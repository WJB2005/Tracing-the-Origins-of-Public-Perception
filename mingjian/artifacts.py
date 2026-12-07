"""明鉴清源 · 辅助可视化与导出。

设计文档要求：展示来源关系、双时间线、主张-证据矩阵，并导出报告与图片；
图表由**程序**生成（SVG），不依赖生图模型，也不引入额外依赖。

职责：
* 把事实档案渲染成三张 SVG 图（来源关系图 / 双时间线 / 主张-证据矩阵）；
* 把档案渲染成 Markdown 报告，并转成可直接分享的 HTML；
* 把图表与报告写入指定目录，供接口下载。

在调查流程中的位置：
    report.build_archive 产出档案字典 → [artifacts] 渲染与落盘
    → api.py 的 /cases/{id}/artifacts/{name} 提供下载

与其他模块的关系：
* 只消费档案字典，不读库、不推理，因此可脱离调查流程单独渲染；
* 档案中的 relations / timeline / evidence_matrix 由
  provenance.py、report.py、evidence.py 计算得到，本模块只负责呈现；
* 为什么图表用程序画：图必须与数据一一对应、可复现、可审阅，
  用生图模型反而会引入不可控的视觉加工。
"""

from __future__ import annotations

import html
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger("mingjian.artifacts")

# 判断结果 → 颜色 / 中文标签：矩阵图每个格子都按这套映射着色与标注
JUDGEMENT_COLORS = {
    "support": "#16a34a",
    "refute": "#dc2626",
    "distort": "#ea580c",
    "conflict": "#d97706",
    "absent": "#94a3b8",
    "": "#e2e8f0",
}
JUDGEMENT_LABELS = {
    "support": "支持", "refute": "反驳", "distort": "失真",
    "conflict": "冲突", "absent": "缺证", "": "—",
}


def _esc(text: Any) -> str:
    """XML/HTML 转义：标题与引文可能含 < & "，不转义会破坏文档结构。

    输入：任意值（None 视作空串）；输出：转义后的字符串；副作用：无。
    """
    return html.escape(str(text or ""))


def _truncate(text: str, n: int) -> str:
    """按字符数截断并补省略号，避免长标题撑破 SVG 画布。

    输入：文本、最大长度 n；输出：不超过 n 个字符的字符串。
    副作用：无。边界：n 很小时仍保证只截断一次，不抛异常。
    """
    text = str(text or "")
    return text if len(text) <= n else text[: n - 1] + "…"


