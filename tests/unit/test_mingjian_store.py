"""P1：明鉴清源数据层与材料留存自测。

测什么：
  * 案件与批次的创建规则（首批次、补充批次追加、旧批次不覆盖）；
  * 材料落库：文本归一化、段落与字符偏移、摘要只作线索、URL 抓取失败后的补录；
  * URL 抓取成功时记录发布方与发布时间；
  * PII 脱敏与摘要截断；统计口径。

覆盖模块：mingjian.store（SQLite）、mingjian.ingest（材料入库与抓取）。

为什么重要：证据溯源的一切都建立在“快照不可变 + 偏移可定位”之上。
数据层一旦允许改写旧快照，后面的引文校验、版本对比都会失效。

如何运行：
  .venv\\Scripts\\python.exe -m pytest tests/unit/test_mingjian_store.py -v
"""

from __future__ import annotations

import pytest

from mingjian.ingest import (
    Ingestor,
    display_excerpt,
    mask_pii,
    normalize_text,
    split_paragraphs,
)
from mingjian.store import Store

CASE_TEXT = (
    "关于部分院系调休补课安排的通知\n"
    "经研究，部分院系将于本周六安排调休补课，具体安排由各院系另行通知。\n"
    "本次补课仅面向已选课学生，新生不参与本次调休补课。\n"
    "教务处正在核实相关安排，尚未最终确定是否调整。"
)


@pytest.fixture()
def store(tmp_path) -> Store:
    """指向临时目录的 Store（SQLite 库 + 快照目录）。

    作用域：function；副作用：只写 pytest 临时目录，测试结束自动清理，不共享状态。
    """
    return Store(tmp_path / "mingjian.db", tmp_path / "snapshots")


def _new_case(store: Store) -> tuple[str, str]:
    """建一个标准测试案件（调休补课范围核查），返回 (case_id, 当前批次 id)。"""
    case = store.create_case(
        question="网传“新生也要参加调休补课”，是否属实？",
        title="调休补课范围核查",
        scope_time="2026-10",
        scope_area="某高校",
    )
    return case["case_id"], case["active_batch"]


# ------------------------------------------------------------------ 案件与批次
def test_create_case_creates_initial_batch(store: Store) -> None:
    """验证建案即自动生成第 1 个批次（reason=initial），并把它设为当前活跃批次。

    业务含义：批次是“一次调查的快照”。任何案件从一开始就有版本起点，
    后续所有补充/纠错都基于这个基线做对比。
    """
    case_id, batch_id = _new_case(store)
    case = store.get_case(case_id)
    assert case and case["status"] == "investigating"
    assert case["active_batch"] == batch_id
    batches = store.list_batches(case_id)
    assert len(batches) == 1 and batches[0]["reason"] == "initial" and batches[0]["seq"] == 1


def test_supplement_batch_is_appended_and_history_kept(store: Store) -> None:
    """验证补充批次是“追加”而非“覆盖”：序号连续 1、2，旧批次仍是原样。

    业务含义：这就是“批次历史不可变”的最小证明 —— 用户补材料后，
    仍能回到第 1 版看当时基于什么证据得出了什么结论。
    """
    case_id, first_batch = _new_case(store)
    second = store.create_batch(case_id, reason="supplement", note="用户补充材料")
    store.update_case(case_id, active_batch=second["batch_id"])
    batches = store.list_batches(case_id)
    assert [b["seq"] for b in batches] == [1, 2]
    # 旧批次不被覆盖
    assert store.get_batch(first_batch)["status"] == "open"
    assert store.get_batch(second["batch_id"])["reason"] == "supplement"


def test_list_cases_search(store: Store) -> None:
    """验证案件列表与标题检索（用于历史台账的查找）。"""
    _new_case(store)
    store.create_case(question="某地暴雨内涝传言核查", title="暴雨传言")
    assert len(store.list_cases()) == 2
    hits = store.list_cases(q="暴雨")
    assert len(hits) == 1 and "暴雨" in hits[0]["title"]


