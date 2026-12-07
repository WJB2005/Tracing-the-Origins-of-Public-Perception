"""联网检索工具与“资料为空→自动检索”链路的测试。

测什么：
  * 检索渠道解析（auto 模式下怎么判断 tavily / searxng）、密钥缺失与 401 的可诊断报错；
  * 来源分级（A/B/C/D）与域名归一化；
  * 流水线在“用户没给资料”时自动检索，检索不到就回到追问分支；
  * 只有联网来源支撑的主张会被降级，不会标成“已确认”。

覆盖模块：gongshitu.search、gongshitu.config（检索相关配置）、
gongshitu.pipeline（集成）、gongshitu.workflows（主张降级）。

为什么重要：检索是 Agent 的“外部感知”，它的可信度直接决定结论可信度；
这里的用例保证检索失败时是“诚实失败”，而不是“假装查到了”。

如何运行：
  .venv\\Scripts\\python.exe -m pytest tests/integration/test_search.py -v
"""

from __future__ import annotations

from dataclasses import replace

from gongshitu.config import get_settings
from gongshitu.pipeline import execute
from gongshitu.search import (
    SearchTool,
    build_search_tool,
    default_source_level,
    domain_of,
    html_to_text,
)


def _mock_search_settings(**overrides):
    """以当前配置为底稿，覆盖成“mock 模型 + mock 检索”的确定性配置。

    不读环境变量、不联网；overrides 用于在单个用例里定制渠道/密钥等字段。
    """
    settings = replace(
        get_settings(),
        llm_provider="mock",
        search_enabled=True,
        search_provider="mock",
        search_max_results=8,
        search_max_queries=3,
        search_fetch_top=0,
    )
    return replace(settings, **overrides) if overrides else settings


# ---------------------------------------------------------------- 单元
def test_domain_level_and_helpers() -> None:
    """验证来源分级先验规则：域名决定“可信度起点”。

    业务含义：政府/官方域名 → A，主流媒体 → B，个人博客/未知站点 → C，社交平台 → D。
    Agent 用这个先验决定“要不要交叉验证”，是后续降级与人工审核的依据。
    """
    assert domain_of("https://www.example.gov.cn/notice/a") == "example.gov.cn"
    assert default_source_level("https://www.beijing.gov.cn/x") == "A"
    assert default_source_level("https://www.people.com.cn/n1/x.html") == "B"
    assert default_source_level("https://weibo.com/123/abc") == "D"
    assert default_source_level("https://some-blog.example.com/p/1") == "C"
    # html_to_text 必须去掉 <script> 等噪声，否则正文会被脚本代码污染
    assert "正文一段" in html_to_text("<html><body><p>正文一段</p><script>x=1</script></body></html>")


def test_mock_provider_hits_only_known_cases() -> None:
    """验证 mock 检索的“诚实性”：命中才有结果，未命中就返回空。

    业务含义：这是离线测试的地基 —— 如果 mock 会对任何查询都编出结果，
    那么“资料不足要追问”等用例就失去了意义。
    """
    tool = SearchTool(_mock_search_settings())
    assert tool.name == "mock"
    hits = tool.search_one("X大学食堂 官方通报 情况说明")
    assert hits, "命中演示案例的查询应返回候选来源"
    assert all(h["url"].startswith("http") for h in hits)
    assert {h["level_hint"] for h in hits} <= {"A", "B", "C", "D"}  # 每条候选都带分级提示
    assert all(h.get("simulated") for h in hits)  # 明确标记为模拟数据，避免被误当真

    empty = tool.search_one("某地完全无关的天气记录查询")
    assert empty == [], "未命中演示案例时应诚实返回空，而不是编造结果"


def test_search_tool_disabled_returns_none() -> None:
    """关闭检索开关时不应构造出检索工具（避免上层误用）。"""
    assert build_search_tool(_mock_search_settings(search_enabled=False)) is None


# ------------------------------------------------- 渠道解析（401 回归）
def test_auto_channel_detects_tavily_by_key_prefix(monkeypatch) -> None:
    """通用 SEARCH_API_KEY 且形如 tvly-… → 必须判定为 tavily（而不是 searxng）。

    回归背景：曾因把 tavily 的 key 误配成 searxng 实例地址，请求打到错误端点 → 401。
    这里锁定“渠道由密钥形态决定”的规则。
    """
    from gongshitu.config import reload_settings

    monkeypatch.setenv("SEARCH_PROVIDER", "auto")
    monkeypatch.setenv("SEARCH_API_KEY", "tvly-dev-abcdefghijklmnop")
    monkeypatch.setenv("SEARCH_BASE_URL", "https://api.tavily.com")  # 曾被误判为 searxng
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    settings = reload_settings()
    assert settings.resolved_search_provider() == "tavily"
    assert settings.search_api_key.startswith("tvly-")
    # searxng 实例变量不得影响 API 渠道端点
    assert settings.search_endpoint_or_default == "https://api.tavily.com"
    tool = build_search_tool(settings)
    assert tool is not None and tool.name == "tavily"


