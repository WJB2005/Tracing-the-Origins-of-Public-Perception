"""把事件运行结果渲染为可直接阅读/分享的 Markdown。

职责：只做“排版”，不计算业务结论。输入是 pipeline.build_view 产出的事件视图，
输出一个完整 Markdown 字符串（由调用方决定打印还是写文件）。

被谁调用：gongshitu/cli.py（run / demo 的 --markdown 与终端打印）；
其他拿到事件 dict 的调用方（如导出接口）也可直接复用，函数无全局状态。

数据流：event view(dict) → 逐节 append 到 lines → "\\n".join(lines)。
分节顺序按“读者路径”组织：
  一~六  理解任务、检索过程、事件概览、事实底座、时间线、受众版本（依据）
  七     可视化传播包（可直接发布的成品）
  八~九  信源分级、风险审校与质量指标（可信度依据）

设计取舍：成品与依据分离——第七节集中放交付内容，读者可只取这一节；
但 Markdown 常被单独转发，所以依据不省略，且所有不确定处显式标注，
避免导出件被误读为“已核实定稿”。
"""

from __future__ import annotations

from typing import Any


def _fmt(v: Any) -> str:
    """把任意值转成可嵌入 Markdown 的字符串：None → 空串，list/dict → JSON 文本。"""
    if v is None:
        return ""
    if isinstance(v, (list, dict)):
        import json
        return json.dumps(v, ensure_ascii=False)
    return str(v)


