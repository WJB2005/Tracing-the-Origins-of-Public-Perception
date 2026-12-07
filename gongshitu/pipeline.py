"""流水线编排层：把一次“公共事件叙事可视化”请求，从入参一路推进到落库。

职责边界：
  本模块不实现具体业务能力（规划/采集/核查/建模/写作都在 workflows.py），
  只负责“组装依赖 → 驱动总控图 → 收集状态 → 持久化 → 对外输出”。

各函数在链路中的位置：
  - normalize_request  请求入口：校验并规范化 API/CLI 入参，后续环节只消费规范后的 dict。
  - Context            依赖注入：一次性构建 settings / 知识库 / LLM / 联网检索工具。
  - build_initial_state 生成 event_id 与初始 EventState，交给 LangGraph。
  - execute            同步路径：graph.invoke 一次跑完，返回完整事件视图。
  - iter_run           流式路径：graph.stream 逐节点产出事件，供 CLI 与 SSE 消费。
  - build_view         把内部 State 整理成对外视图（API 响应 / Markdown / payload 共用）。
  - _persist           落库：写入 event_project 及三张派生表（五张表中的四张）。

数据流：
  request(dict)
    → normalize_request → Context（依赖）
    → build_initial_state（EventState）
    → WorkflowRunner + build_supervisor → graph.invoke / graph.stream
    → 最终 state → build_view → _persist → 返回值 / yield 事件

被谁调用：
  - gongshitu/cli.py（run / demo）：execute 或 iter_run；
  - gongshitu/api/app.py：/api/events/run 走 execute，
    /api/events/run/stream 走 iter_run 并包装成 SSE 的 "data: {...}" 行。

同步执行：  pipeline.execute(request) -> result dict
流式执行：  pipeline.iter_run(request) -> generator[{type, ...}]
"""

from __future__ import annotations

import copy
import logging
import time
from typing import Iterator

from . import db
from .config import Settings, get_settings
from .demo_cases import mock_fragments_for, select_case
from .knowledge import KnowledgeBase, build_knowledge
from .llm import MockLLM, build_llm
from .search import SearchTool, build_search_tool
from .state import default_state
from .supervisor import build_supervisor
from .telemetry import MeteredLLM
from .workflows import WorkflowRunner

logger = logging.getLogger("gongshitu.pipeline")

# 节点中文标签（用于前端进度与日志）
# 键必须与 supervisor.build_supervisor 中 add_node 的节点名一致；
# 分两层：wf* 是 7 个业务工作流，其余是控制节点（检查/澄清/闸门/修订/汇总）。
# 前端只展示 label，避免把内部函数名直接暴露给使用者。
NODE_LABELS = {
    "wf01_plan": "01 事件需求理解与自主规划",
    "wf02a_search": "02a 联网检索（工具调用，资料为空时自动触发）",
    "wf02_collect": "02 多源资料采集与来源分层",
    "wf03_factcheck": "03 事实核查与证据链",
    "wf04_model": "04 事件图谱与叙事结构建模",
    "wf05_narrate": "05 多受众叙事规划",
    "wf06_visual": "06 可视化传播包生成",
    "wf07_review": "07 事实伦理传播风险审校",
    "plan_check": "计划检查（资料/检索决策）",
    "source_check": "来源池校验（拿不到来源则追问）",
    "clarify": "澄清分支：最小必要追问",
    "review_gate": "发布闸门（未核实信息拦截检查）",
    "revision": "自动修订回路",
    "finalize": "汇总最终传播包与指标",
}


class RequestError(ValueError):
    """请求参数不合法（最常见的是缺少 event_request）。

    为什么继承 ValueError：调用方（API/CLI）只需捕获这一种异常即可转成
    “用户输入问题”而不是“系统故障”——API 返回 400，CLI 打印用法提示。
    这里不做任何日志或格式化，保持异常作为“控制信号”的纯粹性。
    """

    pass


