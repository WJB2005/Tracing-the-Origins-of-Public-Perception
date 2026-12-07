"""总控 Agent 图（supervisor）。

职责：
  1. 用 LangGraph 的 StateGraph 把 7 个工作流（wf01~wf07，实现在 workflows.py）
     与若干“控制节点”（plan_check / source_check / clarify / review_gate /
     revision / finalize）组装成一张有向图，并编译为可执行对象；
  2. 负责“路由决策”和“发布闸门 + 自动修订回路”，本身不做 LLM 生成；
  3. 所有节点只通过共享状态 EventState（见 state.py）通信：读自己需要的键，
     返回自己负责的增量键，由 LangGraph 负责合并。

被谁调用：
  pipeline（gongshitu/pipeline.py）调用 build_supervisor(runner) 拿到编译后的图，
  再用 graph.invoke(default_state(...)) 驱动整条流水线。

整体流程图（节点名与下面 add_node 的注册名完全一致）：
  START
    ↓
  wf01_plan            事件需求理解与自主规划（LLM）
    ↓
  plan_check           有资料? ──是──────────────────────────────┐
    │                                                          │
    ├─无资料且允许检索─▶ wf02a_search ──命中──▶ wf02_collect ◀───┘
    │                        └─未命中/未启用─▶ clarify ▶ END
    │
  wf02_collect         多源资料采集 + A/B/C/D 来源分层（LLM）
    ↓
  source_check         来源池为空? ──是──▶ clarify ▶ END
    ↓ 否
  wf03_factcheck       事实核查与证据链（LLM）
    ↓
  wf04_model           事件图谱与叙事结构建模（LLM）
    ↓
  wf05_narrate         多受众叙事规划（LLM）
    ↓
  wf06_visual          可视化传播包：时间线/事件卡/受众卡/短视频/社交文案（LLM+兜底）
    ↓
  wf07_review          事实、伦理与传播风险审校（LLM）
    ↓
  review_gate          纯规则发布闸门：有泄漏且未超上限? ──是──▶ revision ──┐
    │                                              ▲                     │
    │                                              └─────────────────────┘（回闸门复核）
    ↓ 否（无泄漏 / 已达 MAX_REVISIONS）
  finalize             汇总最终传播包 + 覆盖率/拦截率指标
    ↓
   END

编排顺序（对应方案 §4/§8）：
  01 规划 → (资料不足?) → 澄清退出
           ↓（资料充足）
  02 采集 → 03 核查 → 04 建模 → 05 叙事 → 06 可视化 → 07 审校
  → 发布闸门（纯规则）：发现“未核实内容被写成断言” → 进入修订回路（≤MAX 轮）
  → finalize 汇总最终传播包与质量指标
"""

from __future__ import annotations

import logging
from typing import Any

from langgraph.graph import END, START, StateGraph

from .guardrails import compute_coverage, find_leaks, fix_packages
from .state import EventState, append_log
from .workflows import MAX_REVISIONS, WorkflowRunner

logger = logging.getLogger("gongshitu.supervisor")

# 澄清兜底问题（对应“资料不足任务”）：
# wf01_plan 正常会给出 plan["minimal_questions"]；若模型漏项或 MockLLM 未命中
# 演示案例而返回通用计划，clarify 节点就用这三条兜底，保证追问永远不为空。
FALLBACK_QUESTIONS = [
    "具体是哪一事件？请提供事件名称、链接或材料。",
    "内容主要面向哪类受众（如学生、家长、记者、普通公众）？",
    "需要什么交付物与时长（时间线/信息图/短视频 30s/60s/3min）？",
]


