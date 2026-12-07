"""明鉴清源 · 服务层：把输入、材料留存、主张拆解、协作图与档案串成一条流程。

职责：面向调用方（Web API / 命令入口 / 测试）的业务门面。
  * 组装依赖：gongshitu.config 的 Settings → Store / Ingestor / LLM / 联网检索；
  * 提供案件生命周期：创建案件、补充或纠错材料、执行调查、批次对比、人工复核、查看日志。

被谁调用：`mingjian.web` 的 HTTP 接口以及脚本入口。
本层不做业务判断——主张拆解在 claims、证据判断在 evidence、失真检测在 distortion、
智能体分工在 agents；这里只负责"编排 + 持久化 + 组装返回值"。

数据流：
  前端 payload → validate_intake → store.create_case（连带首个批次）
  → Ingestor 存材料与快照 → decompose_claims 拆原子主张
  → investigate：build_graph(...).invoke/stream → 智能体读写 store
  → 生成档案（report.build_archive）→ 可选导出 SVG/HTML 产物文件。
"""

from __future__ import annotations

import logging
from typing import Iterator

from gongshitu.config import Settings, get_settings
from gongshitu.llm import build_llm
from gongshitu.search import build_search_tool

from . import graph as mj_graph
from .agents import Agents
from .artifacts import write_artifacts
from .claims import decompose_claims, save_claims
from .ingest import Ingestor
from .intake import validate_intake
from .report import build_archive, diff_batches
from .store import Store
from .tools import ToolExecutor, tool_catalog

logger = logging.getLogger("mingjian.service")