def normalize_request(data: dict) -> dict:
    """清洗并校验 API/CLI 请求，输出后续所有环节唯一依赖的“规范化请求”。

    输入：API JSON 或 CLI 组装的原始 dict（字段名可能来自旧版前端）。
    输出：固定 8 个键的 dict（见下方 return），值已去空白、统一为列表。
    副作用：无（不读库、不调模型）；校验失败抛出 RequestError。
    位置：execute / iter_run 的第一步，Context 与 build_initial_state 都消费它的结果。
    """
    # 唯一必填项：用户原始需求。为空则无法规划，直接拒绝，而不是让下游节点去猜。
    request = (data.get("event_request") or "").strip()
    if not request:
        raise RequestError("缺少 event_request（用户原始需求）")
    def _str_list(key: str) -> list[str]:
        """把字段统一成“去空白的字符串列表”：既接受单个字符串，也接受列表。"""
        v = data.get(key) or []
        if isinstance(v, str):
            # 兼容前端只传单个字符串的情况（如 audiences: "学生"）
            v = [v]
        # 过滤空串：下游若拿到 [""]，会误判为“用户已指定受众”
        return [str(x).strip() for x in v if str(x).strip()]

    # 规范化后的请求：字段在这里收敛一次，前端改名/加别名都不影响下游代码。
    return {
        "event_request": request,
        "audiences": _str_list("audiences") or _str_list("target_audiences"),  # 兼容旧字段名 target_audiences
        "platforms": _str_list("platforms"),
        "deadline": str(data.get("deadline") or "").strip(),
        # 资料原样保留：元素可为字符串或 dict（含 url/正文），由工作流 02 统一解析
        "source_materials": list(data.get("source_materials") or []),
        "demo_case": str(data.get("demo_case") or data.get("case_key") or "").strip(),  # demo_case / case_key 两种写法都认
        # None = 跟随全局配置；True/False = 本次运行强制开启/关闭联网检索
        "enable_search": data.get("enable_search", None),
        # 只有显式传 False 才关闭演示案例资料注入（用于演示“资料为空 → 自动联网检索”）
        "use_case_materials": data.get("use_case_materials", True) is not False,
    }