# ------------------------------------------------------------------ 来源关系图
def relation_graph_svg(archive: dict, width: int = 900, row_h: int = 74) -> str:
    """绘制来源关系图：一行一份材料，左侧连线表示出处关系。

    输入：事实档案字典（materials + provenance.relations）、画布宽度、行高。
    输出：完整 SVG 字符串；无材料时返回空图占位。
    副作用：无（纯字符串拼装）。

    视觉口径：
    * 实线 = 确定关系（转载/引述/上游链接）；
    * 虚线 = 疑似同源候选，只是提示，不是确定传播边；
    * 左侧色条表示快照获取状态（ok/manual/abstract/失败）。
    标题直接写“材料数量 ≠ 独立证据数量”，防止读者把行数当证据强度。
    """
    # 取出材料与出处关系：没有材料就返回空图占位
    materials = archive.get("materials", [])
    relations = (archive.get("provenance") or {}).get("relations", [])
    if not materials:
        return _empty_svg(width, 120, "暂无来源，无法绘制来源关系图")

    # 画布高度按材料行数增长；index 把 snapshot_id 映射到行号，供连线定位
    height = 60 + row_h * len(materials)
    index = {m["snapshot_id"]: i for i, m in enumerate(materials)}
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-family="system-ui, sans-serif">',
        f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
        '<text x="20" y="30" font-size="16" font-weight="600" fill="#0f172a">来源关系图（材料数量 ≠ 独立证据数量）</text>',
    ]
    # 获取状态 → 颜色：抓取失败的来源要一眼可见（它是追溯缺口，不是“没有事实”）
    status_color = {"ok": "#16a34a", "manual": "#0284c7", "abstract": "#ea580c",
                    "unreachable": "#dc2626", "http_error": "#dc2626", "empty": "#94a3b8"}
    # 逐行画材料卡片：标题一行、元信息（快照号/状态/发布/抓取）一行
    for i, mat in enumerate(materials):
        y = 56 + i * row_h
        color = status_color.get(mat.get("status", ""), "#94a3b8")
        parts.append(f'<rect x="20" y="{y}" width="{width - 40}" height="{row_h - 16}" rx="8" fill="#f8fafc" stroke="#e2e8f0"/>')
        parts.append(f'<rect x="20" y="{y}" width="6" height="{row_h - 16}" rx="3" fill="{color}"/>')
        parts.append(f'<text x="40" y="{y + 22}" font-size="13" font-weight="600" fill="#0f172a">'
                     f'{_esc(_truncate(mat.get("title") or mat.get("url") or mat["snapshot_id"], 60))}</text>')
        parts.append(f'<text x="40" y="{y + 42}" font-size="11" fill="#64748b">'
                     f'{_esc(mat["snapshot_id"])}｜状态 {_esc(mat.get("status"))}｜发布 {_esc(mat.get("publish_time") or "未知")}'
                     f'｜抓取 {_esc(mat.get("fetch_time") or "-")}</text>')

    # 画关系连线：线贴在左侧画布边缘，从“引用方”指向“被引用方”
    for rel in relations:
        a, b = index.get(rel.get("to_snapshot")), index.get(rel.get("from_snapshot"))
        if a is None or b is None:
            continue
        # 取两行的垂直中点作为连线端点，保证连线与卡片对齐
        y1 = 56 + a * row_h + (row_h - 16) / 2
        y2 = 56 + b * row_h + (row_h - 16) / 2
        # 只有确定关系用实线；候选关系用虚线，避免被误读成已证实的传播路径
        confirmed = rel.get("kind") in ("repost", "quote", "link")
        dash = "" if confirmed else ' stroke-dasharray="6 4"'
        color = "#0e7490" if confirmed else "#ea580c"
        parts.append(f'<line x1="14" y1="{y1:.0f}" x2="14" y2="{y2:.0f}" stroke="{color}" stroke-width="2"{dash}/>')
        label = {"repost": "转载/来源标注", "quote": "明确引述", "link": "上游链接",
                 "candidate_same_source": "疑似同源（候选）"}.get(rel.get("kind"), rel.get("kind"))
        parts.append(f'<text x="18" y="{(y1 + y2) / 2:.0f}" font-size="10" fill="{color}">'
                     f'{_esc(label)} {float(rel.get("confidence") or 0):.2f}</text>')
    # 图例必须写明“虚线只是候选、时间先后不构成关系”，否则图表会被过度解读
    parts.append(f'<text x="20" y="{height - 10}" font-size="11" fill="#64748b">'
                 f'实线=确定关系；虚线=疑似同源候选（不作为确定传播边）；仅时间先后不建立关系。</text>')
    parts.append("</svg>")
    return "\n".join(parts)


