"""P3–P5：引文定位校验、证据核对与独立性、出处追踪、五类失真识别自测。

测什么：
  * P3 证据：引文能否在原文中定位（快照+段落+偏移）、支持/反驳/失真三类判定、
    摘要只算线索、结论如何随独立来源数量变化；
  * P4 出处：只有“明确标注上游”才建立确定传播边，纯文本相似只算候选；
  * P5 失真：扩大范围、省略条件、累计 vs 新增、旧闻当新闻、调查中当已确认。

覆盖模块：mingjian.evidence、mingjian.provenance、mingjian.distortion、mingjian.ingest、mingjian.store。

为什么重要：核实类 Agent 的价值不在“说得像”，而在“能被复核”。
每个结论都必须能点回原文的某一段某几个字；否则就是另一种形式的编造。

如何运行：
  .venv\\Scripts\\python.exe -m pytest tests/unit/test_mingjian_evidence.py -v
"""

from __future__ import annotations

from datetime import datetime

import pytest

from mingjian.distortion import CATEGORIES, detect_all, detect_for_pair, human_review_reasons
from mingjian.evidence import (
    claim_conclusion,
    judge_evidence,
    locate_quote,
    verify_quote,
)
from mingjian.ingest import Ingestor
from mingjian.provenance import build_relations, provenance_summary, same_source_groups, similarity
from mingjian.store import Store

NOTICE = "某高校教务处通知：本次调休补课仅面向已选课学生，新生不参与本次调休补课。"
CONFIRM_TEXT = "校方通报：已确认新生需要参加本周六的调休补课。"
REFUTE_TEXT = "校方辟谣：新生不参加调休补课，网传说法不实。"
UNCERTAIN_TEXT = "教务处表示正在调查，尚未确定是否调整补课安排。"


@pytest.fixture()
def env(tmp_path):
    """建立一套“一个案件 + 一个批次 + 一个 Ingestor”的最小环境。

    作用域：function；副作用：仅在 pytest 临时目录内建库/快照，不联网。
    产出元组：(store, ingestor, case_id, batch_id)，各用例自行往里添加材料与主张。
    """
    store = Store(tmp_path / "mj.db", tmp_path / "snap")
    case = store.create_case(question="网传新生也要参加补课，是否属实？", title="补课范围核查")
    ing = Ingestor(store)
    return store, ing, case["case_id"], case["active_batch"]


def _add_text(store, ing, case_id, batch_id, text, title="材料", publish_time=""):
    """便捷封装：提交一条纯文本材料，返回提交结果（含 snapshot_id 用于后续取证）。"""
    return ing.submit_material(
        case_id, batch_id,
        {"kind": "text", "title": title, "text": text, "publish_time": publish_time},
    )


def _claim(store, case_id, batch_id, **kw):
    """便捷封装：在指定批次下新增一条待核查主张（默认是“新生需要参加调休补课”）。"""
    defaults = dict(text="新生需要参加调休补课", subject="新生", action="参加",
                    time_ref="2026-10-10", place="", quantity="", scope="")
    defaults.update(kw)
    return store.add_claim(case_id, batch_id, **defaults)


# ------------------------------------------------------------------ P3 引文校验
def test_verify_quote_ok_and_failures(env) -> None:
    """验证引文定位校验的四种结果：通过、被改写、越界、段落不存在。

    业务含义：这是“防编造引文”的把关。只有 text[start:end] 与引文逐字一致的才通过；
    模型把原文改了字（quote_mismatch）就一律不认，避免“看起来像原文”的伪证。
    """
    store, ing, case_id, batch_id = env
    mat = _add_text(store, ing, case_id, batch_id, NOTICE)
    paragraph = store.list_paragraphs(mat["snapshot_id"])[0]
    text = store.load_snapshot_text(mat["snapshot_id"])

    ok = verify_quote(store, case_id, mat["snapshot_id"], paragraph["paragraph_id"],
                      paragraph["start"], paragraph["end"], text[paragraph["start"]:paragraph["end"]])
    assert ok["ok"] is True

    mismatch = verify_quote(store, case_id, mat["snapshot_id"], paragraph["paragraph_id"],
                            paragraph["start"], paragraph["end"], "被改写过的引文")
    assert mismatch["ok"] is False and mismatch["reason"] == "quote_mismatch"

    out_of_range = verify_quote(store, case_id, mat["snapshot_id"], paragraph["paragraph_id"],
                                0, len(text) + 50, "x")
    assert out_of_range["reason"] == "out_of_range"

    no_para = verify_quote(store, case_id, mat["snapshot_id"], "P999", 0, 5, "x")
    assert no_para["reason"] == "no_paragraph"


