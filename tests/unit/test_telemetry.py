"""可观测性测试：LLM token 统计与节点指标。"""

from __future__ import annotations

from gongshitu.config import Settings
from gongshitu.telemetry import MeteredLLM


class _FakeLLM:
    provider = "fake"

    def chat(self, system, user, hint=""):
        return "ok"


def test_metered_llm_records_usage():
    llm = MeteredLLM(_FakeLLM(), Settings(llm_input_price_per_1k=1.0, llm_output_price_per_1k=2.0))
    assert llm.chat("system", "user", hint="wf01_plan") == "ok"
    usage = llm.snapshot()
    assert usage["calls"] == 1
    assert usage["prompt_tokens"] > 0
    assert usage["completion_tokens"] > 0
    assert usage["by_hint"]["wf01_plan"] == 1
    assert usage["cost_usd"] > 0
