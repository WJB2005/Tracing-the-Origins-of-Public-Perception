"""轻量可观测性：LLM token/成本统计 + 节点耗时。

不依赖外部 APM；默认写结构化日志并把指标放进事件视图，
需要 LangSmith 时设置 LANGCHAIN_TRACING_V2=true 即可（LangGraph 自动上报）。
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import asdict, dataclass, field

from .config import Settings
from .json_utils import extract_json
from .llm import BaseLLM

logger = logging.getLogger("gongshitu.telemetry")


def estimate_tokens(text: str) -> int:
    """粗略 token 估算：中文约 1.5 字/token，英文约 4 字/token，取折中 2。"""
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 2))


@dataclass
class RunUsage:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    prompt_chars: int = 0
    completion_chars: int = 0
    cost_usd: float = 0.0
    by_hint: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


class MeteredLLM(BaseLLM):
    """包装任意 LLM，记录调用次数、token、耗时与估算成本。"""

    def __init__(self, inner: BaseLLM, settings: Settings):
        self._inner = inner
        self._settings = settings
        self.usage = RunUsage()

    @property
    def provider(self) -> str:
        return getattr(self._inner, "provider", "unknown")

    @property
    def model(self) -> str:
        return getattr(self._inner, "model", self._settings.llm_model)

    def _record(self, system: str, user: str, content: str, hint: str, elapsed: float) -> None:
        api_usage = getattr(self._inner, "last_usage", {}) or {}
        prompt_tokens = int(api_usage.get("prompt_tokens") or estimate_tokens(system) + estimate_tokens(user))
        completion_tokens = int(api_usage.get("completion_tokens") or estimate_tokens(content))
        in_price = float(getattr(self._settings, "llm_input_price_per_1k", 0.0) or 0.0)
        out_price = float(getattr(self._settings, "llm_output_price_per_1k", 0.0) or 0.0)
        cost = prompt_tokens / 1000 * in_price + completion_tokens / 1000 * out_price
        self.usage.calls += 1
        self.usage.prompt_tokens += prompt_tokens
        self.usage.completion_tokens += completion_tokens
        self.usage.prompt_chars += len(system) + len(user)
        self.usage.completion_chars += len(content)
        self.usage.cost_usd += cost
        self.usage.by_hint[hint or "-"] = self.usage.by_hint.get(hint or "-", 0) + 1
        logger.info(
            "llm_call provider=%s model=%s hint=%s prompt_tokens=%d completion_tokens=%d cost=%.6f elapsed_ms=%d",
            self.provider,
            self.model,
            hint or "-",
            prompt_tokens,
            completion_tokens,
            cost,
            int(elapsed * 1000),
        )

    def chat(self, system: str, user: str, hint: str = "") -> str:
        started = time.perf_counter()
        content = self._inner.chat(system, user, hint=hint)
        self._record(system, user, content, hint, time.perf_counter() - started)
        return content

    def chat_json(self, system: str, user: str, hint: str = ""):
        raw = self.chat(system, user, hint=hint)
        try:
            return extract_json(raw)
        except ValueError:
            repair = (
                "你上一条输出不是合法 JSON。请只输出一个合法的 JSON 对象/数组，"
                "不要包含任何解释文字或 Markdown 代码块。\n\n重新执行任务：\n" + user
            )
            raw2 = self.chat(system, repair, hint=hint + ":repair")
            return extract_json(raw2)

    def snapshot(self) -> dict:
        return self.usage.to_dict()