def test_verify_quote_rejects_other_case(env) -> None:
    """验证不能借用“别的案件”的原文来给本案件作证。

    业务含义：跨案件取证是最隐蔽的串数据错误；not_in_case 明确拒绝，
    保证每个案件的证据链只包含属于它的材料。
    """
    store, ing, case_id, batch_id = env
    mat = _add_text(store, ing, case_id, batch_id, NOTICE)
    other = store.create_case(question="另一个案件")
    paragraph = store.list_paragraphs(mat["snapshot_id"])[0]
    result = verify_quote(store, other["case_id"], mat["snapshot_id"],
                          paragraph["paragraph_id"], paragraph["start"], paragraph["end"], "x")
    assert result["ok"] is False and result["reason"] == "not_in_case"


def test_locate_quote_fills_offsets(env) -> None:
    """验证给出引文片段时能自动定位出它在快照中的起止偏移。

    业务含义：模型/用户只给一句话，系统也能算出精确位置，
    从而生成“可点击跳转到原文”的证据，而不是让人自己翻找。
    """
    store, ing, case_id, batch_id = env
    mat = _add_text(store, ing, case_id, batch_id, NOTICE)
    located = locate_quote(store, case_id, mat["snapshot_id"], "仅面向已选课学生")
    assert located and located["start"] >= 0
    text = store.load_snapshot_text(mat["snapshot_id"])
    assert "仅面向已选课学生" in text[located["start"]:located["end"]]


def test_judge_evidence_judgements(env) -> None:
    """验证证据判定三分：支持 / 反驳 / 失真（调查中却被当作定论）。

    业务含义：Agent 必须能说“这条材料反对该说法”，也要能识别
    “原文还在调查、转述却当成已确认”这种最常见的扭曲。
    三种判定都要求 quote_ok 为真且权重为正 —— 判定再准，引文造假也不算数。
    """
    store, ing, case_id, batch_id = env
    claim = _claim(store, case_id, batch_id)

    for text, expected in ((CONFIRM_TEXT, "support"), (REFUTE_TEXT, "refute"), (UNCERTAIN_TEXT, "distort")):
        mat = _add_text(store, ing, case_id, batch_id, text)
        quote = text[:20]
        result = judge_evidence(store, case_id, claim, mat["snapshot_id"], quote=quote)
        assert result["judgement"] == expected, f"{text} → {result}"
        assert result["quote_ok"] is True
        assert result["weight"] > 0


def test_abstract_snapshot_is_clue_only(env) -> None:
    """验证“摘要/线索”材料的权重被压到 0.3 以下，并明确写“线索”而非证据。

    业务含义：搜索结果摘要不等于原文。若把摘要当证据，就会形成
    “二手转述支撑结论”的假证据链；因此它在结论里只能起提示作用。
    """
    store, ing, case_id, batch_id = env
    claim = _claim(store, case_id, batch_id)
    mat = ing.submit_material(case_id, batch_id, {"kind": "abstract", "text": CONFIRM_TEXT, "is_abstract": True})
    result = judge_evidence(store, case_id, claim, mat["snapshot_id"], quote=CONFIRM_TEXT[:20])
    assert result["abstract_only"] is True
    assert result["weight"] <= 0.3
    assert "线索" in result["reason"]


def test_claim_conclusion_states(env) -> None:
    """验证主张结论随证据数量演进：证据不足 → 单一来源支持 → 多源支持。

    断言的业务含义：
      * “证据不足”必须附带“不等于已有证据证明该说法错误”的限制，
        避免读者把“查不到”误读成“是假的”；
      * independent_clusters 统计的是独立来源簇（同源转载只算一个），
        所以 2 份材料能得出“多源支持”。
    """
    store, ing, case_id, batch_id = env
    claim = _claim(store, case_id, batch_id)

    none = claim_conclusion(store, case_id, claim)
    assert none["status"] == "证据不足"
    assert "不等于已有证据证明该说法错误" in none["limitation"]

    mat1 = _add_text(store, ing, case_id, batch_id, CONFIRM_TEXT, title="媒体1")
    ev1 = judge_evidence(store, case_id, claim, mat1["snapshot_id"], quote=CONFIRM_TEXT[:20])
    store.add_evidence(claim["claim_id"], case_id, batch_id, snapshot_id=mat1["snapshot_id"],
                       judgement=ev1["judgement"], quote_ok=ev1["quote_ok"], weight=ev1["weight"])
    single = claim_conclusion(store, case_id, claim)
    assert single["status"] == "有单一依据支持" and single["independent_clusters"] == 1

    mat2 = _add_text(store, ing, case_id, batch_id,
                     "校方通报：已确认新生需要参加本周六的调休补课，请各院系落实。", title="媒体2")
    ev2 = judge_evidence(store, case_id, claim, mat2["snapshot_id"], quote="校方通报：已确认新生需要参加本周六的调休补课"[:20])
    store.add_evidence(claim["claim_id"], case_id, batch_id, snapshot_id=mat2["snapshot_id"],
                       judgement=ev2["judgement"], quote_ok=ev2["quote_ok"], weight=ev2["weight"])
    multi = claim_conclusion(store, case_id, claim)
    assert multi["status"] == "得到多源支持" and multi["independent_clusters"] == 2


