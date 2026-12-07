"""明鉴清源 · LangGraph 协作图（五智能体 + 归档）。

流程：
  协调员 → (补查? 搜集员 → 追踪员 → 核查员 → 复核编辑) → 返工回搜集员 / 归档
停止条件：轮数上限、预算用尽、无新增证据、无证据缺口。

职责：把 `mingjian.agents.Agents` 的五个方法注册为图节点，用显式的路由函数决定下一步，
把"多智能体协作"变成一张可读、可追踪的有向图，而不是层层嵌套的 if 判断。

被谁调用：
  * `mingjian.service.MingjianService.investigate` —— 一次性跑完整张图；
  * `MingjianService.iter_investigate` —— 用 stream 逐节点推送进度（前端 SSE）。

数据流：
  initial_state → 每个节点读取 state 并返回"增量更新"（由 LangGraph 自动合并）
  → 中枢字段 route 决定走向 → 归档节点生成档案 → END。
  图本身不写数据库：真正的持久化由各智能体在内部调用 Store 完成，图只负责调度。
"""

from __future__ import annotations

import logging
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

logger = logging.getLogger("mingjian.graph")


class MJState(TypedDict, total=False):
    """协作图的共享状态（total=False 表示所有键都可缺省，节点不必写全）。

    字段按"谁写入"分组：
      公共   —— case_id / batch_id，所有智能体靠它们定位数据；
      协调员 —— plan / gaps / stop_reason / route；
      搜集员 —— added_sources / added_materials / collector_gaps / round / need_more；
      追踪员 —— relations / confirmed_relations / candidate_relations / source_groups / trace_limitation；
      核查员 —— evidence_added / conclusions / recheck_requests；
      复核编辑 —— review / need_more / route；
      归档   —— archive。
    说明：route 是状态机的中枢，协调员与复核编辑都会写它，决定下一个节点是谁。
    """

    case_id: str
    batch_id: str
    round: int
    route: str
    status: str
    plan: dict
    gaps: list
    stop_reason: str
    need_more: bool
    added_sources: int
    added_materials: list
    collector_gaps: list
    relations: int
    confirmed_relations: int
    candidate_relations: int
    source_groups: int
    trace_limitation: str
    evidence_added: int
    conclusions: list
    recheck_requests: list
    review: dict
    archive: dict
    logs: list


def build_graph(agents, archivist: Any | None = None):
    """编译协作图。

    输入：
        agents    —— Agents 实例，提供 coordinator/collector/tracker/verifier/reviewer 五个节点函数；
        archivist —— 可选的自定义归档函数，缺省则封装 report.build_archive。
    输出：编译后的 LangGraph（支持 invoke 与 stream）。
    副作用：仅构图，不写库；归档节点的日志与档案在运行时才产生。
    在流程中的位置：service 在每次调查开始时调用一次，得到本次运行的执行计划。
    """
    def archive_node(state: dict) -> dict:
        """归档节点：生成事件事实档案，并把流程标记为结束。

        输入：当前完整 state（含主张、材料、关系、stop_reason）。
        输出：{"archive": 档案, "status": 结束描述, "route": "done"}。
        副作用：写一条 agent_log（"生成事件事实档案"），档案本身落库由 report 负责。
        """
        case_id = state["case_id"]
        batch_id = state.get("batch_id", "")
        if archivist is not None:
            archive = archivist(state)
        else:  # 延迟导入，避免循环依赖
            from .report import build_archive

            archive = build_archive(agents.store, case_id, batch_id=batch_id or None)
        agents.store.log_agent(case_id, batch_id, "归档", "生成事件事实档案",
                               f"主张 {len(archive.get('claims', []))} 条，来源 {len(archive.get('materials', []))} 份")
        return {
            "archive": archive,
            "status": "调查完成" if not state.get("stop_reason") else f"调查结束（{state['stop_reason']}）",
            "route": "done",
        }

    graph = StateGraph(MJState)
    # 六个节点 = 五个智能体 + 一个归档步骤；节点函数签名统一为 state -> 增量 dict
    graph.add_node("coordinator", agents.coordinator)
    graph.add_node("collector", agents.collector)
    graph.add_node("tracker", agents.tracker)
    graph.add_node("verifier", agents.verifier)
    graph.add_node("reviewer", agents.reviewer)
    graph.add_node("archive", archive_node)

    graph.add_edge(START, "coordinator")  # 入口固定是协调员：先定计划，再由 route 分流
    graph.add_conditional_edges(
        "coordinator",
        lambda s: s.get("route") or "track",  # route 缺省走 track，保证不会停在半路
        {"collect": "collector", "track": "tracker", "verify": "verifier", "archive": "archive"},
    )
    graph.add_edge("collector", "tracker")  # 搜集完必须追踪：先厘清来源间的转载/引用关系
    graph.add_edge("tracker", "verifier")   # 追踪完再核查：核查员要知道哪些来源其实是同一来源
    graph.add_edge("verifier", "reviewer")  # 核查完交复核编辑做最终判断
    graph.add_conditional_edges(
        "reviewer",
        lambda s: s.get("route") or "archive",
        {"rework": "collector", "archive": "archive"},  # 返工回到搜集员再查一轮；否则归档
    )
    graph.add_edge("archive", END)
    return graph.compile()


def initial_state(case_id: str, batch_id: str) -> dict:
    """构造一次调查的初始状态。

    输入：案件 id 与批次 id。
    输出：所有字段初始化为空/零的字典，避免节点读到 None 而报错。
    副作用：无。
    注意：round 从 0 开始——协调员据此区分"首轮"与"补查后"，也是返工能否继续的起点。
    """
    return {
        "case_id": case_id,
        "batch_id": batch_id,
        "round": 0,
        "route": "",
        "status": "开始调查",
        "plan": {},
        "gaps": [],
        "stop_reason": "",
        "need_more": False,
        "added_sources": 0,
        "added_materials": [],
        "collector_gaps": [],
        "relations": 0,
        "evidence_added": 0,
        "conclusions": [],
        "recheck_requests": [],
        "review": {},
        "archive": {},
        "logs": [],
    }