class Context:
    """一次运行所需的依赖集合（等价于手写的依赖注入容器）。

    输入：settings + 规范化请求。
    输出：实例上挂载 kb / llm / case_key / search / search_enabled / sources_input。
    副作用：可能读取知识库目录、初始化 LLM 客户端与检索工具；失败时降级而不抛出。
    位置：execute / iter_run 在跑图之前构建，之后传给 WorkflowRunner，
          使工作流只依赖“能力”，不关心它们从哪里来（mock 还是真实 API）。
    """

    def __init__(self, settings: Settings, request: dict):
        self.settings = settings  # 全局配置（模型、数据库路径、检索端点等）
        self.request = request  # 规范化后的请求
        self.kb = self._build_kb(settings)  # 内置知识库（规则/案例参考文档）
        # mock 模式下返回 (MockLLM, 命中的演示案例 key)；真实模型时 case_key 为空
        self.llm, self.case_key = self._build_llm(settings, request)
        self.search: SearchTool | None = self._build_search(settings, request)  # 不可用时为 None
        self.search_enabled = self.search is not None  # 该标记会写入 state，决定 plan_check 是否走检索分支
        self.sources_input = self._resolve_materials(request)  # 真正进入 state 的初始资料

    def _build_search(self, settings: Settings, request: dict) -> SearchTool | None:
        """按“请求级开关 > 全局配置”的优先级构建联网检索工具。

        输入：settings 与规范化请求（enable_search 可能为 None/True/False）。
        输出：SearchTool 实例；未启用或初始化失败时返回 None。
        副作用：可能读取检索端点/密钥配置，创建网络客户端。
        位置：__init__ 中调用；结果决定 state.search_enabled，进而影响 plan_check 路由。
        """
        override = request.get("enable_search", None)
        if override is False:
            return None
        if override is True:
            # 单次请求显式开启时，忽略全局开关
            from dataclasses import replace
            settings = replace(settings, search_enabled=True)
        # 检索是增强能力而非主链路：初始化失败只降级为“无检索”，不阻断整次运行
        try:
            return build_search_tool(settings)
        except Exception:  # noqa: BLE001
            logger.warning("联网检索工具初始化失败，本次运行禁用检索", exc_info=True)
            return None

    def _build_kb(self, settings: Settings) -> KnowledgeBase:
        """加载知识库目录；失败则退回空库，保证主流程可跑。

        输入：settings（含已解析的知识库目录）。
        输出：KnowledgeBase 实例（可能为空库）。
        副作用：读取磁盘上的知识文档；失败写 warning 日志。
        """
        try:
            return build_knowledge(settings.resolved_knowledge_dir(), settings=settings)
        except Exception:  # noqa: BLE001
            logger.warning("知识库加载失败，继续使用内置规则", exc_info=True)
            return KnowledgeBase("", settings=settings)  # 空库

    def _build_llm(self, settings: Settings, request: dict):
        """按 provider 选择 LLM 实现：mock 用内置演示案例，其余走真实 API 客户端。

        输入：settings、规范化请求（用于演示案例匹配）。
        输出：(llm, case_key)。case_key 只在 mock 命中案例时非空，供 _resolve_materials 注入资料。
        副作用：真实模式下会创建网络客户端（本函数内不发起调用）。
        """
        case = None
        if settings.llm_provider == "mock":
            # 离线演示：先按“事件描述 + 用户资料 + 显式 hint”匹配案例，
            # 命中后由 MockLLM 回放预置片段，整条流水线无需联网即可跑通。
            case = select_case(request["event_request"], request["source_materials"], hint=request["demo_case"])
            llm = MockLLM(mock_fragments_for(case, request["event_request"]), request["event_request"])
            return MeteredLLM(llm, settings), case["key"] if case else ""
        return MeteredLLM(build_llm(settings), settings), ""

    def _resolve_materials(self, request: dict) -> list:
        """解析实际进入状态的事件资料。

        - 真实模型（deepseek/openai）：直接用用户提供的资料（可为空 → 触发联网检索）；
        - mock 演示模式：命中内置演示案例时注入该案例的模拟资料
          （use_case_materials=False 时不注入，用于演示“资料为空→自动联网检索”）；
          未命中案例则返回空 → 走澄清/检索分支，避免离线编造。
        """
        if self.settings.llm_provider == "mock":
            # 用户自带资料永远优先：演示资料只在“没给资料”时注入
            if request["source_materials"]:
                return request["source_materials"]
            # 没命中案例，或用户显式要求不注入 → 返回空，触发检索/澄清分支
            if not self.case_key or not request.get("use_case_materials", True):
                return []
            case = select_case("", [], hint=self.case_key)
            return list(case.get("materials") or []) if case else []
        # 真实模型：不做任何补全，资料为空就交给 plan_check 去决定检索还是追问
        return request["source_materials"]


def build_initial_state(
    request: dict,
    sources_input: list,
    search_enabled: bool = False,
    search_provider: str = "",
) -> dict:
    """构造进入 LangGraph 的初始共享状态（EventState 的 dict 形态）。

    输入：规范化请求、实际可用资料、检索开关与检索渠道名。
    输出：带 event_id/run_id/created_time 的 state，完整字段集见 state.default_state。
    副作用：只生成 ID 与时间戳，不写库（“运行中”占位记录由 execute/iter_run 负责）。
    位置：流水线第一步；此后每个工作流节点都对这份 state 返回增量更新。
    """
    # event_id 同时充当 run_id：一次请求 = 一次运行 = 一条事件记录，便于落库与前端追踪
    event_id = db.new_id("EV")
    now = db.now_iso()
    state = default_state(
        event_request=request["event_request"],
        audiences=request["audiences"],
        platforms=request["platforms"],
        deadline=request["deadline"],
        source_materials=sources_input,
        event_id=event_id,
        run_id=event_id,
        created_time=now,
        status="已提交，等待执行",
        search_enabled=search_enabled,
        search_provider=search_provider,
    )
    return state