# ------------------------------------------------------------------ P4 出处追踪
def test_explicit_repost_creates_confirmed_relation(env) -> None:
    """验证材料里明确写出上游链接时，才会建立“确定的转载/引用关系”，并归为同源组。

    业务含义：这是“谁抄谁”的硬证据。只有白纸黑字的转载标注才算，
    推断出来的相似只能算候选（见下一个用例）。
    """
    store, ing, case_id, batch_id = env
    original = _add_text(store, ing, case_id, batch_id, NOTICE, title="原始通知")
    store.add_snapshot  # noqa: B018  (保持接口可见性)
    # 转述材料包含上游链接 → 确定关系
    upstream_url = store.get_snapshot(original["snapshot_id"])["url"] or "https://example.edu.cn/notice/1"
    store._exec("UPDATE snapshots SET url=? WHERE snapshot_id=?", (upstream_url, original["snapshot_id"]))
    _add_text(store, ing, case_id, batch_id,
              f"转载自某高校通知（{upstream_url}）：补课仅面向已选课学生。", title="转述文章")

    relations = build_relations(store, case_id, batch_id)
    confirmed = [r for r in relations if r["kind"] in ("repost", "quote", "link")]
    assert confirmed, f"应建立确定出处关系，实际：{relations}"
    groups = same_source_groups(store, case_id)
    assert len(groups) == 1 and groups[0]["size"] == 2


def test_similarity_only_yields_candidate_not_confirmed_edge(env) -> None:
    """验证仅靠文本高相似度，只能给出“疑似同源候选”，不得建立确定传播边。

    业务含义：相似不等于抄袭（可能是同一模板、通稿）。
    如果误判为确定同源，就会把两篇独立报道算成一个来源，
    导致“多源支持”的结论虚高。
    """
    store, ing, case_id, batch_id = env
    body = "某高校教务处发布通知说明本次调休补课安排的相关事项与适用范围等内容。" * 6
    _add_text(store, ing, case_id, batch_id, body, title="A")
    _add_text(store, ing, case_id, batch_id, body.replace("某高校", "该高校"), title="B")

    relations = build_relations(store, case_id, batch_id)
    assert relations, "高相似文本应产生疑似同源候选"
    assert all(r["kind"] == "candidate_same_source" for r in relations)
    assert all("未建立确定传播边" in r["note"] for r in relations)
    assert similarity(body, body) > 0.9


def test_time_order_alone_does_not_create_relation(env) -> None:
    """验证“谁先发谁后发”本身不构成传播关系。

    业务含义：时间先后只是线索，两个不相关的材料按时间排在一起毫无意义；
    强行连线会让来源关系图凭空长出边，误导读者。
    """
    store, ing, case_id, batch_id = env
    _add_text(store, ing, case_id, batch_id, "完全不同的第一份材料内容，讨论天气与出行。", title="早", publish_time="2026-10-01 09:00")
    _add_text(store, ing, case_id, batch_id, "另一份毫不相关的材料，讲的是食堂菜品调整。", title="晚", publish_time="2026-10-05 09:00")
    relations = build_relations(store, case_id, batch_id)
    assert relations == [], "仅时间先后不得建立任何传播边"


def test_repost_marker_must_identify_the_upstream_material(env) -> None:
    """来源标注必须确实指向该材料，否则不得建立确定传播边（避免误连）。

    业务含义：只有一条“转载自教务处通知”的标注时，系统必须把边连到那条通知，
    而不能连到同批次的其他材料（例如“网传截图”）。这是来源图可信度的关键。
    """
    store, ing, case_id, batch_id = env
    _add_text(store, ing, case_id, batch_id, NOTICE, title="教务处通知")
    _add_text(store, ing, case_id, batch_id, "网传说法：新生也要参加补课。", title="网传截图")
    _add_text(store, ing, case_id, batch_id,
              "媒体转述：据校方通知，本周六安排调休补课，仅面向已选课学生。（本文转载自该校教务处通知）",
              title="媒体转述")

    relations = build_relations(store, case_id, batch_id)
    confirmed = [r for r in relations if r["kind"] in ("repost", "quote", "link")]
    pairs = {(r["from_snapshot"], r["to_snapshot"]) for r in confirmed}
    snapshots = {s["title"]: s["snapshot_id"] for s in store.list_snapshots(case_id)}
    assert (snapshots["媒体转述"], snapshots["教务处通知"]) in pairs, "应识别出媒体转述指向教务处通知"
    assert not any(
        r["to_snapshot"] == snapshots["网传截图"] for r in confirmed
    ), "来源标注不得误连到无关材料"


