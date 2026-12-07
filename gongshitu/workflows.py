"""LangGraph 工作流实现。

职责：实现总控图（supervisor.py）里的 7 个“专业节点”，每个节点负责一段业务：
  01 事件需求理解与自主规划
  02 多源资料采集与来源分层
  03 事实核查与证据链
  04 事件图谱与叙事结构建模
  05 多受众叙事规划
  06 可视化传播包生成
  07 事实、伦理与传播风险审校（含纯规则发布闸门）

被谁调用：
  - supervisor.build_supervisor(runner) 把 WorkflowRunner 的方法注册成图节点；
  - build_workflow_graphs(runner) 额外产出 7 个可单独运行的子图，便于逐个调试。

每个工作流都是一个可独立编译运行的 LangGraph StateGraph（节点只返回
自己负责的状态键），总控图（supervisor）再把它们串成完整流水线。

数据流约定（重要）：
  节点之间不直接传参，只通过共享状态 EventState（state.py）通信；
  “上游写、下游读”：wf01 写 plan → wf02 读 plan、写 sources → wf03 读 sources、
  写 claims → …… 每个节点返回 dict，由 LangGraph 按键覆盖合并进全局状态。

Mock 模式：llm 可以是 llm.MockLLM（provider="mock"），它按 hint 返回演示案例中的
  确定性 JSON，因此离线也能跑完整条流水线、测试结果可复现。本文件多处对
  provider == "mock" 做了小分支（如 wf02 不再重复合并演示资料）。

依赖：langgraph>=1.0 的稳定 API（StateGraph/START/END/add_conditional_edges）。
"""

from __future__ import annotations

import copy
import logging
import re
from datetime import datetime
from typing import Any

from langgraph.graph import END, START, StateGraph

from . import prompts
from .config import Settings
from .guardrails import canonical_status
from .knowledge import KnowledgeBase
from .llm import BaseLLM
from .search import SearchTool, default_source_level
from .state import EventState, append_log

logger = logging.getLogger("gongshitu.workflows")

MAX_REVISIONS = 2  # 审校-修订回路最大轮数

# ---------------------------------------------------------------- 工具
# 模型输出的类型不可信（该给 dict 可能给 list/str/None），以下四个小工具
# 用来做“防御式取值”，避免后续 .get()/for 在脏数据上抛异常。
def _d(value: Any) -> dict:
    """确保拿到 dict：不是 dict 就返回空 dict。"""
    return value if isinstance(value, dict) else {}


def _l(value: Any) -> list:
    """确保拿到 list：不是 list 就返回空列表。"""
    return value if isinstance(value, list) else []


def _uniq(items: list) -> list:
    """保序去重：保留第一次出现的顺序（用 list 做 seen 是为了兼容不可哈希值）。"""
    seen: list[Any] = []
    for it in items:
        if it not in seen:
            seen.append(it)
    return seen


def _text(value: Any, fallback: str = "") -> str:
    """把模型字段压成去空白的字符串；None/容器等无法转换时用 fallback。"""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return str(value)
    return fallback


# 事实状态 → 默认风险等级：核查结论越不确定，默认风险越高。
# 模型没给 risk_level 时按此表兜底，保证每条主张都有风险等级。
STATUS_TO_RISK = {
    "已确认": "低风险",
    "基本确认": "中风险",
    "待核实": "中风险",
    "存在争议": "高风险",
    "不应传播": "极高风险",
}

# ---------------------------------------------------------------- 传播包字段归一化
# 模型输出不稳定：问答可能缺项或换键名、分镜可能为空或换键名。
# 这里统一归一化并补齐兜底内容，保证「输出内容」不留空白。
_FAQ_Q_KEYS = ("q", "Q", "question", "问", "问题", "标题")
_FAQ_A_KEYS = ("answer", "a", "A", "答", "回答", "answers", "reply", "答案")
# 分镜字段的常见别名：模型可能用英文/中文/不同命名，轮流尝试直到取到非空值
_SHOT_CONTENT_KEYS = ("content", "画面", "镜头内容", "description", "desc", "scene", "shot_content", "text")
_SHOT_SUBTITLE_KEYS = ("subtitle", "字幕", "on_screen_text", "caption")
_SHOT_SOURCE_KEYS = ("source_note", "来源", "source", "来源说明")
_SHOT_LABEL_KEYS = ("needs_label", "label", "标签", "标记")

# 问答文本的前缀分界：允许 Q/A 出现在行首，或跟在句号、分号、逗号、空白之后
_QA_PREFIX = r"(?:^|[\n\r\s。；;！!？?，,、])"
# 用正则识别“Q：”“问:”“问题：”等问句标记，以及“A：”“答:”“回答：”等答句标记
_QA_QUESTION_RE = re.compile(_QA_PREFIX + r"(?:Q|问|问题)\s*[：:]\s*", re.IGNORECASE)
_QA_ANSWER_RE = re.compile(_QA_PREFIX + r"(?:A|答|回答)\s*[：:]\s*", re.IGNORECASE)


