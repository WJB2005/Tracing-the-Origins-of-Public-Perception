"""P6–P7：五智能体协作、白名单工具执行器、预算/返工、事实档案与版本对比自测。

测什么：
  * 工具执行器：只允许白名单工具、必填参数校验、预算与来源数量上限；
  * 五类智能体（协调/搜集/追踪/核查/复核）各自的输入输出契约，以及“无证据就返工”；
  * 协作图（LangGraph）能跑完整流程产出事实档案，且在无主张时安全停止；
  * 补充材料生成新批次时，历史批次与历史结论不可变。

覆盖模块：mingjian.tools、mingjian.agents、mingjian.graph、mingjian.claims、
mingjian.report、mingjian.store、mingjian.ingest。

为什么重要：这是“明鉴清源”证据溯源子系统的核心 —— 用多智能体分工 + 工具白名单，
把“查证”过程变成可审计的流水线，而不是让一个模型自由发挥。

如何运行：
  .venv\\Scripts\\python.exe -m pytest tests/integration/test_mingjian_agents.py -v
"""

from __future__ import annotations

import pytest

from mingjian import graph as mj_graph
from mingjian.agents import Agents
from mingjian.claims import decompose_claims, save_claims
from mingjian.ingest import Ingestor, normalize_text
from mingjian.report import build_archive, diff_batches
from mingjian.store import Store
from mingjian.tools import ToolExecutor, tool_catalog

NOTICE = "某高校教务处通知：本次调休补课仅面向已选课学生，新生不参与本次调休补课。"
CONFIRM = "校方通报：已确认新生需要参加本周六的调休补课，请各院系落实。"
QUESTION = "网传新生也要参加本周六的调休补课"

SEARCH_RESULTS = [
    {"title": "校方通报原文", "url": "https://example.edu.cn/ok/notice", "snippet": "通报内容摘要",
     "source_name": "某高校", "published_time": "2026-10-08 09:00", "level_hint": "A"},
    {"title": "媒体报道", "url": "https://news.example.com/bad/1", "snippet": "据转述，新生也要参加补课。",
     "source_name": "某媒体", "published_time": "2026-10-09 10:00", "level_hint": "B"},
]


def fake_fetch(url: str, timeout: int) -> dict:
    """假的网页抓取器：URL 含 /ok/ 时返回正常正文，其余模拟“超时不可达”。

    用它替代真实抓取，既保证离线确定性，又专门制造“抓取失败”场景，
    以验证失败降级为摘要线索的逻辑。
    """
    if "/ok/" in url:
        return {"status": "ok", "text": normalize_text(CONFIRM + "\n" + NOTICE), "title": "校方通报原文",
                "publisher": "某高校", "publish_time": "2026-10-08 09:00", "error": ""}
    return {"status": "unreachable", "text": "", "title": "", "publisher": "", "publish_time": "",
            "error": "URLError: timed out"}


def fake_search(query: str, max_results: int) -> list[dict]:
    """假的检索器：返回固定的两条候选来源（一条官方 A 级、一条媒体 B 级）。"""
    return SEARCH_RESULTS[:max_results]


@pytest.fixture()
def env(tmp_path):
    """搭好一套可跑通的“明鉴清源”环境，供五个智能体直接调用。

    作用域：function。每个用例独立一套库与快照目录，互不污染。
    副作用：仅在 pytest 的 tmp_path 下写 mj.db 与 snap 目录（测试后自动清理），不联网。
    产出（字典）：
      store / ingestor / executor / agents —— 被测对象；
      case_id / batch_id —— 已建案件及其首个批次；
      options —— 检索与轮次配置；
      claims —— 已落库的原子主张（后续智能体据此核查）。
    """
    store = Store(tmp_path / "mj.db", tmp_path / "snap")
    ingestor = Ingestor(store, fetcher=fake_fetch)
    case = store.create_case(question=QUESTION, title="补课范围核查", scope_time="2026-10")
    executor = ToolExecutor(store, ingestor, search=fake_search, budget_units=24, max_sources=12)
    options = {"enable_search": True, "max_rounds": 3, "max_queries": 3, "search_results": 4,
               "fetch_per_query": 2}
    agents = Agents(store, ingestor, executor, llm=None, options=options)
    claims = save_claims(store, case["case_id"], case["active_batch"],
                         decompose_claims(QUESTION, llm=None))
    return {
        "store": store, "ingestor": ingestor, "executor": executor, "agents": agents,
        "case_id": case["case_id"], "batch_id": case["active_batch"], "options": options,
        "claims": claims,
    }