def test_provenance_summary_limitation_wording(env) -> None:
    """验证出处摘要必须自带边界说明：只声称“收集范围内最早”，且候选不算确定边。

    业务含义：这两句话是“不夸大”的承诺。少了它们，读者会误以为
    系统找到了全网首发、或把所有相似来源都认作同源。
    """
    store, ing, case_id, batch_id = env
    _add_text(store, ing, case_id, batch_id, NOTICE)
    summary = provenance_summary(store, case_id)
    assert "本次收集范围内最早可见记录" in summary["limitation"]
    assert "疑似同源候选不作为确定传播边" in summary["limitation"]


# ------------------------------------------------------------------ P5 失真识别
def test_five_distortion_categories(env) -> None:
    """验证五类转述失真都能被识别，且每条提示都标记“需人工确认”。

    五类分别是：
      * range_expand：部分→全部（扩大范围）；
      * condition_omit：删掉前提条件（“仅面向已选课学生”）；
      * cumulative_vs_new：累计数当新增数；
      * old_news：旧文当新闻；
      * under_investigation_as_confirmed：调查中当已确认。

    业务含义：这五类是谣言传播中最常见的“技术性变形”，
    它们往往不含明显假词，靠人工很难一眼发现，正是 Agent 应当补位的地方。
    """
    store, ing, case_id, batch_id = env

    range_claim = _claim(store, case_id, batch_id, text="所有院系都要参加调休补课", scope="全部")
    found = detect_for_pair(range_claim, "教务处通知：部分院系安排调休补课。", {"snapshot_id": "s"}, now=datetime(2026, 10, 10))
    assert any(f["category"] == "range_expand" for f in found)  # 部分 → 全部

    cond_claim = _claim(store, case_id, batch_id, text="新生也要参加调休补课", conditions="")
    found = detect_for_pair(cond_claim, NOTICE, {"snapshot_id": "s"}, now=datetime(2026, 10, 10))
    assert any(f["category"] == "condition_omit" for f in found)  # 省略“仅面向已选课学生”

    cum_claim = _claim(store, case_id, batch_id, text="累计新增2例")
    found = detect_for_pair(cum_claim, "累计报告10例，当日新增2例。", {"snapshot_id": "s"}, now=datetime(2026, 10, 10))
    assert any(f["category"] == "cumulative_vs_new" for f in found)  # 累计数 ≠ 当日新增

    old_claim = _claim(store, case_id, batch_id, text="近日发生的补课调整", time_ref="2026-10")
    found = detect_for_pair(old_claim, "旧文正文。", {"snapshot_id": "s", "publish_time": "2020-01-15"}, now=datetime(2026, 10, 10))
    assert any(f["category"] == "old_news" for f in found)  # 2020 年的旧文被当作“近日发生”

    certain_claim = _claim(store, case_id, batch_id, text="已经确认新生参加补课")
    found = detect_for_pair(certain_claim, UNCERTAIN_TEXT, {"snapshot_id": "s"}, now=datetime(2026, 10, 10))
    assert any(f["category"] == "under_investigation_as_confirmed" for f in found)  # “正在调查”被写成“已确认”

    assert set(CATEGORIES) == {"range_expand", "condition_omit", "cumulative_vs_new", "old_news",
                               "under_investigation_as_confirmed"}
    for f in found:
        assert f["need_human"] is True


def test_detect_all_persists_and_human_review_reasons(env) -> None:
    """验证批量失真检测会把结果落库，并生成给人工复核的中文理由。

    业务含义：检测不是打印一行日志就完了 —— 结果要能随档案一起展示、
    能对应到具体主张，兼顾“转述失真”与“要素不完整”两类复核理由。
    """
    store, ing, case_id, batch_id = env
    # 材料同时包含「部分…」范围限定与「仅面向…」前提条件
    mat = _add_text(store, ing, case_id, batch_id, "教务处通知：部分院系安排调休补课，仅面向已选课学生。")
    claim = _claim(store, case_id, batch_id, text="所有新生都要参加补课", scope="全部", time_ref="", place="", quantity="")
    store.add_evidence(claim["claim_id"], case_id, batch_id, snapshot_id=mat["snapshot_id"],
                       quote_ok=True, judgement="distort")

    result = detect_all(store, case_id, batch_id, [claim], now=datetime(2026, 10, 10))
    assert result["count"] >= 1
    assert "range_expand" in result["categories"]
    assert "condition_omit" in result["categories"]
    assert len(store.list_distortions(case_id)) == result["count"]

    reasons = human_review_reasons(claim, result["findings"])
    assert any("转述失真" in r for r in reasons)
    assert any("要素不完整" in r for r in reasons)
