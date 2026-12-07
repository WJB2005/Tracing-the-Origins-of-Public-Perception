"""明鉴清源 · 原文取证与证据核对。

对应设计文档：
* 证据记录包括 snapshot_id、paragraph_id、start、end、quote；
  **程序**检查编号属于当前案件、偏移没有越界且切片文字等于引文；
* 通过位置检查后，核查员仍需查看上下文，判断是否支持该主张及其时间、范围和条件；
* 判断呈现：支持 / 反驳 / 失真 / 缺证 / 冲突；
* 独立性按**具体主张**分析：同一文章内的独立采访与转载部分来源关系可能不同；
* 摘要只作线索，不能被当作原始证据。

职责：
* verify_quote：五元组位置校验（纯程序、不依赖模型）；
* locate_quote：把模型给出的引文反向定位到段落偏移；
* judge_evidence：位置校验 + 上下文语义判断 + 权重；
* independence_for_claim：按主张合并来源簇，算独立证据数；
* claim_conclusion：汇总结论（保留不确定性，不给真假二选一）。

在调查流程中的位置：
    provenance 建好关系 → [evidence.judge_evidence] 逐条核对
    → evidence.claim_conclusion 汇总 → distortion 查转述 → report 出档案

与其他模块的关系：
* 依赖 ingest 的段落偏移与 normalize_for_compare；
* 复用 provenance 的“确定关系才合并”口径（此处内联并查集）；
* report.py 直接用 claim_conclusion / independence_for_claim 的结果；
* artifacts.evidence_matrix_svg 依赖每条证据的 judgement 与 quote_ok。

为什么“规则校验”在前、“模型判断”在后：位置校验是确定性的、可复算的，
必须由程序完成；模型只能解释上下文的支持/反驳关系。两者分开，才能解释
一份报告里的每条结论到底来自“事实”还是“判断”。
"""

from __future__ import annotations

import logging
import re
from typing import Any

from .ingest import normalize_for_compare

logger = logging.getLogger("mingjian.evidence")

# 五种判断结果：支持/反驳/失真/缺证/冲突
JUDGEMENTS = ("support", "refute", "distort", "absent", "conflict")

# 语义线索词：只作为“上下文提示”，不是最终裁决，权重也有限
_NEGATION = ("没有", "并未", "未", "不是", "并非", "不实", "谣言", "辟谣", "否认", "尚未", "不可能", "不属实", "假的")
_CONFIRM = ("已确认", "证实", "确认", "已经承认", "承认", "属实", "确有其事")
_UNCERTAIN = ("正在调查", "调查中", "尚未确定", "有待", "初步", "不排除", "未最终", "尚未公布", "待核实")
_SUPPORT_HINTS = ("通报", "说明", "公告", "通知", "回应", "发布")