# ------------------------------------------------------------------ 工具执行器
def test_tool_catalog_and_whitelist(env) -> None:
    """验证工具执行器只放行白名单工具、缺必填参数直接拒绝，且失败调用也会留痕。

    业务含义：这是“Agent 不能乱来”的技术保证 —— 模型无法通过伪造工具名执行 shell；
    每次（包括失败的）调用都记账，出问题时可回溯是谁在什么时候尝试了什么。
    """
    names = {t["name"] for t in tool_catalog()}
    assert {"web_search", "fetch_url", "add_text_material", "read_snapshot", "match_quote",
            "compare_text", "list_snapshots"} <= names

    ex = env["executor"]
    bad = ex.call(env["case_id"], env["batch_id"], "信源搜集员", "shell_exec", {"cmd": "rm -rf /"})
    assert bad["ok"] is False and "白名单" in bad["error"]

    missing = ex.call(env["case_id"], env["batch_id"], "信源搜集员", "fetch_url", {"title": "无 url"})
    assert missing["ok"] is False and "必填参数" in missing["error"]

    logged = env["store"].list_tool_calls(env["case_id"])
    assert len(logged) == 2 and all(row["ok"] == 0 for row in logged)


def test_tool_budget_and_source_limit(env) -> None:
    """验证预算耗尽与来源数量上限都会“硬拒绝”，而不是悄悄继续消耗。

    业务含义：Agent 循环容易失控（反复检索/抓取）。预算与上限是成本闸门，
    保证一次调查的费用与规模可预期；被拒绝时应返回明确原因（budget_exhausted /
    source_limit_reached），便于上层决定是收敛还是提示用户。
    """
    store, ingestor = env["store"], env["ingestor"]
    case = store.create_case(question="预算测试")
    tight = ToolExecutor(store, ingestor, search=fake_search, budget_units=1.0, max_sources=12)
    assert tight.call(case["case_id"], case["active_batch"], "信源搜集员", "web_search", {"query": "x"})["ok"] is True
    blocked = tight.call(case["case_id"], case["active_batch"], "信源搜集员", "fetch_url", {"url": "https://a/b"})
    assert blocked["ok"] is False and blocked["error"] == "budget_exhausted"

    capped = ToolExecutor(store, ingestor, search=fake_search, budget_units=24, max_sources=1)
    first = capped.call(case["case_id"], case["active_batch"], "信源搜集员", "add_text_material",
                        {"text": "材料一"})
    second = capped.call(case["case_id"], case["active_batch"], "信源搜集员", "add_text_material",
                         {"text": "材料二"})
    assert first["ok"] is True
    assert second["ok"] is False and second["error"] == "source_limit_reached"


# ------------------------------------------------------------------ 智能体
def test_coordinator_reports_gaps_and_route(env) -> None:
    """验证协调员会给出“信息缺口 + 剩余预算 + 下一步路由”，并写下调查计划日志。

    业务含义：多智能体协作的前提是有人负责“先想清楚还缺什么”。
    gaps 为空时就不该继续采集，否则只是浪费预算。
    """
    state = {"case_id": env["case_id"], "batch_id": env["batch_id"], "round": 0}
    update = env["agents"].coordinator(state)
    assert update["route"] == "collect"
    assert update["plan"]["gaps"], "尚无证据时协调员应给出缺口"
    assert update["plan"]["budget_left"] > 0
    reasons = [row["action"] for row in env["store"].list_agent_log(env["case_id"])]
    assert "制定调查计划" in reasons