def test_auto_channel_reads_provider_specific_key(monkeypatch) -> None:
    """只配置 TAVILY_API_KEY（未设 SEARCH_API_KEY）时也必须能取到密钥。

    业务含义：用户按渠道官方习惯命名变量也应该能跑通，不必记住项目自定义的通用键名。
    """
    from gongshitu.config import reload_settings

    monkeypatch.setenv("SEARCH_PROVIDER", "auto")
    monkeypatch.setenv("SEARCH_API_KEY", "")
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-dev-providerspecific")
    settings = reload_settings()
    assert settings.resolved_search_provider() == "tavily"
    assert settings.search_api_key == "tvly-dev-providerspecific"
    assert settings.has_search_key is True


def test_searxng_only_selected_when_keyless_with_instance(monkeypatch) -> None:
    """只有在“无密钥 + 给了实例地址”时才会选 searxng（本地自建检索的兜底方案）。"""
    from gongshitu.config import reload_settings

    monkeypatch.setenv("SEARCH_PROVIDER", "auto")
    monkeypatch.setenv("SEARCH_API_KEY", "")
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.setenv("SEARCH_BASE_URL", "http://localhost:8888")
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("LLM_API_KEY", "sk-test-not-used")
    settings = reload_settings()
    assert settings.resolved_search_provider() == "searxng"


def test_tavily_request_uses_bearer_auth(monkeypatch) -> None:
    """Tavily 请求必须携带 Authorization: Bearer，并在 body 兼容 api_key。

    这里替换掉底层的 HTTP 发送函数（monkeypatch），只检查“发出去的请求长什么样”，
    不真正联网 —— 既能验证鉴权格式，又不让测试依赖外网。
    """
    from gongshitu import search as search_mod

    captured: dict = {}

    def fake_post(url, payload, timeout, headers=None):  # noqa: ANN001
        captured["url"] = url
        captured["payload"] = payload
        captured["headers"] = headers or {}
        return {"results": [{"title": "T", "url": "https://www.gov.cn/a", "content": "c"}]}

    monkeypatch.setattr(search_mod, "_http_post_json", fake_post)
    settings = _mock_search_settings(
        search_provider="tavily", search_api_key="tvly-dev-testkey", search_endpoint=""
    )
    provider = search_mod.TavilyProvider(settings)
    out = provider.search("校园食品安全 官方通报", 3)

    assert captured["url"] == "https://api.tavily.com/search"
    assert captured["headers"].get("Authorization") == "Bearer tvly-dev-testkey"
    assert captured["payload"]["api_key"] == "tvly-dev-testkey"  # 兼容旧版 body 传 key
    assert captured["payload"]["query"] == "校园食品安全 官方通报"
    assert out and out[0]["level_hint"] == "A"   # gov.cn → A 级先验


def test_missing_key_fails_fast_without_request(monkeypatch) -> None:
    """密钥缺失时应报出可诊断原因，而不是发起注定 401 的请求。

    业务含义：失败要说清“为什么失败”，否则用户只会看到“检索无结果”，
    误以为“网上真没有相关信息”。
    """
    from gongshitu import search as search_mod

    def boom(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("密钥缺失时不应发起网络请求")

    monkeypatch.setattr(search_mod, "_http_post_json", boom)  # 一旦联网就炸 → 证明没联网
    settings = _mock_search_settings(search_provider="tavily", search_api_key="")
    tool = search_mod.SearchTool(settings)
    assert tool.search_one("任意查询") == []
    assert tool.last_errors and "密钥" in tool.last_errors[0]
    assert "密钥" in tool.errors_summary()


def test_http_401_records_actionable_hint(monkeypatch) -> None:
    """HTTP 401 必须给出“鉴权失败”的可执行提示，并计入 search_note 摘要。

    业务含义：把原始服务端报文（Invalid API key）也带出来，用户才能自己修配置。
    """
    import io
    import urllib.error

    from gongshitu import search as search_mod

    def raise_401(url, payload, timeout, headers=None):  # noqa: ANN001
        raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, io.BytesIO(b'{"detail":"Invalid API key"}'))

    monkeypatch.setattr(search_mod, "_http_post_json", raise_401)
    settings = _mock_search_settings(search_provider="tavily", search_api_key="tvly-dev-badkey")
    tool = search_mod.SearchTool(settings)
    assert tool.search_one("测试") == []
    summary = tool.errors_summary()
    assert "401" in summary and "鉴权失败" in summary
    assert "Invalid API key" in summary


def test_queries_are_derived_from_plan() -> None:
    """验证查询词不是写死的，而是从执行计划（事件名 + 缺失信息）推导出来。

    业务含义：Agent 会针对“还缺什么”去查（如官方通报、核实/辟谣），
    而且查询数量有上限，避免一次跑飞消耗预算。
    """
    tool = SearchTool(_mock_search_settings())
    queries = tool.queries_for_plan({"event_name": "X大学食堂疑似食品安全事件", "missing_information": ["检验结果"]})
    assert any("官方通报" in q for q in queries)
    assert any("核实" in q or "谣言" in q for q in queries)
    assert len(queries) <= 3  # 受 search_max_queries 约束


