"""离线端到端测试：在 mock 提供商下验证完整流水线、发布闸门与澄清分支。

测什么：
  * 一次 execute() 能否把“事件请求”跑成完整交付物（计划 → 事实底座 → 叙事 → 传播包 → 审校 → 落库）；
  * 发布闸门（guardrails）能否识别“未核实信息当结论用”的泄漏，并触发自动修订；
  * 资料不足时 Agent 是否“追问而不是编造”。

覆盖模块：
  gongshitu.pipeline（execute / iter_run）、gongshitu.guardrails（泄漏检测与修复）、
  gongshitu.db（结果持久化）。

为什么重要：这些用例定义了 Agent 的“底线行为契约”——可以少说，但不能瞎说；
传播包里的每句话都必须能追溯到被核实的状态。

如何运行：
  .venv\\Scripts\\python.exe -m pytest tests/integration/test_offline.py -v
"""

from __future__ import annotations

from typing import Any

from gongshitu.guardrails import (
    claim_leak_terms,
    find_leaks,
    fix_packages,
    package_text_leaves,
    sentence_has_leak,
)
from gongshitu.pipeline import execute, iter_run


def _campus_request() -> dict:
    """构造“校园食品安全”演示请求：模拟用户一次性提交完整需求（多受众 + 多形态 + 要求标记未证实信息）。"""
    return {
        "event_request": "请把这起校园食品安全事件讲清楚，面向学生、家长和媒体记者分别生成内容。"
        "我需要事件时间线、一页式事实信息图和两版60秒短视频脚本，并标记尚未证实的信息。",
        "audiences": ["学生", "家长", "媒体记者"],
        "platforms": ["微信公众号", "短视频平台"],
        "source_materials": [],
        "demo_case": "campus_food",
    }


def test_full_pipeline_offline(isolated_env) -> None:
    """验证：一次请求能端到端产出全部交付物，并把结果写进数据库。

    断言的业务含义：
      * 流程无 error、状态为“完成”，说明各节点能串起来不中断；
      * 事实底座同时存在“已确认”和“存在争议”两种状态 —— Agent 会区分“证实了”和“有争议”，
        而不是把一切都当事实；
      * 受众卡数 = 受众数（3）、脚本数 = 用户要的两版 —— 计划里的需求被真正兑现，不是只做一部分；
      * 分镜与问答字段非空 —— 交付物是“能直接用的成品”，不允许出现空白占位。
    """
    result = execute(_campus_request())
    assert result.get("error") is None, result.get("error")
    assert result["event_id"].startswith("EV-")
    assert result["status"].startswith("完成")
    plan = result["plan"]
    assert plan["event_name"]
    assert "学生" in plan["target_audiences"]
    # 事实底座：每条主张都带状态，且状态分布合理（既有已证实、也有争议项）
    claims = result["claims"]
    statuses = {c["status"] for c in claims}
    assert "已确认" in statuses and "存在争议" in statuses
    # 事件模型含时间线（叙事的骨架，缺了就无法讲清“怎么一步步发生的”）
    assert result["event_model"]["timeline"]
    # 受众叙事：每个受众都有一份，不允许漏受众
    audiences = {n["audience"] for n in result["narratives"]}
    assert {"学生", "家长", "媒体记者"} <= audiences
    # 覆盖全部受众卡与短视频脚本
    assert len(result["packages"]["audience_cards"]) == 3
    assert len(result["packages"]["video_scripts"]) == 2
    # 输出内容字段必须完整：每个脚本都有分镜，问答 Q/A 无缺项
    for script in result["packages"]["video_scripts"]:
        shots = script["shot_list"]
        assert len(shots) >= 3, f"分镜不得为空或过少：{script.get('title')}"
        assert all(s["content"].strip() for s in shots)
    faq = result["packages"]["social_post"]["faq"]
    assert len(faq) >= 2, "社交文案应至少有两条高频问答"
    for item in faq:
        assert item["q"].strip() and item["answer"].strip(), f"问答缺项：{item}"
    # 覆盖率指标：说明 Agent 对“有多少主张被证据覆盖”有自评，而不是黑箱输出
    cov = result["coverage"]
    assert cov["total_claims"] >= 5
    assert cov["coverage_rate"] >= 0.5
    # 数据库已保存：结果不是只停在内存，刷新/重启后可回查
    from gongshitu import db
    from gongshitu.config import get_settings
    row = db.get_event(get_settings().resolved_db_path(), result["event_id"])
    assert row is not None


def test_rumor_not_leaked_into_headline_after_gate(isolated_env) -> None:
    """压力测试：网传“100名学生中毒”不得以断言形式进入标题/钩子。

    验证的 Agent 行为：发布闸门（guardrail）必须能识别“未核实信息被写成结论”的泄漏，
    并自动改写传播包；改写后仍要保留“已拦截”的痕迹（revision_count / 拦截率）。

    断言的业务含义：
      * find_leaks 为空 = 最终成品里没有任何“把网传当事实”的句子；
      * revision_count >= 1 = 不是一开始就干净，而是闸门真的起作用了；
      * 拦截率 100% = 所有泄漏点都被处理，而不是漏掉一部分；
      * 高风险 + 人工审核 = 这类话题即使改写也必须有人最终确认。
    """
    result = execute(_campus_request())
    packages = result["packages"]
    leaks = find_leaks(packages, result["claims"])
    assert leaks == [], f"最终传播包仍存在未核实信息泄漏：{leaks}"
    # 修订回路应当被执行（证明闸门不是空转）
    assert result.get("revision_count", 0) >= 1
    # 拦截率应为 100%
    assert result["coverage"]["leaked_claims"] == 0
    assert result["coverage"]["interception_rate"] == 1.0
    # 高风险内容标记人工审核：自动修订不能替代人对高风险结论的确认
    assert result["review_decision"] in ("human_review", "modify")
    assert result["risk_report"]["risk_level"] == "高风险"


