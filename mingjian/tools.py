"""明鉴清源 · 受控工具集与执行器。

设计文档要求：角色提出行动后，由**执行器验证参数并调用白名单工具**，再将结果返回角色；
并限制主张数、来源数、调用数与返工轮数（预算控制）。

职责：
  * `TOOL_SPECS` 是工具白名单：登记每个工具的参数类型、花费（cost）、是否会新增来源；
  * `ToolExecutor` 是唯一执行入口：校验参数 → 扣预算 → 检查来源上限 → 分发执行 → 写调用日志；
  * `tool_catalog()` 把白名单整理成界面可展示的清单。

被谁调用：
  * `mingjian.agents` 里的搜集员/核查员等角色只通过 `executor.call(...)` 行动，
    不直接联网、也不直接写文件——这是"工具白名单"真正生效的地方；
  * `mingjian.service` 在归档时把 `tool_catalog()` 放进档案，供前端展示系统能做什么。

数据流：
  智能体意图（工具名 + 参数） → ToolExecutor.call → validate 清洗
  → 预算/来源上限检查 → _dispatch（检索/抓取/读快照/定位引文）
  → 结果由 Ingestor 落成快照与段落，同时写 tool_calls 审计日志 → 返回给智能体。
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger("mingjian.tools")

# 工具白名单：智能体只能请求这里登记过的动作，名字以外的调用会被 validate 直接拒绝。
# 每条规格包含四类信息：
#   desc        —— 给模型/界面看的说明，也限定了模型能想象的操作范围；
#   required/optional —— 参数名与期望类型，validate 按此校验与清洗；
#   cost        —— 单次消耗的预算单位；贵的动作（抓网页）更贵，促使智能体先检索再抓取；
#   adds_source —— 是否产生新来源快照，True 的工具要受 max_sources 上限约束。
# 白名单的意义：把"智能体能做什么"收敛成可枚举的集合，
# 模型无法凭空发明读写本地文件、执行命令等动作；新增能力必须显式改这里与 _dispatch。
TOOL_SPECS: dict[str, dict[str, Any]] = {
    # 联网检索：只返回候选来源（标题/链接/摘要），不保存快照，因此不占来源名额。
    "web_search": {
        "desc": "联网检索公开材料（只返回候选来源，摘要仅作线索）",
        "required": {"query": str},
        "optional": {"max_results": int},
        "cost": 1.0,
        "adds_source": False,
    },
    # 抓取网页：会真正落一份原文快照，成本最高（2.0），并且计入 max_sources。
    "fetch_url": {
        "desc": "抓取公开网页并保存快照（失败保留状态）",
        "required": {"url": str},
        "optional": {"title": str},
        "cost": 2.0,
        "adds_source": True,
    },
    # 录入文字材料：用户粘贴的原文，或抓取失败后保留的摘要线索（is_abstract=True）。
    "add_text_material": {
        "desc": "把用户或补查得到的文字保存为快照",
        "required": {"text": str},
        "optional": {"title": str, "url": str, "publisher": str, "publish_time": str, "is_abstract": bool},
        "cost": 0.5,
        "adds_source": True,
    },
    # 以下为"零成本"的读取/比对类工具：只读已有快照，不联网、不新增来源，故预算为 0。
    "read_snapshot": {
        "desc": "读取快照正文（可限定范围）",
        "required": {"snapshot_id": str},
        "optional": {"max_chars": int},
        "cost": 0.0,
        "adds_source": False,
    },
    # 定位引文：返回 (快照, 段落, start, end, 引文) 五元组，
    # 是"证据必须能回到原文第几个字符"这一原则的技术支撑。
    "match_quote": {
        "desc": "在快照中定位引文并返回五元组",
        "required": {"snapshot_id": str, "quote": str},
        "optional": {},
        "cost": 0.0,
        "adds_source": False,
    },
    # 比较两份快照：相似度 + 最长相同片段，用来提示转载/同源，但只是参考线索。
    "compare_text": {
        "desc": "比较两份快照的相似度与最长相同片段",
        "required": {"snapshot_a": str, "snapshot_b": str},
        "optional": {},
        "cost": 0.0,
        "adds_source": False,
    },
    "list_snapshots": {
        "desc": "列出当前案件已保存的来源快照",
        "required": {},
        "optional": {},
        "cost": 0.0,
        "adds_source": False,
    },
}


class BudgetExceeded(RuntimeError):
    """预算耗尽（保留的显式异常类型）。

    `ToolExecutor.call` 目前用返回值 {"ok": False, "error": "budget_exhausted"} 表达失败，
    不主动抛出；保留该类型，方便调用方或后续扩展在需要"硬失败"时统一捕获。
    """


class SourceLimitExceeded(RuntimeError):
    """来源数量超限（保留的显式异常类型），语义同上：当前以 error 字段返回。"""


class ToolExecutor:
    """白名单工具执行器：参数校验 → 预算/来源上限 → 执行 → 记录日志。

    它是智能体与外部世界之间唯一的闸门：
      * 智能体只能说"我要调用 web_search"并给出参数，不能自己联网或写文件；
      * 每次调用都落 `tool_calls` 表，天然形成可审计的操作轨迹；
      * 预算（budget_units）与来源数（max_sources）共同防止无限循环与失控抓取。
    """

    def __init__(
        self,
        store,
        ingestor,
        search: Any | None = None,
        budget_units: float = 24.0,
        max_sources: int = 12,
    ):
        """保存依赖并初始化预算计数，不执行任何工具。

        参数：
            store        —— 存储层，用于查快照、写工具调用日志；
            ingestor     —— 材料入库器，抓网页/录文字时由它生成快照；
            search       —— 联网检索对象（可为 None，此时 web_search 返回空列表）；
            budget_units —— 本案件可消耗的预算总量（一次调查共享同一个实例）；
            max_sources  —— 本案件允许新增的来源快照上限。
        副作用：仅保存引用，不写库；used_units 从 0 开始累计。
        """
        self.store = store
        self.ingestor = ingestor
        self.search = search
        self.budget_units = float(budget_units)
        self.max_sources = int(max_sources)
        self.used_units = 0.0

    # ------------------------------------------------------------ 校验
    def validate(self, name: str, params: dict) -> dict:
        """按白名单规格校验并清洗参数。

        输入：name 工具名，params 智能体给出的原始参数（可能是模型生成的任意类型/任意键）。
        输出：只保留白名单声明过的键、且类型已归一化的新字典。
        异常：工具不在白名单、缺必填参数、类型不符、参数过长时抛 ValueError。
        设计意图：模型输出不可信，必须在这里"挡一次"，防止畸形参数流入执行层。
        """
        spec = TOOL_SPECS.get(name)  # 白名单查找：未登记的名字直接拒绝，模型无法调用系统未开放的能力
        if spec is None:
            raise ValueError(f"工具不在白名单内：{name}")
        cleaned: dict[str, Any] = {}
        # 必填参数：缺失或空串都视为不合格，避免"空查询"浪费预算
        for key, expected in spec["required"].items():
            if key not in params or params[key] in (None, ""):
                raise ValueError(f"工具 {name} 缺少必填参数：{key}")
            value = params[key]
            # 类型归一：模型常把 5 写成 "5"，允许一次安全的整数转换
            if expected is int and not isinstance(value, int):
                try:
                    value = int(value)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"参数 {key} 需为整数") from exc
            if expected is str and not isinstance(value, str):
                raise ValueError(f"参数 {key} 需为字符串")
            if expected is str and len(str(value)) > 4000:  # 长度上限：防止把整篇网页塞进参数，撑爆日志与落库
                raise ValueError(f"参数 {key} 过长")
            cleaned[key] = value
        # 可选参数：存在才清洗；转换失败直接丢弃，不影响主流程
        for key, expected in spec["optional"].items():
            if key in params and params[key] is not None:
                value = params[key]
                if expected is int:
                    try:
                        value = int(value)
                    except (TypeError, ValueError):
                        continue
                elif expected is bool:
                    value = bool(value)
                elif expected is str:
                    value = str(value)
                cleaned[key] = value
        return cleaned

    # ------------------------------------------------------------ 执行
    def call(self, case_id: str, batch_id: str, agent: str, name: str, params: dict) -> dict:
        """执行一次工具调用（成功与失败都返回结构化结果，不向上抛异常）。

        输入：case_id/batch_id 定位数据归属，agent 是调用者（写入审计日志），
              name 工具名，params 原始参数。
        输出：{"ok": bool, "error": str, "data": Any, "cost": float}。
        副作用：写 tool_calls 表；adds_source 类工具还会抓网页、写快照文件。
        设计意图：失败以返回值表达，智能体读到错误后可以改参数重试，
        但每次重试都会计费/记账，从而被预算自然限制住。
        """
        try:
            cleaned = self.validate(name, params)
        except ValueError as exc:
            # 第一步：校验失败不计费，只记一条失败日志，让智能体看到错误并自行改正
            self.store.log_tool_call(case_id, batch_id, agent, name, params or {}, False, error=str(exc), cost_units=0.0)
            return {"ok": False, "error": str(exc), "data": None}

        spec = TOOL_SPECS[name]
        cost = float(spec["cost"])
        # 第二步：预算闸门。预算不够就拒绝执行，这是防止无限检索/抓取的第一道硬约束
        if self.used_units + cost > self.budget_units:
            self.store.log_tool_call(case_id, batch_id, agent, name, cleaned, False,
                                     error="budget_exhausted", cost_units=0.0)
            return {"ok": False, "error": "budget_exhausted", "data": None}

        if spec["adds_source"]:
            # 第三步：来源上限。只有会新增快照的工具才检查，避免同一案件无限膨胀
            current = len(self.store.list_snapshots(case_id))
            if current >= self.max_sources:
                self.store.log_tool_call(case_id, batch_id, agent, name, cleaned, False,
                                         error="source_limit_reached", cost_units=0.0)
                return {"ok": False, "error": "source_limit_reached", "data": None}

        # 第四步：真正执行。异常在此被捕获并转为 ok=False，智能体拿到的是结构化错误而不是崩溃
        try:
            data = self._dispatch(case_id, batch_id, name, cleaned)
            ok, error = True, ""
        except Exception as exc:  # noqa: BLE001
            logger.warning("工具执行失败 %s", name, exc_info=True)
            data, ok, error = None, False, f"{type(exc).__name__}: {exc}"

        self.used_units += cost  # 第五步：扣费。失败也计费，否则智能体可反复失败重试来绕过预算
        summary = self._summarize(name, data)
        # 第六步：落审计日志，记录清洗后的参数、结果摘要与错误，供前台"日志"页展示
        self.store.log_tool_call(case_id, batch_id, agent, name, cleaned, ok,
                                 result_summary=summary, error=error, cost_units=cost)
        return {"ok": ok, "error": error, "data": data, "cost": cost}

    def _dispatch(self, case_id: str, batch_id: str, name: str, params: dict) -> Any:
        """按工具名分发到具体实现（名字必须已在白名单中）。

        输入：case_id/batch_id 表明数据归属，name 为工具名，params 为清洗后的参数。
        输出：直接返回给智能体的 data（列表或字典）。
        副作用：fetch_url / add_text_material 会写快照文件与库表；其余工具均为只读。
        设计意图：把"能做什么"集中成一张显式分支表，
        新增工具必须同时改 TOOL_SPECS 和这里，不会出现"白名单没写却偷偷生效"的动作。
        """
        if name == "web_search":
            # 检索：只给候选来源，不落库
            return self._web_search(params["query"], int(params.get("max_results", 5)))
        if name == "fetch_url":
            # 抓取：委托 Ingestor 生成快照；失败时状态（unreachable/http_error）同样会落库
            return self.ingestor.submit_material(
                case_id, batch_id,
                {"kind": "url", "url": params["url"], "title": params.get("title", "")},
            )
        if name == "add_text_material":
            # 录入文字：is_abstract=True 表示摘要/线索，后续不会被当作原始证据引用
            return self.ingestor.submit_material(
                case_id, batch_id,
                {
                    "kind": "text", "text": params["text"], "title": params.get("title", ""),
                    "url": params.get("url", ""), "publisher": params.get("publisher", ""),
                    "publish_time": params.get("publish_time", ""),
                    "is_abstract": bool(params.get("is_abstract", False)),
                },
            )
        if name == "read_snapshot":
            # 只读：默认截断到 2000 字，避免把整篇原文灌进模型上下文与日志
            text = self.store.load_snapshot_text(params["snapshot_id"])
            return {"snapshot_id": params["snapshot_id"], "text": text[: int(params.get("max_chars", 2000))]}
        if name == "match_quote":
            # 定位引文：延迟导入避免模块循环依赖；found=False 表示原文里确实找不到这句话
            from .evidence import locate_quote

            located = locate_quote(self.store, case_id, params["snapshot_id"], params["quote"])
            return {"found": bool(located), "location": located}
        if name == "compare_text":
            # 文本比对：同样延迟导入；结果只用于提示疑似同源，不直接判定转载
            from .provenance import longest_common_run, similarity

            a = self.store.load_snapshot_text(params["snapshot_a"])
            b = self.store.load_snapshot_text(params["snapshot_b"])
            return {"similarity": round(similarity(a, b), 3), "longest_common_run": longest_common_run(a, b)}
        if name == "list_snapshots":
            # 快照索引：只返回元数据（标题/链接/状态），让智能体有合法的 snapshot_id 可用，避免编造
            return [
                {"snapshot_id": s["snapshot_id"], "title": s["title"], "url": s["url"],
                 "status": s["status"], "publish_time": s["publish_time"]}
                for s in self.store.list_snapshots(case_id)
            ]
        raise ValueError(f"未实现的工具：{name}")  # 理论上不可达：validate 与 TOOL_SPECS 已挡住白名单外的名字

    def _web_search(self, query: str, max_results: int) -> list[dict]:
        """执行联网检索并归一化字段。

        输入：query 检索词，max_results 单次最多条数。
        输出：统一结构的候选列表（title/url/snippet/source_name/publish_time/level_hint）。
        副作用：访问网络（由注入的 search 对象负责），不写库。
        设计意图：兼容两种检索实现（带 search_many 的对象 / 测试注入的可调用对象），
        并把不同搜索引擎的字段差异对上层隐藏起来。
        """
        if self.search is None:
            return []  # 未配置检索工具时退化为"离线空结果"，保证调查仍能基于已有材料跑完
        if hasattr(self.search, "search_many"):
            results = self.search.search_many([query], per_query=max_results)
        else:  # 可调用对象（测试注入）
            results = self.search(query, max_results) or []
        # 字段归一：不同检索源命名不一致，这里统一成智能体认识的形状
        return [
            {
                "title": r.get("title", ""),
                "url": r.get("url", ""),
                "snippet": r.get("snippet", ""),
                "source_name": r.get("source_name", ""),
                "publish_time": r.get("published_time", "") or r.get("publish_time", ""),
                "level_hint": r.get("level_hint", "C"),  # 默认可信等级 C：检索摘要只是线索，不能当证据
            }
            for r in results
        ]

    @staticmethod
    def _summarize(name: str, data: Any) -> str:
        """为工具调用日志生成一句话结果摘要（只用于展示，不参与任何判断）。"""
        if data is None:
            return "无结果"
        if isinstance(data, list):
            return f"返回 {len(data)} 条"
        if isinstance(data, dict):
            if "snapshot_id" in data:
                return f"快照 {data['snapshot_id']}｜状态 {data.get('status', '')}｜段落 {data.get('paragraphs', 0)}"
            if "text" in data:
                return f"正文 {len(data['text'])} 字"
            if "similarity" in data:
                return f"相似度 {data['similarity']}｜最长相同 {data['longest_common_run']} 字"
            if "found" in data:
                return f"定位{'成功' if data['found'] else '失败'}"
        return str(data)[:80]


def tool_catalog() -> list[dict]:
    """给界面/文档展示的白名单工具清单。

    输出：由 TOOL_SPECS 派生的列表（名称、说明、单价、是否新增来源、参数名）。
    副作用：无（纯函数）。
    被谁调用：mingjian.service 归档时写入 archive["tool_catalog"]，前端据此展示"可用动作"。
    """
    return [
        {"name": name, "desc": spec["desc"], "cost": spec["cost"],
         "adds_source": spec["adds_source"],
         "required": sorted(spec["required"]), "optional": sorted(spec["optional"])}
        for name, spec in TOOL_SPECS.items()
    ]