def verify_quote(
    store,
    case_id: str,
    snapshot_id: str,
    paragraph_id: str,
    start: int,
    end: int,
    quote: str,
) -> dict[str, Any]:
    """五元组定位校验（程序检查，不依赖模型）。

    输入：案件编号、快照编号、段落编号、起止偏移、引文。
    输出：{ok, reason, note, slice}；任何一项不通过都返回 ok=False 并给出原因。
    副作用：只读。

    检查顺序（先便宜后昂贵、先粗后细）：
        1. 快照存在且属于当前案件（防止跨案引用）
        2. 偏移合法且不越界
        3. 段落存在，且引文不跨段（保证“段内定位”的语义）
        4. 正文切片（空白归一化后）必须与引文完全一致

    为什么必须绑定字符偏移：只存“引文”的话，原文一旦被改写或版本变化，
    就无法证明这句话真的来自这份快照；偏移让证据可复算、可复核。
    """
    # 1) 快照必须存在，且属于当前案件——跨案引用会让证据链断裂
    snapshot = store.get_snapshot(snapshot_id)
    if not snapshot:
        return {"ok": False, "reason": "snapshot_not_found", "note": "来源编号不存在"}
    if snapshot.get("case_id") != case_id:
        return {"ok": False, "reason": "not_in_case", "note": "来源编号不属于当前案件"}

    text = store.load_snapshot_text(snapshot_id)
    # 2) 偏移必须是正区间且不超出正文
    if start is None or end is None or int(start) < 0 or int(end) <= int(start):
        return {"ok": False, "reason": "bad_range", "note": "偏移范围非法"}
    if int(end) > len(text):
        return {"ok": False, "reason": "out_of_range", "note": f"偏移越界（正文长度 {len(text)}）"}

    # 3) 段落编号必须存在，且引文完全落在该段落内
    paragraph = store.get_paragraph(snapshot_id, paragraph_id)
    if not paragraph:
        return {"ok": False, "reason": "no_paragraph", "note": "段落编号不存在"}
    if not (int(paragraph["start"]) <= int(start) and int(end) <= int(paragraph["end"])):
        return {"ok": False, "reason": "cross_paragraph", "note": "引文跨越了段落边界"}

    # 4) 切片与引文比对：只容忍空白差异，其他任何改写都算不通过
    slice_text = text[int(start):int(end)]
    if normalize_for_compare(slice_text) != normalize_for_compare(quote):
        return {
            "ok": False,
            "reason": "quote_mismatch",
            "note": "切片文字与引文不一致（可能被改写或截断）",
            "slice": slice_text[:120],
        }
    return {"ok": True, "reason": "ok", "note": "位置校验通过", "slice": slice_text}


def locate_quote(store, case_id: str, snapshot_id: str, quote: str) -> dict[str, Any] | None:
    """在快照中定位引文（用于模型给出的引文未带偏移时补齐五元组）。

    输入：案件/快照编号、待定位引文。
    输出：{paragraph_id, start, end}；定位不到时返回 None。
    副作用：只读。

    边界：先做空白归一化再查找，找到后再按“归一化后的位置”近似映射回原文，
    因此当段落内含大量空白时，start/end 只是近似值，仍要再过一遍 verify_quote。
    """
    snapshot = store.get_snapshot(snapshot_id)
    if not snapshot or snapshot.get("case_id") != case_id:
        return None
    target = normalize_for_compare(quote)
    if not target:
        return None
    for paragraph in store.list_paragraphs(snapshot_id):
        # 先在“归一化文本”里判断是否包含，再回到原文找偏移
        if target in normalize_for_compare(paragraph["text"]):
            raw = paragraph["text"]
            # 在段落内用空白折叠后的位置近似映射回原文
            probe = re.sub(r"\s+", " ", raw)
            idx = probe.find(target)
            if idx < 0:
                continue
            start = paragraph["start"] + idx
            end = start + len(target)
            return {"paragraph_id": paragraph["paragraph_id"], "start": start, "end": end}
    return None


def _contains_any(text: str, words: tuple[str, ...]) -> list[str]:
    """返回 text 中出现的线索词列表（按词表顺序）。

    输入：待检查文本、线索词元组。
    输出：命中的词列表。
    副作用：无。

    只做“是否出现”的字面匹配，不做否定/语境消歧——这是有意的保守设计：
    命中只作为提示，最终判断仍要人看上下文。
    """
    return [w for w in words if w in text]