# ------------------------------------------------------------ 纯节点
def plan_check(state: dict) -> dict:
    """资料是否满足最低要求 → 决定：直接采集 / 先联网检索 / 澄清追问。

    判定以“是否存在输入资料”为准（用户给了官方通报/媒体/网传条目，或命中演示
    案例并自动注入模拟资料），不依赖模型自评，避免模型误判卡死试用。
    资料为空且启用联网检索时，先调用检索工具补齐来源，而不是立刻追问。

    输入 state：source_materials（是否有资料）、search_enabled（是否允许联网）。
    返回 state：route（"proceed" / "search" / "clarify"，供条件边选下一节点）、
                need_clarification、logs，分支必要时附带 status。
    副作用：只向 logs 追加一条运行日志；不调用 LLM、不联网。
    Agent 位置：wf01_plan 之后的第一处分叉（条件边路由节点）。
    """
    # 关键判定只看“有没有资料”，不看模型自评，避免模型误判把流程卡死
    has_material = bool(state.get("source_materials"))
    if has_material:
        # ① 用户/演示案例已提供资料 → 直接进入 02 采集
        logs = append_log(state, "已收到事件资料 → 进入 02 多源资料采集与来源分层")
        return {"need_clarification": False, "route": "proceed", "logs": logs}
    if state.get("search_enabled"):
        # ② 没资料但允许检索 → 交给 wf02a_search 工具节点补候选来源
        logs = append_log(state, "未收到任何事件资料 → 自动调用联网检索工具采集候选来源")
        return {"need_clarification": False, "route": "search", "logs": logs, "status": "联网检索中"}
    # ③ 既没资料也不能检索 → 转澄清，宁可暂停也不编造
    logs = append_log(state, "无任何事件资料且未启用联网检索 → 转入澄清分支（不编造内容）")
    return {
        "need_clarification": True,
        "route": "clarify",
        "logs": logs,
        "status": "等待补充资料",
    }


def source_check(state: dict) -> dict:
    """采集后校验：确实拿不到任何来源时，回到澄清分支而不是继续编造。

    输入 state：sources（wf02_collect 产出的分层来源池）、search_note（失败原因）。
    返回 state：route（"proceed" / "clarify"）、need_clarification、logs、status。
    副作用：仅写日志。
    Agent 位置：wf02_collect 之后、wf03_factcheck 之前的质量卡口。
    """
    if state.get("sources"):
        # 来源池非空才允许进入核查，保证后续“每条事实都有出处”的前提成立
        return {"route": "proceed", "logs": append_log(state, "来源池非空 → 进入 03 事实核查")}
    # 空来源池：带上检索/采集阶段的说明，让用户知道为什么停下
    note = state.get("search_note") or "未获得可用来源"
    logs = append_log(state, f"来源池为空（{note}）→ 转入澄清分支")
    return {"route": "clarify", "need_clarification": True, "logs": logs, "status": "缺少可用来源"}


def clarify_node(state: dict) -> dict:
    """资料不足时的最小必要追问 + 结构化占位成果。

    输入 state：plan（复用其中的事件理解与 minimal_questions）、search_*（检索记录）、
                search_used（是否真的检索过）。
    返回 state：final（可直接展示的“待补充资料”结果）、route="done"、
                need_clarification、review_decision、logs、status。
    副作用：仅写日志；不调用 LLM。
    Agent 位置：plan_check / source_check / wf02a_search 三条路径的共同终点之一。
    设计意图：即使任务无法完成，也先把“已理解什么、缺什么、下一步怎么做”结构化
              输出，避免用户得到一个空白结果。
    """
    plan = state.get("plan") or {}
    # 优先复用 01 规划给出的问题；模型漏项时退回内置兜底问题
    questions = plan.get("minimal_questions") or FALLBACK_QUESTIONS
    searched = bool(state.get("search_used"))
    # 区分两种停因：从未检索 vs 检索过但无结果（对用户解释更诚实）
    summary = "为不编造内容，本任务在完成意图理解后暂停，等待用户补充关键资料。"
    if searched:
        summary = (
            "已自动尝试联网检索（"
            + (state.get("search_note") or "无结果")
            + "），但仍未获得可用资料。为不编造内容，本任务暂停并请求补充关键资料。"
        )
    # 组装结构化占位结果：任务理解 + 问题清单 + 检索透明信息 + 恢复说明
    final = {
        "title": "需要补充资料后才能继续",
        "summary": summary,
        "task_understanding": {
            "event_name": plan.get("event_name", ""),
            "user_goal": plan.get("user_goal", ""),
            "target_audiences": plan.get("target_audiences", []),
            "deliverables": plan.get("deliverables", []),
            "risk_points": plan.get("risk_points", []),
        },
        "clarification_questions": questions,
        "search": {
            "used": searched,
            "provider": state.get("search_provider", ""),
            "queries": state.get("search_queries") or [],
            "result_count": len(state.get("search_results") or []),
        },
        "boundary_note": "补充资料后，将自动继续执行事实核查、事件建模、受众叙事、可视化与风险审校；也可改为提供资料链接由检索工具自动采集。",
    }
    logs = append_log(state, "澄清节点完成：输出补充问题清单")
    return {
        "final": final,
        "route": "done",
        "need_clarification": True,
        "review_decision": "human_review",
        "logs": logs,
        "status": "完成（需补充资料）",
    }


