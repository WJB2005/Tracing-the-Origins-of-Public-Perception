"""明鉴清源 · 事件事实档案与版本管理。

对应设计文档：
* 事件事实档案：汇总关键主张、事件经过、来源、未知项及结论限制；
* 新证据与纠错：接收补充材料，**新建调查批次**并保留历史结论；
* 快照与批次不可变，报告展示修改前后和依据。

职责：
* build_archive：把库里的主张、证据、出处、失真、缺口组装成一份档案字典；
* 生成摘要统计、双时间线、主张-证据矩阵与结论限制；
* diff_batches：对比两个批次的结论变化，保留“结论是怎么变的”。

在调查流程中的位置：
    claims / ingest / provenance / evidence / distortion 全部完成后
    → [report.build_archive] → artifacts 渲染 → api 返回/下载

与其他模块的关系：
* 只读 store，不写库；由 service 在每次查询档案时调用；
* 复用 claims.missing_dimensions、evidence.claim_conclusion、
  provenance.provenance_summary、distortion.CATEGORIES、ingest.display_excerpt；
* artifacts.py 的输入就是本模块输出的档案字典。

为什么档案要单列“未知项”和“结论限制”：核查报告最常见的误用，是把
“本次查到的情况”当成“事情的全部真相”。把缺口与限制写进档案结构里，
就无法在导出时被省略。
"""

from __future__ import annotations

from typing import Any

from .claims import missing_dimensions
from .distortion import CATEGORIES
from .evidence import claim_conclusion, independence_for_claim
from .ingest import display_excerpt
from .provenance import provenance_summary