def build_view(state: dict, settings: Settings, started: float, kb: KnowledgeBase | None = None) -> dict:
    """把内部 State 整理成对外可见的事件视图。

    输入：任务结束（或失败）后的 state、运行配置、起始时间、知识库（可选，只用于展示文档清单）。
    输出：扁平 dict；API 响应、Markdown 渲染、event_project.payload 都复用它，键名即契约。
    副作用：无（只读 state；updated_time 取当前时间）。
    位置：execute / iter_run 收尾时调用，是“图内状态”与“对外结果”之间的唯一转换点。
    """
    plan = state.get("plan") or {}  # 01 规划节点的产物；多处字段会回退到它取值
    # 视图 = 元信息 + 检索过程 + 各工作流产物 + 日志。
    # 一次给全，调用方不必再读库或访问图内部状态，也保证与 payload 保存的内容一致。
    return {
        "event_id": state.get("event_id", ""),
        "created_time": state.get("created_time", ""),
        "updated_time": db.now_iso(),
        "status": state.get("status", ""),
        "llm_provider": settings.llm_provider,
        "llm_model": settings.llm_model if settings.llm_provider != "mock" else "mock(离线演示)",
        "runtime_ms": int((time.time() - started) * 1000),  # 端到端耗时，前端展示 + 性能观察
        "need_clarification": bool(state.get("need_clarification")),
        # 澄清问题优先用 clarify 节点写入的字段，其次回退到 01 规划里的最小问题列表
        "clarification_questions": state.get("clarification_questions") or (state.get("plan") or {}).get("minimal_questions") or [],
        "revision_count": state.get("revision_count", 0),
        "trace_nodes": state.get("_trace", []),  # 已执行节点顺序；_trace 只在内存流转，不落库
        "search_enabled": bool(state.get("search_enabled")),
        "search_used": bool(state.get("search_used")),
        "search_provider": state.get("search_provider", ""),
        "search_queries": state.get("search_queries") or [],
        "search_results": state.get("search_results") or [],
        "search_note": state.get("search_note", ""),
        "search_trace": state.get("search_trace") or [],
        "knowledge_docs": (kb.document_list() if kb is not None else []),  # 本次参考了哪些内置知识文档
        "plan": plan,
        "sources": state.get("sources", []),
        "claims": state.get("claims", []),
        "event_model": state.get("event_model", {}),
        "narratives": state.get("narratives", []),
        "packages": state.get("packages", {}),
        "risk_report": state.get("risk_report", {}),
        "review_decision": state.get("review_decision", ""),
        "coverage": state.get("coverage", {}),
        "final": state.get("final", {}),
        "run_metrics": state.get("_run_metrics", {}),
        "logs": state.get("logs", []),
    }


def _persist(ctx: Context, state: dict, started: float) -> dict:
    """把运行结果持久化到 SQLite，并返回对外视图。

    输入：Context（提供配置与知识库）、最终 state、起始时间。
    输出：build_view 生成的视图（可能带 error 字段，由调用方补充）。
    副作用：写 event_project（1 行）+ source_material / fact_claim / narrative_package（N 行）。
    位置：execute / iter_run 的最后一步；成功与失败路径都走这里，保证“失败也留痕”。
    """
    settings = ctx.settings
    view = build_view(state, settings, started, ctx.kb)
    # 运行指标：节点耗时 + LLM token/成本（mock 也有估算值，便于演示看板）
    usage = ctx.llm.snapshot() if hasattr(ctx.llm, "snapshot") else {}
    view["run_metrics"] = {
        "total_ms": view["runtime_ms"],
        "nodes": state.get("_node_metrics", []),
        "llm": usage,
    }
    plan = state.get("plan") or {}
    # 主表的“可检索列”：只放列表/筛选真正会用到的字段，长文本一律进 payload
    event = {
        "event_id": state["event_id"],
        "event_name": (plan.get("event_name") or ""),
        "event_type": (plan.get("event_type") or ""),
        "user_goal": (plan.get("user_goal") or ""),
        "target_audiences": plan.get("target_audiences") or state.get("audiences") or [],
        "status": view["status"],
        "created_time": state.get("created_time", db.now_iso()),
        "updated_time": view["updated_time"],
        "review_status": state.get("review_decision") or "",
    }
    # 事件行 payload 存完整视图（不含重复列）。
    # 为什么另存完整 payload：视图会持续加字段（检索明细、覆盖率、日志等），
    # 存在 JSON 里就无需为每次新增字段改表结构，历史记录也不会因缺列而读不出来。
    payload = {k: v for k, v in view.items() if k not in ("event_id", "created_time", "updated_time", "status")}
    db.upsert_event(settings.resolved_db_path(), {**event, "payload": payload})  # 表 1：event_project
    db.save_derived_rows(settings.resolved_db_path(), state["event_id"], state)  # 表 2/3/4：来源、事实、叙事包
    return view


