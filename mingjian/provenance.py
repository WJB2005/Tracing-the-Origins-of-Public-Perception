"""明鉴清源 · 出处与引用追踪。

对应设计文档：
* 优先依据「转载自」、正文链接与明确引述建立**确定**出处关系；
* 文本相似度**仅**用于提出「疑似同源」候选，不建立确定传播边；
* 仅有相似度或时间先后时不建立确定传播边；
* 保留追溯限制（不推断全网首发）。

职责：
* 对两两快照做双向探测，判断“谁引用了谁”，建立确定/候选关系；
* 把确定关系合并成“来源簇”，为 evidence.py 计算独立证据数；
* 汇总出处概况，并显式输出追溯限制。

在调查流程中的位置：
    ingest 存好快照 → [provenance.build_relations] 建关系
    → provenance.same_source_groups 合并来源簇 → evidence 判独立性 → report 出档案

与其他模块的关系：
* 依赖 ingest.normalize_for_compare 做引文比对前的空白归一化；
* evidence.independence_for_claim 复用同样的“确定关系才合并”的口径；
* artifacts.relation_graph_svg 直接渲染本模块写入的 relations。

核心理念：材料条数 ≠ 独立证据数量。多家媒体转载同一篇通稿，只是同一个
来源被复制了多次；只有确认了转载/引述关系，才把它们合并成一个来源簇。
"""

from __future__ import annotations

import logging
import re
from difflib import SequenceMatcher
from typing import Any

from .ingest import normalize_for_compare

logger = logging.getLogger("mingjian.provenance")

# 只有这三类被视为“确定关系”；candidate_same_source 只是提示
CONFIRMED_KINDS = ("repost", "quote", "link")
CANDIDATE_KIND = "candidate_same_source"

# 转载标注词：出现这些词说明作者自己声明了来源
_REPOST_MARKERS = ("转载自", "转自", "来源：", "来源:", "据…报道", "综合报道", "编译自", "引用自")
# 引述标记：成对引号与“某某称”类表述，用于识别大段原文引用
_QUOTE_MARKERS = ("“", "”", "「", "」", "原文称", "通报称", "通知称", "称：“")
# 正文中的链接：可据此建立“上游链接”关系
_URL_RE = re.compile(r"https?://[^\s，。；)）\"'<>]+")


def shingles(text: str, n: int = 5) -> set[str]:
    """把文本切成字符 n-gram 集合（默认 5 字）。

    输入：文本、n。
    输出：n-gram 集合；文本短于 n 时返回整串（或空集）。
    副作用：无。先去掉所有空白，避免换行影响相似度。
    """
    clean = re.sub(r"\s+", "", text or "")
    if len(clean) < n:
        return {clean} if clean else set()
    return {clean[i:i + n] for i in range(len(clean) - n + 1)}