def review_gate(state: dict) -> dict:
    """发布闸门：未核实信息是否泄漏到对外文案。

    为什么用纯规则而不是模型：这是“最后一道安全阀”，需要确定、可复现、可解释，
    模型可能漏判或自相矛盾；规则（guardrails.find_leaks）能精确指出泄漏在
    “哪个字段、哪条主张”，并且不会因为温度/服务波动而放行。
    同时用 revision_count < MAX_REVISIONS 给修订回路设硬上限，防止无限循环。

    输入 state：packages（对外文案）、claims（事实状态）、revision_count。
    返回 state：route（"revision" 回改 / "finish" 收尾）、review_decision、logs。
    副作用：只写日志，不调用 LLM、不改 packages（真正改写交给 revision 节点）。
    Agent 位置：wf07_review 之后、finalize 之前。
    """
    packages = state.get("packages") or {}
    claims = state.get("claims") or []
    # 纯规则扫描：逐条未核实主张 × 每个对外文案叶子，命中且无澄清词即视为泄漏
    leaks = find_leaks(packages, claims)
    # 只有“有泄漏”且“还没到修订上限”才允许自动回路，二者缺一即收尾
    fixable = bool(leaks) and (state.get("revision_count") or 0) < MAX_REVISIONS
    decision = state.get("review_decision") or "modify"
    if leaks:
        # 可修 → modify 让 revision 自动改写；超限 → human_review 交人工，绝不硬改
        decision = "modify" if fixable else "human_review"
        logs = append_log(state, f"发布闸门发现 {len(leaks)} 处未核实信息泄漏 → {'进入自动修订' if fixable else '超过修订上限，转人工'}")
    else:
        # 无泄漏：不放行也不强制改，沿用 07 的审校结论（approve / human_review 等）
        logs = append_log(state, "发布闸门通过：未发现未核实信息泄漏到标题/脚本/钩子")
    return {"route": "revision" if fixable else "finish", "review_decision": decision, "logs": logs}


def revision_node(state: dict) -> dict:
    """自动修订：把泄漏文案改写为护栏表达。

    输入 state：packages（待改传播包）、claims（据其抽取泄漏关键词）、revision_count。
    返回 state：packages（改写后的副本）、revision_count+1、logs。
    副作用：deepcopy 后原地改写（fix_packages 内部复制，不污染旧状态），写日志。
    Agent 位置：review_gate 判为 fixable 时进入，改完立即回到 review_gate 复核；
               revision_count 的递增是回路终止条件。
    """
    packages, fixes = fix_packages(state.get("packages") or {}, state.get("claims") or [])
    # 计数 +1：每绕一圈回路都会消耗额度，达到 MAX_REVISIONS 后闸门改走人工
    count = (state.get("revision_count") or 0) + 1
    logs = append_log(state, f"自动修订第 {count} 轮：改写 {fixes} 处泄漏表达 → 返回发布闸门复核")
    return {"packages": packages, "revision_count": count, "logs": logs}