# ------------------------------------------------------------------ 双时间线
def dual_timeline_svg(archive: dict, width: int = 900, row_h: int = 46) -> str:
    """绘制双时间线：左列发布时间、右列收集（抓取）时间。

    输入：事实档案字典（timeline 与 earliest_record）、画布宽度、行高。
    输出：SVG 字符串。
    副作用：无。

    为什么要两条线：发布时间线回答“消息有多新”，抓取时间线回答“我们何时
    看到它”。二者混在一起，就会把“调查时间”误当成“事件发生时间”。
    """
    timeline = archive.get("timeline") or {}
    publish_line = timeline.get("publish_line") or []
    fetch_line = timeline.get("fetch_line") or []
    # 行数取两条线中较长者，保证两条线都有足够画布空间
    rows = max(len(publish_line), len(fetch_line), 1)
    height = 120 + row_h * rows
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-family="system-ui, sans-serif">',
        f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
        '<text x="20" y="30" font-size="16" font-weight="600" fill="#0f172a">双时间线：发布时间 vs 收集（抓取）时间</text>',
        '<text x="20" y="52" font-size="12" fill="#0e7490">● 发布时间线（判断新旧与时效）</text>',
        '<text x="470" y="52" font-size="12" fill="#ea580c">● 收集时间线（说明调查过程）</text>',
        '<line x1="30" y1="72" x2="30" y2="' + str(60 + row_h * len(publish_line)) + '" stroke="#0e7490" stroke-width="2"/>',
        '<line x1="480" y1="72" x2="480" y2="' + str(60 + row_h * len(fetch_line)) + '" stroke="#ea580c" stroke-width="2"/>',
    ]
    # 左侧：按发布时间升序排布（判断新旧与时效）
    for i, item in enumerate(publish_line):
        y = 76 + i * row_h
        parts.append(f'<circle cx="30" cy="{y}" r="4" fill="#0e7490"/>')
        parts.append(f'<text x="44" y="{y + 4}" font-size="12" fill="#0f172a">{_esc(item["time"])}｜'
                     f'{_esc(_truncate(item["title"], 42))}</text>')
    # 右侧：按抓取时间排布（说明调查过程本身）
    for i, item in enumerate(fetch_line):
        y = 76 + i * row_h
        parts.append(f'<circle cx="480" cy="{y}" r="4" fill="#ea580c"/>')
        parts.append(f'<text x="494" y="{y + 4}" font-size="12" fill="#0f172a">{_esc(item["time"][:19])}｜'
                     f'{_esc(_truncate(item["title"], 36))}</text>')
    # 图脚固定附上“最早可见记录”的口径与限制，避免被当成“全网首发”
    earliest = archive.get("earliest_record")
    if earliest:
        parts.append(f'<text x="20" y="{height - 14}" font-size="11" fill="#64748b">'
                     f'{_esc(earliest["wording"])}：{_esc(earliest["publish_time"])}｜{_esc(earliest["limitation"])}</text>')
    parts.append("</svg>")
    return "\n".join(parts)


# ------------------------------------------------------------------ 主张-证据矩阵
def evidence_matrix_svg(archive: dict, width: int = 900, cell: int = 46) -> str:
    """绘制主张-证据矩阵：行=主张，列=来源，格子=判断结果。

    输入：事实档案字典（evidence_matrix）、画布宽度、单元格宽度。
    输出：SVG 字符串；缺行或缺列时返回空图占位。
    副作用：无。

    读图方式：颜色表示支持/反驳/失真/冲突/缺证，半透明表示该引文未通过
    位置校验——也就是说，同一个颜色里，“可信的证据”和“没能核实的证据”
    在视觉上必须可区分。
    """
    matrix = archive.get("evidence_matrix") or {"columns": [], "rows": []}
    columns, rows = matrix.get("columns", []), matrix.get("rows", [])
    if not rows or not columns:
        return _empty_svg(width, 120, "暂无可绘制的证据矩阵（需要至少一条主张与一条依据）")
    # 左侧留出主张文字区，其余按列数展开；高度按主张行数计算
    left = 260
    width = max(width, left + cell * len(columns) + 30)
    height = 110 + 34 * len(rows)
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-family="system-ui, sans-serif">',
        f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
        '<text x="20" y="30" font-size="16" font-weight="600" fill="#0f172a">主张 — 证据矩阵</text>',
    ]
    # 表头：每列一个来源快照编号（列多时自动加宽画布）
    for c, col in enumerate(columns):
        x = left + c * cell + cell // 2
        parts.append(f'<text x="{x}" y="62" font-size="11" text-anchor="middle" fill="#64748b">{_esc(col["snapshot_id"])}</text>')
    # 每行一条主张：左侧写主张摘要与结论状态，右侧逐格填判断颜色
    for r, row in enumerate(rows):
        y = 78 + r * 34
        parts.append(f'<text x="20" y="{y + 16}" font-size="12" fill="#0f172a">'
                     f'{_esc(_truncate(row["text"], 34))}</text>')
        parts.append(f'<text x="20" y="{y + 30}" font-size="10" fill="#64748b">{_esc(row["status"])}</text>')
        for c, item in enumerate(row["cells"]):
            color = JUDGEMENT_COLORS.get(item["judgement"], "#e2e8f0")
            x = left + c * cell + 4
            # 透明度编码“引文是否通过位置校验”：0.9=通过，0.45=未通过
            parts.append(f'<rect x="{x}" y="{y}" width="{cell - 8}" height="24" rx="5" fill="{color}" '
                         f'opacity="{0.9 if item["quote_ok"] else 0.45}"/>')
            label = JUDGEMENT_LABELS.get(item["judgement"], "—")
            parts.append(f'<text x="{x + (cell - 8) / 2}" y="{y + 16}" font-size="10" text-anchor="middle" '
                         f'fill="#ffffff">{_esc(label)}</text>')
    # 图例：颜色含义 + 透明度含义，两者都要说明
    legend_y = 78 + 34 * len(rows) + 16
    parts.append(f'<text x="20" y="{legend_y}" font-size="11" fill="#64748b">'
                 f'颜色：支持/反驳/失真/冲突/缺证；半透明表示未通过引文位置校验。</text>')
    parts.append("</svg>")
    return "\n".join(parts)