def similarity(a: str, b: str) -> float:
    """字符 5-gram Jaccard 相似度（稳定、无需模型）。

    输入：两段文本。
    输出：0~1 的相似度；任一方为空时返回 0。
    副作用：无。

    为什么用 Jaccard 而不是编辑距离：它只看“共同片段占比”，对插入删除
    相对稳健，也不会像朴素编辑距离那样把长文短文的局部相同算成高相似。
    """
    sa, sb = shingles(a), shingles(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def longest_common_run(a: str, b: str) -> int:
    """最长公共连续片段长度（用于识别明确引述）。

    输入：两段文本。
    输出：最长公共连续子串的字符数；任一为空时为 0。
    副作用：无。

    用途：相似度低但存在很长的逐字相同片段，通常意味着“整段引述”，
    这与“改写转述”性质不同，值得单独建立确定关系。
    """
    if not a or not b:
        return 0
    matcher = SequenceMatcher(None, a, b, autojunk=False)
    match = matcher.find_longest_match(0, len(a), 0, len(b))
    return match.size


def _marker_contexts(text: str, markers: tuple[str, ...], width: int = 60) -> list[str]:
    """取出每个标记词前后各 width 字的上下文窗口。

    输入：正文、标记词元组、窗口半宽。
    输出：上下文片段列表。
    副作用：无。

    之所以要上下文：光看到“转载自”还不够，必须看到它指向哪家媒体/哪篇标题，
    才能确认这条关系确实指向目标材料，而不是指向第三篇文章。
    """
    contexts: list[str] = []
    for marker in markers:
        start = 0
        # 同一标记可能多次出现，逐个向后扫描
        while True:
            idx = text.find(marker, start)
            if idx < 0:
                break
            contexts.append(text[max(0, idx - width): idx + width])
            start = idx + len(marker)
    return contexts


def _identifies(target: dict, contexts: list[str]) -> bool:
    """判断转载/来源标注是否指向该上游材料（标题关键词或发布者）。

    输入：上游材料信息、标注上下文片段列表。
    输出：是否指向该材料。
    副作用：无。

    规则：发布者名（≥3 字）出现，或标题中长度 ≥4 的片段出现，即视为指向。
    短词（如“通报”“通知”）不参与匹配，避免到处都是“误命中”。
    """
    publisher = normalize_for_compare(target.get("publisher", ""))
    if len(publisher) >= 3 and any(publisher in ctx for ctx in contexts):
        return True
    title = normalize_for_compare(target.get("title", ""))
    keys = [t for t in re.split(r"[，。；、\s（）()\[【】]", title) if len(t) >= 4]
    return any(any(key in ctx for key in keys) for ctx in contexts)


def _explicit_signals(source_text: str, target: dict) -> list[str]:
    """只有在标注确实指向该上游材料时才建立确定关系。

    输入：来源正文、目标材料信息。
    输出：命中的依据说明列表（空列表表示没有确定信号）。
    副作用：无。
    """
    basis: list[str] = []
    target_url = (target.get("url") or "").rstrip("/")
    # 信号一：来源正文里直接出现上游链接
    if target_url and target_url in source_text:
        basis.append("正文包含上游链接")
    # 信号二：转载标注的上下文确实指向上游材料
    contexts = _marker_contexts(source_text, _REPOST_MARKERS)
    if contexts and _identifies(target, contexts):
        basis.append("来源标注指向该材料")
    return basis


def _later(a: dict, b: dict) -> tuple[dict, dict]:
    """返回 (较晚, 较早)，时间未知时按传入顺序。

    输入：两份快照信息。
    输出：二元组（较晚者, 较早者）。
    副作用：无。

    注意：这里只用于给“同一句话被双方互相引述”这类对称情况定方向，
    时间先后本身不能建立传播边——晚发不等于转载，早发也不等于首发。
    """
    ta, tb = (a.get("publish_time") or "").strip(), (b.get("publish_time") or "").strip()
    if ta and tb and tb > ta:
        return b, a
    return a, b


def build_relations(
    store,
    case_id: str,
    batch_id: str,
    similarity_threshold: float = 0.55,
    min_common_run: int = 24,
    min_run_similarity: float = 0.3,
) -> list[dict]:
    """构建出处关系（确定关系优先，相似度只给候选；每对材料最多一条关系）。

    输入：store、案件/批次编号、相似度阈值、最长公共片段阈值。
    输出：本次新建的关系记录列表。
    副作用：写入 relations 表。

    判定顺序（先强后弱，命中即停）：
        1) 明确的转载标注/上游链接 → repost（确定）
        2) 长片段逐字相同 + 引述标记 → quote（确定）
        3) 相似度够高 → candidate_same_source（仅候选，不断言传播方向）
    每条边都带 basis（依据），让读者能自己复核“为什么这样连”。
    """
    snapshots = [s for s in store.list_snapshots(case_id) if s["snapshot_id"]]
    texts = {s["snapshot_id"]: store.load_snapshot_text(s["snapshot_id"]) for s in snapshots}
    relations: list[dict] = []
    seen_pairs: set[tuple[str, str]] = set()
    # 两两组合遍历：n 不大（受 max_sources 限制），代价可接受
    for i, first in enumerate(snapshots):
        for second in snapshots[i + 1:]:
            a_id, b_id = first["snapshot_id"], second["snapshot_id"]
            pair = tuple(sorted((a_id, b_id)))
            if pair in seen_pairs:
                continue
            flat_a = normalize_for_compare(texts[a_id])
            flat_b = normalize_for_compare(texts[b_id])
            # 抓取失败/空正文的材料无法比较，直接跳过（其状态已由 ingest 保留）
            if not flat_a or not flat_b:
                continue

            later, earlier = _later(first, second)
            # 双向探测：谁的文字里出现了指向对方的引用信号，边就从谁指向对方
            basis_a = _explicit_signals(flat_a, second)   # a 引用了 b
            basis_b = _explicit_signals(flat_b, first)    # b 引用了 a
            if basis_a or basis_b:
                # 只有单向信号时方向明确；双向都命中时退化为“晚→早”的保守方向
                if basis_a and not basis_b:
                    src, dst, basis = a_id, b_id, basis_a
                elif basis_b and not basis_a:
                    src, dst, basis = b_id, a_id, basis_b
                else:
                    src, dst = later["snapshot_id"], earlier["snapshot_id"]
                    basis = (basis_b if src == b_id else basis_a) or basis_a or basis_b
                relations.append(store.add_relation(
                    case_id, batch_id, src, dst,
                    kind="repost", confidence=0.9, basis="；".join(sorted(set(basis))),
                    note="依据指向该材料的来源标注或上游链接建立确定关系",
                ))
                seen_pairs.add(pair)
                continue

            # 没有确定信号时，才考虑“长片段引述”与“相似度候选”
            score = similarity(flat_a, flat_b)
            run = longest_common_run(flat_a, flat_b)
            marker_in_a = any(marker in flat_a for marker in _QUOTE_MARKERS)
            marker_in_b = any(marker in flat_b for marker in _QUOTE_MARKERS)
            # 相似度不高但存在超长逐字片段且带引述标记 → 判定为明确引述
            if run >= min_common_run and score < similarity_threshold and (marker_in_a or marker_in_b):
                if marker_in_a and not marker_in_b:
                    src, dst = a_id, b_id
                elif marker_in_b and not marker_in_a:
                    src, dst = b_id, a_id
                else:
                    src, dst = later["snapshot_id"], earlier["snapshot_id"]
                relations.append(store.add_relation(
                    case_id, batch_id, src, dst,
                    kind="quote", confidence=0.75, basis=f"存在 {run} 字明确引述片段",
                    note="依据明确引述片段建立确定关系",
                ))
                seen_pairs.add(pair)
                continue

            # 只有相似度达标时，仅登记“疑似同源候选”，不建立确定传播边
            if score >= similarity_threshold or (run >= min_common_run and score >= min_run_similarity):
                relations.append(store.add_relation(
                    case_id, batch_id, later["snapshot_id"], earlier["snapshot_id"],
                    kind=CANDIDATE_KIND, confidence=round(score, 3),
                    basis=f"文本相似度 {score:.2f}" + (f"，最长相同片段 {run} 字" if run >= min_common_run else ""),
                    note="疑似同源候选：仅有相似度，未建立确定传播边；时间先后不作为依据",
                ))
                seen_pairs.add(pair)
    return relations


def same_source_groups(store, case_id: str) -> list[dict]:
    """按确定关系（转载/引用/链接）合并来源簇。

    输入：store、案件编号。
    输出：[{group_id, snapshots, size}]，按来源簇编号排列。
    副作用：只读。

    实现：并查集。只沿确定关系合并——候选同源故意不合并，这样独立来源数
    不会被“疑似”关系人为放大或缩小。
    """
    parent: dict[str, str] = {}

    def find(node: str) -> str:
        """并查集查找，带路径压缩。"""
        parent.setdefault(node, node)
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    # 先把所有确定关系合成连通分量
    for rel in store.list_relations(case_id):
        if rel["kind"] in CONFIRMED_KINDS:
            ra, rb = find(rel["from_snapshot"]), find(rel["to_snapshot"])
            if ra != rb:
                parent[rb] = ra

    # 再把每份快照归到它所属的根节点下
    groups: dict[str, list[str]] = {}
    for snap in store.list_snapshots(case_id):
        groups.setdefault(find(snap["snapshot_id"]), []).append(snap["snapshot_id"])
    return [
        {"group_id": f"G{i + 1}", "snapshots": sorted(members), "size": len(members)}
        for i, (_root, members) in enumerate(groups.items())
    ]


def provenance_summary(store, case_id: str) -> dict[str, Any]:
    """出处概况：材料数、确定/候选关系数、来源簇与追溯限制。

    输入：store、案件编号。
    输出：供 report.py 直接放进档案的字典。
    副作用：只读（会触发一次 same_source_groups 计算）。

    为什么一定要带 limitation：出处分析只能覆盖“本次收集到且可访问”的材料，
    因此报告必须说明“不推断全网首发”，否则读者容易把“最早可见”误读成“最早”。
    """
    relations = store.list_relations(case_id)
    confirmed = [r for r in relations if r["kind"] in CONFIRMED_KINDS]
    candidates = [r for r in relations if r["kind"] == CANDIDATE_KIND]
    snapshots = store.list_snapshots(case_id)
    return {
        "material_count": len(snapshots),
        "confirmed_relations": len(confirmed),
        "candidate_relations": len(candidates),
        "groups": same_source_groups(store, case_id),
        "relations": relations,
        "limitation": (
            "出处关系仅覆盖本次收集范围内可访问的材料；疑似同源候选不作为确定传播边；"
            "不推断全网首发，最早记录只能表述为“本次收集范围内最早可见记录”。"
        ),
    }