def test_stress_task_detects_case_by_keywords(isolated_env) -> None:
    """仅输入一句网传说法，也应命中演示案例并执行完整核查流程。

    验证的 Agent 行为：需求解析（wf01_plan）能从口语化的一句话里识别出“要核查什么”，
    进而自动匹配演示案例资料 —— 用户不必按模板填表。

    断言的业务含义：即使输入极简，也要把该说法拆成一条可核查的主张，
    并且最终的对外文案里没有把它当事实断言。
    """
    result = execute(
        {
            "event_request": "网上有人说有100名学生中毒，还说学校已经承认了。这个说法是真的吗？"
            "请核查后告诉我能不能放进视频标题。",
            "audiences": ["学生"],
            "source_materials": [],
            "demo_case": "",
        }
    )
    assert result.get("error") is None
    claims = {c["claim"] for c in result["claims"]}
    # 用户原话被拆成主张，说明“网传说法”被当成待核查对象，而不是直接采信
    assert any("100名学生中毒" in c for c in claims)
    # 未核实信息不得以断言形式进入对外文案
    assert find_leaks(result["packages"], result["claims"]) == []


def test_missing_material_goes_to_clarify(isolated_env) -> None:
    """无资料、无命中案例时：进入澄清分支，绝不编造内容。

    验证的 Agent 行为：资料不足时主动“追问”，而不是凭空生成。

    断言的业务含义：
      * need_clarification 为真 + 有问题列表 = 系统明确告诉用户“还缺什么”；
      * claims 为空、packages 为空 = 在信息不足时不会产出一份看似完整的假报告。
    """
    result = execute(
        {
            "event_request": "帮我把昨天学校那件事做成视频",
            "audiences": [],
            "source_materials": [],
            "demo_case": "",
        }
    )
    assert result.get("error") is None
    assert result["need_clarification"] is True
    assert result["clarification_questions"]
    assert result["claims"] == []
    assert result["packages"] == {}


def test_stream_iteration_yields_node_events(isolated_env) -> None:
    """验证：流式执行会逐个节点推送事件，前端才能显示“Agent 正在做什么”。

    断言的业务含义：
      * 事件序列以 start 开头、result 结尾且无 error —— 一次完整可观测的运行；
      * node 事件里出现 wf01_plan / wf07_review / finalize —— 节点轨迹是完整的，
        用户能看到“规划 → ... → 审校 → 定稿”的全过程，而不是黑箱一次性吐出结果；
      * 最终 result 里有脚本 —— 流式与一次性执行的产出保持一致。
    """
    events = list(iter_run(_campus_request()))
    types = [e["type"] for e in events]
    assert "start" in types and "result" in types and "error" not in types
    nodes = [e["node"] for e in events if e["type"] == "node"]
    # 节点轨迹必须覆盖起点、审校与收尾，前端进度条才不会“跳步”
    assert "wf01_plan" in nodes and "wf07_review" in nodes and "finalize" in nodes
    result = next(e["event"] for e in events if e["type"] == "result")
    assert result["packages"]["video_scripts"]


# ---------------------------------------------------------------- 闸门单元
def test_guardrails_unit() -> None:
    """验证闸门的最小单元行为（不跑整条流水线，直接测判定与修复函数）。

    覆盖三个环节：
      * claim_leak_terms：从一条“存在争议”的主张中提取禁止直接断言的表达；
      * sentence_has_leak：能区分“当结论用”和“明确标注为网传”两种写法；
      * fix_packages：能定位泄漏位置并改写，且改写后不再泄漏。

    为什么重要：这是“未核实信息不进标题”这条底线的实现层，单测保证规则本身可靠。
    """
    claim = {
        "claim_id": "C1",
        "claim": "网传有100名学生中毒，学校已经承认",
        "status": "存在争议",
        "forbidden_expression": "100名学生中毒；学校已经承认",
    }
    terms = claim_leak_terms(claim)
    assert any("100" in t or "中毒" in t for t in terms)
    # 直接断言 → 判为泄漏
    assert sentence_has_leak("已有100名学生中毒，X大学食堂怎么了？", terms) is True
    # 明确标注“网传/尚未证实” → 不算泄漏（允许带限定的转述）
    assert sentence_has_leak("网传“100名学生中毒”尚未证实", terms) is False

    packages: dict[str, Any] = {
        "video_scripts": [{"hook": "已有100名学生中毒，X大学食堂怎么了？"}]
    }
    leaks = find_leaks(packages, [claim])
    # 能定位到具体位置（哪个产物、哪个字段），便于自动修订与人工核对
    assert len(leaks) == 1 and leaks[0]["where"].startswith("短视频")
    fixed, fixes = fix_packages(packages, [claim])
    assert fixes >= 1
    assert find_leaks(fixed, [claim]) == []
    # 文案叶子遍历：修复逻辑依赖“可枚举的所有文本片段”，这里确认标签可读
    leaves = package_text_leaves(fixed)
    assert any("开场钩子" in leaf["label"] for leaf in leaves)