# ------------------------------------------------------------------ 文本与段落
def test_normalize_text_and_paragraph_offsets(store: Store) -> None:
    """验证“一段多行文本 = 1 份材料 + 1 个快照 + 多个段落”，且段落偏移可精确还原。

    断言的业务含义：text[start:end] 必须逐字等于段落原文 ——
    这是所有引文定位的基础，偏移错一个字，后续证据校验就会全线失准。
    同时确认材料与快照是 1:1、段落只是快照内部的切片，不是独立材料。
    """
    case_id, batch_id = _new_case(store)
    ing = Ingestor(store)
    result = ing.submit_material(case_id, batch_id, {"kind": "text", "title": "校方通知", "text": CASE_TEXT})

    # 完整对象提交：一段多行文本 = 1 个材料 + 1 个快照，段落是内部的
    assert result["paragraphs"] >= 4
    assert len(store.list_materials(case_id)) == 1
    assert len(store.list_snapshots(case_id)) == 1
    assert store.get_material(result["material_id"])["snapshot_id"] == result["snapshot_id"]

    text = store.load_snapshot_text(result["snapshot_id"])
    paragraphs = store.list_paragraphs(result["snapshot_id"])
    assert paragraphs, "段落必须落库"
    for p in paragraphs:
        # 偏移校验：text[start:end] 必须等于段落原文
        assert text[p["start"]:p["end"]] == p["text"]
        assert p["paragraph_id"].startswith("P")


def test_split_paragraphs_long_line_is_chunked_by_sentence() -> None:
    """验证超长行会按句子切分成多段，且每段偏移长度与文本长度一致。

    业务含义：网页正文常常整篇没有换行；不切块会导致“一段引文覆盖半篇文章”，
    既无法精确定位，也无法在前端高亮。
    """
    long_line = "第一句说明情况。" * 300  # 超过 max_len
    paras = split_paragraphs(long_line)
    assert len(paras) > 1
    for p in paras:
        assert p["end"] - p["start"] == len(p["text"])


def test_abstract_material_is_clue_not_evidence(store: Store) -> None:
    """验证摘要类材料入库即打上 abstract 状态，并在快照备注里写明“仅作线索”。

    业务含义：状态在入库时就确定，后续核查逻辑才能自动把它降权，
    不依赖调用方“记得”这是一条摘要。
    """
    case_id, batch_id = _new_case(store)
    ing = Ingestor(store)
    res = ing.submit_material(
        case_id, batch_id,
        {"kind": "abstract", "title": "搜索摘要", "text": "据转述，新生也要参加补课。", "is_abstract": True},
    )
    assert res["status"] == "abstract"
    assert res["is_abstract"] is True
    snap = store.get_snapshot(res["snapshot_id"])
    assert "仅作线索" in snap["note"]


# ------------------------------------------------------------------ URL 抓取与缺口
def test_url_material_failure_keeps_status_and_allows_manual_text(store: Store) -> None:
    """验证 URL 抓取失败后保留失败状态、记录检索缺口，且允许人工补录正文。

    断言的业务含义：
      * 缺口备注写“不代表事实不存在” —— 抓不到 ≠ 事情没发生，措辞必须克制；
      * 补录文本会新建快照，旧快照状态不变 —— 快照不可变，任何补充都是新版本；
      * 材料指向最新快照 —— 后续核查默认用最新内容。
    """
    case_id, batch_id = _new_case(store)

    def failing_fetcher(url: str, timeout: int) -> dict:
        return {"status": "unreachable", "text": "", "title": "", "publisher": "",
                "publish_time": "", "error": "URLError: timed out"}

    ing = Ingestor(store, fetcher=failing_fetcher)
    res = ing.submit_material(case_id, batch_id, {"kind": "url", "url": "https://example.gov.cn/notice/1"})
    assert res["status"] == "unreachable" and "timed out" in res["error"]

    gaps = ing.retrieval_gaps(case_id)
    assert len(gaps) == 1 and gaps[0]["status"] == "unreachable"
    assert "不代表事实不存在" in gaps[0]["note"]

    # 抓取失败后补文字：生成新快照，旧快照保持不可变
    snap_before = store.get_snapshot(res["snapshot_id"])
    patched = ing.attach_manual_text(case_id, batch_id, res["material_id"], CASE_TEXT)
    assert patched["snapshot_id"] != res["snapshot_id"]
    assert store.get_snapshot(res["snapshot_id"])["status"] == snap_before["status"]
    assert len(store.list_snapshots(case_id)) == 2
    # 材料指向最新快照
    assert store.get_material(res["material_id"])["snapshot_id"] == patched["snapshot_id"]