def judge_evidence(
    store,
    case_id: str,
    claim: dict,
    snapshot_id: str,
    paragraph_id: str = "",
    start: int = -1,
    end: int = -1,
    quote: str = "",
    llm: Any | None = None,
) -> dict[str, Any]:
    """证据核对：位置校验 + 语义判断（规则为主，模型可选增强）。

    输入：案件编号、主张、快照编号，以及可选的段落/偏移/引文。
    输出：{judgement, reason, quote_ok, verify_note, paragraph_id, start, end,
    weight, abstract_only, context_window}。
    副作用：只读（llm 参数目前仅作接口占位，不在此处发请求）。
    流程位置：每条「主张 × 来源」都要跑一次，结果供结论汇总与矩阵图使用。

    判定优先级（从上到下，命中即停）：
        位置校验失败 → absent（不能当依据）
        出现否定/澄清 → refute
        “已确认”与“尚未确定”并存 → conflict
        数字完全对不上 → conflict
        只有“调查中”表述 → distort（把调查中写成已确定）
        数量口径不一致 → distort
        有确认/通报类表述 → support
        其余 → absent（原文没说，不等于原文否定）
    """
    # 缺偏移时先尝试用引文反查位置；定位不到就无法把它当作证据
    adjusted = {"paragraph_id": paragraph_id, "start": start, "end": end}
    if not paragraph_id or start < 0 or end < 0:
        located = locate_quote(store, case_id, snapshot_id, quote)
        if located:
            adjusted.update(located)
        else:
            return {
                "judgement": "absent",
                "reason": "无法在原文中定位该引文，不能作为依据",
                "quote_ok": False,
                "verify_note": "定位失败",
                "paragraph_id": "", "start": -1, "end": -1,
                "weight": 0.0, "abstract_only": False,
            }

    # 程序校验在前：位置不通过，后面的语义判断都没有意义
    check = verify_quote(store, case_id, snapshot_id, adjusted["paragraph_id"],
                         adjusted["start"], adjusted["end"], quote)
    snapshot = store.get_snapshot(snapshot_id) or {}
    abstract_only = snapshot.get("status") == "abstract"
    context = store.load_snapshot_text(snapshot_id)
    # 取引文前后各 200 字的上下文窗口：判断范围/条件/确定性必须看上下文
    window = context[max(0, int(adjusted["start"]) - 200): int(adjusted["end"]) + 200]
    quote_text = quote or window

    # 上下文线索词（仅提示，不单独决定结论）
    negations = _contains_any(window, _NEGATION)
    confirms = _contains_any(window, _CONFIRM)
    uncertain = _contains_any(window, _UNCERTAIN)

    # 数量比对：主张里的数字集合 vs 引文里的数字集合
    claim_qty = str(claim.get("quantity") or "")
    claim_nums = set(re.findall(r"\d+(?:\.\d+)?", claim.get("text", "")))
    quote_nums = set(re.findall(r"\d+(?:\.\d+)?", quote_text))

    # 分支判断：顺序即优先级，越靠前越保守
    if not check["ok"] and check["reason"] != "ok":
        judgement, reason = "absent", f"位置校验未通过：{check['note']}"
    elif negations and not uncertain:
        # 明确否认/辟谣，且没有“调查中”的模糊语气 → 反驳
        judgement = "refute"
        reason = f"原文出现否定/澄清表述：{'、'.join(negations[:3])}"
    elif uncertain and confirms:
        # 同一上下文里既说“已确认”又说“尚未确定” → 冲突，不能二选一
        judgement = "conflict"
        reason = "原文同时包含'已确认'与'尚未确定'类表述，存在冲突"
    elif claim_nums and quote_nums and claim_nums.isdisjoint(quote_nums):
        # 两边的数字完全没有交集 → 大概率口径不同或转述错误
        judgement = "conflict"
        reason = "原文数字与主张数字不一致（口径可能不同）"
    elif uncertain and not confirms:
        # 原文只是“调查中”，主张却当确定事实 → 失真
        judgement = "distort"
        reason = f"原文为调查中表述（{'、'.join(uncertain[:2])}），不能作为确定结论的依据"
    elif claim_qty and claim_qty.replace(" ", "") not in quote_text.replace(" ", "") and claim_nums & quote_nums:
        # 数字有交集但完整数量说法对不上（如“累计 10 例”当成“新增 10 例”）
        judgement = "distort"
        reason = "原文数量口径与主张表述不一致"
    elif confirms or _contains_any(window, _SUPPORT_HINTS):
        # 有确认表述或通报/公告类来源 → 支持
        judgement = "support"
        reason = "原文上下文支持该主张" + ("（含官方通报类表述）" if _contains_any(window, _SUPPORT_HINTS) else "")
    else:
        # 原文既没支持也没反驳：这是“缺证”，不是“证伪”
        judgement = "absent"
        reason = "原文未提供支持或反驳该主张的依据"

    # 权重：位置可信 + 判断力度 + 来源状态 + 是否有发布时间，逐项累加
    weight = 0.0
    if check["ok"]:
        weight += 0.4
    if judgement == "support":
        weight += 0.3
    elif judgement in ("refute", "distort", "conflict"):
        weight += 0.2
    if snapshot.get("status") == "ok":
        weight += 0.2
    if snapshot.get("publish_time"):
        weight += 0.1
    # 摘要/转述不能当原始证据：无论前面得分多高，权重上限 0.3
    if abstract_only:
        weight = min(weight, 0.3)
        reason += "；该来源为摘要/转述，仅作线索，不能作为原始证据"

    return {
        "judgement": judgement,
        "reason": reason,
        "quote_ok": bool(check["ok"]),
        "verify_note": check["note"],
        "paragraph_id": adjusted["paragraph_id"],
        "start": int(adjusted["start"]),
        "end": int(adjusted["end"]),
        "weight": round(min(weight, 1.0), 2),
        "abstract_only": abstract_only,
        "context_window": window[:300],
    }