def _empty_svg(width: int, height: int, message: str) -> str:
    """生成“暂无数据”占位图。

    输入：画布宽高、提示文案。
    输出：只包含一句说明文字的 SVG；副作用：无。
    用途：没有材料/矩阵时仍返回合法 SVG，前端不必额外处理空状态。
    """
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-family="system-ui, sans-serif">'
        f'<rect width="{width}" height="{height}" fill="#ffffff"/>'
        f'<text x="20" y="60" font-size="13" fill="#64748b">{_esc(message)}</text></svg>'
    )


# ------------------------------------------------------------------ 报告导出
def archive_markdown(archive: dict) -> str:
    """把事实档案渲染成 Markdown 报告。

    输入：report.build_archive 产出的档案字典。
    输出：Markdown 字符串（包含结论概览、逐条主张、双时间线、来源表、
    失真提示、未知项与结论限制）。
    副作用：无（纯字符串拼装）。

    结构说明：结论永远与“依据 + 限制”同屏出现——只给结论的核查报告
    容易被断章取义，因此每条主张都附带引文、位置校验结果与限制说明。
    """
    case = archive.get("case", {})
    summary = archive.get("summary", {})
    lines = [
        f"# 明鉴清源 · 事实档案：{case.get('title') or case.get('case_id', '')}",
        "",
        f"> 待核实说法：{case.get('question', '')}",
        f"> 适用范围：{case.get('scope_area') or '未指定'} ｜ 时间范围：{case.get('scope_time') or '未指定'}",
        f"> 生成时间：{case.get('updated_time', '')} ｜ 批次：{(archive.get('batch') or {}).get('seq', '-')}"
        f"（{(archive.get('batch') or {}).get('reason', '全部批次')}）",
        "",
        "## 一、结论概览",
        "",
        f"- 原子主张：{summary.get('claims', 0)} 条；有依据支持：{summary.get('supported', 0)} 条；"
        f"未解决/需人工：{summary.get('unresolved', 0)} 条",
        f"- 材料：{summary.get('materials', 0)} 份（原始来源 {summary.get('original_sources', 0)}、"
        f"摘要线索 {summary.get('abstract_clues', 0)}）；独立来源簇：{summary.get('independent_groups', 0)}",
        f"- 出处关系：确定 {summary.get('confirmed_relations', 0)} 条、疑似同源候选 "
        f"{summary.get('candidate_relations', 0)} 条；失真提示：{summary.get('distortions', 0)} 条",
        "",
    ]

    # 第一节：结论概览——先给数字，让人快速知道“查了几条、支持几条、还剩几条”
    lines.append("## 二、逐条主张与依据")
    lines.append("")
    # 第二节：逐条主张——状态、要素、独立依据、每条证据的引用位置与判断
    for claim in archive.get("claims", []):
        conclusion = claim.get("conclusion", {})
        lines.append(f"### {claim['claim_id']}：{claim['text']}")
        lines.append("")
        lines.append(f"- **状态**：{conclusion.get('status', '')}（{conclusion.get('detail', '')}）")
        dims = "，".join(f"{k}={v}" for k, v in claim.items()
                         if k in ("subject", "action", "time_ref", "place", "quantity", "scope", "conditions") and v)
        lines.append(f"- **要素**：{dims or '（要素不完整，需人工确认）'}")
        lines.append(f"- **独立依据**：{claim.get('independence', {}).get('independent_clusters', 0)} 个来源簇"
                     f"（材料 {claim.get('independence', {}).get('evidence_count', 0)} 条）")
        for ev in claim.get("evidence", []):
            lines.append(
                f"  - [{JUDGEMENT_LABELS.get(ev['judgement'], ev['judgement'])}] "
                f"{ev['snapshot_id']} {ev['paragraph_id']}[{ev['start']}:{ev['end']}]"
                f"｜位置校验 {'通过' if ev['quote_ok'] else '未通过'}｜权重 {ev['weight']}"
            )
            lines.append(f"    > {ev['quote']}")
            lines.append(f"    依据：{ev['reason']}（{ev['snapshot_title'] or ev['snapshot_url']}）")
        for d in claim.get("distortions", []):
            lines.append(f"  - ⚠ 失真[{d.get('category_label') or d['category']}]：{d['detail']}")
        lines.append(f"- **限制**：{conclusion.get('limitation', '')}")
        lines.append("")

    # 第三节：双时间线——发布时间与收集时间分开列，避免混淆“事件时间”与“调查时间”
    timeline = archive.get("timeline", {})
    lines.append("## 三、双时间线")
    lines.append("")
    lines.append("**发布时间线**")
    for item in timeline.get("publish_line", []) or []:
        lines.append(f"- {item['time']}｜{item['title']}（{item['status']}）")
    lines.append("")
    lines.append("**收集（抓取）时间线**")
    for item in timeline.get("fetch_line", []) or []:
        lines.append(f"- {item['time'][:19]}｜{item['title']}（{item['status']}）")
    lines.append("")

    # 第四节：来源与出处关系——表格列出每份快照的状态，下面列出每条关系
    lines.append("## 四、来源与出处关系")
    lines.append("")
    lines.append("| 快照 | 标题 | 状态 | 发布 | 抓取 | 说明 |")
    lines.append("|---|---|---|---|---|---|")
    for mat in archive.get("materials", []):
        lines.append(f"| {mat['snapshot_id']} | {_truncate(mat['title'] or mat['url'], 40)} | {mat['status']} "
                     f"| {mat['publish_time'] or '-'} | {mat['fetch_time'][:19]} | {mat['note'] or mat['error'] or '-'} |")
    lines.append("")
    for rel in (archive.get("provenance") or {}).get("relations", []):
        kind = {"repost": "转载", "quote": "引述", "link": "链接",
                "candidate_same_source": "疑似同源候选"}.get(rel["kind"], rel["kind"])
        lines.append(f"- {rel['from_snapshot']} → {rel['to_snapshot']}：{kind}（置信度 {rel['confidence']}，{rel['basis']}）")
    lines.append("")

    # 第五节：失真提示（只在有命中时出现），保留原文与转述两侧片段
    if archive.get("distortions"):
        lines.append("## 五、原文转述对照（失真提示）")
        lines.append("")
        for d in archive["distortions"]:
            lines.append(f"- [{d.get('category_label') or d['category']}] {d['detail']}")
            lines.append(f"  - 原文：{_truncate(d.get('source_quote', ''), 120)}")
            lines.append(f"  - 转述：{_truncate(d.get('claimed_text', ''), 120)}")
        lines.append("")

    # 第六节：未知项与追溯缺口——把“不知道什么”写清楚，是档案可信的一部分
    lines.append("## 六、未知项与追溯缺口")
    lines.append("")
    for item in archive.get("unknowns", []):
        lines.append(f"- {item['claim_id']}｜{item['status']}：{item.get('detail', '')}")
    for gap in archive.get("retrieval_gaps", []):
        lines.append(f"- 未能获取原文：{gap['url']}（{gap['error'] or gap['status']}）——{gap['note']}")
    if archive.get("earliest_record"):
        rec = archive["earliest_record"]
        lines.append(f"- {rec['wording']}：{rec['publish_time']}｜{rec['title']}｜{rec['limitation']}")
    lines.append("")

    # 第七节：结论限制——固定列出适用范围与免责边界，随报告一起分发
    lines.append("## 七、结论限制")
    lines.append("")
    for limit in archive.get("limits", []):
        lines.append(f"- {limit}")
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("*本档案由“明鉴清源”自动生成，用于辅助核查；不自动发布核查结论，纠错材料进入待复核流程。*")
    return "\n".join(lines)


