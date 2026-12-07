"""检索 Agent 小循环：检索 → 评估覆盖 → 改写查询再检索 / 停止。

这是项目里最“Agent”的一处：不再是一次 search_many 调用，而是带预算、
带停止条件的 ReAct 式循环。真实模型下用结构化动作决策（function-calling
风格的 JSON）；mock/离线时用规则决策，保证演示与测试可复现。
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field

from ..config import Settings
from ..llm import BaseLLM, LLMError
from ..search import SearchTool, domain_of

logger = logging.getLogger("gongshitu.agent.search")

_ACTION_PROMPT = """你是检索协调员。根据当前计划、已发起查询和已命中来源，决定下一步。
只输出 JSON：
{"action":"search"|"stop","queries":["..."],"reason":"一句话理由"}
规则：
- 如果来源已覆盖至少 3 个独立域名且不少于 3 条，action=stop；
- 否则给出 1-3 条更具体的新查询（可加“官方通报/辟谣/最新进展”等限定）；
- 不要编造来源，不要重复已发起的查询。"""


@dataclass
class SearchLoopResult:
    queries: list[str]
    results: list[dict]
    trace: list[dict] = field(default_factory=list)
    provider: str = ""
    stopped_reason: str = ""


class SearchLoop:
    """最多 max_rounds 轮检索；每轮都记录“为什么继续/停止”。"""

    def __init__(
        self,
        tool: SearchTool,
        settings: Settings | None = None,
        llm: BaseLLM | None = None,
        max_rounds: int = 3,
    ):
        self.tool = tool
        self.settings = settings
        self.llm = llm
        self.max_rounds = max(1, max_rounds)

    def _assess(self, queries: list[str], results: list[dict]) -> tuple[bool, list[str]]:
        domains = {domain_of(r.get("url", "")) for r in results if r.get("url")}
        domains.discard("")
        enough = len(results) >= 3 and len(domains) >= 2
        gaps: list[str] = []
        if len(results) < 3:
            gaps.append("命中来源不足 3 条")
        if len(domains) < 2:
            gaps.append("独立域名不足 2 个")
        return enough, gaps

    def _rule_queries(self, plan: dict, used: list[str], gaps: list[str]) -> list[str]:
        name = str(plan.get("event_name") or "").strip()
        missing = plan.get("missing_information") or []
        candidates = []
        if name:
            candidates += [f"{name} 官方通报", f"{name} 辟谣", f"{name} 最新进展"]
        for item in missing[:2]:
            text = str(item).strip()
            if text:
                candidates.append(f"{name} {text}".strip())
        if gaps:
            candidates.append(f"{name} 权威媒体 交叉核实".strip())
        result = []
        for query in candidates:
            if query and query not in used and query not in result:
                result.append(query)
        return result[:3]

    def _llm_queries(self, plan: dict, used: list[str], results: list[dict]) -> tuple[str, list[str], str]:
        if self.llm is None or getattr(self.llm, "provider", "mock") == "mock":
            return "search", [], "mock/规则决策"
        context = {
            "event": plan.get("event_name", ""),
            "goal": plan.get("user_goal", ""),
            "missing": plan.get("missing_information", []),
            "used_queries": used[-6:],
            "hits": [
                {"title": r.get("title", "")[:80], "url": r.get("url", "")[:120]}
                for r in results[-6:]
            ],
        }
        try:
            raw = self.llm.chat_json(_ACTION_PROMPT, json.dumps(context, ensure_ascii=False), hint="search_decision")
            action = str(raw.get("action") or "stop").lower()
            queries = [str(q).strip() for q in (raw.get("queries") or []) if str(q).strip()]
            reason = str(raw.get("reason") or "模型决策")
            return action, queries[:3], reason
        except (LLMError, ValueError, TypeError):
            logger.warning("检索决策失败，退回规则决策", exc_info=True)
            return "search", [], "LLM 决策失败，规则兜底"

    def run(self, plan: dict) -> SearchLoopResult:
        used: list[str] = []
        all_results: list[dict] = []
        trace: list[dict] = []
        queries = self.tool.queries_for_plan(plan)
        stopped = "max_rounds"

        for round_index in range(1, self.max_rounds + 1):
            round_queries = [q for q in queries if q not in used]
            if not round_queries:
                stopped = "no_new_queries"
                break
            started = time.perf_counter()
            results = self.tool.search_many(round_queries)
            used.extend(round_queries)
            all_results.extend(results)
            enough, gaps = self._assess(used, all_results)
            elapsed = int((time.perf_counter() - started) * 1000)
            trace.append(
                {
                    "round": round_index,
                    "queries": round_queries,
                    "hits": len(results),
                    "total_hits": len(all_results),
                    "domains": len({domain_of(r.get("url", "")) for r in results if r.get("url")}),
                    "enough": enough,
                    "gaps": gaps,
                    "elapsed_ms": elapsed,
                }
            )
            if enough:
                stopped = "enough_sources"
                break
            if round_index >= self.max_rounds:
                stopped = "max_rounds"
                break

            action, next_queries, reason = self._llm_queries(plan, used, all_results)
            if action == "stop":
                stopped = "agent_stop: " + reason
                trace[-1]["decision"] = reason
                break
            if not next_queries:
                next_queries = self._rule_queries(plan, used, gaps)
            trace[-1]["decision"] = reason
            if not next_queries:
                stopped = "no_new_queries"
                break
            queries = next_queries

        return SearchLoopResult(
            queries=used,
            results=all_results,
            trace=trace,
            provider=self.tool.name,
            stopped_reason=stopped,
        )