def build_archive(store, case_id: str, batch_id: str | None = None) -> dict[str, Any]:
    """生成事实档案（默认覆盖案件全部批次，批内视图由 batch_id 指定）。

    输入：store、案件编号、可选批次编号。
    输出：档案字典，包含 case / batch / claims / conclusions / summary /
    materials / timeline / provenance / distortions / unknowns /
    retrieval_gaps / earliest_record / limits / evidence_matrix 等。
    副作用：只读（会多次查询 store，并读取快照正文生成摘录）。
    流程位置：调查链路的最后一环“出档案”，之后交给 artifacts 渲染。

    注意：无论结论多么“完整”，limits 字段都会固定附上适用范围与免责说明，
    这不是客套话，而是核查结论的使用边界。
    """
    case = store.get_case(case_id) or {}
    batches = store.list_batches(case_id)
    claims = store.list_claims(case_id, batch_id=batch_id) or (
        store.list_claims(case_id, batch_id=batch_id) if batch_id else store.list_claims(case_id)
    )
    # 主张范围：指定批次时只看该批次，否则看全部批次（历史结论仍可对比）
    if batch_id:
        claims = store.list_claims(case_id, batch_id=batch_id)
    else:
        claims = store.list_claims(case_id)

    claims_view: list[dict] = []
    # 逐条主张组装视图：结论、独立性、证据明细（含引文与位置）与失真提示
    for claim in claims:
        evidence = store.list_evidence(case_id, claim_id=claim["claim_id"])
        independence = independence_for_claim(store, case_id, claim["claim_id"])
        conclusion = claim_conclusion(store, case_id, claim)
        evidence_view = []
        # 每条证据都带上快照元信息与展示用摘录：读者可据此回到原文核对
        for ev in evidence:
            snapshot = store.get_snapshot(ev["snapshot_id"]) or {}
            evidence_view.append(
                {
                    "evidence_id": ev["evidence_id"],
                    "snapshot_id": ev["snapshot_id"],
                    "snapshot_title": snapshot.get("title", ""),
                    "snapshot_url": snapshot.get("url", ""),
                    "snapshot_status": snapshot.get("status", ""),
                    "publish_time": snapshot.get("publish_time", ""),
                    "fetch_time": snapshot.get("fetch_time", ""),
                    "paragraph_id": ev["paragraph_id"],
                    "start": ev["start"],
                    "end": ev["end"],
                    "quote": display_excerpt(ev["quote"], 300),
                    "quote_ok": bool(ev["quote_ok"]),
                    "verify_note": ev["verify_note"],
                    "judgement": ev["judgement"],
                    "reason": ev["reason"],
                    "weight": ev["weight"],
                }
            )
        claims_view.append(
            {
                **claim,
                "missing_dimensions": missing_dimensions(claim),
                "conclusion": conclusion,
                "independence": independence,
                "evidence": evidence_view,
                "distortions": [
                    {**d, "category_label": CATEGORIES.get(d["category"], d["category"])}
                    for d in store.list_distortions(case_id, claim_id=claim["claim_id"])
                ],
            }
        )

    materials = []
    # 材料视图：状态、时间、摘录（脱敏+截断）——正文本身不整篇放进档案
    for snap in store.list_snapshots(case_id, batch_id=batch_id):
        materials.append(
            {
                "snapshot_id": snap["snapshot_id"],
                "batch_id": snap["batch_id"],
                "title": snap["title"],
                "url": snap["url"],
                "publisher": snap["publisher"],
                "publish_time": snap["publish_time"],
                "fetch_time": snap["fetch_time"],
                "status": snap["status"],
                "error": snap["error"],
                "para_count": snap["para_count"],
                "text_len": snap["text_len"],
                "note": snap["note"],
                "excerpt": display_excerpt(store.load_snapshot_text(snap["snapshot_id"]), 160),
            }
        )

    # 统计口径：只有“多源支持/单一支持”算有依据支持；冲突/反驳/失真/不足算未解决
    conclusions = [c["conclusion"] for c in claims_view]
    supported = [c for c in conclusions if c["status"] in ("得到多源支持", "有单一依据支持")]
    unresolved = [
        {"claim_id": c["claim_id"], "text": next((x["text"] for x in claims_view if x["claim_id"] == c["claim_id"]), ""),
         "status": c["status"], "detail": c["detail"]}
        for c in conclusions if c["status"] in ("证据不足", "存在冲突", "存在反驳", "转述失真")
    ]
    unknowns = [item for item in unresolved]
    # 要素缺失也并入未知项：缺时间/数量/范围时，结论的适用范围并不确定
    for claim in claims_view:
        missing = claim["missing_dimensions"]
        if missing:
            unknowns.append(
                {
                    "claim_id": claim["claim_id"],
                    "text": "缺少要素：" + "、".join(missing),
                    "status": "要素缺失",
                    "detail": "主张要素不完整，结论需人工确认适用范围",
                }
            )

    relations = provenance_summary(store, case_id)
    # 追溯缺口：抓取失败的来源要单独列出，说明“没查到”不等于“不存在”
    gaps = _retrieval_gaps(store, case_id)

    return {
        "case": {
            "case_id": case_id,
            "title": case.get("title", ""),
            "question": case.get("question", ""),
            "scope_time": case.get("scope_time", ""),
            "scope_area": case.get("scope_area", ""),
            "status": case.get("status", ""),
            "created_time": case.get("created_time", ""),
            "updated_time": case.get("updated_time", ""),
        },
        "batch": next((b for b in batches if b["batch_id"] == batch_id), None) if batch_id else None,
        "batches": batches,
        "claims": claims_view,
        "conclusions": conclusions,
        "summary": {
            "claims": len(claims_view),
            "supported": len(supported),
            "unresolved": len(unresolved),
            "materials": len(materials),
            "original_sources": len([m for m in materials if m["status"] in ("ok", "manual")]),
            "abstract_clues": len([m for m in materials if m["status"] == "abstract"]),
            "confirmed_relations": relations["confirmed_relations"],
            "candidate_relations": relations["candidate_relations"],
            "independent_groups": len(relations["groups"]),
            "distortions": len(store.list_distortions(case_id)),
        },
        "materials": materials,
        "timeline": _dual_timeline(materials),
        "provenance": relations,
        "distortions": [
            {**d, "category_label": CATEGORIES.get(d["category"], d["category"])}
            for d in store.list_distortions(case_id)
        ],
        "unknowns": unknowns,
        "retrieval_gaps": gaps,
        "earliest_record": _earliest_record(materials),
        # 固定附带的结论限制：不随材料多少而删除，防止报告被当成最终裁决
        "limits": [
            "结论仅覆盖本次收集范围内可访问的材料，不等同于司法鉴定、法律存证或最终事实裁决。",
            "材料数量不等于独立证据数量；疑似同源候选不作为确定传播边。",
            "没有找到支持证据，不等于已有证据证明该说法错误。",
            "未找到的记录可能存在于已删除内容或封闭平台；本次追溯存在缺口。",
            "涉及个人信息的内容在展示时已做脱敏处理。",
        ],
        "evidence_matrix": _evidence_matrix(claims_view),
        "tool_calls": store.list_tool_calls(case_id, batch_id=batch_id),
        "agent_log": store.list_agent_log(case_id, batch_id=batch_id),
        "review_actions": store.list_review_actions(case_id, batch_id=batch_id),
    }