def archive_html(archive: dict) -> str:
    """把 Markdown 报告转成可直接分享的 HTML（含内联 SVG 图表）。

    输入：事实档案字典。
    输出：单文件 HTML 字符串（样式内联、图表内联，不依赖外部资源）。
    副作用：无。

    实现方式：逐行扫描 Markdown，识别标题/引用/列表/表格并转成对应标签。
    只覆盖本模块生成的 Markdown 子集，不追求通用 Markdown 兼容性。
    """
    md = archive_markdown(archive)
    # 逐行转换：表格需要“跨行状态”，因此用 in_table 标记当前是否处于表格内
    blocks: list[str] = []
    in_table = False
    for raw in md.splitlines():
        line = raw.rstrip()
        if line.startswith("|"):
            cells = [c.strip() for c in line.strip("|").split("|")]
            if all(set(c) <= set("-: ") for c in cells):
                continue
            if not in_table:
                blocks.append('<table border="1" cellspacing="0" cellpadding="6" style="border-collapse:collapse">')
                in_table = True
                blocks.append("<tr>" + "".join(f"<th>{_esc(c)}</th>" for c in cells) + "</tr>")
            else:
                blocks.append("<tr>" + "".join(f"<td>{_esc(c)}</td>" for c in cells) + "</tr>")
            continue
        if in_table:
            blocks.append("</table>")
            in_table = False
        if line.startswith("### "):
            blocks.append(f"<h3>{_esc(line[4:])}</h3>")
        elif line.startswith("## "):
            blocks.append(f"<h2>{_esc(line[3:])}</h2>")
        elif line.startswith("# "):
            blocks.append(f"<h1>{_esc(line[2:])}</h1>")
        elif line.startswith("> "):
            blocks.append(f"<blockquote>{_esc(line[2:])}</blockquote>")
        elif line.startswith("  - "):
            blocks.append(f"<div style='margin-left:24px'>{_esc(line[4:])}</div>")
        elif line.startswith("- "):
            blocks.append(f"<div>• {_esc(line[2:])}</div>")
        elif line.strip() == "---":
            blocks.append("<hr/>")
        elif line:
            blocks.append(f"<p>{_esc(line)}</p>")
    if in_table:
        blocks.append("</table>")

    # 把三张 SVG 图拼到正文之后，形成“文字结论 + 图形证据”的完整报告
    charts = "".join(
        f"<section><h2>{title}</h2>{svg}</section>"
        for title, svg in (
            ("来源关系图", relation_graph_svg(archive)),
            ("双时间线", dual_timeline_svg(archive)),
            ("主张-证据矩阵", evidence_matrix_svg(archive)),
        )
    )
    return (
        "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<title>明鉴清源 · 事实档案</title>"
        "<style>body{font-family:system-ui,'Microsoft YaHei',sans-serif;max-width:1000px;margin:24px auto;"
        "padding:0 16px;line-height:1.7;color:#1e293b}blockquote{color:#64748b;border-left:3px solid #cbd5e1;"
        "padding-left:10px;margin:6px 0}h1,h2{color:#0f172a}table{font-size:13px;margin:8px 0}</style></head><body>"
        + "\n".join(blocks) + charts + "</body></html>"
    )