def test_successful_url_fetch_creates_ok_snapshot(store: Store) -> None:
    """验证抓取成功时记录发布方与发布时间（双时间线与旧闻识别的输入）。

    业务含义：发布时间是判断“旧闻当新闻”的关键依据；
    来源发布方则决定信源分级与同源归组。
    """
    case_id, batch_id = _new_case(store)

    def ok_fetcher(url: str, timeout: int) -> dict:
        return {"status": "ok", "text": normalize_text(CASE_TEXT), "title": "校方通知",
                "publisher": "某高校教务处", "publish_time": "2026-10-08 09:00", "error": ""}

    ing = Ingestor(store, fetcher=ok_fetcher)
    res = ing.submit_material(case_id, batch_id, {"kind": "url", "url": "https://example.edu.cn/notice"})
    assert res["status"] == "ok" and res["paragraphs"] >= 4
    snap = store.get_snapshot(res["snapshot_id"])
    assert snap["publisher"] == "某高校教务处" and snap["publish_time"] == "2026-10-08 09:00"


def test_earliest_visible_record_wording(store: Store) -> None:
    """验证“最早记录”按发布时间选出，且措辞限定为“本次收集范围内最早可见记录”。

    业务含义：这正是“不夸大”的典型示例 —— 系统只能证明“在我看到的材料里它最早”，
    不能声称“全网首发”，limitation 里也明确说不承诺找到首发。
    """
    case_id, batch_id = _new_case(store)
    ing = Ingestor(store)
    ing.submit_material(case_id, batch_id, {"kind": "text", "title": "后发转述",
                                            "text": "转述：新生也要补课。", "publish_time": "2026-10-09 10:00"})
    ing.submit_material(case_id, batch_id, {"kind": "text", "title": "原始通知",
                                            "text": CASE_TEXT, "publish_time": "2026-10-08 09:00"})
    earliest = ing.earliest_visible_record(case_id)
    assert earliest and earliest["title"] == "原始通知"
    assert earliest["wording"] == "本次收集范围内最早可见记录"
    assert "不承诺找到全网首发" in earliest["limitation"]


# ------------------------------------------------------------------ 脱敏
def test_pii_masking_and_excerpt() -> None:
    """验证脱敏与摘要截断：手机号保留首尾、邮箱与身份证整体隐藏、长文截断加省略号。

    业务含义：对外展示材料时不能泄露当事人隐私（这不是司法取证系统），
    但又要保留足够的可辨识信息，方便判断“这是同一段话”。
    """
    raw = "联系人张三，电话13812345678，邮箱zhang@example.com，身份证110101199001011234。"
    masked = mask_pii(raw)
    assert "13812345678" not in masked and "138****78" in masked
    assert "zhang@example.com" not in masked
    assert "110101199001011234" not in masked
    excerpt = display_excerpt("正文" * 300, limit=50)
    assert len(excerpt) <= 52 and excerpt.endswith("……")


# ------------------------------------------------------------------ 统计
def test_case_stats_counts(store: Store) -> None:
    """验证案件统计口径：材料、主张、证据各自计数正确（列表页与档案摘要都依赖它）。

    注意这里的“无支持来源”也会记一条证据（judgement=absent）——
    记录“查过但没有证据”本身也是信息，不能被悄悄丢掉。
    """
    case_id, batch_id = _new_case(store)
    ing = Ingestor(store)
    ing.submit_material(case_id, batch_id, {"kind": "text", "text": CASE_TEXT})
    claim = store.add_claim(case_id, batch_id, "新生也要参加调休补课", subject="新生", action="参加")
    store.add_evidence(claim["claim_id"], case_id, batch_id, judgement="absent", reason="无支持来源")
    stats = store.case_stats(case_id)
    assert stats["materials"] == 1 and stats["claims"] == 1 and stats["evidence"] == 1
