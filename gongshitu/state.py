"""LangGraph 共享状态定义（对应方案中的总控变量）。

职责：
  * 定义贯穿 7 个工作流的共享状态 `EventState`，以及初始化字典的工厂函数。
  * 约定“每个节点只写自己负责的键”，让各工作流的产出叠加而不互相覆盖。

上下游调用者：
  * 上游：LangGraph 图构建（StateGraph(EventState)）与各节点函数。
  * 下游：`storage` 落库、`app` 接口序列化、`guardrails` 读取 claims/packages。

关键概念：
  * 共享状态（State）是 LangGraph 的“白板”：节点读取它、返回增量更新它，
    编排器负责把增量合并回状态并决定下一个节点。
  * total=False 让所有键都是可选的——节点只需返回自己改动的字段，
    不需要（也不应该）回传整份状态。

节点间的数据流大致是：
  输入 → wf01 plan → wf02 sources/claims → wf04 event_model
       → wf05 narratives → wf06 packages → wf07 risk_report → final
"""

from __future__ import annotations

from typing import Any, TypedDict

# 所有字段均“可选”，允许各工作流节点按需返回增量更新。
# LangGraph 对 TypedDict 的合并语义为“覆盖”，我们约定每个节点只写自己负责的键，
# 保证多工作流叠加互不覆盖。
#
# 为什么用 total=False：
#   1) 节点只需返回增量（return {"claims": [...]}），无需构造完整状态；
#   2) 部分流程会提前结束（如资料不足→追问），后续键永远不该存在；
#   3) 避免用 Optional[...] 把每个字段都写成 "类型 | None"，可读性更好。
#   坑：total=False 下拼错键名不会报类型错误，编辑器也难提示，
#       因此键名统一在各节点里以字面量方式书写。


class EventState(TypedDict, total=False):
    # ---- 输入 ----
    event_request: str              # 用户原始诉求（一句话描述要做什么内容）
    audiences: list[str]           # 用户指定受众（可为空 → 由工作流 01 推断）
    platforms: list[str]           # 用户指定平台（可为空）
    deadline: str                  # 可选
    source_materials: list[Any]    # 原始资料（字符串/字典）
    # ---- 元信息 ----
    event_id: str                  # 事件唯一 ID，用于落库与产物命名
    run_id: str                    # 单次运行 ID，便于追踪同事件的多轮生成
    created_time: str
    status: str                    # 运行状态/阶段描述
    logs: list[str]                # 给前端展示的执行日志（人可读）
    revision_count: int            # 修订轮次，配合 wf07 的 modify 循环
    route: str                     # 图内路由字段
    demo_case_key: str             # mock 模式下选用哪套演示数据
    _trace: list[str]              # 已执行节点轨迹（不入库）
    _node_metrics: list[dict]      # 每个节点的耗时（不入库）
    # ---- 工作流 01 ----
    plan: dict[str, Any]
    need_clarification: bool       # True 表示资料不足，需要向用户追问
    clarification_questions: list[str]
    # ---- 工作流 02 ----
    sources: list[dict[str, Any]]
    # ---- 联网检索工具（资料为空时自动调用）----
    # 这组字段记录“是否检索、用了哪个渠道、检索式、结果”，
    # 让最终报告能说明资料来源，也方便排查检索失败原因。
    search_enabled: bool
    search_used: bool
    search_provider: str
    search_queries: list[str]
    search_results: list[dict[str, Any]]
    search_note: str
    search_trace: list[dict[str, Any]]
    # ---- 工作流 03 ----
    claims: list[dict[str, Any]]   # 事实主张+核实状态，护栏扫描的唯一依据
    # ---- 工作流 04 ----
    event_model: dict[str, Any]    # 事件结构化模型（时间线/要素/关系）
    # ---- 工作流 05 ----
    narratives: list[dict[str, Any]]  # 面向不同受众的叙事方案
    # ---- 工作流 06 ----
    packages: dict[str, Any]       # 多平台传播包（标题/脚本/社交文案）
    # ---- 工作流 07 ----
    risk_report: dict[str, Any]
    review_decision: str           # approve | modify | human_review | reject
    # ---- 最终 ----
    final: dict[str, Any]          # 汇总后的最终产物
    coverage: dict[str, Any]       # 来源覆盖率等质量指标（见 guardrails）


def default_state(**overrides: Any) -> dict[str, Any]:
    """构造一份带全部默认值的初始状态。

    输入：任意字段覆盖值（如 event_request="..."）。
    输出：可直接交给 LangGraph 的 dict。
    设计意图：把“所有键都给默认值”集中一处，节点无需到处写 .get(...) or []；
    预先填好空容器还能避免 LangGraph 合并时把 list/dict 变成 None。
    """
    state: dict[str, Any] = {
        "event_request": "",
        "audiences": [],
        "platforms": [],
        "deadline": "",
        "source_materials": [],
        "event_id": "",
        "run_id": "",
        "created_time": "",
        "status": "初始化",
        "logs": [],
        "revision_count": 0,
        "route": "",
        "demo_case_key": "",
        "_trace": [],
        "_node_metrics": [],
        "need_clarification": False,
        "clarification_questions": [],
        "plan": {},
        "sources": [],
        "search_enabled": True,
        "search_used": False,
        "search_provider": "",
        "search_queries": [],
        "search_results": [],
        "search_note": "",
        "search_trace": [],
        "claims": [],
        "event_model": {},
        "narratives": [],
        "packages": {},
        "risk_report": {},
        "review_decision": "",
        "final": {},
        "coverage": {},
    }
    # 覆盖用户显式传入的字段（如 event_request / demo_case_key）
    state.update(overrides)
    return state


def append_log(state: dict[str, Any], message: str) -> list[str]:
    """返回“追加一条日志”后的新列表（不原地修改 state）。

    为什么要拷贝：LangGraph 依赖节点的返回值判断状态变化，
    原地 append 会与框架的不可变更新约定冲突，导致日志丢失或重复。

    典型用法：return {"logs": append_log(state, "wf03 完成")}
    """
    logs = list(state.get("logs") or [])
    logs.append(message)
    return logs

