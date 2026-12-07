"""明鉴清源 · 五类智能体（调查协调员 / 信源搜集员 / 出处追踪员 / 证据核查员 / 复核编辑）。

职责与输出对应设计文档「多智能体调用机制」表：
  协调员 → 调查计划、补查任务、结束原因
  搜集员 → 来源快照、检索范围、资料缺口
  追踪员 → 确定关系、疑似关系与追溯限制
  核查员 → 主张结论、依据与补查请求
  复核编辑 → 通过、返工或待人工复核

分工原则：
  * 每个角色只负责一种判断，且只能通过 `ToolExecutor` 访问外部世界（联网/抓取）；
  * 角色之间不直接调用，靠共享 state 与数据库交接（见 mingjian.graph 的节点与路由）。

被谁调用：`mingjian.graph.build_graph` 把本类五个方法注册为 LangGraph 节点；
本模块自身不做流程控制，只回答"我这一步产出什么"。

数据流：读 state（case_id/batch_id/plan/round…）→ 用 store 查主张与证据、
用 executor 调白名单工具 → 结论写回 store（证据/日志），并返回增量 dict 交给图合并。
"""

from __future__ import annotations

import logging
import re
from typing import Any

from . import provenance
from .claims import claim_query, missing_dimensions
from .distortion import detect_all, human_review_reasons
from .evidence import claim_conclusion, judge_evidence

logger = logging.getLogger("mingjian.agents")

AGENT_NAMES = {
    "coordinator": "调查协调员",
    "collector": "信源搜集员",
    "tracker": "出处追踪员",
    "verifier": "证据核查员",
    "reviewer": "复核编辑",
}

_STOPWORDS = set("的了和与及或在是有为对将要把被这那其也就都还一个我们他们你们以及等等等")


def keywords(text: str, n: int = 2) -> set[str]:
    """把文本切成 n-gram 关键词集合，用于粗排"主张与段落是否相关"。

    输入：text 原文；n 片段长度（默认二元）。
    输出：去标点、去停用词后的字符片段集合。
    说明：这是成本极低的相似度近似，只用于挑候选段落；
    真正的语义判断交给 evidence.judge_evidence，避免"字面像"被当成"事实上成立"。
    """
    clean = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", text or "")  # 去标点与空白，避免符号干扰切分
    clean = "".join(ch for ch in clean if ch not in _STOPWORDS)  # 去高频虚词，减少"的/了/和"这类零信息片段
    return {clean[i:i + n] for i in range(max(0, len(clean) - n + 1))}  # 滑动窗口切 n-gram