def test_collector_fetches_and_marks_clue_on_failure(env) -> None:
    """验证信源搜集员：抓取成功的进原始来源，抓取失败的降级为“摘要线索”并记缺口。

    业务含义：失败不等于“没有证据”。降级为 abstract（线索）而不是丢弃，
    既保留了线索价值，又不会让“摘要”伪装成“原文证据”；同时缺口会被明确写出，
    提醒后续核查或让用户补充材料。
    """
    state = {"case_id": env["case_id"], "batch_id": env["batch_id"], "round": 0,
             "plan": {"queries": ["新生 参加 官方通报"]}}
    update = env["agents"].collector(state)
    assert update["added_sources"] >= 1, "成功抓取应计入原始来源"
    snapshots = env["store"].list_snapshots(env["case_id"])
    statuses = {s["status"] for s in snapshots}
    assert "ok" in statuses and "abstract" in statuses, "抓取失败必须降级为摘要线索"
    assert any("原文不可访问" in g for g in update["collector_gaps"])
    assert update["round"] == 1


def test_collector_stops_when_no_new_evidence(env) -> None:
    """验证没有新证据时会主动停止采集，并给出原因。

    业务含义：防死循环 —— 搜不到就应该收手并如实报告“未找到新增证据”，
    而不是换个说法反复搜、把预算烧完。
    """
    env["executor"].search = lambda query, max_results: []
    state = {"case_id": env["case_id"], "batch_id": env["batch_id"], "round": 0,
             "plan": {"queries": ["查询"]}}
    update = env["agents"].collector(state)
    assert update["added_sources"] == 0
    assert "未找到新增证据" in update["stop_reason"]


def test_tracker_builds_relations(env) -> None:
    """验证出处追踪员会建立来源关系分组，并声明“全网首发无法保证”的能力边界。

    业务含义：追踪“谁先发、谁转述谁”能识别同源刷屏；
    但必须同时承认“只能看到收集范围内的最早记录”，不能宣称找到了首发。
    """
    env["agents"].collector({"case_id": env["case_id"], "batch_id": env["batch_id"], "round": 0,
                             "plan": {"queries": ["q"]}})
    update = env["agents"].tracker({"case_id": env["case_id"], "batch_id": env["batch_id"]})
    assert update["source_groups"] >= 1
    assert "全网首发" in update["trace_limitation"]


def test_verifier_creates_verified_evidence_and_conclusion(env) -> None:
    """验证证据核查员：生成带位置校验的证据条目，并据此给出主张结论。

    业务含义：证据不是一句“我查到了”，而是 快照 + 段落 + 字符偏移 + 引文 的可复核定位；
    quote_ok 为真才说明引文确实出现在原文里，否则可能是模型编造的引文。
    """
    env["agents"].collector({"case_id": env["case_id"], "batch_id": env["batch_id"], "round": 0,
                             "plan": {"queries": ["q"]}})
    update = env["agents"].verifier({"case_id": env["case_id"], "batch_id": env["batch_id"]})
    assert update["evidence_added"] >= 1
    evidence = env["store"].list_evidence(env["case_id"])
    assert any(e["quote_ok"] for e in evidence), "证据必须通过位置校验"
    assert any(c["status"] for c in update["conclusions"])


def test_reviewer_approves_with_evidence_and_reworks_without(env) -> None:
    """验证复核编辑的两条分支：无证据 → 返工；补充证据后 → 通过（或转人工）。

    业务含义：这是“自我纠错回路”。允许 Agent 先失败再重做，但每一步都必须留痕
    （review_actions），最终结论不能凭空过关。
    """
    # 无证据 → 返工
    review = env["agents"].reviewer({"case_id": env["case_id"], "batch_id": env["batch_id"], "round": 0})
    assert review["review"]["decision"] == "rework"
    assert review["need_more"] is True and review["route"] == "rework"

    # 补充证据后 → 通过
    env["agents"].collector({"case_id": env["case_id"], "batch_id": env["batch_id"], "round": 0,
                             "plan": {"queries": ["q"]}})
    env["agents"].verifier({"case_id": env["case_id"], "batch_id": env["batch_id"]})
    approved = env["agents"].reviewer({"case_id": env["case_id"], "batch_id": env["batch_id"], "round": 1})
    assert approved["review"]["decision"] in ("approve", "human_review")
    assert approved["route"] == "archive"
    assert env["store"].list_review_actions(env["case_id"]), "复核意见必须留痕"