# ------------------------------------------------------------------ #
# 独立性：材料条数 ≠ 独立证据
# ------------------------------------------------------------------ #
def _union_find_merge(parent: dict[str, str], a: str, b: str) -> None:
    """并查集合并两个节点（把 b 的根挂到 a 的根下）。

    输入：父指针字典、两个节点。
    输出：无；原地修改 parent。
    """
    ra, rb = _find(parent, a), _find(parent, b)
    if ra != rb:
        parent[rb] = ra


def _find(parent: dict[str, str], node: str) -> str:
    """并查集查找根节点，带路径压缩。

    输入：父指针字典、节点。
    输出：该节点所在集合的根。
    副作用：会压缩路径，但结果不变。
    """
    parent.setdefault(node, node)
    while parent[node] != node:
        parent[node] = parent[parent[node]]
        node = parent[node]
    return node


def independence_for_claim(store, case_id: str, claim_id: str) -> dict[str, Any]:
    """按主张分析独立性：确定关系（转载/引用/链接）合并为同一来源簇。

    输入：store、案件编号、主张编号。
    输出：{claim_id, evidence_count, independent_clusters, confirmed_edges,
    candidate_pairs, clusters, limitation}。
    副作用：只读。

    为什么要按“具体主张”而不是整个案件统计：同一篇文章里，独立采访得到的
    段落与转载来的段落，独立性并不相同；只有针对某条主张的举证集合，
    “独立来源数”才有意义。
    """
    evidence = store.list_evidence(case_id, claim_id=claim_id)
    relations = store.list_relations(case_id)
    parent: dict[str, str] = {}
    confirmed_edges = 0
    # 只用确定关系合并；候选同源不参与合并，避免把独立来源误算成一个
    for rel in relations:
        if rel["kind"] in ("repost", "quote", "link"):
            _union_find_merge(parent, rel["from_snapshot"], rel["to_snapshot"])
            confirmed_edges += 1

    clusters: dict[str, list[dict]] = {}
    for ev in evidence:
        # 没有快照编号的证据归入 unknown 簇，单独计一组
        root = _find(parent, ev["snapshot_id"]) if ev["snapshot_id"] else "unknown"
        clusters.setdefault(root, []).append(ev)

    candidates = [r for r in relations if r["kind"] == "candidate_same_source"]
    return {
        "claim_id": claim_id,
        "evidence_count": len(evidence),
        "independent_clusters": len(clusters),
        "confirmed_edges": confirmed_edges,
        "candidate_pairs": len(candidates),
        "clusters": [
            {
                "cluster_id": f"E{i + 1}",
                "snapshots": sorted({e["snapshot_id"] for e in evs}),
                "evidence_ids": [e["evidence_id"] for e in evs],
            }
            for i, (_root, evs) in enumerate(clusters.items())
        ],
        "limitation": (
            "独立来源数按已确认的转载/引用关系合并计算；疑似同源候选未合并，"
            "仅作提示，不构成确定传播边。"
        ),
    }