def finalize_node(state: dict) -> dict:
    """汇总最终传播包与质量指标。

    输入 state：packages / claims / risk_report / plan / event_model / review_decision /
                coverage 相关与 search_* 元信息。
    返回 state：final（对外交付的结构化结果）、coverage（覆盖率/拦截率）、logs、status。
    副作用：重新跑一次 find_leaks 与 compute_coverage（纯计算），写日志。
    Agent 位置：图的终点（只在 review_gate 判定 finish 后进入）。
    """
    packages = state.get("packages") or {}
    claims = state.get("claims") or []
    # 收尾时再扫一遍：此时 packages 已过修订回路，统计的是“最终泄漏数”
    leaks_now = find_leaks(packages, claims)
    coverage = compute_coverage(claims, leaked_claims=len(leaks_now))
    risk = state.get("risk_report") or {}
    plan = state.get("plan") or {}
    model = state.get("event_model") or {}
    human_items = list(risk.get("human_review_items") or [])
    # 风险等级高时即使模型没给人工项，也强制补一条，防止高风险内容被自动发布
    if risk.get("verdict") == "human_review" or risk.get("risk_level") in ("高风险", "极高风险"):
        if not human_items:
            human_items.append("风险等级为高风险/极高风险，对外发布前必须人工审核。")
    # 三种情况都视为“需人工审核”：审校要求人工 / 被拒 / 存在人工审核事项
    needs_review = state.get("review_decision") in ("human_review", "reject") or bool(human_items)

    # 组装最终交付结构：任务理解 → 事件概览 → 五个传播产物 → 事实统计 → 来源/指标/风险
    final = {
        "title": f"{plan.get('event_name', '事件')} · 共识图传播包",
        "task_understanding": {
            "event_name": plan.get("event_name"),
            "event_type": plan.get("event_type"),
            "user_goal": plan.get("user_goal"),
            "target_audiences": plan.get("target_audiences"),
            "platforms": plan.get("platforms"),
            "deliverables": plan.get("deliverables"),
            "execution_steps": plan.get("execution_steps"),
        },
        "event_overview": (model.get("event_overview") or {}),
        "timeline": packages.get("timeline"),
        "event_card": packages.get("event_card"),
        "audience_cards": packages.get("audience_cards"),
        "video_scripts": packages.get("video_scripts"),
        "social_post": packages.get("social_post"),
        "design_guidance": packages.get("design_guidance"),
        # 事实状态汇总：把五种核查结论压缩成计数，方便前端画“事实构成”图
        "claims_summary": {
            "total": coverage["total_claims"],
            "confirmed": coverage["status_counts"].get("已确认", 0),
            "basically_confirmed": coverage["status_counts"].get("基本确认", 0),
            "pending": coverage["status_counts"].get("待核实", 0),
            "disputed": coverage["status_counts"].get("存在争议", 0),
            "not_to_spread": coverage["status_counts"].get("不应传播", 0),
        },
        "sources": state.get("sources"),
        "coverage": coverage,
        "risk_report": risk,
        "review_decision": state.get("review_decision"),
        "human_review_items": human_items,
        "updated_time": state.get("created_time", ""),
        # 检索透明信息：让用户知道是否联网、用什么查询、命中多少、其中多少进了来源池
        "search": {
            "enabled": bool(state.get("search_enabled")),
            "used": bool(state.get("search_used")),
            "provider": state.get("search_provider", ""),
            "queries": state.get("search_queries") or [],
            "result_count": len(state.get("search_results") or []),
            "network_source_count": sum(1 for s in (state.get("sources") or []) if s.get("via_search")),
            "note": state.get("search_note", ""),
        },
        # 边界声明：固定告知“自动生成初稿 + 联网来源未核验 + 高风险须人工”
        "boundary_note": "本内容由“共识图”自动生成初稿，用于辅助编辑工作；"
                         "联网检索来源未经人工核验，须与官方通报/原始证据交叉验证；"
                         "高风险内容须经人工审核后方可对外发布。",
    }
    # 有任一人工审核信号 → 状态标记为“需人工审核”，前端据此显示红色提示
    status = "完成（需人工审核）" if needs_review else "完成"
    logs = append_log(state, f"finalize：来源覆盖率 {coverage['coverage_rate'] * 100:.1f}%，未核实信息 {coverage['unverified_claims']} 条，泄漏 {coverage['leaked_claims']} 条，拦截率 {coverage['interception_rate'] * 100:.1f}%")
    return {
        "final": final,
        "coverage": coverage,
        "logs": logs,
        "status": status,
    }