# ---------------------------------------------------------------- 集成
def test_pipeline_auto_search_when_materials_empty(isolated_env) -> None:
    """资料为空 + 启用检索 → 自动检索来源并继续完成全流程。

    验证的 Agent 行为：LLM 可以主动调用检索工具补齐证据，并且把检索到的来源
    登记进来源池、标注分级，最终仍要通过发布闸门。

    断言的业务含义：
      * search_used / search_queries / search_results 齐全 = 工具调用可追溯；
      * via_search 的来源必须带 A~D 分级 = 检索来的信息不会“免检”；
      * leaked_claims == 0 = 有了新资料也不能放松闸门。
    """
    result = execute(
        {
            "event_request": "请把这起校园食品安全事件讲清楚，面向学生、家长和媒体记者分别生成内容。",
            "audiences": ["学生", "家长", "媒体记者"],
            "source_materials": [],
            "demo_case": "campus_food",
            "enable_search": True,
            "use_case_materials": False,   # 关键：不注入演示资料，强制走检索
        }
    )
    assert result.get("error") is None, result.get("error")
    # 检索确实被调用并留下痕迹
    assert result["search_used"] is True
    assert result["search_provider"] == "mock"
    assert result["search_queries"], "应记录检索查询词"
    assert len(result["search_results"]) > 0
    # 检索来源进入来源池，并标注 via_search / 分级
    via = [s for s in result["sources"] if s.get("via_search")]
    assert via, "联网检索命中的来源必须进入来源池"
    assert all(s["credibility_level"] in ("A", "B", "C", "D") for s in via)
    # 流程继续走完（不是澄清分支），且最终的发布闸门仍然拦住未核实信息
    assert result["need_clarification"] is False
    assert result["packages"]["video_scripts"]
    assert result["coverage"]["leaked_claims"] == 0
    # 最终包中记录检索信息：交付物自带“依据从哪来”的说明
    assert result["final"]["search"]["used"] is True
    assert result["final"]["search"]["network_source_count"] >= 1


def test_pipeline_search_empty_falls_back_to_clarify(isolated_env) -> None:
    """检索不到任何资料时，必须回到追问分支，而不是编造。

    断言的业务含义：检索“跑了但没结果” ≠ 可以开始编；此时 claims 与 packages 必须为空。
    """
    result = execute(
        {
            "event_request": "帮我讲清楚某个完全没有公开资料的小众事件",
            "audiences": [],
            "source_materials": [],
            "demo_case": "",
            "enable_search": True,
        }
    )
    assert result.get("error") is None, result.get("error")
    assert result["search_used"] is True
    assert result["search_results"] == []
    assert result["need_clarification"] is True
    assert result["claims"] == [] and result["packages"] == {}


def test_pipeline_search_disabled_goes_to_clarify(isolated_env) -> None:
    """显式关闭检索 + 无资料 → 直接追问（保持原有“不编造”行为）。

    业务含义：这是一个可关闭的能力开关，关掉后行为必须仍然安全。
    """
    result = execute(
        {
            # 注意：文本不含任何演示案例关键词，避免自动注入案例资料
            "event_request": "请把某地一起公共事件讲清楚并给出传播建议",
            "audiences": ["普通公众"],
            "source_materials": [],
            "demo_case": "",
            "enable_search": False,
        }
    )
    assert result["search_used"] is False
    assert result["need_clarification"] is True


def test_network_only_claims_are_downgraded() -> None:
    """仅由联网检索/C-D 级来源支撑的主张不得标记为“已确认”。

    验证的 Agent 行为：结论强度受证据强度约束 —— 证据只有“网传/低可信来源”时，
    状态降为“基本确认”并转人工复核；有 A 级官方来源支撑的主张则不受影响。

    断言的业务含义：
      * weak：状态降级 + need_human_review + 提示要做交叉验证 + 置信度封顶 0.6；
      * strong：原状态保留且不被打上“需复核”标记（避免误伤可靠证据）。
    """
    from gongshitu.llm import MockLLM
    from gongshitu.workflows import WorkflowRunner

    runner = WorkflowRunner(MockLLM({}))
    sources = [
        {"source_id": "N01", "credibility_level": "C", "via_search": True},
        {"source_id": "N02", "credibility_level": "D", "via_search": True},
        {"source_id": "A01", "credibility_level": "A", "via_search": False},
    ]
    claims = [
        {"claim_id": "C1", "claim": "仅检索来源支撑", "status": "已确认", "confidence": 0.95,
         "evidence": [{"source_id": "N01"}], "safe_expression": "某说法"},
        {"claim_id": "C2", "claim": "有官方来源支撑", "status": "已确认", "confidence": 0.95,
         "evidence": [{"source_id": "A01"}], "safe_expression": "官方通报称"},
    ]
    out = runner._cap_network_only_claims(claims, sources)  # noqa: SLF001
    weak, strong = out[0], out[1]
    assert weak["status"] == "基本确认"
    assert weak["need_human_review"] is True
    assert "交叉验证" in weak["verification_note"]
    assert weak["confidence"] <= 0.6
    # 有 A 级官方来源支撑的主张不受影响
    assert strong["status"] == "已确认"
    assert "verification_note" not in strong