def execute(request: dict) -> dict:
    """同步执行完整流水线并持久化（一次跑完，无中间进度）。

    输入：原始请求 dict（字段容错见 normalize_request）。
    输出：事件视图；失败时不抛出，而是在视图里带 status="执行失败…" 与 error 字段。
    副作用：写 event_project 及三张派生表；期间会产生一次“运行中”占位写入。
    位置：/api/events/run、CLI 非流式模式的入口；与 iter_run 共用同一套
          Context / 初始状态 / build_view / _persist，只把“驱动图”的方式换成 invoke。
          这样两条路径的结果结构天然一致，前端无需按接口写两套渲染。
    """
    settings = get_settings()
    req = normalize_request(request)  # 校验失败直接抛 RequestError，交给上层转 400/用法提示
    ctx = Context(settings, req)
    state = build_initial_state(req, ctx.sources_input, ctx.search_enabled,
                                ctx.search.name if ctx.search else "")
    started = time.time()
    runner = WorkflowRunner(ctx.llm, ctx.kb, search=ctx.search, search_enabled=ctx.search_enabled, settings=settings)
    graph = build_supervisor(runner)  # 编译总控图（节点/路由/修订回路）
    # 预热记录（便于失败排查）：先落一条“运行中”，进程中途崩溃也能在前端/库里看到这条事件
    db.upsert_event(
        settings.resolved_db_path(),
        {
            "event_id": state["event_id"],
            "event_name": "",
            "status": "运行中",
            "created_time": state["created_time"],
            "updated_time": state["created_time"],
            "review_status": "",
            "payload": {"request": req},
        },
    )
    # 开跑日志写入 state.logs，会随最终落库一起保存，便于事后回放执行过程
    state["logs"] = [*state.get("logs", []), f"开始执行：{req['event_request'][:60]}……"]
    # 同步路径没有逐节点回调，_trace 保持空列表，维持视图字段结构一致
    state["_trace"] = []
    try:
        # 用 stream 而非 invoke：同步接口也需要逐节点耗时，指标与 SSE 路径保持一致
        merged = copy.deepcopy(state)
        node_metrics: list[dict] = []
        node_started = time.perf_counter()
        for chunk in graph.stream(merged, stream_mode="updates"):
            for node_name, update in chunk.items():
                now = time.perf_counter()
                node_metrics.append(
                    {"node": node_name, "duration_ms": int((now - node_started) * 1000)}
                )
                node_started = now
                merged.update(update)
        state.update({k: v for k, v in merged.items() if k not in ("_trace",)})
        state["_trace"] = merged.get("_trace", [])
        state["_node_metrics"] = node_metrics
        return _persist(ctx, state, started)
    except Exception as exc:  # noqa: BLE001
        logger.exception("流水线执行失败 event_id=%s", state["event_id"])
        # 失败也要落库：前端/CLI 拿到的视图与成功路径同构，仅多一个 error 字段，
        # 同时把原因写进 status/logs，保证问题可追溯。此处不 re-raise：
        # API 层通过 view["error"] 决定 HTTP 500，CLI 直接打印状态即可。
        state["status"] = f"执行失败：{exc}"
        state["logs"] = [*state.get("logs", []), f"ERROR: {exc}"]
        view = _persist(ctx, state, started)
        view["error"] = str(exc)
        return view


