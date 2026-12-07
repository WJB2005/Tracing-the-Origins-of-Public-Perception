"""明鉴清源 · 原文转述对照（失真识别）。

对应设计文档：围绕主体、时间、范围、数量、单位、条件和确定性比较，
第一版重点覆盖五类问题：
  1. 范围扩大（range_expand）
  2. 条件遗漏（condition_omit）
  3. 累计与新增混淆（cumulative_vs_new）
  4. 旧闻重发（old_news）
  5. 将调查中写成已确定（under_investigation_as_confirmed）

无法可靠判断时保留人工复核出口（need_human=True），不强行给出失真结论。

职责：
* 逐对比较“主张 × 单一来源”，输出五类失真提示；
* 每条提示带原文片段与转述片段，便于人工复核；
* 把提示落库，供报告与图表引用。

在调查流程中的位置：
    evidence 核对完证据 → [distortion.detect_all] 查转述失真
    → report.build_archive 汇总 → artifacts 出可视化与报告

与其他模块的关系：
* 读取 claims 的 conditions/scope 与 ingest 的快照发布时间；
* report.py 与 artifacts.py 直接展示 category 与 category_label；
* human_review_reasons 给人工复核提供理由清单。

设计取向：这里是“可疑点检测器”，不是“判决器”。所有命中都标记 need_human，
因为规则只能看出字面差异，无法理解上下文语气。
"""

from __future__ import annotations

import logging
import re
from datetime import datetime

logger = logging.getLogger("mingjian.distortion")

# 类别代码 → 中文名（报告与界面展示用）
CATEGORIES = {
    "range_expand": "范围扩大",
    "condition_omit": "条件遗漏",
    "cumulative_vs_new": "累计与新增混淆",
    "old_news": "旧闻重发",
    "under_investigation_as_confirmed": "将调查中写成已确定",
}

# 范围词：原文出现“部分/个别”，主张却写“全部”，即范围扩大
_RANGE_PARTIAL = ("部分", "个别", "少数", "某些", "一些", "个别院系", "多数")
_RANGE_ALL = ("全部", "所有", "全体", "一律", "普遍", "全都", "全校", "统统", "任何")
# 条件标记：原文有限定条件而主张没有，即条件遗漏
_CONDITION_MARKERS = ("仅限", "仅面向", "只面向", "不包括", "前提", "若", "如果", "情况下", "除外", "除…外")
# 确定性词：一边“调查中”、一边“已确认”，即把未定写成已定
_UNCERTAIN_MARKERS = ("正在调查", "调查中", "尚未确定", "尚不确定", "有待", "初步", "不排除", "未最终", "尚未公布", "待核实")
_CERTAIN_MARKERS = ("已确认", "证实", "确认", "已经承认", "承认", "属实", "确凿", "确定")
# 时效词：主张里出现“近日/最新”，但原文发布时间很旧，即旧闻重发
_RECENT_MARKERS = ("近日", "日前", "刚刚", "最新", "昨天", "今天", "突发")

# 日期解析：优先到日，其次只到年月（缺失的日默认按 1 号处理）
_DATE_RES = [
    re.compile(r"(20\d{2})\s*[-/年]\s*(\d{1,2})\s*[-/月]\s*(\d{1,2})"),
    re.compile(r"(20\d{2})\s*[-/年]\s*(\d{1,2})"),
]


def _parse_dt(value: str) -> datetime | None:
    """把时间字符串解析成 datetime（只用于新旧比较）。

    输入：任意时间字符串（快照发布时间或主张时间表述）。
    输出：datetime；解析失败返回 None。
    副作用：无。

    边界：只认 20xx 年的“年-月-日 / 年-月”，且月份夹到 1~12、
    日期夹到 1~28（避免 2 月 30 日之类直接抛异常）。精度不足时宁可保守。
    """
    text = str(value or "").strip()
    if not text:
        return None
    for pattern in _DATE_RES:
        m = pattern.search(text)
        if m:
            groups = m.groups()
            year = int(groups[0])
            month = int(groups[1]) if len(groups) > 1 else 1
            day = int(groups[2]) if len(groups) > 2 else 1
            try:
                return datetime(year, max(1, min(month, 12)), max(1, min(day, 28)))
            except ValueError:
                # 年份等取值异常时放弃解析，交由调用方按“未知”处理
                return None
    return None