def build_supervisor(runner: WorkflowRunner) -> Any:
    """编译总控图：7 个工作流 + 联网检索工具 + 澄清分支 + 发布闸门/修订回路 + finalize。

    输入：runner —— 持有 llm / kb / search 依赖的 WorkflowRunner（见 workflows.py），
          图中所有 wfXX 节点都直接绑定它的方法。
    返回：g.compile() 产出的 CompiledStateGraph，可直接 .invoke(state) / .stream(state)。
    副作用：无（只构图，不执行；LLM/检索要到 invoke 时才被调用）。
    Agent 位置：整条流水线的“装配车间”，pipeline 启动时调用一次。

    LangGraph 构建三件套（初学者重点）：
      StateGraph(EventState)  ：声明共享状态类型，节点返回的 dict 会按键合并进状态；
      add_node(name, fn)      ：注册节点，fn(state) -> dict（只返回自己负责的键）；
      add_edge / add_conditional_edges：连固定边或用路由函数动态选下一个节点；
      compile()               ：把图冻结成可执行对象（之后才能 invoke）。
    """
    # ① 创建状态图：所有节点共享 EventState 的字段（TypedDict，见 state.py）
    g = StateGraph(EventState)
    # 主流程节点（对应 7 个工作流）
    # add_node 的第二个参数是普通函数，签名 (state) -> dict；
    # runner.wf01_plan 等方法已符合该签名，因此可以直接注册。
    g.add_node("wf01_plan", runner.wf01_plan)
    g.add_node("wf02a_search", runner.wf02a_search)   # 联网检索工具（资料为空时）
    g.add_node("wf02_collect", runner.wf02_collect)
    g.add_node("wf03_factcheck", runner.wf03_factcheck)
    g.add_node("wf04_model", runner.wf04_model)
    g.add_node("wf05_narrate", runner.wf05_narrate)
    g.add_node("wf06_visual", runner.wf06_visual)
    g.add_node("wf07_review", runner.wf07_review)
    # 控制节点
    # 这些节点是 supervisor.py 内的纯函数，只做路由判断/规则改写/汇总，不调 LLM
    g.add_node("plan_check", plan_check)
    g.add_node("source_check", source_check)
    g.add_node("clarify", clarify_node)
    g.add_node("review_gate", review_gate)
    g.add_node("revision", revision_node)
    g.add_node("finalize", finalize_node)

    # ② 固定边：A → B，执行完 A 必定进入 B
    g.add_edge(START, "wf01_plan")
    g.add_edge("wf01_plan", "plan_check")
    # ③ 条件边：add_conditional_edges(源节点, 路由函数, {路由值: 目标节点})
    #    路由函数读 state["route"]，LangGraph 再按映射表决定下一跳；
    #    route 取不到或不在映射表内会报错，所以每个分支都必须写 route。
    g.add_conditional_edges(
        "plan_check",
        lambda s: s.get("route"),
        {"clarify": "clarify", "search": "wf02a_search", "proceed": "wf02_collect"},
    )
    g.add_conditional_edges(
        "wf02a_search",
        lambda s: s.get("route"),
        {"clarify": "clarify", "wf02": "wf02_collect"},
    )
    g.add_edge("wf02_collect", "source_check")
    g.add_conditional_edges(
        "source_check",
        lambda s: s.get("route"),
        {"clarify": "clarify", "proceed": "wf03_factcheck"},
    )
    # 澄清是“终止分支”：直接连 END，不会再往下跑任何生成步骤
    g.add_edge("clarify", END)
    # ④ 主干固定链：核查 → 建模 → 叙事 → 可视化 → 审校
    g.add_edge("wf03_factcheck", "wf04_model")
    g.add_edge("wf04_model", "wf05_narrate")
    g.add_edge("wf05_narrate", "wf06_visual")
    g.add_edge("wf06_visual", "wf07_review")
    g.add_edge("wf07_review", "review_gate")
    # ⑤ 发布闸门条件边：revision（自动修订）或 finish（收尾）
    g.add_conditional_edges(
        "review_gate",
        lambda s: s.get("route"),
        {"revision": "revision", "finish": "finalize"},
    )
    # ⑥ 修订回路：revision 改完回到闸门复核；是否继续由闸门里的
    #    revision_count < MAX_REVISIONS 决定，因此不会无限循环。
    g.add_edge("revision", "review_gate")
    g.add_edge("finalize", END)
    # ⑦ 编译：冻结图结构，返回可执行对象；之后才能 invoke/stream
    return g.compile()