# ------------------------------------------------------------------ 协作图
def test_graph_full_run_produces_archive(env) -> None:
    """验证 LangGraph 协作图一次完整运行能产出“事实档案”，且五类智能体都参与其中。

    断言的业务含义：
      * archive 含 claims / limits / 双时间线 / 复核动作 —— 档案是“带限制说明的结论”，
        而不是一句斩钉截铁的判定；
      * limits 中出现“不等于（司法鉴定/事实认定）” —— 明确能力边界；
      * agent_log 覆盖五类智能体 —— 协作不是摆设，每个角色都真的执行过。
    """
    compiled = mj_graph.build_graph(env["agents"])
    final = compiled.invoke(mj_graph.initial_state(env["case_id"], env["batch_id"]))

    assert final["archive"], "协作图结束必须产出事实档案"
    archive = final["archive"]
    assert archive["claims"], "档案应包含关键主张"
    assert archive["limits"] and any("不等于" in x for x in archive["limits"])
    assert archive["timeline"]["publish_line"], "双时间线应包含发布时间线"
    assert archive["review_actions"], "复核动作应留痕"
    assert final["stop_reason"] or final["review"]["decision"] in ("approve", "human_review")
    # 协作过程可检查：五类智能体都留下日志
    agents_logged = {row["agent"] for row in env["store"].list_agent_log(env["case_id"])}
    assert {"调查协调员", "信源搜集员", "出处追踪员", "证据核查员", "复核编辑"} <= agents_logged


def test_graph_stops_when_no_claims(tmp_path) -> None:
    """验证没有可核查主张时，协作图立即停止并给出明确原因，不硬跑流程。

    业务含义：空输入应当“快速诚实地失败”，产出空档案并说明“没有可核查的原子主张”，
    而不是耗完预算后给出一份没有任何依据的结论。
    """
    store = Store(tmp_path / "mj.db", tmp_path / "snap")
    ingestor = Ingestor(store, fetcher=fake_fetch)
    case = store.create_case(question="没有问题")
    executor = ToolExecutor(store, ingestor, search=fake_search)
    agents = Agents(store, ingestor, executor, options={"enable_search": True, "max_rounds": 1})
    final = mj_graph.build_graph(agents).invoke(mj_graph.initial_state(case["case_id"], case["active_batch"]))
    assert "没有可核查的原子主张" in final["stop_reason"]
    assert final["archive"]["claims"] == []


# ------------------------------------------------------------------ 版本对比
def test_supplement_batch_and_diff_keeps_history(env) -> None:
    """验证补充材料会开新批次并做版本对比，旧批次的结论保持不变（历史不可变）。

    断言的业务含义：
      * 新批次能识别出新增主张、diff 明确标注“不可变”；
      * 旧批次的主张列表逐字不变 —— 审阅者可以回到任一版本复现当时的结论；
      * 档案里能看到两个批次 —— 演进过程完整可追溯。
    这是“可审计”的核心要求：不能因为补充了新证据就把过去的记录改掉。
    """
    store = env["store"]
    compiled = mj_graph.build_graph(env["agents"])
    compiled.invoke(mj_graph.initial_state(env["case_id"], env["batch_id"]))
    old_claims = [c["text"] for c in store.list_claims(env["case_id"], batch_id=env["batch_id"])]

    # 新证据 → 新批次
    second = store.create_batch(env["case_id"], reason="supplement", note="用户补充新证据")
    store.update_case(env["case_id"], active_batch=second["batch_id"])
    save_claims(store, env["case_id"], second["batch_id"],
                decompose_claims("另外，有说法称所有院系都要补课", llm=None))

    diff = diff_batches(store, env["case_id"], env["batch_id"], second["batch_id"])
    assert diff["new_claims"], "新批次应识别出新增主张"
    assert diff["changed"] is True
    assert "不可变" in diff["note"]
    # 历史结论保留
    assert [c["text"] for c in store.list_claims(env["case_id"], batch_id=env["batch_id"])] == old_claims
    archive = build_archive(store, env["case_id"], batch_id=second["batch_id"])
    assert archive["batch"]["reason"] == "supplement"
    assert len(archive["batches"]) == 2