def _quote_for(source_text: str, keywords: tuple[str, ...], width: int = 80) -> str:
    """截取命中关键词附近的一段原文，作为失真提示的“原文依据”。

    输入：原文、关键词表、片段长度。
    输出：约 width 字的原文片段；关键词都没命中时返回开头 width 字。
    副作用：无。

    为什么要带原文片段：提示必须可复核，读者能立刻看到“原文到底怎么写的”。
    """
    for word in keywords:
        idx = source_text.find(word)
        if idx >= 0:
            start = max(0, idx - width // 2)
            return source_text[start:start + width].strip()
    return source_text[:width].strip()


def detect_range_expand(claim: dict, source_text: str) -> dict | None:
    """检测“范围扩大”：原文限部分对象，转述说成全部。

    输入：主张、来源正文。
    输出：提示字典；未命中返回 None。
    副作用：无。命中只代表“字面可疑”，仍需人工看上下文。
    """
    claim_text = claim.get("text", "")
    # 主张侧必须出现“全部/所有”类词（或要素里 scope=全部）
    if any(word in claim_text for word in _RANGE_ALL) or str(claim.get("scope") or "") == "全部":
        # 原文侧必须出现“部分/个别”类限定词，两者并存才构成夸大
        if any(word in source_text for word in _RANGE_PARTIAL):
            return {
                "category": "range_expand",
                "detail": "原文限定为部分对象，转述中扩大为全部/所有。",
                "source_quote": _quote_for(source_text, _RANGE_PARTIAL),
                "claimed_text": claim_text,
                "severity": "high",
                "confidence": 0.75,
            }
    return None


def detect_condition_omit(claim: dict, source_text: str) -> dict | None:
    """检测“条件遗漏”：原文有前提条件，转述里没体现。

    输入：主张、来源正文。
    输出：提示字典；未命中返回 None。
    副作用：无。

    判定：原文含条件标记，且主张既没有 conditions 要素、正文里也没有条件词。
    """
    if any(marker in source_text for marker in _CONDITION_MARKERS):
        claim_text = claim.get("text", "")
        claim_has_condition = bool(str(claim.get("conditions") or "").strip()) or any(
            marker in claim_text for marker in _CONDITION_MARKERS
        )
        if not claim_has_condition:
            return {
                "category": "condition_omit",
                "detail": "原文带有前提条件（如适用对象/范围限制），转述中未体现该条件。",
                "source_quote": _quote_for(source_text, _CONDITION_MARKERS),
                "claimed_text": claim_text,
                "severity": "high",
                "confidence": 0.7,
            }
    return None


def _number_after(text: str, label: str) -> str | None:
    """取某个标签词后面紧跟的数字（允许中间隔 ≤6 个非数字字符）。

    输入：原文、标签词（如“累计”“新增”）。
    输出：数字字符串；找不到返回 None。
    副作用：无。

    边界：只取第一个数字，“累计报告相关病例 10 例”会取到 10。
    """
    m = re.search(re.escape(label) + r"[^0-9]{0,6}(\d+(?:\.\d+)?)", text)
    return m.group(1) if m else None


def detect_cumulative_vs_new(claim: dict, source_text: str) -> dict | None:
    """检测“累计与新增混淆”：原文区分两个口径，转述把数字张冠李戴。

    输入：主张、来源正文。
    输出：提示字典；未命中返回 None。
    副作用：无。

    判定：原文同时出现“累计”和“新增”且数值不同；主张提到其中一个口径，
    却使用了另一个口径的数字。
    """
    has_cumulative = any(w in source_text for w in ("累计", "累积"))
    has_new = "新增" in source_text
    # 原文没同时出现两个口径，就无从判断是否混淆
    if not (has_cumulative and has_new):
        return None
    cumulative = _number_after(source_text, "累计") or _number_after(source_text, "累积")
    new_value = _number_after(source_text, "新增")
    if not cumulative or not new_value or cumulative == new_value:
        return None
    claim_text = claim.get("text", "")
    claim_nums = set(re.findall(r"\d+(?:\.\d+)?", claim_text))
    # 交叉错位：说“累计”却用新增值，或说“新增”却用累计值
    mismatch = (
        ("累计" in claim_text and cumulative not in claim_nums and new_value in claim_nums)
        or ("新增" in claim_text and new_value not in claim_nums and cumulative in claim_nums)
    )
    if mismatch:
        return {
            "category": "cumulative_vs_new",
            "detail": f"原文区分累计（{cumulative}）与新增（{new_value}），转述中两者口径混用。",
            "source_quote": _quote_for(source_text, ("累计", "新增")),
            "claimed_text": claim_text,
            "severity": "medium",
            "confidence": 0.6,
        }
    return None


def detect_old_news(claim: dict, snapshot: dict, now: datetime | None = None) -> dict | None:
    """检测“旧闻重发”：原文发布时间很旧，转述却用“近日/最新”。

    输入：主张、快照信息、可注入的“当前时间”（便于测试确定性）。
    输出：提示字典；未命中返回 None。
    副作用：无（now 未提供时会读取系统时间）。

    判定：主张含时效词；原文发布时间早于参照时间 365 天以上。
    注意：这只是“可能是旧闻”的提示，不排除原文近期被再次报道。
    """
    publish = _parse_dt(snapshot.get("publish_time", ""))
    claim_text = claim.get("text", "")
    # 缺发布时间或主张没有时效表述，都无从判断“旧闻”
    if not publish:
        return None
    if not any(word in claim_text for word in _RECENT_MARKERS):
        return None
    # 参照时间优先用主张自带的 time_ref，其次用注入的 now，最后用系统时间
    reference = _parse_dt(claim.get("time_ref", "")) or now or datetime.now()
    days = (reference - publish).days
    if days >= 365:
        return {
            "category": "old_news",
            "detail": f"原文发布于 {publish.date()}，转述使用“{'、'.join(w for w in _RECENT_MARKERS if w in claim_text)}”等时效表述，间隔约 {days // 30} 个月。",
            "source_quote": f"发布时间：{snapshot.get('publish_time')}",
            "claimed_text": claim_text,
            "severity": "high",
            "confidence": 0.65,
        }
    return None


def detect_uncertain_as_certain(claim: dict, source_text: str) -> dict | None:
    """检测“将调查中写成已确定”：原文说在调查，转述说已确认。

    输入：主张、来源正文。
    输出：提示字典；未命中返回 None。
    副作用：无。

    判定：原文含不确定标记，主张含确定标记。两者只要字面同时出现就提示，
    是否真的“改写过度”需要人工结合上下文判断（因此 need_human=True）。
    """
    uncertain = [w for w in _UNCERTAIN_MARKERS if w in source_text]
    certain = [w for w in _CERTAIN_MARKERS if w in claim.get("text", "")]
    if uncertain and certain:
        return {
            "category": "under_investigation_as_confirmed",
            "detail": f"原文为调查中表述（{'、'.join(uncertain[:3])}），转述使用了确定表述（{'、'.join(certain[:3])}）。",
            "source_quote": _quote_for(source_text, tuple(uncertain)),
            "claimed_text": claim.get("text", ""),
            "severity": "high",
            "confidence": 0.7,
        }
    return None


def detect_for_pair(claim: dict, source_text: str, snapshot: dict, now: datetime | None = None) -> list[dict]:
    """对「主张 × 单条来源」执行五类失真检查。

    输入：主张、来源正文、快照信息、参照时间。
    输出：命中的提示列表（可能为空）。
    副作用：无。

    为什么逐个 try/except：单个检测器异常不应拖垮其它检测器，更不应中断调查；
    异常只记日志并跳过。
    """
    findings: list[dict] = []
    for detector in (
        lambda: detect_range_expand(claim, source_text),
        lambda: detect_condition_omit(claim, source_text),
        lambda: detect_cumulative_vs_new(claim, source_text),
        lambda: detect_old_news(claim, snapshot, now=now),
        lambda: detect_uncertain_as_certain(claim, source_text),
    ):
        try:
            result = detector()
        except Exception:  # noqa: BLE001
            logger.warning("失真检查异常", exc_info=True)
            continue
        if result:
            # 所有命中都强制进入人工复核，不把规则结果当最终结论
            result["need_human"] = True
            findings.append(result)
    return findings


def detect_all(store, case_id: str, batch_id: str, claims: list[dict], now: datetime | None = None) -> dict:
    """对全部主张与证据来源做失真检查并落库。

    输入：store、案件/批次编号、主张列表、参照时间。
    输出：{count, categories, findings}。
    副作用：写入 distortions 表。

    遍历范围：只检查“已登记为证据的来源”，保证失真提示都能对应到原文，
    避免对没有证据关系的材料凭空比较。
    """
    findings: list[dict] = []
    for claim in claims:
        evidence = store.list_evidence(case_id, claim_id=claim["claim_id"])
        for ev in evidence:
            snapshot = store.get_snapshot(ev["snapshot_id"])
            # 快照缺失或正文为空时跳过（状态已由 ingest 记录为追溯缺口）
            if not snapshot:
                continue
            source_text = store.load_snapshot_text(ev["snapshot_id"])
            if not source_text:
                continue
            for found in detect_for_pair(claim, source_text, snapshot, now=now):
                record = store.add_distortion(
                    case_id, batch_id, claim["claim_id"], found["category"], found["detail"],
                    source_quote=found.get("source_quote", ""),
                    claimed_text=found.get("claimed_text", ""),
                    severity=found.get("severity", "medium"),
                    need_human=found.get("need_human", True),
                )
                # confidence 只在本次返回结果里附带，不单独落库字段
                record["confidence"] = found.get("confidence", 0.5)
                findings.append(record)
    return {
        "count": len(findings),
        "categories": sorted({f["category"] for f in findings}),
        "findings": findings,
    }


def human_review_reasons(claim: dict, findings: list[dict]) -> list[str]:
    """人工复核出口：无法可靠判断或缺要素时，不强行下结论。

    输入：主张、该主张的失真提示列表。
    输出：人类可读的复核理由列表（可能为空）。
    副作用：无。

    设计意图：宁可输出“需要人工确认”，也不在信息不足时给出确定结论。
    """
    reasons: list[str] = []
    if findings:
        # 按中文类别名汇总，避免界面出现英文代码
        reasons.append("检测到转述失真：" + "、".join(sorted({CATEGORIES.get(f["category"], f["category"]) for f in findings})))
    missing = [k for k in ("time_ref", "place", "quantity", "scope") if not str(claim.get(k) or "").strip()]
    if missing:
        reasons.append("主张要素不完整（" + "、".join(missing) + "），需要人工确认适用范围")
    if not claim.get("_has_source_time"):
        reasons.append("部分来源缺少发布时间，无法判断时效与新旧")
    return reasons
