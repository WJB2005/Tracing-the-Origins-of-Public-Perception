"""明鉴清源 · 输入整理（待核实说法输入）。

对应设计文档功能「待核实说法输入」：接收事件问题、文字材料与公开链接，
并明确时间与适用范围；材料不足时明确提示需要补充的内容。

职责：
* 把前端/接口传来的松散 payload 规范化为后续流程统一使用的结构；
* 对材料做类型收敛（文字 / 链接 / 摘要）、数量截断与空值过滤；
* 收敛高级选项的取值范围，避免异常参数把后续调查拖垮；
* 对“缺材料、缺时间范围、缺适用范围”等情况生成人类可读的提示。

在调查流程中的位置：
    /api/mj/cases 请求 → [intake.validate_intake] → claims.decompose_claims
    → ingest.Ingestor 存快照 → provenance / evidence / distortion → report

与其他模块的关系：
* 上游：mingjian/api.py 收到 CaseIn 请求体后交给 service，再由 service 调用本函数；
* 下游：claims.py 使用 question 拆解主张，ingest.py 使用 materials 生成快照；
* 本模块只做“校验与整理”，不抓取、不推理、不写库，因此可以离线单独测试。
"""

from __future__ import annotations

from typing import Any

# 单次调查的材料上限：既控制抓取成本，也避免报告被海量材料淹没
MAX_MATERIALS = 30

# 高级选项默认值：所有上限都存在的原因是可预期地控制联网补查的成本与轮数
DEFAULT_OPTIONS = {
    "enable_search": True,      # 联网补查
    "max_claims": 8,            # 主张上限（控制成本）
    "max_rounds": 3,            # 补查轮数上限
    "budget_units": 24,         # 工具调用预算
    "max_sources": 12,          # 来源上限
}


def validate_intake(payload: dict[str, Any]) -> dict[str, Any]:
    """校验并规范化输入。

    输入：
        payload —— 来自接口的字典，可含 question/claim、materials、scope_time、
        scope_area、options 以及若干顶层开关。
    输出：
        {question, materials, scope_time, scope_area, options, warnings}。
        materials 为**完整对象**列表（kind/title/url/text/publisher/publish_time/
        is_abstract），不做换行拆分——一份材料就是一个来源，这是后续“来源数量
        ≠ 独立证据数量”判断的基础。
    副作用：
        * 只抛 ValueError（既无说法也无材料时），不写库、不发请求；
        * 会截断超过 MAX_MATERIALS 的材料，并写入 warnings 说明。
    流程位置：
        调查流程的第一步。这里产生的 warnings 会一路传递到事实档案，用来解释
        “为什么本次结论的覆盖面有限”。
    """
    # 说法允许用 question 或 claim 两个字段名，任一存在即可
    question = str(payload.get("question") or payload.get("claim") or "").strip()
    raw_materials = payload.get("materials") or []
    # 允许只传单个对象（而不是列表），减少调用方出错的机会
    if isinstance(raw_materials, dict):
        raw_materials = [raw_materials]
    # 允许直接传一段字符串，视作一份文字材料
    if isinstance(raw_materials, str):
        raw_materials = [{"kind": "text", "text": raw_materials}]

    materials: list[dict] = []
    normalized: list[dict[str, Any]] = []
    # 第一遍：把纯字符串条目补成对象，丢弃非字典的脏数据
    for item in raw_materials:
        if isinstance(item, str):
            item = {"kind": "text", "text": item}
        if not isinstance(item, dict):
            continue
        normalized.append(item)
    # 第二遍：按上限截断，逐条归一化字段
    for item in normalized[:MAX_MATERIALS]:
        # kind 缺省时按是否带 url 推断，再统一小写
        kind = str(item.get("kind") or ("url" if item.get("url") else "text")).lower()
        text = str(item.get("text") or "")
        url = str(item.get("url") or "").strip()
        # 链接类必须有 url；非链接类必须有正文，否则视为无效材料直接跳过
        if kind == "url" and not url:
            continue
        if kind != "url" and not text.strip():
            continue
        materials.append(
            {
                "kind": kind,
                "title": str(item.get("title") or "").strip(),
                "url": url,
                "text": text,
                # 发布者与发布时间是后面判断“出处”和“新旧”的依据，缺失就留空
                "publisher": str(item.get("publisher") or "").strip(),
                "publish_time": str(item.get("publish_time") or "").strip(),
                # 摘要/转述只能当线索（evidence.py 会据此把权重上限压到 0.3）
                "is_abstract": bool(item.get("is_abstract")) or kind == "abstract",
            }
        )

    # 完全没有任何可核查对象时直接报错：与其产出一份空报告，不如让调用方补输入
    if not question and not materials:
        raise ValueError("请提供需要核实的说法，或至少提交一份材料")

    # 高级选项：先铺默认值，再用调用方提供的值覆盖，只接受已知键
    options = dict(DEFAULT_OPTIONS)
    given = payload.get("options") or {}
    if isinstance(given, dict):
        for key, value in given.items():
            if key in options and value is not None:
                options[key] = value
    # 高级选项中的开关也可直接写在顶层（前端表单）
    for key in ("enable_search",):
        if payload.get(key) is not None:
            options[key] = bool(payload[key])
    # 数值型选项统一夹到合理区间：防止 0/负数/超大值把调查放大或压死
    try:
        options["max_claims"] = max(1, min(int(options["max_claims"]), 20))
        options["max_rounds"] = max(1, min(int(options["max_rounds"]), 6))
        options["budget_units"] = max(4, min(int(options["budget_units"]), 100))
        options["max_sources"] = max(1, min(int(options["max_sources"]), 40))
    except (TypeError, ValueError):
        # 类型不可转换时整体回退默认值，而不是让整个调查失败
        options.update(DEFAULT_OPTIONS)

    # 警告不是错误：它们会随档案一起展示，帮助读者理解结论的覆盖面
    warnings: list[str] = []
    if not materials:
        warnings.append("尚未提交任何材料：将仅依据待核实说法拆解主张，并尝试联网补查原文。")
    if not str(payload.get("scope_time") or "").strip():
        warnings.append("未指定适用时间范围：结论将默认只覆盖本次收集范围内的材料。")
    if not str(payload.get("scope_area") or "").strip():
        warnings.append("未指定适用范围（地区/机构）：涉及范围的判断会保持保留表述。")
    if len(normalized) > MAX_MATERIALS:
        warnings.append(f"材料数量超过上限 {MAX_MATERIALS} 份，已截断。")

    # 返回结构即为下游模块的“输入契约”：字段名一改，claims/ingest 都要跟着改
    return {
        "question": question,
        "materials": materials,
        "scope_time": str(payload.get("scope_time") or "").strip(),
        "scope_area": str(payload.get("scope_area") or "").strip(),
        "options": options,
        "warnings": warnings,
    }