def iter_run(request: dict) -> Iterator[dict]:
    """流式执行：逐节点产出 {type, ...} 事件，供 SSE / CLI 使用。

    输入：原始请求 dict（内部先 normalize；失败直接抛 RequestError）。
    输出：生成器，事件类型共五种，前端按 type 分发：
      start  — 立即给出 event_id / 模型渠道，前端可先占位；
      node   — 每完成一个图节点发一条：节点名 + 中文标签 + 该节点增量 update；
      log    — 节点新增的最后一条日志，用于滚动日志区；
      result — 全量事件视图（与 execute 返回值同构），前端据此渲染结果区；
      error  — 执行异常，附带已落库的视图，避免前端只拿到一句话而丢失上下文。
    副作用：与 execute 相同——结束（或失败）后写入 SQLite 五张表中的四张。
    位置：/api/events/run/stream（包成 SSE）与 CLI --stream 消费本生成器。
          与 execute 共用 Context / 初始状态 / build_view / _persist，
          因此“同步”与“流式”只是驱动方式不同，结果与落库逻辑完全一致。
    """
    settings = get_settings()
    req = normalize_request(request)
    # 依赖构建与初始状态和同步路径完全一致，两条路径的差异只体现在如何驱动图
    ctx = Context(settings, req)
    state = build_initial_state(req, ctx.sources_input, ctx.search_enabled,
                                ctx.search.name if ctx.search else "")
    started = time.time()
    # 先发 start：此时还没有任何节点结果，但前端已需要 event_id 来占位并关联后续请求
    yield {
        "type": "start",
        "event_id": state["event_id"],
        "provider": settings.llm_provider,
        "search_provider": ctx.search.name if ctx.search else "",
    }
    runner = WorkflowRunner(ctx.llm, ctx.kb, search=ctx.search, search_enabled=ctx.search_enabled, settings=settings)
    graph = build_supervisor(runner)
    trace: list[str] = []
    # merged 是本地累加的状态：stream_mode="updates" 只给增量，需要自己合并出完整 state。
    # 不复用 stream 的返回值，是因为生成器中途抛错时拿不到“最终状态”，
    # 而失败路径同样要落库，必须随时持有一份可用的 state。
    merged: dict = copy.deepcopy(state)
    node_metrics: list[dict] = []
    node_started = time.perf_counter()
    try:
        for chunk in graph.stream(merged, stream_mode="updates"):
            # chunk 形如 {节点名: 该节点返回的增量 dict}；通常一个 chunk 只有一个节点，
            # 这里仍按接口约定遍历，避免未来并发分支时漏发事件。
            for node_name, update in chunk.items():
                now = time.perf_counter()
                node_metrics.append(
                    {"node": node_name, "duration_ms": int((now - node_started) * 1000)}
                )
                node_started = now
                trace.append(node_name)  # 手工维护轨迹：updates 模式不提供现成的执行顺序
                merged.update(update)  # 把增量叠加到本地 state，等价于图内的状态合并
                # 增量里剔除 logs：日志可能很长且已通过 log 事件单独发送，
                # 保留会让 node 事件体积翻倍。
                payload = {k: v for k, v in update.items() if k != "logs"}
                yield {
                    "type": "node",
                    "node": node_name,
                    "label": NODE_LABELS.get(node_name, node_name),  # 未知节点回退为原始名，避免前端空白
                    "duration_ms": node_metrics[-1]["duration_ms"],
                    "update": payload,  # 前端据此局部刷新（如检索结果、事实表）
                }
                logs = update.get("logs")
                if logs and isinstance(logs, list):
                    # 只发最后一条：同节点追加多条时，较早的日志会在结果视图的 logs 里完整保留，
                    # 实时区只关心“刚刚发生了什么”。
                    tail = logs[-1] if logs else ""
                    if tail:
                        yield {"type": "log", "message": tail}
        # 图跑完：merged 即最终状态（与 invoke 返回值等价），补上轨迹后统一落库
        state = merged
        state["_trace"] = trace
        state["_node_metrics"] = node_metrics
        view = _persist(ctx, state, started)
        yield {"type": "result", "event": view}
    except Exception as exc:  # noqa: BLE001
        logger.exception("流式执行失败 event_id=%s", state.get("event_id"))
        # 生成器内部不能靠 raise 把异常交给调用方（SSE 响应头已发出），
        # 所以：记录日志 → 用 error 事件替代 result 收尾 → 保证连接正常结束。
        # 此时 state 仍是初始状态（merged 的赋值发生在 try 末尾），
        # 但 event_id / created_time 都在，落库后仍能查到这条失败记录。
        state["status"] = f"执行失败：{exc}"
        state["_trace"] = trace
        state["_node_metrics"] = node_metrics
        view = _persist(ctx, state, started)
        view["error"] = str(exc)
        yield {"type": "error", "message": str(exc), "event": view}