def _retrieval_gaps(store, case_id: str) -> list[dict]:
    """列出未能获取原文的快照（追溯缺口）。

    输入：store、案件编号。
    输出：[{snapshot_id, url, title, status, error, note}]。
    副作用：只读。

    与 Ingestor.retrieval_gaps 逻辑一致，此处独立实现是为了让档案生成
    不依赖 Ingestor 实例（只需要 store）。
    """
    gaps = []
    for snap in store.list_snapshots(case_id):
        if snap["status"] in ("unreachable", "http_error", "empty"):
            gaps.append(
                {
                    "snapshot_id": snap["snapshot_id"],
                    "url": snap["url"],
                    "title": snap["title"],
                    "status": snap["status"],
                    "error": snap["error"],
                    "note": "未能获取原文，仅记录状态；不代表事实不存在",
                }
            )
    return gaps


def _dual_timeline(materials: list[dict]) -> dict[str, Any]:
    """双时间线：发布时间线 + 抓取/收集时间线。

    输入：材料视图列表。
    输出：{publish_line, fetch_line, note}。
    副作用：无。缺时间的材料不会进入对应时间线（而不是按空值排序）。
    """
    published = sorted(
        [m for m in materials if (m.get("publish_time") or "").strip()],
        key=lambda m: str(m["publish_time"]),
    )
    fetched = sorted(
        [m for m in materials if (m.get("fetch_time") or "").strip()],
        key=lambda m: str(m["fetch_time"]),
    )
    return {
        "publish_line": [
            {"time": m["publish_time"], "title": m["title"] or m["url"], "snapshot_id": m["snapshot_id"],
             "status": m["status"]}
            for m in published
        ],
        "fetch_line": [
            {"time": m["fetch_time"], "title": m["title"] or m["url"], "snapshot_id": m["snapshot_id"],
             "status": m["status"]}
            for m in fetched
        ],
        "note": "发布时间线用于判断新旧与时效；抓取时间线用于说明调查过程。",
    }


def _earliest_record(materials: list[dict]) -> dict | None:
    """本次收集范围内最早可见记录。

    输入：材料视图列表。
    输出：最早一条带发布时间的材料摘要；没有则 None。
    副作用：无。

    边界：只按本次收集到的材料排序，不能据此推断“全网首发”。
    """
    published = [m for m in materials if (m.get("publish_time") or "").strip()]
    if not published:
        return None
    first = sorted(published, key=lambda m: str(m["publish_time"]))[0]
    return {
        "snapshot_id": first["snapshot_id"],
        "title": first["title"],
        "url": first["url"],
        "publish_time": first["publish_time"],
        "wording": "本次收集范围内最早可见记录",
        "limitation": "不承诺找到全网首发；已删除内容与封闭平台可能存在更早记录。",
    }