class Agents:
    """五类智能体的确定性实现（可选用大模型增强）。

    共同约定：
      * 输入都是图状态 state（至少含 case_id / batch_id），输出都是"增量 dict"，由 LangGraph 合并；
      * 副作用统一走 store（写证据、写日志）与 executor（联网/抓取），方法本身不碰网络；
      * 关键判断（引文校验、结论、失真）委托给 evidence / distortion / provenance 模块，
        原则是"程序算得出来的就不交给模型猜"，模型只在可选处做语义增强。
    """

    def __init__(self, store, ingestor, executor, llm: Any | None = None, options: dict | None = None):
        """保存依赖，不执行任何调查动作。

        参数：store 存储层、ingestor 材料入库器、executor 工具执行器、
        llm 可选大模型（None 时全走确定性规则）、options 案件级配置
        （max_rounds / max_queries / search_results / fetch_per_query / enable_search 等）。
        副作用：无；真正写库发生在各角色方法内部。
        """
        self.store = store
        self.ingestor = ingestor
        self.executor = executor
        self.llm = llm
        self.options = options or {}

    # ------------------------------------------------------------ 协调员
    def coordinator(self, state: dict) -> dict:
        """调查协调员：找证据缺口、定补查查询、决定走向与停止条件。

        输入：state（至少含 case_id / batch_id / round）。
        输出增量：plan（本轮计划快照）、gaps（缺证据的主张）、stop_reason、route、status。
        副作用：写一条 agent_log。
        在流程中的位置：图的第一站，也是每轮补查后"是否继续"的裁判。
        设计要点：
          * 只把"没有任何通过定位校验的证据"的主张计为缺口——
            "没找到证据"不等于"说法错误"，所以这里产出的是补查任务，不是否定结论；
          * route 的三种有效走向：collect（去搜集）、track（跳过补查直接追踪）、archive（结束）；
          * 全部停止条件都显式写在下面，确保任何路径都会终止。
        """
        case_id, batch_id = state["case_id"], state["batch_id"]
        claims = self.store.list_claims(case_id, batch_id=batch_id) or self.store.list_claims(case_id)  # 当前批次优先，没有则回退到案件全部主张
        gaps = []
        for claim in claims:
            evidence = self.store.list_evidence(case_id, claim_id=claim["claim_id"])
            verified = [e for e in evidence if e["quote_ok"]]  # 只有通过程序位置校验的证据才算"已核到"
            if not verified:
                gaps.append(
                    {
                        "claim_id": claim["claim_id"],
                        "text": claim["text"],
                        "query": claim_query(claim),
                        "missing_dimensions": missing_dimensions(claim),
                    }
                )
        # 三个硬上限：补查轮数、是否允许联网、剩余预算
        max_rounds = int(self.options.get("max_rounds", 3))
        search_enabled = bool(self.options.get("enable_search", True))
        budget_left = self.executor.budget_units - self.executor.used_units

        stop_reason = ""
        if not claims:
            stop_reason = "没有可核查的原子主张"  # 结束条件一：没有核查对象
        elif int(state.get("round", 0)) >= max_rounds:
            stop_reason = f"达到补查轮数上限（{max_rounds} 轮）"  # 结束条件二：防止无限返工
        elif budget_left <= 0:
            stop_reason = "检索/抓取预算已用尽"  # 结束条件三：防止无限检索/抓取
        elif not gaps and int(state.get("round", 0)) > 0:
            stop_reason = "已无证据缺口"  # 结束条件四：补查过一轮后确实无事可做

        if stop_reason:
            route = "archive"
        elif gaps and search_enabled and budget_left > 0 and (
            int(state.get("round", 0)) == 0 or state.get("need_more")
        ):
            # 有缺口、允许联网、还有预算，且是首轮或上一轮明确要求补查：去搜集
            route = "collect"
        else:
            # 不补查时也必须先做出处追踪（确定关系与独立性），再进入证据核查
            route = "track"

        # 计划写进 state，同时也是给界面展示的"当前决策"快照
        plan = {
            "claims_total": len(claims),
            "gaps": gaps,
            "queries": [g["query"] for g in gaps if g["query"]][: int(self.options.get("max_queries", 3))],
            "search_enabled": search_enabled,
            "budget_left": round(budget_left, 1),
            "stop_reason": stop_reason,
            "route": route,
        }
        self.store.log_agent(case_id, batch_id, AGENT_NAMES["coordinator"], "制定调查计划",
                             f"主张 {len(claims)} 条，缺口 {len(gaps)} 条，路径 {route}"
                             + (f"，停止原因：{stop_reason}" if stop_reason else ""))
        return {"plan": plan, "gaps": gaps, "stop_reason": stop_reason, "route": route,
                "status": "协调完成"}

    # ------------------------------------------------------------ 搜集员
    def collector(self, state: dict) -> dict:
        """信源搜集员：按计划中的查询做检索与抓取，把材料变成快照。

        输入：state["plan"]["queries"]（协调员给出的补查查询）。
        输出增量：added_sources / added_materials / collector_gaps、round+1、need_more、stop_reason。
        副作用：通过 executor 调用 web_search / fetch_url / add_text_material，
                会联网、会写快照文件，并由执行器写 tool_calls 日志。
        在流程中的位置：协调员判定需要补查时进入；产出由后续追踪员与核查员消费。
        """
        case_id, batch_id = state["case_id"], state["batch_id"]
        queries = (state.get("plan") or {}).get("queries") or []
        added: list[dict] = []
        gaps: list[str] = []

        # 每个查询都走白名单工具；单条失败不中断整轮，而是记成缺口交给协调员判断
        for query in queries:
            search = self.executor.call(case_id, batch_id, AGENT_NAMES["collector"], "web_search",
                                        {"query": query, "max_results": int(self.options.get("search_results", 4))})
            if not search["ok"]:
                gaps.append(f"检索失败：{query}（{search.get('error')}）")
                continue
            results = search["data"] or []
            if not results:
                gaps.append(f"未检索到相关材料：{query}")
                continue
            for item in results[: int(self.options.get("fetch_per_query", 2))]:
                url = item.get("url") or ""
                if not url:
                    continue
                fetched = self.executor.call(case_id, batch_id, AGENT_NAMES["collector"], "fetch_url",
                                             {"url": url, "title": item.get("title", "")})
                # 抓取成功且状态为 ok 才算原始来源；其它状态（unreachable/http_error/empty）走线索分支
                if fetched["ok"] and (fetched["data"] or {}).get("status") == "ok":
                    added.append(fetched["data"])
                else:
                    # 抓取失败：保留摘要作为线索（不作为原始证据）
                    snippet = item.get("snippet") or ""
                    if snippet:
                        # 摘要入库时标 is_abstract=True：之后只能当线索，不能充当原始证据
                        clue = self.executor.call(
                            case_id, batch_id, AGENT_NAMES["collector"], "add_text_material",
                            {"text": snippet, "title": item.get("title", "") or url,
                             "url": url, "publisher": item.get("source_name", ""),
                             "publish_time": item.get("publish_time", ""), "is_abstract": True},
                        )
                        if clue["ok"]:
                            added.append(clue["data"])
                        gaps.append(f"原文不可访问，仅保留摘要线索：{url}")
                    else:
                        gaps.append(f"抓取失败且无摘要：{url}")

        new_sources = len([a for a in added if not a.get("is_abstract")])  # 只数原始来源：摘要线索不算新增证据
        stop = ""
        if not added:
            stop = "未找到新增证据，停止补查并保留证据不足"  # 一轮颗粒无收：明确停止原因，避免空转
        self.store.log_agent(case_id, batch_id, AGENT_NAMES["collector"], "执行检索与抓取",
                             f"查询 {len(queries)} 条，新增材料 {len(added)} 份（原始来源 {new_sources}）")
        return {
            # round 加一；need_more 需"确有新增原始来源，且上一轮仍在要补查"才为真
            "added_sources": new_sources,
            "added_materials": added,
            "collector_gaps": gaps,
            "round": int(state.get("round", 0)) + 1,
            "need_more": bool(new_sources) and bool(state.get("need_more")),
            "stop_reason": stop or state.get("stop_reason", ""),
            "status": "搜集完成",
        }

    # ------------------------------------------------------------ 追踪员
    def tracker(self, state: dict) -> dict:
        """出处追踪员：分析来源之间的转载/引用/链接关系与同源簇。

        输入：state（用 case_id / batch_id 定位本批次的快照）。
        输出增量：relations（总边数）、confirmed_relations、candidate_relations、
                  source_groups、trace_limitation。
        副作用：写一条 agent_log；关系本身由 provenance.build_relations 落库。
        在流程中的位置：核查之前。只有先知道"哪些来源其实是同一来源"，
        核查员才能判断证据是否相互独立，而不是把同一篇通稿复制多次当成多方印证。
        """
        case_id, batch_id = state["case_id"], state["batch_id"]
        relations = provenance.build_relations(self.store, case_id, batch_id)
        groups = provenance.same_source_groups(self.store, case_id)
        # 确定关系（转载/引用/链接）才真正建边，进入关系图
        confirmed = [r for r in relations if r["kind"] in provenance.CONFIRMED_KINDS]
        # 疑似同源只作为候选，不建边：看起来像不等于就是，提示给人看、判断留给复核
        candidates = [r for r in relations if r["kind"] == provenance.CANDIDATE_KIND]
        self.store.log_agent(case_id, batch_id, AGENT_NAMES["tracker"], "分析出处关系",
                             f"确定关系 {len(confirmed)} 条，疑似同源候选 {len(candidates)} 条，来源簇 {len(groups)} 个")
        return {
            "relations": len(relations),
            "confirmed_relations": len(confirmed),
            "candidate_relations": len(candidates),
            "source_groups": len(groups),
            # 重要的限制声明：不推断全网首发，避免"本次收集范围内最早"被误读为"最初来源"
            "trace_limitation": "不推断全网首发；最早记录仅表述为本次收集范围内最早可见记录。",
            "status": "追踪完成",
        }

    # ------------------------------------------------------------ 核查员
    def verifier(self, state: dict) -> dict:
        """证据核查员：为主张找到最相关的原文段落，写入带偏移的证据记录。

        输入：当前批次主张 + 案件全部快照。
        输出增量：evidence_added、conclusions（每条主张的最终结论）、recheck_requests（缺依据的主张）。
        副作用：写 evidence 表（含 snapshot_id / paragraph_id / start / end / quote）与 agent_log。
        在流程中的位置：追踪员之后、复核编辑之前。
        设计要点：证据必须绑定"哪个快照的哪一段、从第几个字符到第几个字符"，
        这样复核时能一键跳回原文，而不是只信一句"有资料显示"。
        """
        case_id, batch_id = state["case_id"], state["batch_id"]
        claims = self.store.list_claims(case_id, batch_id=batch_id) or self.store.list_claims(case_id)
        snapshots = self.store.list_snapshots(case_id)
        added = 0
        conclusions: list[dict] = []
        requests: list[str] = []

        for claim in claims:
            claim_kw = keywords(claim["text"])
            best: tuple[int, dict, dict] | None = None
            for snapshot in snapshots:
                if snapshot["status"] not in ("ok", "manual"):
                    continue  # 只用状态正常的快照：抓取失败的页面没有可引用的原文
                for paragraph in self.store.list_paragraphs(snapshot["snapshot_id"]):
                    score = len(claim_kw & keywords(paragraph["text"]))
                    if score < 2:
                        continue  # 关键词交集 < 2 视为不相关，压低误配成"依据"的概率
                    if best is None or score > best[0]:
                        best = (score, snapshot, paragraph)  # 保留重合度最高的段落作为候选依据
            if best is None:
                # 找不到可定位段落：记为补查请求，而不是判"说法错误"——没找到证据 ≠ 有反证
                requests.append(f"{claim['claim_id']} 缺少可定位的原文依据，建议补查")
                continue

            _score, snapshot, paragraph = best
            result = judge_evidence(
                self.store, case_id, claim, snapshot["snapshot_id"],
                paragraph_id=paragraph["paragraph_id"],
                start=paragraph["start"], end=paragraph["end"], quote=paragraph["text"],
                llm=self.llm,
            )
            # 落证据：位置（快照/段落/start/end）与引文一起存，保证结论能回溯到原文
            self.store.add_evidence(
                claim["claim_id"], case_id, batch_id,
                snapshot_id=snapshot["snapshot_id"], paragraph_id=result["paragraph_id"],
                start=result["start"], end=result["end"], quote=paragraph["text"],
                quote_ok=result["quote_ok"], verify_note=result["verify_note"],
                judgement=result["judgement"], reason=result["reason"], weight=result["weight"],
            )
            added += 1

        # 全部证据落库后再统一出结论，避免结论读到半截数据
        for claim in claims:
            conclusions.append(claim_conclusion(self.store, case_id, claim))
        self.store.log_agent(case_id, batch_id, AGENT_NAMES["verifier"], "逐条核对证据",
                             f"新增证据 {added} 条，结论 {len(conclusions)} 条，补查请求 {len(requests)} 条")
        return {
            "evidence_added": added,
            "conclusions": conclusions,
            "recheck_requests": requests,
            "status": "核查完成",
        }

    # ------------------------------------------------------------ 复核编辑
    def reviewer(self, state: dict) -> dict:
        """复核编辑：检查证据是否可靠、是否存在失真，决定通过 / 返工 / 人工。

        输入：当前批次主张（含已写入的证据与失真检测结果）。
        输出增量：review（决策与分类清单）、need_more、route、status。
        副作用：写 review_actions 与 agent_log。
        在流程中的位置：核查之后；它既是返工循环的出口，也是"交给人"的入口。
        设计要点：返工不是自动重试，必须同时满足"有返工项、未超轮数、还有预算、允许联网"。
        """
        case_id, batch_id = state["case_id"], state["batch_id"]
        claims = self.store.list_claims(case_id, batch_id=batch_id) or self.store.list_claims(case_id)
        distortions = detect_all(self.store, case_id, batch_id, claims)
        rework: list[str] = []
        human: list[str] = []
        approved: list[str] = []

        # 三条出口：返工（无依据）、人工（依据冲突）、通过（含仅有失真提示的情况）
        for claim in claims:
            evidence = self.store.list_evidence(case_id, claim_id=claim["claim_id"])
            verified = [e for e in evidence if e["quote_ok"]]
            finding = [f for f in distortions["findings"] if f["claim_id"] == claim["claim_id"]]
            reasons = human_review_reasons(claim, finding)

            if not verified:
                rework.append(claim["claim_id"])
                reasons.append("缺少通过位置校验的依据，退回补查")  # 无依据 ≠ 说法错误：退回补查而不是判假
            elif any(e["judgement"] == "conflict" for e in verified):
                human.append(claim["claim_id"])
                reasons.append("依据之间存在冲突，需人工判断")  # 程序无法裁决时交给人，不硬下结论
            elif finding:
                approved.append(claim["claim_id"])   # 结论可给出，但保留失真提示与人工复核项
            else:
                approved.append(claim["claim_id"])

            if reasons:
                # 只要留下理由就写一条复核记录：通过/返工/人工都要留痕，便于事后追责与复盘
                self.store.add_review_action(
                    case_id, batch_id, claim["claim_id"], AGENT_NAMES["reviewer"],
                    "rework" if claim["claim_id"] in rework else ("human" if claim["claim_id"] in human else "approve"),
                    "；".join(reasons),
                )

        # 决策优先级：有返工项先返工，其次转人工，否则通过
        decision = "rework" if rework else ("human_review" if human else "approve")
        # 返工的四个前提必须同时成立，任一不满足就结束，防止"返工—补查"无限循环
        can_rework = (
            decision == "rework"
            and int(state.get("round", 0)) < int(self.options.get("max_rounds", 3))
            and self.executor.budget_units - self.executor.used_units > 0
            and bool(self.options.get("enable_search", True))
        )
        self.store.log_agent(case_id, batch_id, AGENT_NAMES["reviewer"], "复核引用与推理",
                             f"结论 {decision}：通过 {len(approved)}、返工 {len(rework)}、待人工复核 {len(human)}")
        return {
            "review": {
                "decision": decision,
                "approved": approved,
                "rework": rework,
                "human_review": human,
                "distortions": distortions["count"],
                "distortion_categories": distortions["categories"],
            },
            "need_more": can_rework,
            "route": "rework" if can_rework else "archive",  # 交给图：rework 回搜集员，archive 去归档
            "status": "复核完成",
        }