class MingjianService:
    """明鉴清源的业务门面：持有存储、入库、模型与检索四个依赖。

    生命周期：进程内创建一个实例即可；Store 内部有锁并使用 WAL，可跨线程共享。
    降级说明：llm 与 search 都可能为 None（mock 模式 / 初始化失败），
    此时系统退化为"纯规则 + 只用已有材料"，调查流程依然完整，只是不再主动联网。
    """

    def __init__(self, settings: Settings | None = None):
        """装配依赖。

        输入：settings 可选配置，缺省读 gongshitu.config.get_settings()。
        副作用：创建数据库目录与私有快照目录、建表；尝试初始化检索工具（失败只记警告）。
        """
        self.settings = settings or get_settings()
        self.store = Store(
            self.settings.resolved_mingjian_db(),
            self.settings.resolved_mingjian_snapshots(),  # 快照落在私有目录，不经 Web 暴露
        )
        self.ingestor = Ingestor(self.store, timeout=self.settings.search_timeout)
        self.llm = None if self.settings.llm_provider == "mock" else build_llm(self.settings)  # mock 模式不建真实模型，保证离线可复现
        self.search = None
        try:
            self.search = build_search_tool(self.settings)
        except Exception:  # noqa: BLE001
            logger.warning("检索工具初始化失败，明鉴清源将以离线方式运行", exc_info=True)  # 检索不可用即降级：仍可核查用户提交的材料

    # ------------------------------------------------------------ 案件
    def create_case(self, payload: dict) -> dict:
        """创建案件：校验输入 → 建案件与首个批次 → 存材料 → 拆原子主张。

        输入：payload（question / materials / scope / options 等前端表单字段）。
        输出：{case, batch, warnings, materials, claims}，前端据此进入调查页。
        副作用：写 cases / batches / materials / snapshots / claims 表，
                可能联网抓取用户给的链接，并写一条协调员日志。
        在流程中的位置：调查之前的第一步，决定"要核查哪些具体说法"。
        """
        intake = validate_intake(payload)
        options = intake["options"]
        case = self.store.create_case(
            question=intake["question"],
            title=str(payload.get("title") or "").strip(),
            scope_time=intake["scope_time"],
            scope_area=intake["scope_area"],
            options=options,
        )
        case_id, batch_id = case["case_id"], case["active_batch"]
        added = self.ingestor.submit_materials(case_id, batch_id, intake["materials"])
        # 原子主张是后续一切核查的最小单位：一条主张对应一组证据，结论按主张给出
        claims = save_claims(
            self.store, case_id, batch_id,
            decompose_claims(intake["question"], llm=self.llm,
                             material_hint="".join(m.get("text", "")[:200] for m in intake["materials"]),
                             max_claims=int(options.get("max_claims", 8))),
        )
        self.store.log_agent(case_id, batch_id, "调查协调员", "创建调查任务",
                            f"材料 {len(added)} 份，原子主张 {len(claims)} 条")
        return {
            "case": self.store.get_case(case_id),
            "batch": self.store.get_batch(batch_id),
            "warnings": intake["warnings"],
            "materials": added,
            "claims": claims,
        }

    def list_sessions(self, q: str = "", limit: int = 50) -> list[dict]:
        """列出案件（会话）列表，并为每条附带统计数字。

        输入：q 关键字（模糊匹配标题/问题），limit 条数上限。
        输出：案件摘要列表，每项多一个 stats 字段。
        副作用：无（只读）。
        """
        rows = self.store.list_cases(limit=limit, q=q)
        for row in rows:
            row["stats"] = self.store.case_stats(row["case_id"])  # 列表页一次拿全计数，避免前端逐个请求
        return rows

    def get_case(self, case_id: str) -> dict | None:
        """读取单个案件的详情（含统计与全部批次）。

        输入：case_id。
        输出：案件 dict；不存在时返回 None。
        副作用：无（只读）。
        """
        case = self.store.get_case(case_id)
        if case:
            case["stats"] = self.store.case_stats(case_id)
            case["batches"] = self.store.list_batches(case_id)
        return case

    # ------------------------------------------------------------ 补充材料 / 纠错
    def add_materials(self, case_id: str, materials: list, reason: str = "supplement", note: str = "") -> dict:
        """补充材料或提交纠错材料：总是开新批次，绝不覆盖历史结论。

        输入：case_id、materials（原始材料列表）、reason（supplement / correction）、note。
        输出：{batch, materials, claims, diff, note}；diff 是本批次与上一批次的结论差异。
        副作用：新建批次并设为 active_batch、写材料/快照/主张、写协调员日志。
        设计意图：历史批次不可变——纠错不是"改答案"，而是"开新版本"，
        这样任何结论都能追溯到当时依据的材料，也方便前后对比、复盘判断如何被修正。
        """
        case = self.store.get_case(case_id)
        if not case:
            raise ValueError(f"案件不存在：{case_id}")
        intake = validate_intake({"question": case["question"] or "补充材料", "materials": materials})
        if not intake["materials"]:
            raise ValueError("没有可提交的有效材料")
        reason = reason if reason in ("supplement", "correction") else "supplement"  # 只接受两种已知原因
        batch = self.store.create_batch(case_id, reason=reason, note=note or "补充/纠错材料")  # 新批次 = 新版本，旧批次原样保留
        self.store.update_case(case_id, active_batch=batch["batch_id"], status="investigating")
        added = self.ingestor.submit_materials(case_id, batch["batch_id"], intake["materials"])
        claim_rows = save_claims(
            self.store, case_id, batch["batch_id"],
            decompose_claims(case["question"], llm=self.llm,
                             material_hint="".join(m.get("text", "")[:200] for m in intake["materials"]),
                             max_claims=int((case.get("options") or {}).get("max_claims", 8))),
        )
        batches = self.store.list_batches(case_id)
        previous = batches[-2]["batch_id"] if len(batches) >= 2 else ""
        # 与上一批次对比只读差异，不改动任何历史记录（这也是批次不可变带来的能力）
        diff = diff_batches(self.store, case_id, previous, batch["batch_id"]) if previous else None
        self.store.log_agent(case_id, batch["batch_id"], "调查协调员",
                            "新建调查批次" if reason == "supplement" else "接收纠错材料",
                            f"批次 {batch['seq']}，材料 {len(added)} 份（历史结论保留，不直接覆盖）")
        return {"batch": batch, "materials": added, "claims": claim_rows, "diff": diff,
                "note": "纠错材料进入待复核流程，不直接覆盖现有结论。" if reason == "correction" else
                        "新材料已进入新批次，历史批次与结论保持不变。"}

    # ------------------------------------------------------------ 调查
    def _build(self, case: dict):
        """按案件选项装配执行器与智能体集合。

        输入：case（含 options）。
        输出：(options, executor, agents)。
        副作用：无（不写库）；executor 的预算从 0 开始计，每次调查重新计算。
        说明：预算与来源上限来自案件选项，是限制单次调查规模的硬约束。
        """
        options = dict(case.get("options") or {})
        executor = ToolExecutor(
            self.store, self.ingestor, search=self.search,
            budget_units=options.get("budget_units", 24),
            max_sources=options.get("max_sources", 12),
        )
        agents = Agents(self.store, self.ingestor, executor, llm=self.llm, options=options)
        return options, executor, agents

    def investigate(self, case_id: str, batch_id: str | None = None, save_artifacts: bool = True) -> dict:
        """执行一次完整调查（同步版）：跑完协作图后返回档案。

        输入：case_id、可选 batch_id（缺省用案件当前批次）、是否导出图表产物。
        输出：档案 dict（主张/材料/关系… + run 运行信息 + tool_catalog）。
        副作用：智能体内部写证据/关系/日志；这里还更新案件状态，并可写 SVG/Markdown/HTML 产物文件。
        在流程中的位置：核心入口，由前端"开始调查"触发。
        """
        case = self.store.get_case(case_id)
        if not case:
            raise ValueError(f"案件不存在：{case_id}")
        batch_id = batch_id or case.get("active_batch") or ""
        options, executor, agents = self._build(case)
        self.store.update_case(case_id, status="investigating")  # 先置为调查中，避免中途失败时仍显示旧状态
        compiled = mj_graph.build_graph(agents)
        final = compiled.invoke(mj_graph.initial_state(case_id, batch_id))
        status = "needs_review" if (final.get("review") or {}).get("human_review") else "done"  # 有转人工项则待复核
        # 先落案件状态，再生成档案，保证档案里的状态是最新的
        self.store.update_case(case_id, status=status)
        archive = final.get("archive") or build_archive(self.store, case_id, batch_id=batch_id or None)
        # run 字段记录本轮"为什么停、花了多少预算"，让过程可解释、可复盘
        archive["run"] = {
            "rounds": final.get("round", 0),
            "stop_reason": final.get("stop_reason", ""),
            "review": final.get("review", {}),
            "budget_used": round(executor.used_units, 1),
            "budget_units": executor.budget_units,
            "relations": final.get("relations", 0),
            "source_groups": final.get("source_groups", 0),
        }
        archive["tool_catalog"] = tool_catalog()  # 附上白名单清单，前端可展示"系统做过/能做哪些动作"
        archive["case"]["status"] = status
        if save_artifacts:
            try:
                archive["artifacts"] = write_artifacts(archive, self.settings.resolved_mingjian_artifacts())
            except Exception:  # noqa: BLE001
                logger.warning("图表导出失败（不影响档案）", exc_info=True)  # 产物是附属品，导出失败不应让调查结果丢失
        return archive

    def iter_investigate(self, case_id: str, batch_id: str | None = None) -> Iterator[dict]:
        """流式：逐节点返回协作进度，最后返回档案。

        输入：同 investigate（case_id、可选 batch_id）。
        输出：生成器，依次 yield
              {"type": "start"} → 若干 {"type": "node"} → {"type": "result", archive}。
        副作用：同 investigate（写证据/日志/状态、导出产物）；
                节点事件用于前端 SSE 展示"某个智能体正在做什么"。
        实现要点：compiled.stream(stream_mode="updates") 每步只给出增量，
        因此用 merged 累积出最终状态，档案在最后一次性生成。
        """
        case = self.store.get_case(case_id)
        if not case:
            raise ValueError(f"案件不存在：{case_id}")
        batch_id = batch_id or case.get("active_batch") or ""
        options, executor, agents = self._build(case)
        self.store.update_case(case_id, status="investigating")
        compiled = mj_graph.build_graph(agents)
        state = mj_graph.initial_state(case_id, batch_id)
        labels = {
            # 节点名 → 中文提示：前端进度条直接显示，让用户看懂"谁在干活"
            "coordinator": "调查协调员：制定调查计划与补查任务",
            "collector": "信源搜集员：检索与抓取材料",
            "tracker": "出处追踪员：分析引用与转载关系",
            "verifier": "证据核查员：定位引文并核对语义",
            "reviewer": "复核编辑：检查引用、范围与推理",
            "archive": "生成事件事实档案",
        }
        merged = dict(state)  # 增量合并：最终等价于 invoke 得到的完整状态
        yield {"type": "start", "case_id": case_id, "batch_id": batch_id}
        for chunk in compiled.stream(state, stream_mode="updates"):
            for node, update in chunk.items():
                merged.update(update or {})
                # update 中排除 archive，避免把整份档案塞进每个进度事件（体积过大）
                yield {"type": "node", "node": node, "label": labels.get(node, node),
                       "update": {k: v for k, v in (update or {}).items() if k not in ("archive",)}}
        archive = merged.get("archive") or build_archive(self.store, case_id, batch_id=batch_id or None)
        status = "needs_review" if (merged.get("review") or {}).get("human_review") else "done"
        archive["run"] = {
            "rounds": merged.get("round", 0),
            "stop_reason": merged.get("stop_reason", ""),
            "review": merged.get("review", {}),
            "budget_used": round(executor.used_units, 1),
            "budget_units": executor.budget_units,
        }
        archive["tool_catalog"] = tool_catalog()
        archive["case"]["status"] = status
        self.store.update_case(case_id, status=status)  # 流式版本同样要落案件状态
        try:
            archive["artifacts"] = write_artifacts(archive, self.settings.resolved_mingjian_artifacts())
        except Exception:  # noqa: BLE001
            logger.warning("图表导出失败（不影响档案）", exc_info=True)
        yield {"type": "result", "archive": archive}

    # ------------------------------------------------------------ 查询与导出
    def archive(self, case_id: str, batch_id: str | None = None) -> dict:
        """只读：按批次生成事件事实档案，不执行任何调查动作。"""
        return build_archive(self.store, case_id, batch_id=batch_id)

    def diff(self, case_id: str, batch_a: str = "", batch_b: str = "") -> dict:
        """对比两个批次的结论差异（默认倒数第二版 vs 最新版）。

        输入：case_id、两个批次 id（可为空，空则自动取最近的两次）。
        输出：diff_batches 的结果（新增/消失/变化的主张与证据）。
        副作用：无（只读）。批次不足两个时抛 ValueError。
        """
        batches = self.store.list_batches(case_id)
        if len(batches) < 2:
            raise ValueError("只有一个批次，暂无可对比的版本")
        batch_a = batch_a or batches[-2]["batch_id"]  # 历史批次只增不改，所以"版本对比"总是成立
        batch_b = batch_b or batches[-1]["batch_id"]
        return diff_batches(self.store, case_id, batch_a, batch_b)

    def artifact_file(self, case_id: str, name: str):
        """返回某类产物文件的路径；文件缺失时重建档案并重新导出。

        输入：case_id、name（relation_graph / dual_timeline / evidence_matrix /
              report_markdown / report_html 之一）。
        输出：Path。
        副作用：可能写文件（首次访问或文件被删时）。
        """
        folder = self.settings.resolved_mingjian_artifacts()
        suffixes = {
            # 白名单式映射：未列出的名字一律拒绝，避免用 name 拼路径造成目录穿越
            "relation_graph": "_relation_graph.svg",
            "dual_timeline": "_dual_timeline.svg",
            "evidence_matrix": "_evidence_matrix.svg",
            "report_markdown": "_report.md",
            "report_html": "_report.html",
        }
        if name not in suffixes:
            raise ValueError(f"未知产物：{name}")
        path = folder / f"{case_id}{suffixes[name]}"
        if not path.exists():
            archive = self.archive(case_id)
            write_artifacts(archive, folder)  # 文件可能被清理掉了：重建一次再返回
        if not path.exists():
            raise ValueError(f"产物不存在：{name}")
        return path

    def add_review_action(self, case_id: str, claim_id: str, decision: str, reason: str, reviewer: str = "人工审核员") -> dict:
        """记录人工复核动作，并按需调整案件状态。

        输入：case_id、claim_id、decision（approve / rework / human）、reason、reviewer。
        输出：写入的 review_actions 记录。
        副作用：写 review_actions 与 agent_log；decision=rework 时把案件退回 investigating。
        说明：人工复核是返工循环之外的最后一道闸门，结论里始终保留人的决定痕迹。
        """
        if decision not in ("approve", "rework", "human"):  # 只接受三种已知决策，防止前端传入任意值
            raise ValueError("decision 必须是 approve / rework / human")
        case = self.store.get_case(case_id)
        if not case:
            raise ValueError(f"案件不存在：{case_id}")
        action = self.store.add_review_action(case_id, case.get("active_batch", ""), claim_id, reviewer, decision, reason)
        self.store.log_agent(case_id, case.get("active_batch", ""), reviewer,
                            f"人工复核：{decision}", f"{claim_id}｜{reason}")
        if decision == "rework":
            self.store.update_case(case_id, status="investigating")  # 返工要重新进入调查流程；其它决策保持现状
        return action

    def log_view(self, case_id: str) -> dict:
        """汇总一个案件的过程日志（供前端"日志"页展示）。

        输出：{agent_log 协作日志, tool_calls 工具调用, review_actions 复核动作, tools 白名单清单}。
        副作用：无（只读）。
        """
        return {
            "agent_log": self.store.list_agent_log(case_id),
            "tool_calls": self.store.list_tool_calls(case_id),
            "review_actions": self.store.list_review_actions(case_id),
            "tools": tool_catalog(),
        }