def render_event_markdown(event: dict) -> str:
    """把一个事件视图渲染成完整的 Markdown 文档。

    输入：build_view / get_event 返回的事件 dict（字段缺失时按空值容错）。
    输出：Markdown 字符串；副作用：无（不写文件、不打日志、不读库）。
    位置：流水线收尾后的“可分享产物”生成步骤，与 API 响应共用同一份事件视图。

    为什么全程用 event.get(...)：事件可能是失败或澄清状态，只跑了一半，
    渲染层不应因为缺字段再抛一次异常，否则用户连已有的部分结果都看不到。
    """
    lines: list[str] = []
    # 先把各模块产物取出为局部变量，后面每一节只读这些变量，避免长链 get 难以阅读
    final = event.get("final") or {}
    plan = event.get("plan") or {}
    claims = event.get("claims") or []
    sources = event.get("sources") or []
    model = event.get("event_model") or {}
    packages = event.get("packages") or {}
    risk = event.get("risk_report") or {}
    coverage = event.get("coverage") or {}

    # 标题三级回退：01 规划的事件名 → final 标题 → 通用名，保证任何情况下都有标题
    title = plan.get("event_name") or final.get("title") or "共识图传播包"
    lines.append(f"# {title}")
    lines.append("")
    # 首屏摘要：状态 / 事件 ID / 生成时间，便于截图分享时回溯来源
    lines.append(f"> 状态：{event.get('status')} ｜ 事件 ID：{event.get('event_id')} ｜ 生成时间：{event.get('updated_time')}")
    # 需要补充资料时提前返回：此时没有事实与传播包，继续渲染只会得到一串空表
    if event.get("need_clarification"):
        lines.append("")
        lines.append("## ⚠ 需要补充资料")
        for q in event.get("clarification_questions") or []:
            lines.append(f"- {q}")
        lines.append("")
        return "\n".join(lines)

    # 一、任务理解：先讲清“这次要做什么”，后面的事实与成品才有上下文
    lines.append("## 一、任务理解与执行计划")
    lines.append("")
    lines.append(f"- **事件类型**：{plan.get('event_type', '')}")
    lines.append(f"- **传播目标**：{plan.get('user_goal', '')}")
    lines.append(f"- **目标受众**：{'、'.join(plan.get('target_audiences') or [])}")
    lines.append(f"- **平台**：{'、'.join(plan.get('platforms') or []) or '多平台'}")
    lines.append(f"- **交付物**：{'、'.join(plan.get('deliverables') or [])}")
    lines.append(f"- **风险点**：{'；'.join(plan.get('risk_points') or []) or '无'}")
    lines.append("")
    lines.append("执行步骤：")
    for i, step in enumerate(plan.get("execution_steps") or [], 1):
        lines.append(f"{i}. {step}")
    lines.append("")

    # 二、联网检索：只有开启或实际用过检索时才出现，避免无关过程信息干扰阅读
    if event.get("search_used") or event.get("search_enabled"):
        lines.append("## 二、联网检索（工具调用）")
        lines.append("")
        # 用 search_used 区分“调过但没结果”与“压根没触发”，二者对读者的含义不同
        lines.append(f"- 状态：{'已调用' if event.get('search_used') else '未触发（已有用户资料）'}"
                     f" ｜ 渠道：{event.get('search_provider') or '-'}")
        if event.get("search_note"):
            lines.append(f"- 说明：{event['search_note']}")
        if event.get("search_queries"):
            lines.append("- 查询词：" + "；".join(event["search_queries"]))
        hits = event.get("search_results") or []
        if hits:
            lines.append("")
            lines.append("| # | 标题 | 等级先验 | 来源 | 发布时间 | 链接 |")
            lines.append("|---|---|---|---|---|---|")
            for i, h in enumerate(hits, 1):
                lines.append(
                    f"| {i} | {h.get('title', '')} | {h.get('level_hint', '')} | "
                    f"{h.get('source_name', '')} | {h.get('published_time', '') or '-'} | {h.get('url', '')} |"
                )
            # 离线演示必须显式标注，避免读者把模拟结果当成真实检索
            if any(h.get("simulated") for h in hits):
                lines.append("")
                lines.append("> 注：本次为离线模拟检索结果（simulated），实际部署时由真实检索渠道返回。")
        else:
            # 没有结果时强调“不编造”：这是产品边界承诺，不是失败提示
            lines.append("- 检索未获得可用资料：Agent 不会因此编造内容，而是转入“补充资料”追问。")
        lines.append("> 联网检索来源未经人工核验，不得单独支撑“已确认”事实，须与官方通报/原始证据交叉验证。")
        lines.append("")

    # 三、事件概览：04 建模产出的结构化摘要；即使为空也保留标题，维持分节编号稳定
    ov = model.get("event_overview") or {}
    lines.append("## 三、事件概览")
    lines.append("")
    if ov:
        for k, label in [
            ("what_happened", "发生了什么"), ("when", "时间"), ("where", "地点"),
            ("who_involved", "涉及主体"), ("current_status", "当前状态"),
        ]:
            if ov.get(k):
                lines.append(f"- **{label}**：{ov[k]}")
    lines.append("")

    # 四、事实与证据表（事实底座）：每条主张都带状态/置信度/来源，便于逐条核对
    lines.append("## 四、事实与证据表（事实底座）")
    lines.append("")
    lines.append("| 编号 | 事实主张 | 状态 | 置信度 | 来源 | 人工审核 |")
    lines.append("|---|---|---|---|---|---|")
    for c in claims:
        # 把证据列表拼成来源 ID 字符串；没有证据时在表格里显示 "-"
        sids = "、".join(e.get("source_id", "") for e in (c.get("evidence") or []))
        lines.append(
            f"| {c.get('claim_id', '')} | {c.get('claim', '')} | {c.get('status', '')} "
            f"| {c.get('confidence', 0):.0%} | {sids or '-'} | {'是' if c.get('need_human_review') else '否'} |"
        )
    lines.append("")
    # 单独列出“禁止表述”：给编辑可直接执行的改写提示，而不只是标风险
    if any(c.get("forbidden_expression") for c in claims):
        lines.append("**不建议使用的表述**：")
        for c in claims:
            if c.get("forbidden_expression"):
                lines.append(f"- {c.get('claim_id')}：`{c['forbidden_expression']}`（{c.get('status')}）")
        lines.append("")
    # 仅由联网检索/非权威来源支撑的主张单独列出：对外引用时必须加限定语
    net_claims = [c for c in claims if c.get("verification_note")]
    if net_claims:
        lines.append(f"**需交叉核验（仅由联网检索/非权威来源支撑，共 {len(net_claims)} 条）**：")
        for c in net_claims:
            lines.append(f"- {c.get('claim_id')}：{c.get('claim')}")
        lines.append("")

    # 五、时间线：优先用 06 可视化包里已整理好的 timeline，回退到 04 建模的原始时间线
    timeline = packages.get("timeline") or {}
    items = timeline.get("items") or model.get("timeline") or []
    lines.append("## 五、事件时间线")
    lines.append("")
    if timeline.get("title"):
        lines.append(f"**{timeline.get('title')}**")
        lines.append("")
    for it in items:
        st = it.get("fact_status", "")
        # fact_status 用反引号标出：提醒编辑该时间点能否直接断言
        lines.append(f"- **{it.get('time', '')}**：{it.get('event', '')} ｜ `{st}` ｜ 来源：{'、'.join(it.get('source_ids') or []) or '-'}")
    lines.append("")

    # 六、多受众叙事版本：05 叙事产物的成品化卡片；无内容时整节省略
    cards = packages.get("audience_cards") or []
    if cards:
        lines.append("## 六、受众适配内容")
        lines.append("")
        for card in cards:
            lines.append(f"### {card.get('audience', '')}版")
            lines.append("")
            if card.get("headline"):
                lines.append(f"推荐标题：**{card.get('headline')}**")
                lines.append("")
            if card.get("body"):
                lines.append(card.get("body", ""))
                lines.append("")
        lines.append("")

    # 七、传播包：本文件中最接近“交付物”的一节——一页式事件卡 / 短视频脚本 / 社交文案，
    # 均按“可直接复制使用”组织。与仪表盘“输出优先、过程折叠”的思路一致，
    # 但 Markdown 常被单独转发，因此前六节的依据仍需保留，保证导出件可自证。
    lines.append("## 七、可视化传播包")
    lines.append("")
    ec = packages.get("event_card") or {}
    if ec:
        lines.append(f"### 一页式事件卡：{ec.get('title', '')}")
        lines.append("")
        if ec.get("core_message"):
            lines.append(f"- 核心信息：{ec['core_message']}")
        if ec.get("confirmed"):
            lines.append("- **已确认**：" + "；".join(ec["confirmed"]))
        if ec.get("unconfirmed"):
            lines.append("- **未确认/待核实**：" + "；".join(ec["unconfirmed"]))
        if ec.get("actions"):
            lines.append("- **行动建议**：" + "；".join(ec["actions"]))
        lines.append("")
    scripts = packages.get("video_scripts") or []
    for i, vs in enumerate(scripts, 1):
        lines.append(f"### 短视频脚本 {i}：{vs.get('title', '')}")
        lines.append("")
        if vs.get("hook"):
            lines.append(f"- 开场钩子：{vs['hook']}")
        if vs.get("voiceover"):
            lines.append(f"- 旁白：{vs['voiceover']}")
        if vs.get("shot_list"):
            lines.append("- 分镜：")
            for shot in vs.get("shot_list", []):
                if isinstance(shot, dict):
                    lines.append(f"  - 镜头{shot.get('shot', '')}：{shot.get('content', '')}（字幕：{shot.get('subtitle', '')}）")
        lines.append("")
    sp = packages.get("social_post") or {}
    if sp.get("title"):
        lines.append("### 社交文案")
        lines.append("")
        lines.append(f"- 标题：{sp.get('title')}")
        if sp.get("body"):
            lines.append(f"- 正文：{sp.get('body')}")
        lines.append("")

    # 八、来源：信源分级表；via_search 的来源额外标注“（检索）”，提示其可信度低于官方来源
    lines.append("## 八、信源分级")
    lines.append("")
    lines.append("| 编号 | 标题 | 类型 | 等级 | 发布者 | 偏差说明 |")
    lines.append("|---|---|---|---|---|---|")
    for s in sources:
        src_type = s.get("source_type", "")
        if s.get("via_search"):
            # 保留原类型并追加标记，而不是覆盖成“联网检索”，信息量更大
            src_type = (src_type or "联网检索") + "（检索）"
        bias = s.get("possible_bias", "") or "-"
        lines.append(
            f"| {s.get('source_id', '')} | {s.get('source_title', '')} | {src_type} "
            f"| {s.get('credibility_level', '')} | {s.get('publisher', '')} | {bias} |"
        )
    lines.append("")

    # 九、审校与指标：用覆盖率/拦截率量化“证据是否到位、未核实信息是否被拦住”
    lines.append("## 九、风险审校与质量指标")
    lines.append("")
    lines.append(f"- 审校结论：`{risk.get('verdict', '-')}` ｜ 风险等级：{risk.get('risk_level', '-')}")
    # 覆盖率 = 有来源支撑的主张 / 全部主张；括号内给出分子分母，避免只看百分比
    lines.append(f"- 来源覆盖率：{coverage.get('coverage_rate', 0) * 100:.1f}%（{coverage.get('sourced_claims', 0)}/{coverage.get('total_claims', 0)}）")
    lines.append(f"- 未核实信息 {coverage.get('unverified_claims', 0)} 条，泄漏 {coverage.get('leaked_claims', 0)} 条，拦截率 {coverage.get('interception_rate', 0) * 100:.1f}%")
    if event.get("revision_count"):
        lines.append(f"- 自动修订轮数：{event.get('revision_count')}")
    lines.append("")
    for issue in risk.get("issues") or []:
        if isinstance(issue, dict):
            lines.append(f"- ⚠ [{issue.get('category', '')}] {issue.get('detail', '')}（位置：{issue.get('location', '')}）")
    if risk.get("human_review_items"):
        lines.append("")
        lines.append("**人工审核项**：")
        for h in risk["human_review_items"]:
            lines.append(f"- {h}")
    lines.append("")
    # 固定尾注：明确“初稿 + 必须人工审核”的产品边界，避免导出件被当成定稿
    lines.append("---")
    lines.append("")
    lines.append("*本内容由“共识图”自动生成初稿，用于辅助编辑工作；高风险内容须经人工审核后方可对外发布。*")
    lines.append("")
    return "\n".join(lines)
