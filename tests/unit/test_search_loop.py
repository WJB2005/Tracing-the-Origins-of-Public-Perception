"""检索 Agent 循环测试：先空结果，再改写查询并命中。"""

from __future__ import annotations

from gongshitu.agent.search_loop import SearchLoop


class _FakeTool:
    name = "fake"

    def __init__(self):
        self.calls = 0

    def queries_for_plan(self, plan):
        return ["某事件 官方通报"]

    def search_many(self, queries):
        self.calls += 1
        if self.calls == 1:
            return []
        return [
            {"url": "https://a.gov.cn/1", "title": "通报一"},
            {"url": "https://b.example.com/2", "title": "报道二"},
            {"url": "https://c.example.com/3", "title": "报道三"},
        ]


def test_search_loop_refines_after_empty_round():
    tool = _FakeTool()
    loop = SearchLoop(tool, max_rounds=3)
    result = loop.run({"event_name": "某事件", "missing_information": ["官方通报"]})
    assert tool.calls == 2
    assert len(result.trace) == 2
    assert result.trace[0]["hits"] == 0
    assert result.trace[1]["hits"] == 3
    assert result.stopped_reason == "enough_sources"
    assert len(result.queries) >= 2