def _evidence_matrix(claims_view: list[dict]) -> dict[str, Any]:
    """主张-证据矩阵数据（供图形/表格渲染）。

    输入：主张视图列表（每个主张含 evidence）。
    输出：{columns, rows}：columns 是所有出现过的来源，rows 是主张及其格子。
    副作用：无。

    格子缺失（该主张没有来自该来源的证据）时 judgement 记空串，
    图上显示为浅灰“—”，表示“没有这条证据”，而不是“缺证”判断。
    """
    snapshots: list[dict] = []
    seen: set[str] = set()
    # 列 = 所有主张用到的来源并集，按首次出现顺序去重
    for claim in claims_view:
        for ev in claim["evidence"]:
            if ev["snapshot_id"] in seen:
                continue
            seen.add(ev["snapshot_id"])
            snapshots.append({"snapshot_id": ev["snapshot_id"], "title": ev["snapshot_title"] or ev["snapshot_id"]})
    rows = []
    # 每行一条主张；用 snapshot_id 建索引，避免 O(列数×证据数) 的重复查找
    for claim in claims_view:
        by_snapshot = {ev["snapshot_id"]: ev for ev in claim["evidence"]}
        rows.append(
            {
                "claim_id": claim["claim_id"],
                "text": claim["text"],
                "status": claim["conclusion"]["status"],
                "cells": [
                    {
                        "snapshot_id": s["snapshot_id"],
                        "judgement": (by_snapshot.get(s["snapshot_id"]) or {}).get("judgement", ""),
                        "quote_ok": (by_snapshot.get(s["snapshot_id"]) or {}).get("quote_ok", False),
                    }
                    for s in snapshots
                ],
            }
        )
    return {"columns": snapshots, "rows": rows}


def diff_batches(store, case_id: str, batch_a: str, batch_b: str) -> dict[str, Any]:
    """版本对比：展示修改前后与依据（保留历史结论）。

    输入：store、案件编号、两个批次编号。
    输出：新增/移除的主张、结论变化、新增快照与是否有变化。
    副作用：只读。

    为什么按主张文本做键：批次间 claim_id 会变，但“同一句话”的结论变化
    才是读者关心的；文本相同即视为同一条主张的演进。
    """
    def snapshot_view(batch_id: str) -> dict:
        """抓取单个批次的“快照视图”，供两侧对比。

        输入：批次编号；输出：{claims, materials, distortions}；副作用：只读。
        """
        claims = store.list_claims(case_id, batch_id=batch_id)
        return {
            "claims": {c["text"]: claim_conclusion(store, case_id, c) for c in claims},
            "materials": [s["snapshot_id"] for s in store.list_snapshots(case_id, batch_id=batch_id)],
            "distortions": [d["distortion_id"] for d in store.list_distortions(case_id)
                            if d["batch_id"] == batch_id],
        }

    a, b = snapshot_view(batch_a), snapshot_view(batch_b)
    # 新增/移除：按主张文本集合做差
    new_claims = [text for text in b["claims"] if text not in a["claims"]]
    removed_claims = [text for text in a["claims"] if text not in b["claims"]]
    # 结论变化：同一句话在前后两个批次里的 status 不同
    changed = [
        {
            "text": text,
            "before": a["claims"][text]["status"],
            "after": b["claims"][text]["status"],
            "detail": b["claims"][text]["detail"],
        }
        for text in b["claims"]
        if text in a["claims"] and a["claims"][text]["status"] != b["claims"][text]["status"]
    ]
    return {
        "batch_a": batch_a,
        "batch_b": batch_b,
        "new_claims": new_claims,
        "removed_claims": removed_claims,
        "changed_conclusions": changed,
        "new_snapshots": [s for s in b["materials"] if s not in a["materials"]],
        "changed": bool(new_claims or removed_claims or changed or set(b["materials"]) - set(a["materials"])),
        "note": "历史批次与快照不可变；本对比用于展示新证据带来的结论变化及依据。",
    }