def write_artifacts(archive: dict, out_dir: str | Path) -> dict[str, str]:
    """落盘：关系图 / 双时间线 / 矩阵 / Markdown / HTML。

    输入：事实档案字典、输出目录（不存在会自动创建）。
    输出：{类别: 文件绝对路径}，供接口按名下载。
    副作用：创建目录并写入 5 个文件。

    文件名统一带 case_id 前缀，避免同一目录下多案件互相覆盖。
    """
    folder = Path(out_dir)
    folder.mkdir(parents=True, exist_ok=True)
    case_id = (archive.get("case") or {}).get("case_id", "case")
    files = {
        "relation_graph": folder / f"{case_id}_relation_graph.svg",
        "dual_timeline": folder / f"{case_id}_dual_timeline.svg",
        "evidence_matrix": folder / f"{case_id}_evidence_matrix.svg",
        "report_markdown": folder / f"{case_id}_report.md",
        "report_html": folder / f"{case_id}_report.html",
    }
    files["relation_graph"].write_text(relation_graph_svg(archive), encoding="utf-8")
    files["dual_timeline"].write_text(dual_timeline_svg(archive), encoding="utf-8")
    files["evidence_matrix"].write_text(evidence_matrix_svg(archive), encoding="utf-8")
    files["report_markdown"].write_text(archive_markdown(archive), encoding="utf-8")
    files["report_html"].write_text(archive_html(archive), encoding="utf-8")
    return {key: str(path) for key, path in files.items()}