def claim_conclusion(store, case_id: str, claim: dict) -> dict[str, Any]:
    """按主张汇总结论（保留不确定性，不给真假二选一）。

    输入：store、案件编号、主张（字典或编号）。
    输出：{claim_id, status, detail, limitation, independent_clusters, counts}。
    副作用：只读（内部会计算一次独立性）。

    状态口径（从强到弱）：存在冲突 / 存在反驳 / 存在冲突（数字）/ 转述失真 /
    得到多源支持 / 有单一依据支持 / 证据不足。

    为什么不做“真/假”二选一：
    * 没有找到支持证据 ≠ 证明说法错误，可能只是材料没收集到；
    * 多条材料也可能同源，数量多不代表证据强；
    * 所以输出“证据状态 + 限制”，把判断留给读者和人工复核。
    """
    claim_id = claim["claim_id"] if isinstance(claim, dict) else str(claim)
    evidence = store.list_evidence(case_id, claim_id=claim_id)
    # 没有任何证据时直接给“证据不足”，并显式说明这不等于“已证伪”
    if not evidence:
        return {
            "claim_id": claim_id,
            "status": "证据不足",
            "detail": "目前材料中没有可用于该主张的依据。",
            "limitation": "没有找到支持证据，不等于已有证据证明该说法错误。",
            "independent_clusters": 0,
        }

    independence = independence_for_claim(store, case_id, claim_id)
    # 只有通过位置校验的证据才参与结论计数
    verified = [e for e in evidence if e["quote_ok"]]
    supports = [e for e in verified if e["judgement"] == "support"]
    refutes = [e for e in verified if e["judgement"] == "refute"]
    distorts = [e for e in verified if e["judgement"] == "distort"]
    conflicts = [e for e in verified if e["judgement"] == "conflict"]
    clusters = independence["independent_clusters"]

    # 判断顺序：冲突 > 反驳 > 数字冲突 > 失真 > 多源支持 > 单一支持 > 不足
    if refutes and supports:
        status, detail = "存在冲突", f"{len(supports)} 条支持、{len(refutes)} 条反驳，需要人工判断。"
    elif refutes:
        status, detail = "存在反驳", f"{len(refutes)} 条原文依据与主张相反（含否定/澄清表述）。"
    elif conflicts:
        status, detail = "存在冲突", f"{len(conflicts)} 条依据与主张在数字或口径上不一致。"
    elif distorts:
        status, detail = "转述失真", f"{len(distorts)} 条原文与主张存在范围、条件或确定性差异。"
    elif supports and clusters >= 2:
        status, detail = "得到多源支持", f"{len(supports)} 条依据，来自 {clusters} 个独立来源簇。"
    elif supports:
        status, detail = "有单一依据支持", f"{len(supports)} 条依据，但均来自同一来源簇，独立依据不足。"
    else:
        status, detail = "证据不足", "现有材料无法确认或反驳该主张。"

    return {
        "claim_id": claim_id,
        "status": status,
        "detail": detail,
        "limitation": "结论仅覆盖本次收集范围内的材料；材料数量不等于独立证据数量。",
        "independent_clusters": clusters,
        "counts": {
            "support": len(supports), "refute": len(refutes),
            "distort": len(distorts), "conflict": len(conflicts),
            "total": len(evidence), "verified": len(verified),
        },
    }