def _as_text(value: Any) -> str:
    """把任意模型输出压成一行可读文本（列表/字典也能拼接）。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple)):
        parts = [_as_text(v) for v in value]
        return "；".join(p for p in parts if p)
    if isinstance(value, dict):
        parts = [_as_text(v) for v in value.values()]
        return "；".join(p for p in parts if p)
    return str(value).strip()


def _pick(item: dict, keys: tuple[str, ...]) -> str:
    """按候选键顺序取值：返回第一个非空的可读文本，全空则返回 ""。"""
    for key in keys:
        if key in item:
            text = _as_text(item.get(key))
            if text:
                return text
    return ""


def _parse_qa_text(text: str) -> tuple[str, str]:
    """把 “Q：…？ A：…” 这类整段文本拆成问答对。

    返回值：(问题, 答案)；只有一半时另一半为空串，由调用方决定丢弃或兜底。
    """
    raw = (text or "").strip()
    if not raw:
        return "", ""
    q_match = _QA_QUESTION_RE.search(raw)
    a_match = _QA_ANSWER_RE.search(raw)
    # 正常情况：Q 在前、A 在后 → 分别截取两段
    if q_match and a_match and a_match.start() > q_match.start():
        question = raw[q_match.end(): a_match.start()].strip(" 　：:")
        answer = raw[a_match.end():].strip(" 　：:")
        return question, answer
    # 只有 A：把整段当答案（例如模型直接写了“答：……”）
    if a_match:
        return "", raw[a_match.end():].strip(" 　：:")
    # 没有标记：整段视作问题，答案留空交给下游兜底
    return raw, ""


def _normalize_faq(raw: Any) -> list[dict]:
    """归一化高频问答：统一为 [{q, answer}]，只保留问答两侧都不为空的条目。"""
    if not raw:
        return []
    entries = raw
    if isinstance(raw, dict):
        if _pick(raw, _FAQ_Q_KEYS) or _pick(raw, _FAQ_A_KEYS):
            entries = [raw]                      # 单条 {"q": "...", "answer": "..."}
        else:
            entries = [{"q": k, "answer": v} for k, v in raw.items()]   # {"问题": "答案"}
    elif isinstance(raw, str):
        entries = [raw]
    if not isinstance(entries, list):
        return []

    items: list[dict] = []
    seen: set[str] = set()
    for entry in entries:
        if isinstance(entry, dict):
            question = _pick(entry, _FAQ_Q_KEYS)
            answer = _pick(entry, _FAQ_A_KEYS)
            if not question and not answer:
                for key, value in entry.items():
                    question = _parse_qa_text(_as_text(key))[0] or _as_text(key)
                    answer = _as_text(value)
                    break
        else:
            question, answer = _parse_qa_text(_as_text(entry))
        question, answer = question.strip(), answer.strip()
        if not question or not answer:
            continue                              # 缺项条目直接丢弃，由兜底补齐
        if question in seen:
            continue
        seen.add(question)
        items.append({"q": question, "answer": answer})
    return items


def _normalize_shot_list(raw: Any) -> list[dict]:
    """归一化分镜：支持 list[str] / list[dict] 及常见别名键，保证每镜有画面内容。"""
    shots: list[dict] = []
    for idx, entry in enumerate(_l(raw)):
        if isinstance(entry, dict):
            content = _pick(entry, _SHOT_CONTENT_KEYS)
            subtitle = _pick(entry, _SHOT_SUBTITLE_KEYS)
            if not content and not subtitle:
                continue
            raw_no = entry.get("shot", entry.get("index", entry.get("镜头")))
            try:
                shot_no = int(raw_no)
            except (TypeError, ValueError):
                shot_no = idx + 1
            shots.append({
                "shot": shot_no if shot_no > 0 else idx + 1,
                "content": content or subtitle,
                "subtitle": subtitle or content,
                "source_note": _pick(entry, _SHOT_SOURCE_KEYS),
                "needs_blur": bool(entry.get("needs_blur")),
                "needs_label": _pick(entry, _SHOT_LABEL_KEYS),
            })
        else:
            text = _as_text(entry)
            if not text:
                continue
            shots.append({
                "shot": idx + 1, "content": text, "subtitle": text[:40],
                "source_note": "", "needs_blur": False, "needs_label": "",
            })
    return _renumber_shots(shots)


def _renumber_shots(shots: list[dict]) -> list[dict]:
    """重排镜头号（从 1 连续递增），并把各字段统一转成文本/布尔，保证结构稳定。"""
    out: list[dict] = []
    for i, shot in enumerate(shots):
        item = dict(shot)
        item["shot"] = i + 1
        item["content"] = _as_text(item.get("content")) or f"镜头{i + 1}"
        item["subtitle"] = _as_text(item.get("subtitle"))
        item["source_note"] = _as_text(item.get("source_note"))
        item["needs_label"] = _as_text(item.get("needs_label"))
        item["needs_blur"] = bool(item.get("needs_blur"))
        out.append(item)
    return out


def _ensure_min_shots(shots: list[dict], script: dict, fallback: list[dict] | None, minimum: int = 3) -> list[dict]:
    """分镜数量不足时补足（60 秒脚本至少 3 个镜头），补的镜头不与已有内容重复。"""
    out = list(shots)
    if len(out) >= minimum:
        return _renumber_shots(out)
    existing = {_as_text(s.get("content")) for s in out}
    for candidate in _synthesize_shots({**script, "on_screen_text": []}, fallback=fallback) + (fallback or []):
        text = _as_text(candidate.get("content"))
        if not text or text in existing:
            continue
        out.append(candidate)
        existing.add(text)
        if len(out) >= minimum:
            break
    if len(out) < minimum:
        for candidate in _synthesize_shots({}):
            text = _as_text(candidate.get("content"))
            if text in existing:
                continue
            out.append(candidate)
            existing.add(text)
            if len(out) >= minimum:
                break
    return _renumber_shots(out)


def _synthesize_shots(script: dict, fallback: list[dict] | None = None) -> list[dict]:
    """分镜兜底：字幕 → 内容结构 → 默认骨架，逐级回退，确保分镜不为空。"""
    shots: list[dict] = []
    for entry in _l(script.get("on_screen_text")):
        if isinstance(entry, dict):
            text = _as_text(entry.get("text") or entry.get("content"))
            time_hint = _as_text(entry.get("time"))
        else:
            text, time_hint = _as_text(entry), ""
        if not text:
            continue
        shots.append({
            "shot": len(shots) + 1,
            "content": (time_hint + " " + text).strip(),
            "subtitle": text[:40],
            "source_note": "见事实表",
            "needs_blur": False,
            "needs_label": "",
        })
    for entry in _l(script.get("structure_60s")):
        text = _as_text(entry)
        if text:
            shots.append({
                "shot": len(shots) + 1, "content": text, "subtitle": text[:40],
                "source_note": "", "needs_blur": False, "needs_label": "",
            })
    if not shots and fallback:
        shots = [dict(s) for s in fallback]
    if not shots:
        shots = [
            {"shot": 1, "content": "事件标题卡（说明信息状态）", "subtitle": "事件正在调查，请以官方通报为准",
             "source_note": "无", "needs_blur": False, "needs_label": "待核实"},
            {"shot": 2, "content": "时间线动画（事件经过）", "subtitle": "已确认事实见事实卡",
             "source_note": "见事实表", "needs_blur": False, "needs_label": ""},
            {"shot": 3, "content": "事实卡（已确认 vs 待核实）", "subtitle": "网传说法未经证实，请勿转发",
             "source_note": "来源编号", "needs_blur": False, "needs_label": "待核实"},
            {"shot": 4, "content": "行动指引与来源页", "subtitle": "来源与更新时间见视频末尾",
             "source_note": "来源编号", "needs_blur": False, "needs_label": ""},
        ]
    return _renumber_shots(shots)


# ------------------------------------------------------------ 运行器
class WorkflowRunner:
    """持有 LLM、知识库与联网检索工具依赖，实现全部工作流节点。

    为什么用“类”而不是散函数：LLM/kb/search 是节点共享的外部依赖，挂在实例上
    可以避免每个节点重复传参；supervisor 只需传入一个 runner，就能注册全部节点。

    每个 wfXX 方法都是标准 LangGraph 节点：入参 state: dict，返回“增量 dict”，
    只包含本节点的产出键（如 plan / sources / claims），不会整体覆盖 state。
    """

    def __init__(
        self,
        llm: BaseLLM,
        kb: KnowledgeBase | None = None,
        search: SearchTool | None = None,
        search_enabled: bool = False,
        settings: Settings | None = None,
    ):
        # llm 可能是 RealLLM（在线）或 MockLLM（离线确定性），节点代码无需区分
        self.llm = llm
        self.kb = kb
        self.search = search
        self.settings = settings
        # 只有“开关打开 + 真的传入了检索工具”才认为联网检索可用
        self.search_enabled = search_enabled and search is not None

    # ---------------- 知识库检索上下文 ----------------
    def kb_context(self, state: dict, query: str) -> str:
        """从本地知识库取与 query 最相关的片段，拼成提示词上下文。

        输入：query（检索关键词），state 未实际使用（保留统一签名）。
        返回：字符串上下文；未配置 kb / 检索异常时返回 ""（降级不影响主流程）。
        副作用：检索本地知识库；异常只记 warning 日志，不抛出。
        Agent 位置：被各 wfXX 在调用 LLM 前调用，用于“检索增强”提示词。
        """
        if self.kb is None:
            return ""
        try:
            # top_k=3、min_score=2：只取少量高相关片段，避免撑爆提示词
            return self.kb.context_for(query, top_k=3, min_score=2)
        except Exception:  # noqa: BLE001
            # 知识库只是增强项，失败就降级为空上下文，绝不阻断流水线
            logger.warning("知识库检索失败：%s", query, exc_info=True)
            return ""

    # ---------------- 工作流 01 ----------------
    # 解决什么问题：把用户一句自然语言需求，变成可执行的任务计划
    #   （事件名、受众、平台、交付物、执行步骤、风险点、缺失资料）。
    # 输入 state：event_request / audiences / platforms / deadline / source_materials。
    # 产出 state：plan（结构统一）、status、logs。
    # 失败/降级：模型漏字段由 _normalize_plan 补默认值；MockLLM 未命中演示案例时
    #   返回“资料不足”的通用计划，交给 plan_check 决定检索或澄清。
    def wf01_plan(self, state: dict) -> dict:
        """工作流 01 节点：调用 LLM 生成计划并归一化。

        副作用：调用 LLM（chat_json）+ 可能检索知识库 + 写日志。
        位置：总控图第一个节点，START 之后。
        """
        system, user = prompts.wf01_prompt(state, self.kb_context(state, "公共事件 受众 交付物 传播目标 任务规划"))
        # chat_json 负责“解析失败再让模型修复一次”，这里拿到的一定是 Python 对象
        plan = _d(self.llm.chat_json(system, user, hint="wf01_plan"))
        # 归一化：补默认值、用户显式指定优先、字段类型统一
        plan = self._normalize_plan(plan, state)
        logs = append_log(state, f"工作流01完成 → 已识别事件「{plan.get('event_name','')}」，受众 {plan.get('target_audiences')}，交付物 {plan.get('deliverables')}")
        return {
            "plan": plan,
            "status": "01 事件需求理解与自主规划",
            "logs": logs,
        }

    def _normalize_plan(self, plan: dict, state: dict) -> dict:
        """把模型计划补齐为固定结构。

        输入：plan（模型原始输出）、state（用户显式指定项）。
        返回：字段齐全的 plan；缺项用用户需求截断或内置默认值兜底。
        原则：用户显式指定 > 模型推断 > 系统默认，保证“用户意图最高优先级”。
        """
        req = _text(state.get("event_request"))
        # 用户显式指定的受众/平台优先于模型推断（用户意图是最高优先级）
        audiences = _uniq(_l(state.get("audiences"))) or _uniq(_l(plan.get("target_audiences")))
        if not audiences:
            # 两侧都为空时给最小默认受众，保证后续“多受众叙事”不会产出空列表
            audiences = ["普通公众"]
        platforms = _uniq(_l(state.get("platforms"))) or _uniq(_l(plan.get("platforms")))
        # 模型没给执行步骤时，用“采集→拆事实→核查→建模→受众→可视化→审校”的固定骨架
        default_steps = [
            "采集与整理资料", "拆解事实主张", "交叉核查事实与来源", "建立事件时间线",
            "分析不同受众需求", "生成可视化传播内容", "执行事实/伦理/传播风险审校",
        ]
        steps = _l(plan.get("execution_steps")) or default_steps
        normalized = {
            # 事件名兜底：取用户需求前 40 字，仍为空则用占位名
            "event_name": _text(plan.get("event_name"), req[:40] or "（未命名公共事件）"),
            "event_type": _text(plan.get("event_type"), "公共事件"),
            "user_goal": _text(plan.get("user_goal"), req[:120]),
            "target_audiences": audiences,
            "platforms": platforms,
            "deliverables": _l(plan.get("deliverables")) or ["事件说明"],
            "known_information": _l(plan.get("known_information")),
            "missing_information": _l(plan.get("missing_information")),
            "risk_points": _l(plan.get("risk_points")),
            "execution_steps": steps,
            "need_human_review": bool(plan.get("need_human_review", False)),
            "sufficient_material": bool(plan.get("sufficient_material", True)),
            "minimal_questions": _l(plan.get("minimal_questions")),
        }
        return normalized

    # ---------------- 工作流 02a：联网检索（工具调用） ----------------
    # 解决什么问题：用户没给资料，但任务允许联网时，先由工具节点补候选来源，
    #   而不是马上把问题抛回给用户。
    # 输入 state：plan（用于生成查询词）、source_materials（已有资料）。
    # 产出 state：search_*（查询、命中、说明）、source_materials（追加检索结果）、route。
    # 失败/降级：未启用检索 → route="clarify"；检索无结果/异常 → 记录 note 并澄清，
    #   全程不编造。Mock 检索工具会返回标注 simulated 的离线结果。
    def wf02a_search(self, state: dict) -> dict:
        """资料为空时自动联网检索：构造查询 → 检索 → 抓取正文 → 形成候选来源。

        副作用：调用检索工具（可能访问网络/读取离线样例）、写日志。
        位置：plan_check 判定 route="search" 后进入。
        """
        if not self.search_enabled or self.search is None:
            # 双重保险：没配置工具时不报错，直接把路由切到澄清
            logs = append_log(state, "02a 未启用联网检索 → 转入澄清分支")
            return {
                "route": "clarify",
                "search_used": False,
                "search_note": "未启用联网检索",
                "logs": logs,
                "status": "未启用联网检索",
            }
        plan = _d(state.get("plan"))
        # ① 自主检索小循环：查询 → 评估 → 改写/停止（真实模型走结构化决策，mock 走规则）
        from .agent import SearchLoop

        loop = SearchLoop(
            self.search,
            settings=self.settings,
            llm=self.llm,
            max_rounds=int(getattr(self.settings, "search_max_rounds", 3)),
        )
        loop_result = loop.run(plan)
        queries = loop_result.queries
        trace = loop_result.trace
        # ② 只对最终合并结果抓一次正文，避免每轮重复请求同一页面
        results = self.search.enrich(loop_result.results)
        # ③ 把检索结果转成统一的“资料”结构，便于 wf02 再分级
        materials = [self.search.to_material(r) for r in results]
        # ④ 与用户已有资料合并（检索只会追加，不覆盖用户材料）
        merged = list(state.get("source_materials") or []) + materials
        # 记录检索透明信息：供应商、查询数、命中数、轮次与停止原因
        note = (
            f"provider={self.search.name}；查询 {len(queries)} 条；命中候选来源 {len(results)} 条；"
            f"检索 {len(trace)} 轮（{loop_result.stopped_reason}）"
            + ("（含离线模拟结果，标注 simulated）" if any(r.get("simulated") for r in results) else "")
        )
        errs = self.search.errors_summary()
        if errs:
            # 失败原因写进 note，最终会展示给用户，便于排查
            note += f"；检索失败原因：{errs}"
        if not results:
            # 没命中 → 不编造，带着检索记录去澄清
            logs = append_log(
                state,
                f"02a 联网检索完成 → {note}；未检索到可用资料，转入澄清分支（不编造内容）",
            )
            return {
                "route": "clarify",
                "search_used": True,
                "search_provider": self.search.name,
                "search_queries": queries,
                "search_results": [],
                "search_note": note,
                "search_trace": trace,
                "source_materials": merged,
                "logs": logs,
                "status": "联网检索未获得资料",
            }
        logs = append_log(state, f"02a 联网检索完成 → {note}")
        return {
            # route="wf02" 对应 supervisor 中 {"wf02": "wf02_collect"} 的映射
            "route": "wf02",
            "search_used": True,
            "search_provider": self.search.name,
            "search_queries": queries,
            "search_results": results,
            "search_note": note,
            "search_trace": trace,
            "source_materials": merged,
            "logs": logs,
            "status": "02a 联网检索（工具调用）",
        }

    # ---------------- 工作流 02 ----------------
    # 解决什么问题：把“原始材料 + 检索结果”整理成带可信度等级（A官方/B主流媒体/
    #   C一般来源/D不可靠）的来源池，为 03 事实核查提供证据编号。
    # 输入 state：source_materials（用户资料）、search_results（检索命中）。
    # 产出 state：sources（排序后的来源记录）、status、logs。
    # 失败/降级：模型漏列材料 → _merge_extra_materials 补录；检索命中的来源无论模型
    #   是否收录都会并入；最终来源为空由 supervisor 的 source_check 拦下转澄清。
    def wf02_collect(self, state: dict) -> dict:
        """工作流 02 节点：LLM 分层 + 规则补漏，产出 sources。

        副作用：调用 LLM、写日志；不联网（联网发生在 02a）。
        位置：plan_check（proceed）或 wf02a_search（命中）之后。
        """
        system, user = prompts.wf02_prompt(state, self.kb_context(state, "来源分级 官方通报 媒体报道 网络流传 可信度"))
        raw = self.llm.chat_json(system, user, hint="wf02_sources")
        # ① 归一化模型来源：补 source_id、把非法等级压成 C、字段统一
        records = self._normalize_sources(raw)
        # 覆盖/合并用户提供的原始资料中未被收录的内容
        # （mock 演示案例的来源记录已完整覆盖资料，无需再合并）
        if getattr(self.llm, "provider", "") != "mock":
            # ② 非 mock 模式：把模型漏掉的用户材料补成来源，避免“资料存在但没进来源池”
            records = self._merge_extra_materials(records, state)
        # 联网检索命中的来源必须进入来源池（无论模型是否收录）
        # ③ 检索来源去重合并：已收录则补链接并标 via_search，未收录则追加
        records = self._append_search_sources(records, state)
        # ④ 按可信度 A→Z、来源编号排序，前端展示与人工核对更直观
        records.sort(key=lambda r: (r.get("credibility_level", "Z"), r.get("source_id", "")))
        search_part = ""
        if state.get("search_used"):
            # 有检索时额外提示“其中 N 条来自联网、需交叉核验”
            search_part = f"；其中联网检索来源 {sum(1 for r in records if r.get('via_search'))} 条（需交叉核验）"
        logs = append_log(state, f"工作流02完成 → 收录 {len(records)} 条来源（A/B/C/D 分级）{search_part}")
        return {"sources": records, "status": "02 多源资料采集与来源分层", "logs": logs}

    def _search_results_to_sources(self, results: list[dict]) -> list[dict]:
        """把检索结果转换成标准来源记录（source_id 用 N 前缀与模型来源 S 区分）。

        输入：results（search_many/enrich 的输出）。
        返回：来源记录列表；无标题且无 URL 的条目直接丢弃。
        """
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        out: list[dict] = []
        for i, r in enumerate(results, 1):
            url = _text(r.get("url"))
            if not url and not _text(r.get("title")):
                # 既无链接也无标题 → 无法作为可追溯来源
                continue
            out.append(
                {
                    "source_id": f"N{i:02d}",
                    "source_title": _text(r.get("title"), url),
                    "source_type": "联网检索",
                    "source_url": url,
                    "publish_time": _text(r.get("published_time")),
                    "publisher": _text(r.get("source_name"), "网络来源"),
                    "credibility_level": _text(r.get("level_hint")) or default_source_level(url),
                    "content_summary": _text(r.get("content") or r.get("snippet"))[:800],
                    "fact_claims": [],
                    "usable_for": ["线索", "待核查事实"],
                    "possible_bias": "联网检索结果，未经人工核验，须与官方通报等来源交叉验证"
                    + ("（离线模拟结果）" if r.get("simulated") else ""),
                    "retrieved_time": now,
                    "via_search": True,
                    "search_query": _text(r.get("query")),
                    "simulated": bool(r.get("simulated")),
                }
            )
        return out

    def _append_search_sources(self, records: list[dict], state: dict) -> list[dict]:
        """把联网检索命中的来源并入来源池。

        若该来源已被模型收录（标题/链接一致），则补全真实链接并标记 via_search
        （表示“由检索命中”）；否则作为新来源追加。这样来源池既能反映检索过程，
        也不会重复列同一份材料。
        """
        results = state.get("search_results") or []
        if not results:
            return records
        out = list(records)
        for rec in self._search_results_to_sources(results):
            matched = next(
                (
                    r for r in out
                    if (rec["source_title"] and r.get("source_title") == rec["source_title"])
                    or (rec["source_url"] and r.get("source_url") == rec["source_url"])
                ),
                None,
            )
            if matched is not None:
                if not str(matched.get("source_url") or "").startswith("http"):
                    matched["source_url"] = rec["source_url"]
                matched["via_search"] = True
                matched["search_query"] = matched.get("search_query") or rec.get("search_query", "")
                matched["retrieved_time"] = matched.get("retrieved_time") or rec.get("retrieved_time", "")
                if rec.get("simulated"):
                    matched["simulated"] = True
                continue
            out.append(rec)
        return out

    def _normalize_sources(self, raw: Any) -> list[dict]:
        """归一化模型来源列表：保证 source_id 唯一、等级合法、字段齐全。

        输入：raw（模型原始输出，任意类型）。
        返回：来源记录列表；content_summary 截断到 800 字，避免状态过大。
        """
        out: list[dict] = []
        seen_ids: set[str] = set()
        for i, item in enumerate(_l(raw)):
            item = _d(item)
            # source_id 缺失时按 S001、S002… 自动编号；重复则重新编号保证唯一
            sid = _text(item.get("source_id")) or f"S{len(out) + 1:03d}"
            if sid in seen_ids:
                sid = f"S{len(out) + 1:03d}"
            seen_ids.add(sid)
            # 只接受 A/B/C/D，模型给出其他值一律按 C（一般来源）保守处理
            level = _text(item.get("credibility_level"), "C").upper()
            if level not in ("A", "B", "C", "D"):
                level = "C"
            out.append(
                {
                    "source_id": sid,
                    "source_title": _text(item.get("source_title"), item.get("title", "")),
                    "source_type": _text(item.get("source_type"), "其他"),
                    "source_url": _text(item.get("source_url"), item.get("url", "")),
                    "publish_time": _text(item.get("publish_time")),
                    "publisher": _text(item.get("publisher")),
                    "credibility_level": level,
                    "content_summary": _text(item.get("content_summary"), item.get("content", ""))[:800],
                    "fact_claims": _l(item.get("fact_claims")),
                    "usable_for": _l(item.get("usable_for")),
                    "possible_bias": _text(item.get("possible_bias")),
                    "retrieved_time": _text(item.get("retrieved_time")),
                    "via_search": bool(item.get("via_search")),
                }
            )
        return out

    def _merge_extra_materials(self, records: list[dict], state: dict) -> list[dict]:
        """把用户提供/联网检索到但未被模型收录的材料补为来源记录，避免信息丢失。

        输入：records（已归一化的模型来源）、state["source_materials"]。
        返回：追加补录后的来源列表（原地 append 并返回）。
        判重策略：URL 完全相同，或正文前 60 字已出现在已收录文本中 → 视为重复。
        """
        covered_text = "".join(r.get("content_summary", "") + r.get("source_title", "") for r in records)
        covered_urls = {r.get("source_url") for r in records if r.get("source_url")}
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        for i, m in enumerate(_l(state.get("source_materials"))):
            # 材料可能是 dict（结构化）或 str（纯文本），先统一取出四个关键字段
            if isinstance(m, dict):
                content = _text(m.get("content") or m.get("snippet"))
                title = _text(m.get("title"), "")
                url = _text(m.get("url"))
                via_search = bool(m.get("via_search"))
                is_dict_material = True
            else:
                content, title, url, via_search, is_dict_material = _text(m), "", "", False, False
            if not content and not title:
                # 空材料直接跳过
                continue
            if url and url in covered_urls:
                # URL 命中 → 已收录
                continue
            if content and content[:60] in covered_text:
                # 正文前缀命中 → 同一份材料的另一种表述，避免重复列来源
                continue
            # 等级优先取材料自带等级；缺失时按 URL 域名推断，再不行按 C
            level = _text(m.get("credibility_level")) if isinstance(m, dict) else ""
            if level not in ("A", "B", "C", "D"):
                level = default_source_level(url) if url else "C"
            records.append(
                {
                    "source_id": f"S{len(records) + 1:03d}",
                    "source_title": title or f"用户提供材料{i + 1}",
                    "source_type": "联网检索" if via_search else "用户提供",
                    "source_url": url,
                    "publish_time": _text(m.get("publish_time")) if isinstance(m, dict) else "",
                    "publisher": _text(m.get("publisher"), "网络来源" if via_search else "用户提供")
                    if isinstance(m, dict) else "用户提供",
                    "credibility_level": level,
                    "content_summary": content[:800],
                    "fact_claims": [],
                    "usable_for": ["线索", "待核查事实"] if via_search else [],
                    "possible_bias": (
                        "联网检索结果，未经人工核验，须与官方通报等来源交叉验证"
                        if via_search else "未经专业核验，仅作为线索"
                    ),
                    "retrieved_time": now,
                    "via_search": via_search,
                    "search_query": _text(m.get("query")) if isinstance(m, dict) else "",
                    "simulated": bool(m.get("simulated")) if isinstance(m, dict) else False,
                }
            )
            if url:
                covered_urls.add(url)
            if is_dict_material:
                covered_text += title + content[:60]
        return records

    # ---------------- 工作流 03 ----------------
    # 解决什么问题：把材料拆成一条条“事实主张”，逐条给状态与证据编号，形成
    #   事实底座（后续所有文案都只允许使用这里的事实）。
    # 输入 state：sources（带编号与等级的来源池）、event_request。
    # 产出 state：claims（已确认/基本确认/待核实/存在争议/不应传播 + 证据 + 安全表达）。
    # 失败/降级：模型字段缺失由 _normalize_claims 补默认（默认“待核实”最保守）；
    #   证据仅来自 C/D 级来源时由 _cap_network_only_claims 降级并要求人工复核。
    def wf03_factcheck(self, state: dict) -> dict:
        """工作流 03 节点：LLM 拆解主张 + 规则降级，产出 claims。

        副作用：调用 LLM、写日志。
        位置：source_check 通过之后。
        """
        system, user = prompts.wf03_prompt(state, self.kb_context(state, "事实核查 证据比对 来源独立 状态规范"))
        raw = self.llm.chat_json(system, user, hint="wf03_claims")
        # ① 归一化：状态合法性、置信度范围、证据结构
        claims = self._normalize_claims(raw)
        # ② 规则兜底：低可信来源不能单独支撑“已确认”，按证据等级降级
        claims = self._cap_network_only_claims(claims, _l(state.get("sources")))
        # 统计因来源不足被降级/标注的主张数量，写进日志便于追溯
        net = sum(1 for c in claims if c.get("verification_note"))
        extra = f"；其中 {net} 条仅由联网检索/非权威来源支撑，已降级并标注需核验" if net else ""
        logs = append_log(state, f"工作流03完成 → 拆解 {len(claims)} 条事实主张并完成状态标注{extra}")
        return {"claims": claims, "status": "03 事实核查与证据链", "logs": logs}

    def _cap_network_only_claims(self, claims: list[dict], sources: list[dict]) -> list[dict]:
        """低可信来源（C/D 级，含联网检索网页）不能单独支撑“已确认”。

        注：由检索“命中”但本身是 A/B 级来源（官方通报、主流媒体）的文档仍具权威性，
        不做降级；只有全部证据都落在 C/D 级时才降级并要求人工复核。

        输入：claims（已归一化主张）、sources（含 source_id→credibility_level 映射）。
        返回：原地修改后的 claims（可能改写 status/confidence/safe_expression）。
        纯规则：不调用 LLM，保证降级判定可复现。
        """
        level_by_id = {s.get("source_id"): s.get("credibility_level", "C") for s in sources}
        for c in claims:
            evidence = c.get("evidence") or []
            if not evidence:
                # 没有任何证据的主张不在此处处理（下游会按“待核实”保守展示）
                continue
            # 逐条证据查来源等级；查不到来源默认按 C 级（保守）
            levels = [level_by_id.get(e.get("source_id"), "C") for e in evidence]
            if not all(lv in ("C", "D") for lv in levels):
                # 只要有一条 A/B 级证据，就保留模型判断
                continue
            if c.get("status") == "已确认":
                # “已确认”降为“基本确认”，避免弱证据被写成定论
                c["status"] = "基本确认"
            # 置信度封顶 0.6，并强制人工复核
            c["confidence"] = min(float(c.get("confidence", 0.5)), 0.6)
            c["need_human_review"] = True
            note = "仅由联网检索/非权威来源支撑，须以官方通报或原始证据交叉验证"
            c["verification_note"] = note
            # 安全表达也追加提示，确保对外文案自带“待核验”说明
            safe = c.get("safe_expression") or c.get("claim", "")
            if note not in safe:
                c["safe_expression"] = f"{safe}（{note}）"
        return claims

    def _normalize_claims(self, raw: Any) -> list[dict]:
        """归一化事实主张：状态合法、证据结构统一、置信度收敛到 [0,1]。

        输入：raw（模型原始输出）。
        返回：claims 列表；无 claim 文本的条目直接丢弃。
        关键规则：非法/缺失状态一律按“待核实”；涉隐私、未成年人、伤亡、责任归因
        或高风险等级时，强制 need_human_review=True。
        """
        valid_status = {"已确认", "基本确认", "待核实", "存在争议", "不应传播"}
        out: list[dict] = []
        seen: set[str] = set()
        for i, item in enumerate(_l(raw)):
            item = _d(item)
            # claim_id 缺失自动编号 C001…；重复则重新编号
            cid = _text(item.get("claim_id")) or f"C{len(out) + 1:03d}"
            if cid in seen:
                cid = f"C{len(out) + 1:03d}"
            seen.add(cid)
            claim_text = _text(item.get("claim"))
            if not claim_text:
                # 没有主张文本的记录没有意义，直接跳过
                continue
            # 状态必须落在五种规范值内，否则按最保守的“待核实”
            status = _text(item.get("status"), "待核实")
            if status not in valid_status:
                status = "待核实"
            evidence = []
            for e in _l(item.get("evidence")):
                e = _d(e)
                if _text(e.get("source_id")):
                    # 证据必须有来源编号，否则无法回溯
                    evidence.append(
                        {
                            "source_id": _text(e.get("source_id")),
                            "evidence_text": _text(e.get("evidence_text"))[:300],
                            "support_level": _text(e.get("support_level"), "支持"),
                        }
                    )
            try:
                # 置信度夹到 [0,1]，模型可能给出 1.5、-1 或字符串
                confidence = max(0.0, min(1.0, float(item.get("confidence", 0.5))))
            except (TypeError, ValueError):
                confidence = 0.5
            claim_type = _text(item.get("claim_type"), "其他")
            need_human = bool(item.get("need_human_review"))
            # 风险等级缺失时按“状态→风险”映射兜底
            risk_level = _text(item.get("risk_level")) or STATUS_TO_RISK.get(status, "中风险")
            # 涉及隐私/未成年人/责任归因的默认要求人工复核（硬性伦理底线）
            sensitive = any(k in claim_text for k in ("未成年人", "姓名", "隐私", "受伤", "死亡", "责任"))
            if risk_level in ("高风险", "极高风险") or sensitive:
                need_human = True
            out.append(
                {
                    "claim_id": cid,
                    "claim": claim_text,
                    "claim_type": claim_type,
                    "evidence": evidence,
                    "status": status,
                    "confidence": round(confidence, 2),
                    "safe_expression": _text(item.get("safe_expression"), claim_text),
                    "forbidden_expression": _text(item.get("forbidden_expression")),
                    "need_human_review": need_human,
                    "risk_level": risk_level,
                }
            )
        return out

    # ---------------- 工作流 04 ----------------
    # 解决什么问题：在事实底座之上建立“事件结构”：概览、时间线、相关主体、
    #   因果链、争议点、公众疑问、未知项，为叙事与可视化提供骨架。
    # 输入 state：claims（事实底座）、plan（事件名/受众）、sources。
    # 产出 state：event_model、status、logs。
    # 失败/降级：字段缺失由 _normalize_event_model 补空结构；时间无法解析时排到末尾；
    #   可视化候选为空时给“时间线/关系图/事实卡”默认值，保证 05/06 有输入。
    def wf04_model(self, state: dict) -> dict:
        """工作流 04 节点：LLM 建模 + 结构归一化，产出 event_model。

        副作用：调用 LLM、写日志。
        位置：wf03_factcheck 之后。
        """
        system, user = prompts.wf04_prompt(state, self.kb_context(state, "事件建模 时间线 主体 因果 争议"))
        raw = _d(self.llm.chat_json(system, user, hint="wf04_model"))
        model = self._normalize_event_model(raw, state)
        logs = append_log(state, f"工作流04完成 → 事件模型（{len(model.get('timeline', []))} 个时间节点，{len(model.get('stakeholders', []))} 个相关主体）")
        return {"event_model": model, "status": "04 事件图谱与叙事结构建模", "logs": logs}

    def _normalize_event_model(self, raw: dict, state: dict) -> dict:
        """归一化事件模型：时间线按时间近似排序、复合事实状态取最保守值。

        输入：raw（模型输出）、state（claims 用于统计 claim_count）。
        返回：固定键集合的事件模型；缺失列表用 [] 或默认候选兜底。
        不调用 LLM，纯结构化整理。
        """
        overview = _d(raw.get("event_overview"))
        timeline = []
        for t in _l(raw.get("timeline")):
            t = _d(t)
            if _text(t.get("event")):
                # 没有 event 描述的节点无法展示，丢弃
                timeline.append(
                    {
                        "time": _text(t.get("time")),
                        "event": _text(t.get("event")),
                        # 归一化：模型可能输出复合状态（如“A基本确认；B待核实”），
                        # 取最保守状态，保证下游展示/校验一致
                        "fact_status": canonical_status(t.get("fact_status"), "待核实"),
                        "source_ids": _l(t.get("source_ids")),
                    }
                )
        # 按时间近似排序（可解析时）
        def _ts(item: dict) -> str:
            """把 “2025/03/12”“2025.3.12” 之类的文本压成可比较的字符串键。"""
            t = item.get("time", "")
            parts = [p for p in t.replace("/", "-").replace(".", "-").split("-") if p]
            # 无法解析的时间统一排到最后（"9999" 保证排序稳定）
            return "".join(parts) if parts else "9999"

        timeline.sort(key=_ts)
        stakeholders = []
        for s in _l(raw.get("stakeholders")):
            s = _d(s)
            if _text(s.get("name")):
                stakeholders.append(
                    {
                        "name": _text(s.get("name")),
                        "role": _text(s.get("role")),
                        "known_position": _text(s.get("known_position")),
                        "interest": _text(s.get("interest")),
                        "evidence_ids": _l(s.get("evidence_ids")),
                    }
                )
        claims = _l(state.get("claims"))
        return {
            "event_overview": {
                "what_happened": _text(overview.get("what_happened")),
                "when": _text(overview.get("when")),
                "where": _text(overview.get("where")),
                "who_involved": _text(overview.get("who_involved")),
                "current_status": _text(overview.get("current_status")),
            },
            "timeline": timeline,
            "stakeholders": stakeholders,
            "causal_chain": _l(raw.get("causal_chain")),
            "controversies": _l(raw.get("controversies")),
            "public_questions": _l(raw.get("public_questions")),
            "unknowns": _l(raw.get("unknowns")),
            "visualization_candidates": _l(raw.get("visualization_candidates"))
            or ["时间线", "关系图", "事实卡"],
            "claim_count": len(claims),
        }

    # ---------------- 工作流 05 ----------------
    # 解决什么问题：同一事件对不同受众（学生/家长/记者/公众）要有不同的重点、
    #   语气与行动建议，但事实不能变——本工作流只做“表达适配”。
    # 输入 state：plan（target_audiences）、claims（已确认/未确认锚点）、event_model。
    # 产出 state：narratives（每个受众一份叙事方案）、status、logs。
    # 失败/降级：模型漏掉某受众 → 用 _assemble_narrative 以事实底座生成基础版；
    #   未确认信息会强制写入 uncertainty_note，避免适配时“把不确定说成确定”。
    def wf05_narrate(self, state: dict) -> dict:
        """工作流 05 节点：LLM 生成多受众叙事 + 规则补齐。

        副作用：调用 LLM、写日志。
        位置：wf04_model 之后。
        """
        system, user = prompts.wf05_prompt(state, self.kb_context(state, "受众分层 叙事 语言难度 可视化 行动建议"))
        raw = _l(self.llm.chat_json(system, user, hint="wf05_narratives"))
        narratives = self._normalize_narratives(raw, state)
        logs = append_log(state, f"工作流05完成 → 为 {len(narratives)} 类受众设计差异化叙事")
        return {"narratives": narratives, "status": "05 多受众叙事规划", "logs": logs}

    def _normalize_narratives(self, raw: list, state: dict) -> list[dict]:
        """保证“计划里要求几类受众，就产出几份叙事”。

        输入：raw（模型输出列表）、state（plan["target_audiences"] 为基准）。
        返回：与目标受众一一对应的 narratives。
        策略：模型结果按 audience 建索引；缺失的受众走 _assemble_narrative 兜底。
        """
        plan = _d(state.get("plan"))
        # 以 01 规划的受众为准；规划为空时退回用户显式指定，再退回普通公众
        needed = _uniq(_l(plan.get("target_audiences"))) or _uniq(_l(state.get("audiences")))
        if not needed:
            needed = ["普通公众"]
        by_aud: dict[str, dict] = {}
        for item in raw:
            item = _d(item)
            aud = _text(item.get("audience"))
            if not aud:
                continue
            # 同一受众出现多次时只保留第一份，避免重复卡片
            by_aud.setdefault(aud, item)
        result: list[dict] = []
        for aud in needed:
            # 允许“家长”与“家长员”这类近似命名匹配（模型偶发多字）
            src = by_aud.get(aud) or by_aud.get(aud.replace("员", "")) or {}
            result.append(self._assemble_narrative(aud, src, state))
        return result

    def _assemble_narrative(self, audience: str, src: dict, state: dict) -> dict:
        """组装单个受众的叙事卡：模型内容优先，缺项用事实底座与默认骨架补齐。

        输入：audience（受众名）、src（模型给该受众的原始片段）、state。
        返回：固定键的叙事 dict（含 confirmed_anchor / unconfirmed_anchor）。
        关键约束：unconfirmed_anchor 会生成 uncertainty_note，确保“不确定性可视”。
        """
        claims = _l(state.get("claims"))
        # 已确认事实最多取 3 条，作为该受众的“事实锚点”
        confirmed = [c.get("claim", "") for c in claims if c.get("status") == "已确认"][:3]
        # 未确认/争议/不应传播最多取 3 条，用于提示“这些还不能当结论”
        unconfirmed = [
            c.get("claim", "") for c in claims
            if c.get("status") in ("待核实", "存在争议", "不应传播")
        ][:3]
        goal = _text(src.get("core_goal"), f"让{audience}准确、清晰地理解该事件及其影响")
        tone = _text(src.get("tone_and_language"), "简洁清楚，事实优先")
        headline = _text(
            src.get("headline"),
            f"{_d(state.get('plan')).get('event_name','')}：事件梳理与行动指南（{audience}版）",
        )
        # 展示不确定性，是受众适配的硬性要求
        uncertainty_note = ""
        if unconfirmed:
            uncertainty_note = "需注意：" + "；".join(f"「{u}」目前尚未得到证实" for u in unconfirmed[:2])
        return {
            "audience": audience,
            "core_goal": goal,
            "top_questions": _l(src.get("top_questions")),
            "narrative_order": _l(src.get("narrative_order")) or ["先给结论", "再讲经过", "说明已知与未知", "给出行动建议"],
            "tone_and_language": tone,
            "visual_forms": _l(src.get("visual_forms")) or ["事实卡", "时间线"],
            "headline": headline,
            "structure_60s": _l(src.get("structure_60s")) or [
                "0-5秒：说明主题与信息状态",
                "5-15秒：事件基本事实",
                "15-35秒：时间线进展",
                "35-48秒：已确认/待核实内容",
                "48-56秒：行动建议",
                "56-60秒：来源与更新时间",
            ],
            "avoid_expressions": _l(src.get("avoid_expressions")) or ["未经证实的数字", "煽情化描述", "确定性归因"],
            "action_advice": _l(src.get("action_advice")) or ["关注官方通报", "不传播未经核实信息"],
            "need_human_review": bool(src.get("need_human_review")),
            "confirmed_anchor": confirmed,
            "unconfirmed_anchor": unconfirmed,
            "uncertainty_note": _text(src.get("uncertainty_note"), uncertainty_note),
        }

    # ---------------- 工作流 06 ----------------
    # 解决什么问题：把“事实 + 叙事”落成可直接用于传播的成品：时间线、事件卡、
    #   受众卡、短视频脚本、社交文案、设计规范。
    # 输入 state：event_model / claims / narratives / plan。
    # 产出 state：packages（对外文案的唯一来源，发布闸门就扫它）、status、logs。
    # 失败/降级：先构造“确定性基础包”保证结构完整，再用模型结果覆盖；模型缺项时
    #   由 _finalize_social_post / _finalize_script / _synthesize_shots 逐级兜底，
    #   确保任何字段都不会是空白。
    def wf06_visual(self, state: dict) -> dict:
        """工作流 06 节点：LLM 生成传播包 + 确定性兜底，产出 packages。

        副作用：调用 LLM、写日志。
        位置：wf05_narrate 之后、wf07_review 之前。
        """
        system, user = prompts.wf06_prompt(state, self.kb_context(state, "信息图 时间线 短视频 可视化 数据来源"))
        raw = _d(self.llm.chat_json(system, user, hint="wf06_packages"))
        packages = self._assemble_packages(raw, state)
        logs = append_log(state, "工作流06完成 → 生成可视化传播包（时间线/事件卡/受众卡/短视频脚本/社交文案）")
        return {"packages": packages, "status": "06 可视化传播包生成", "logs": logs}

    def _assemble_packages(self, raw: dict, state: dict) -> dict:
        """三段式组装传播包：确定性基础包 → 模型覆盖 → 缺项兜底。

        输入：raw（模型输出）、state（event_model/claims/narratives/plan）。
        返回：六个板块齐全的 packages（timeline/event_card/audience_cards/
              video_scripts/social_post/design_guidance）。
        为什么先建基础包：模型可能整段缺失或返回空列表，先用规则保证“可用”，
        再让模型只负责提升表达质量；这样离线 Mock 也能得到稳定结构。
        """
        model = _d(state.get("event_model"))
        claims = _l(state.get("claims"))
        narratives = _l(state.get("narratives"))
        plan = _d(state.get("plan"))
        event_name = _text(plan.get("event_name"), model.get("event_overview", {}).get("what_happened", "事件"))

        # —— 确定性基础包（保证结构完整）——
        timeline_items = []
        for t in _l(model.get("timeline")):
            timeline_items.append(
                {
                    "time": _text(t.get("time")),
                    "event": _text(t.get("event")),
                    "fact_status": canonical_status(t.get("fact_status"), "待核实"),
                    "source_ids": _l(t.get("source_ids")),
                }
            )
        if not timeline_items:
            # 模型时间线为空时给一个“待核”节点，避免时间线板块整块消失
            timeline_items = [
                {"time": "（时间待核）", "event": "事件经过待官方与多方材料补充确认", "fact_status": "待核实", "source_ids": []}
            ]
        # 已确认/基本确认用“安全表达”（已被 03 加过护栏），最多 6 条
        confirmed_list = [c.get("safe_expression", c.get("claim", "")) for c in claims if c.get("status") in ("已确认", "基本确认")][:6]
        # 未核实清单单独列出，事件卡必须把“已确认 vs 未确认”并列展示
        unconfirmed_list = [c.get("claim", "") for c in claims if c.get("status") in ("待核实", "存在争议", "不应传播")]
        affected = []
        # 受影响主体取前 4 个（名称 + 角色），过多会让卡片信息过载
        for s in _l(model.get("stakeholders"))[:4]:
            affected.append(_text(s.get("name")) + "（" + _text(s.get("role")) + "）")
        base = {
            "timeline": {
                "title": f"{event_name}：事实时间线",
                "caption": "节点均标注事实状态与来源编号；未核实内容不进入标题。",
                "items": timeline_items,
            },
            "event_card": {
                "title": f"{event_name}：一页式事件卡",
                "core_message": _text(model.get("event_overview", {}).get("what_happened"), "事件情况正在整理，请以官方通报为准。"),
                "confirmed": confirmed_list,
                "unconfirmed": unconfirmed_list,
                "affected": affected,
                "actions": ["关注官方通报与权威媒体", "不转发未经证实的信息", "受影响人群按指引求助"],
                "sources_note": "来源见事实表；更新时间见文末。",
                "updated_time": "",
            },
            "audience_cards": [],
            "video_scripts": [],
            "social_post": {"title": "", "body": "", "faq": []},
            "design_guidance": {
                "color_meaning": "已确认=绿色，基本确认=蓝色，待核实=橙色，存在争议/不应传播=红色",
                "layout": "自上而下：标题 → 时间线 → 事实卡 → 行动建议 → 来源与更新时间",
                "highlight": "突出“已确认”与“待核实”的视觉差异，禁止用红色渲染未核实信息",
                "accessibility": "大字号、高对比度、短句；适合朗读；数据标注单位与时间范围",
            },
        }
        # 受众卡：每个受众一张卡，正文固定为“核心目标 + 事实要点 + 行动建议”
        # （有未证实提醒时再追加一段，保证不确定性不被藏起来）
        for i, n in enumerate(narratives):
            aud = n.get("audience", f"受众{i + 1}")
            base["audience_cards"].append(
                {
                    "audience": aud,
                    "headline": n.get("headline", f"{event_name}（{aud}版）"),
                    "body": "\n".join(
                        [
                            f"【核心目标】{n.get('core_goal', '')}",
                            "【事实要点】" + ("；".join(n.get("confirmed_anchor", [])[:3]) or "（待补充）"),
                            "【行动建议】" + ("；".join(n.get("action_advice", [])) or "关注官方渠道"),
                        ]
                        + ([f"【未证实信息提醒】{n.get('uncertainty_note', '')}"] if n.get("uncertainty_note") else [])
                    ),
                }
            )
            if i < 2:
                # 最多为前两类受众生成默认短视频脚本，控制篇幅
                base["video_scripts"].append(self._default_script(n, event_name, i))
        base["social_post"] = {
            "title": f"{event_name}：一张图看懂经过与待核实信息",
            "body": "发生了什么、确认了什么、还没确认什么、你该做什么——来源与更新时间见长图。",
            "faq": [
                {"q": "现在最可靠的信息源是哪些？", "answer": "以官方通报与权威媒体为准，本文事实表已标注来源编号。"},
            ],
        }

        # —— 用模型结果覆盖（保留其叙事表达）——
        # 只在模型给了“非空值”时覆盖；空 dict/空列表不算，避免把基础包覆盖成空白
        merged = copy.deepcopy(base)
        for key in ("timeline", "event_card", "audience_cards", "video_scripts", "social_post", "design_guidance"):
            if _d(raw).get(key) not in (None, {}, []):
                merged[key] = _d(raw).get(key)
        # 事件卡时间默认填当前运行时间，由 pipeline 回填
        if not merged["event_card"].get("updated_time"):
            merged["event_card"]["updated_time"] = state.get("created_time", "")
        # 模型覆盖后的时间线同样需要状态归一化（避免复合状态流入前端与 Markdown）
        tl_merged = _d(merged.get("timeline"))
        if tl_merged.get("items"):
            for item in tl_merged["items"]:
                item["fact_status"] = canonical_status(item.get("fact_status"), "待核实")

        # —— 模型输出可能缺项：社交文案问答与短视频分镜统一补齐，保证输出不留空白 ——
        merged["social_post"] = self._finalize_social_post(merged.get("social_post"), state, event_name)
        scripts = [_d(vs) for vs in _l(merged.get("video_scripts")) if isinstance(vs, (dict,))]
        if not scripts:
            scripts = [self._default_script(n, event_name, i) for i, n in enumerate(narratives[:2])]
        merged["video_scripts"] = [
            self._finalize_script(script, narratives, event_name, idx)
            for idx, script in enumerate(scripts)
        ]
        return merged

    def _finalize_social_post(self, raw: Any, state: dict, event_name: str) -> dict:
        """社交文案：标题/正文兜底 + 问答归一化（不足两条时用事实补齐）。

        输入：raw（模型社交文案）、state（claims 用于兜底问答）、event_name。
        返回：含 title/body/faq 的社交文案；faq 至少 2 条、最多 4 条。
        纯规则，不调用 LLM。
        """
        sp = _d(raw)
        # 标题/正文缺失时用“一张图看懂…”模板，保证社交平台可直接发布
        title = _as_text(sp.get("title")) or f"{event_name}：一张图看懂经过与待核实信息"
        body = _as_text(sp.get("body") or sp.get("content")) or (
            "发生了什么、确认了什么、还没确认什么、你该做什么——来源与更新时间见文末。"
        )
        # 模型可能用 faq/faqs/qa/问答/常见问题 多种键名，统一归一化为 [{q, answer}]
        faq = _normalize_faq(
            sp.get("faq") or sp.get("faqs") or sp.get("qa") or sp.get("问答") or sp.get("常见问题")
        )
        if len(faq) < 2:
            # 不足两条时由事实底座生成问答（用已有问题去重），补到 4 条为止
            existing = {item["q"] for item in faq}
            for item in self._faq_from_facts(state, event_name):
                if item["q"] in existing:
                    continue
                faq.append(item)
                existing.add(item["q"])
                if len(faq) >= 4:
                    break
        return {**sp, "title": title, "body": body, "faq": faq}

    @staticmethod
    def _faq_from_facts(state: dict, event_name: str) -> list[dict]:
        """由事实底座生成兜底问答（始终同时具备 Q 与 A）。"""
        claims = _l(state.get("claims"))
        confirmed = [
            _as_text(c.get("safe_expression") or c.get("claim"))
            for c in claims if c.get("status") in ("已确认", "基本确认")
        ]
        unverified = [
            _as_text(c.get("claim")) for c in claims
            if c.get("status") in ("待核实", "存在争议", "不应传播")
        ]
        confirmed = [c for c in confirmed if c][:3]
        unverified = [u for u in unverified if u][:3]
        updated = _as_text(state.get("created_time")) or "（生成时间）"
        items = [
            {
                "q": f"{event_name}目前已经确认了哪些事实？",
                "answer": "；".join(confirmed) + "。" if confirmed else "目前材料中还没有可以确认的事实，请以官方通报为准。",
            },
            {
                "q": "网上流传的哪些说法还没有得到证实？",
                "answer": ("；".join(unverified) + "。这些说法尚未得到证实，不要写进标题或开场钩子。")
                if unverified else "目前没有发现明显未证实的流传说法。",
            },
            {
                "q": "看到这些信息，我应该怎么做？",
                "answer": "关注官方通报与权威媒体；不转发未经证实的信息；受影响人群按官方指引求助。",
            },
            {
                "q": "这些信息的来源和更新时间是什么？",
                "answer": f"关键事实均标注来源编号；本内容生成于 {updated}，如有新进展将更新。",
            },
        ]
        return items

    def _finalize_script(self, script: dict, narratives: list, event_name: str, idx: int) -> dict:
        """短视频脚本：标题/钩子/旁白/字幕/分镜逐项补齐（分镜保证非空且每镜有画面）。

        输入：script（模型脚本）、narratives（用于取受众）、event_name、idx。
        返回：键齐全的脚本；shot_list 至少 3 镜，on_screen_text 至少 4 条。
        纯规则，不调用 LLM；所有默认文案都自带“待核实/勿转发”护栏。
        """
        narrative = _d(narratives[idx]) if idx < len(_l(narratives)) else {}
        audience = _as_text(script.get("audience")) or _as_text(narrative.get("audience")) or "通用受众"
        title = _as_text(script.get("title")) or f"{event_name}·{audience}版 60 秒短视频脚本"
        hook = _as_text(script.get("hook") or script.get("开场钩子")) or f"{event_name}：这些信息你需要知道（{audience}版）"
        voiceover = _as_text(script.get("voiceover") or script.get("narration") or script.get("旁白")) or (
            "先说结论：事件仍在调查中，请以官方通报为准。已确认事实与待核实信息见画面字幕；"
            "请勿转发未经证实的说法。信息来源与更新时间见视频末尾。"
        )

        on_screen: list[dict] = []
        for entry in _l(script.get("on_screen_text") or script.get("字幕")):
            if isinstance(entry, dict):
                text = _as_text(entry.get("text") or entry.get("content"))
                if text:
                    on_screen.append({"time": _as_text(entry.get("time")), "text": text})
            else:
                text = _as_text(entry)
                if text:
                    on_screen.append({"time": "", "text": text})
        if not on_screen:
            on_screen = [
                {"time": "0-5s", "text": "事件正在调查，请以官方通报为准"},
                {"time": "5-15s", "text": "已确认事实见事实卡"},
                {"time": "35-48s", "text": "网传说法未经证实，请勿转发"},
                {"time": "56-60s", "text": "来源与更新时间见视频末尾"},
            ]

        # 分镜来源可能叫 shot_list / shots / storyboard / 分镜，统一归一化
        shots = _normalize_shot_list(
            script.get("shot_list") or script.get("shots") or script.get("storyboard") or script.get("分镜")
        )
        fallback = self._default_script({"audience": audience}, event_name, idx).get("shot_list")
        if not shots:
            # 完全没有分镜 → 由字幕/结构/默认骨架合成
            shots = _synthesize_shots({**script, "on_screen_text": on_screen}, fallback=fallback)
        else:
            # 有分镜但不足 3 镜 → 用兜底镜头补足（60 秒视频至少 3 个画面）
            shots = _ensure_min_shots(shots, {**script, "on_screen_text": on_screen}, fallback, minimum=3)
        # 来源展示方案：模型没给时默认“右下角标来源编号 + 待核实橙色标签”
        plan = _l(script.get("source_display_plan")) or ["画面右下角标注来源编号", "待核实信息加“待核实”标签"]

        return {
            **script,
            "audience": audience,
            "title": title,
            "hook": hook,
            "voiceover": voiceover,
            "shot_list": shots,
            "on_screen_text": on_screen,
            "source_display_plan": plan,
        }

    def _default_script(self, narrative: dict, event_name: str, idx: int) -> dict:
        """生成一份“保底可用”的 60 秒短视频脚本（标题/钩子/旁白/4 镜/字幕/来源方案）。

        输入：narrative（至少含 audience）、event_name、idx（受众序号）。
        返回：结构完整的脚本；纯静态模板，不调用模型，用于兜底与测试。
        """
        aud = narrative.get("audience", f"受众{idx + 1}")
        return {
            "title": f"{event_name}·{aud}版 60 秒短视频脚本",
            "hook": f"{event_name}，这些信息你需要知道（{aud}版）",
            "voiceover": (
                f"大家好，这里是{event_name}的{aud}版说明。"
                "首先说结论：事件还在调查中，请以官方通报为准。"
                "目前已确认的事实包括……；需要特别说明的是，网上流传的一些说法，"
                "比如有关“百名学生中毒”的说法，目前尚未得到官方证实。"
                "如果你或身边的人受到影响，请按官方指引求助。"
                "信息来源与更新时间见视频末尾。"
            ),
            "shot_list": [
                {"shot": 1, "content": "事件标题卡", "subtitle": "信息状态说明", "source_note": "无", "needs_blur": False, "needs_label": "演示材料"},
                {"shot": 2, "content": "时间线动画", "subtitle": "事件经过", "source_note": "见事实表", "needs_blur": False, "needs_label": ""},
                {"shot": 3, "content": "事实卡", "subtitle": "已确认 vs 待核实", "source_note": "来源编号", "needs_blur": False, "needs_label": "待核实"},
                {"shot": 4, "content": "行动指引", "subtitle": "你可以做什么", "source_note": "无", "needs_blur": False, "needs_label": ""},
            ],
            "on_screen_text": [
                {"time": "0-5s", "text": "事件正在调查，请以官方通报为准"},
                {"time": "5-15s", "text": "已确认事实见事实卡"},
                {"time": "35-48s", "text": "网传说法未经证实，请勿转发"},
                {"time": "56-60s", "text": "来源：见文末来源表；更新时间：见文末"},
            ],
            "source_display_plan": ["画面右下角标注来源编号", "涉及待核实信息必须加橙色‘待核实’标签"],
        }

    # ---------------- 工作流 07 ----------------
    # 解决什么问题：对成品做“事实/伦理/传播”三合一审校，给出审校结论与风险等级，
    #   并列出必须人工确认的事项；它只“评估”，真正自动改写交给 supervisor.revision。
    # 输入 state：packages（成品文案）、claims（事实状态）、sources、plan。
    # 产出 state：risk_report、review_decision（approve/modify/human_review/reject）、
    #   status、logs。
    # 失败/降级：模型结论非法时按“modify + 中风险”处理（偏保守，不让异常结论放行）。
    def wf07_review(self, state: dict) -> dict:
        """工作流 07 节点：LLM 风险审校 + 结论归一化。

        副作用：调用 LLM、写日志。
        位置：wf06_visual 之后；随后进入 supervisor 的纯规则发布闸门 review_gate。
        """
        system, user = prompts.wf07_prompt(state, self.kb_context(state, "风险审校 隐私 未成年人 责任归因 煽情 一致性"))
        raw = _d(self.llm.chat_json(system, user, hint="wf07_review"))
        report = self._normalize_review(raw, state)
        decision = report.get("verdict", "modify")
        logs = append_log(state, f"工作流07完成 → 审校结论 {decision} / {report.get('risk_level')}，发现 {len(report.get('issues', []))} 处问题")
        return {"risk_report": report, "review_decision": decision, "status": "07 事实伦理传播风险审校", "logs": logs}

    def _normalize_review(self, raw: dict, state: dict) -> dict:
        """归一化审校报告：verdict/risk_level 只允许枚举值，非法值按最保守处理。

        输入：raw（模型输出）、state（当前未使用，保留统一签名）。
        返回：risk_report 固定结构（issues / must_fix_sentences / human_review_items 等）。
        """
        verdict = _text(raw.get("verdict"), "modify")
        if verdict not in ("approve", "modify", "human_review", "reject"):
            # 非法结论不能放行 → 退回到“需要修改”
            verdict = "modify"
        risk_level = _text(raw.get("risk_level"), "中风险")
        if risk_level not in ("低风险", "中风险", "高风险", "极高风险"):
            risk_level = "中风险"
        return {
            "verdict": verdict,
            "risk_level": risk_level,
            "issues": _l(raw.get("issues")),
            "must_fix_sentences": _l(raw.get("must_fix_sentences")),
            "recommended_replacements": _l(raw.get("recommended_replacements")),
            "human_review_items": _l(raw.get("human_review_items")),
            "conclusion": _text(raw.get("conclusion")),
        }


# ------------------------------------------------------------ 图构建
def _single_step(name: str, node) -> "Any":
    """把一个节点函数包装为可独立运行的单节点工作流图。

    LangGraph 最小图结构：声明状态 → 注册节点 → START→节点→END → compile。
    这样每个 wfXX 都能单独 invoke 调试，而不必跑完整条流水线。
    返回 CompiledStateGraph（可 .invoke(state)）。
    """
    g = StateGraph(EventState)
    g.add_node(name, node)
    g.add_edge(START, name)
    g.add_edge(name, END)
    # compile 之后图结构不可再改，产出的对象才是可执行图
    return g.compile()


def build_workflow_graphs(runner: WorkflowRunner) -> dict[str, Any]:
    """编译 7 个可独立运行的工作流子图。

    返回 {工作流名: 编译后的单节点图}，供测试/示例逐个调用；
    正式流水线走的是 supervisor.build_supervisor（把节点串成完整图）。
    """
    return {
        "wf01": _single_step("wf01", runner.wf01_plan),
        "wf02": _single_step("wf02", runner.wf02_collect),
        "wf03": _single_step("wf03", runner.wf03_factcheck),
        "wf04": _single_step("wf04", runner.wf04_model),
        "wf05": _single_step("wf05", runner.wf05_narrate),
        "wf06": _single_step("wf06", runner.wf06_visual),
        "wf07": _single_step("wf07", runner.wf07_review),
    }
