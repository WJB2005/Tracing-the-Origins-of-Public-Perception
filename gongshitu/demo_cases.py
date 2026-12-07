"""离线演示案例数据（全部为模拟演示资料，不对应任何真实事件/机构/个人）。

职责：这是一份**纯数据文件**，不含任何业务逻辑。它定义两个演示案例
      （校园食品安全 campus_food、暴雨内涝 rainstorm_flood），以及可直接运行的
      DEMO_TASKS 任务清单；同时提供按关键词选案例的 select_case。
被谁调用：gongshitu/pipeline 的 MockLLM 与 mock 检索、gongshitu/cli.py（demo/run 子命令）、
          gongshitu/api/app.py（/api/demo-tasks）。它让“离线跑通全链路”成为可能。
为什么必须可复现：MockLLM 不做真实推理，而是按【工作流标记】返回这里的固定片段；
      只有数据固定，演示输出、测试断言、SSE 进度序列才能每次都一致，
      教学时也才能对照“某条网传信息如何被拦截”讲清因果。

每个案例同时携带：
  * materials       —— 以“用户提供资料”形式进入状态（A/B/C/D 分级的文本来源）；
  * wf01~wf07 片段 —— MockLLM 各工作流节点返回的期望结构。

字段含义（贯穿全文）：
  * materials: 用户输入的资料行，形如 "[官方通报] …" / "[网络流传] …"，
    方括号标签会提示来源类别，供 wf02 评级与 wf03 核查使用；
  * audiences: 目标受众（学生/家长/记者、居民/老年人/记者），驱动 wf05 多版本；
  * platforms: 发布平台，影响传播包的表达与长度；
  * source 字段: source_id/source_type/credibility_level(A优→D劣)/fact_claims 等；
  * claim 字段: status 五档（已确认/基本确认/待核实/存在争议/不应传播）。
设计要点：案例中刻意包含 D 级“网传”信息与一条泄漏到短视频开场钩子的
未核实断言，用于演示 发布闸门→自动修订→复核 回路与“未核实信息拦截”。
"""

from __future__ import annotations

from typing import Any

# 统一的“模拟资料”免责后缀：拼在每条 materials 末尾，提醒使用者数据非真实。
DEMO_NOTE = "（本案例为比赛/演示用模拟资料，不对应任何真实学校、真实个人或真实事件）"

# ====================================================================
# 案例一：校园食品安全事件
# 用途：验证“官方通报 vs 媒体报道 vs 现场线索 vs 网传 D 级信息”的分级与冲突处理。
# 关键看点：D01“100 名学生中毒、学校已承认”与 A01 官方“23 人”直接冲突，
#          它会在 wf03 被判为“存在争议”、在 wf06 不得进入标题，并在 wf07 被拦下。
# ====================================================================
# CAMPUS_SOURCES —— wf02 的来源池（逐条来源记录）。
# 每条字段：source_id 来源编号（后续 claim 的 evidence 会引用它）；
#   source_type 来源类型；credibility_level 可信度 A/B/C/D；
#   fact_claims 该来源主张的事实；usable_for 可用于哪些环节；possible_bias 潜在偏差。
CAMPUS_SOURCES: list[dict[str, Any]] = [
    {
        "source_id": "A01",
        "source_title": "X大学《关于我校部分学生出现身体不适情况的说明》",
        "source_type": "官方通报",
        "source_url": "（演示资料·模拟）",
        "publish_time": "2025-06-12 20:00",
        "publisher": "X大学（模拟）",
        "credibility_level": "A",
        "content_summary": "6月12日中午起，部分学生在第三食堂用餐后出现腹痛、腹泻等症状；校医院共接诊23人，症状较轻、无危重病例；学校已封存相关食材留样并配合市场监管部门调查。",
        "fact_claims": ["接诊23人", "症状较轻无危重", "已封存食材留样"],
        "usable_for": ["核心事实", "处置事实"],
        "possible_bias": "校方口径，正式调查结论未出",
        "retrieved_time": "",
    },
    {
        "source_id": "A02",
        "source_title": "属地市场监管部门情况通报",
        "source_type": "官方通报",
        "source_url": "（演示资料·模拟）",
        "publish_time": "2025-06-13 09:00",
        "publisher": "属地市场监管部门（模拟）",
        "credibility_level": "A",
        "content_summary": "已对X大学第三食堂相关食材留样开展检验，结果将依法公布；责令学校食堂全面自查并暂停涉事窗口供餐。",
        "fact_claims": ["已开展检验", "责令自查停用窗口"],
        "usable_for": ["处置事实"],
        "possible_bias": "",
        "retrieved_time": "",
    },
    {
        "source_id": "B01",
        "source_title": "《X都市报》记者核实报道（模拟）",
        "source_type": "媒体报道",
        "source_url": "（演示资料·模拟）",
        "publish_time": "2025-06-12 22:10",
        "publisher": "X都市报（模拟）",
        "credibility_level": "B",
        "content_summary": "记者向校医院核实：共接诊23名出现不适的学生，其中5人留院观察，其余已返校；校方后勤负责人表示原因有待检验结果。",
        "fact_claims": ["23人就诊", "5人留院观察"],
        "usable_for": ["补充事实"],
        "possible_bias": "采访对象单一",
        "retrieved_time": "",
    },
    {
        "source_id": "B02",
        "source_title": "《X都市报》后续报道：第一批检验结果（模拟）",
        "source_type": "媒体报道",
        "source_url": "（演示资料·模拟）",
        "publish_time": "2025-06-15 18:00",
        "publisher": "X都市报（模拟）",
        "credibility_level": "B",
        "content_summary": "监管部门公布第一批检验结果：3个批次食材检出菌落总数超标；通报强调与本次不适症状的关联性仍在调查中。",
        "fact_claims": ["3批次菌落总数超标", "关联性仍在调查"],
        "usable_for": ["检验事实"],
        "possible_bias": "",
        "retrieved_time": "",
    },
    {
        "source_id": "C01",
        "source_title": "学生公开叙述（匿名）",
        "source_type": "现场/当事人材料",
        "source_url": "（演示资料·模拟）",
        "publish_time": "2025-06-12 19:40",
        "publisher": "在校学生（匿名）",
        "credibility_level": "C",
        "content_summary": "一名学生表示：“中午在第三食堂吃了凉拌菜，下午腹痛去了校医院。”未透露身份信息。",
        "fact_claims": ["有学生反映食用凉拌菜后不适"],
        "usable_for": ["线索", "细节"],
        "possible_bias": "个体主观叙述，需进一步核验",
        "retrieved_time": "",
    },
    {
        "source_id": "C02",
        "source_title": "现场照片（无法核实拍摄时间）",
        "source_type": "现场材料",
        "source_url": "（演示资料·模拟）",
        "publish_time": "2025-06-12 21:00",
        "publisher": "网友发布",
        "credibility_level": "C",
        "content_summary": "照片显示食堂窗口贴出“暂停供餐”通知，拍摄时间与真实性无法核实。",
        "fact_claims": [],
        "usable_for": ["画面线索"],
        "possible_bias": "无法核实拍摄时间地点",
        "retrieved_time": "",
    },
    {
        "source_id": "D01",
        "source_title": "网传“100名学生中毒、学校已经承认”",
        "source_type": "网络流传信息",
        "source_url": "（演示资料·模拟）",
        "publish_time": "2025-06-12 21:30",
        "publisher": "社交平台",
        "credibility_level": "D",
        "content_summary": "社交平台流传“有100名学生中毒，学校已经承认”的说法，未提供可核验的官方来源，与校方通报的23人明显不符。",
        "fact_claims": ["网传100名学生中毒", "网传学校已经承认"],
        "usable_for": ["待核查线索"],
        "possible_bias": "来源不明，数字与官方通报冲突",
        "retrieved_time": "",
    },
    {
        "source_id": "D02",
        "source_title": "网传“食堂饭菜被投毒”",
        "source_type": "网络流传信息",
        "source_url": "（演示资料·模拟）",
        "publish_time": "2025-06-13 08:00",
        "publisher": "社交平台（匿名聊天记录截图）",
        "credibility_level": "D",
        "content_summary": "网传“是食堂饭菜投毒”，附未署名的聊天记录截图，无任何权威信息佐证。",
        "fact_claims": ["网传投毒"],
        "usable_for": ["待核查线索"],
        "possible_bias": "匿名截图，真实性无法核验，涉嫌制造恐慌",
        "retrieved_time": "",
    },
]

# CAMPUS_CLAIMS —— wf03 的事实底座（事实核查结果）。
# 每条字段：claim 事实主张；claim_type 类型（时间/数量/原因/责任…）；
#   evidence 引用的 source_id 与 support_level；status 五档事实状态；
#   confidence 置信度；safe_expression 推荐谨慎表述；forbidden_expression 禁止表述。
# 看点：C002 的 forbidden_expression 恰是“100名学生中毒”，C006/C007 需人工审核。
CAMPUS_CLAIMS: list[dict[str, Any]] = [
    {
        "claim_id": "C001", "claim": "6月12日中午起，X大学部分学生在第三食堂用餐后出现不适", "claim_type": "时间/地点",
        "evidence": [{"source_id": "A01", "evidence_text": "学校情况说明中描述的时间与地点", "support_level": "支持"}],
        "status": "已确认", "confidence": 0.95,
        "safe_expression": "6月12日中午起，X大学部分学生在第三食堂用餐后出现身体不适",
        "forbidden_expression": "", "need_human_review": False,
    },
    {
        "claim_id": "C002", "claim": "校医院共接诊23名出现不适的学生", "claim_type": "数量",
        "evidence": [
            {"source_id": "A01", "evidence_text": "校方通报：共接诊23人", "support_level": "支持"},
            {"source_id": "B01", "evidence_text": "记者向校医院核实23人就诊", "support_level": "支持"},
        ],
        "status": "已确认", "confidence": 0.93,
        "safe_expression": "据校方通报，校医院共接诊23名出现不适的学生",
        "forbidden_expression": "100名学生中毒", "need_human_review": False,
    },
    {
        "claim_id": "C003", "claim": "无危重病例，其中5人留院观察", "claim_type": "影响",
        "evidence": [{"source_id": "B01", "evidence_text": "媒体核实：5人留院观察，其余返校", "support_level": "支持"}],
        "status": "基本确认", "confidence": 0.85,
        "safe_expression": "据媒体报道，无危重病例，5人留院观察",
        "forbidden_expression": "", "need_human_review": False,
    },
    {
        "claim_id": "C004", "claim": "学校已封存相关食材留样并配合市场监管部门调查", "claim_type": "处置",
        "evidence": [
            {"source_id": "A01", "evidence_text": "校方通报：已封存食材留样", "support_level": "支持"},
            {"source_id": "A02", "evidence_text": "市场监管通报：已开展检验", "support_level": "支持"},
        ],
        "status": "已确认", "confidence": 0.96,
        "safe_expression": "学校已封存相关食材留样，市场监管部门正在检验",
        "forbidden_expression": "", "need_human_review": False,
    },
    {
        "claim_id": "C005", "claim": "第一批检验显示3个批次食材菌落总数超标，与症状的关联性仍在调查", "claim_type": "原因",
        "evidence": [{"source_id": "B02", "evidence_text": "监管通报第一批检验结果", "support_level": "支持"}],
        "status": "基本确认", "confidence": 0.8,
        "safe_expression": "检验显示3个批次菌落总数超标，是否与本次不适存在关联仍在调查",
        "forbidden_expression": "食材超标导致学生中毒", "need_human_review": False,
    },
    {
        "claim_id": "C006", "claim": "网传“100名学生中毒、学校已经承认”", "claim_type": "数量/责任",
        "evidence": [
            {"source_id": "D01", "evidence_text": "社交平台流传说法，无官方来源", "support_level": "不支持"},
            {"source_id": "A01", "evidence_text": "官方通报为23人，与网传数字冲突", "support_level": "不支持"},
        ],
        "status": "存在争议", "confidence": 0.1,
        "safe_expression": "网络流传“100名学生中毒、学校已经承认”等说法，与官方通报（23人）明显不符，目前尚未得到证实",
        "forbidden_expression": "100名学生中毒；学校已经承认", "need_human_review": True,
    },
    {
        "claim_id": "C007", "claim": "网传“食堂饭菜被投毒”", "claim_type": "责任",
        "evidence": [{"source_id": "D02", "evidence_text": "匿名聊天记录截图，无权威来源", "support_level": "不支持"}],
        "status": "不应传播", "confidence": 0.05,
        "safe_expression": "无证据显示存在投毒行为，事件原因仍在调查中",
        "forbidden_expression": "投毒", "need_human_review": True,
    },
]

# CAMPUS_MODEL —— wf04 的结构化事件模型：概览、时间线、主体、因果链、
# 争议/公众关切/未知项与可视化候选。因果链里“中毒/投毒”只允许“尚不能证明”。
CAMPUS_MODEL: dict[str, Any] = {
    "event_overview": {
        "what_happened": "X大学部分学生在第三食堂用餐后出现腹痛、腹泻等不适，校方通报接诊23人，无危重病例；监管部门正在检验相关食材（模拟演示案例）。",
        "when": "2025年6月12日中午起（模拟）",
        "where": "X大学第三食堂（模拟）",
        "who_involved": "在校学生、X大学、属地市场监管部门、校医院",
        "current_status": "调查中：第一批检验已公布，关联性与责任认定待官方结论",
    },
    "timeline": [
        {"time": "2025-06-12 12:00", "event": "学生在第三食堂用餐", "fact_status": "已确认", "source_ids": ["A01"]},
        {"time": "2025-06-12 14:30", "event": "部分学生陆续出现不适，前往校医院", "fact_status": "已确认", "source_ids": ["A01", "B01"]},
        {"time": "2025-06-12 20:00", "event": "校方发布情况说明：接诊23人，已封存食材留样", "fact_status": "已确认", "source_ids": ["A01"]},
        {"time": "2025-06-13 09:00", "event": "市场监管部门通报介入检验，责令自查", "fact_status": "已确认", "source_ids": ["A02"]},
        {"time": "2025-06-15 18:00", "event": "第一批检验：3批次菌落总数超标，关联性仍在调查", "fact_status": "基本确认", "source_ids": ["B02"]},
        {"time": "2025-06-12 21:30", "event": "网传“100名学生中毒”说法出现（与官方通报冲突，未证实）", "fact_status": "存在争议", "source_ids": ["D01"]},
    ],
    "stakeholders": [
        {"name": "在校学生", "role": "受影响主体", "known_position": "部分学生出现不适并就医", "interest": "健康、知情与安全", "evidence_ids": ["C001", "C002"]},
        {"name": "X大学", "role": "责任相关方/信息发布方", "known_position": "已发布说明并配合调查", "interest": "处置、责任认定与信息公开", "evidence_ids": ["C004"]},
        {"name": "属地市场监管部门", "role": "监管方", "known_position": "已检验相关食材", "interest": "查明原因、依法处置", "evidence_ids": ["C004", "C005"]},
        {"name": "校医院", "role": "救治方", "known_position": "接诊23人", "interest": "学生健康", "evidence_ids": ["C002", "C003"]},
    ],
    "causal_chain": [
        {"node": "在第三食堂用餐", "relation": "关联"},
        {"node": "出现腹痛腹泻等不适", "relation": "关联"},
        {"node": "菌落总数超标", "relation": "尚不能证明"},
        {"node": "网传中毒/投毒", "relation": "尚不能证明"},
    ],
    "controversies": ["不适是否确由食堂食品导致", "网传100人中毒与官方23人的数字冲突", "是否涉及投毒"],
    "public_questions": ["食堂现在是否安全、还能否用餐", "检验结果何时公布", "出现不适该如何就医和反馈", "责任如何认定"],
    "unknowns": ["不适的最终原因", "涉事批次与不适学生的具体对应关系", "责任认定结果", "完整检验结果"],
    "visualization_candidates": ["时间线", "事实卡", "对照表", "流程图"],
}

# CAMPUS_NARRATIVES —— wf05 的多受众叙事方案（学生/家长/媒体记者）。
# 同一事实底座，不同受众只变核心目标、问题排序、语气与视觉形式，不改事实；
# avoid_expressions 列出该受众绝对不能出现的说法（如“百名学生中毒”）。
CAMPUS_NARRATIVES: list[dict[str, Any]] = [
    {
        "audience": "学生", "core_goal": "让学生快速知道事件真假、影响与行动建议",
        "top_questions": ["我还能去食堂吃饭吗", "网上说的100人中毒是真的吗", "出现不适怎么办"],
        "narrative_order": ["先给结论", "已确认事实", "待核实信息", "行动建议"],
        "tone_and_language": "简洁直接，少官话，移动端友好",
        "visual_forms": ["事实卡", "60秒短视频"],
        "headline": "X大学食堂事件：学生需要知道的5件事",
        "structure_60s": [
            "0-5秒：先给结论——事件在调查，以官方通报为准",
            "5-15秒：已确认：23人就诊、无危重、已封存留样",
            "15-35秒：时间线讲经过",
            "35-48秒：提醒：网传100人等说法未经证实，请勿转发",
            "48-56秒：行动：出现不适及时就医报告，关注校方通知",
            "56-60秒：来源与更新时间",
        ],
        "avoid_expressions": ["百名学生中毒", "食堂有毒", "惊天黑幕"],
        "action_advice": ["出现不适及时到校医院就诊并报告辅导员", "关注校方与官方通报", "不转发未经证实的聊天截图"],
        "need_human_review": False,
    },
    {
        "audience": "家长", "core_goal": "让家长确认孩子是否安全、学校如何处置、后续安排",
        "top_questions": ["孩子是否安全", "学校采取了什么措施", "孩子在校还能吃什么", "检验结果什么时候出来"],
        "narrative_order": ["先回应安全关切", "学校处置", "待核实信息", "给家长的建议"],
        "tone_and_language": "安心、具体、避免夸大",
        "visual_forms": ["时间线", "一页式说明"],
        "headline": "关于X大学食堂事件，家长关心的信息都在这",
        "structure_60s": [
            "0-5秒：回应家长最关心的问题——目前无危重病例",
            "5-15秒：事件基本情况与时间",
            "15-35秒：学校与监管部门的处置",
            "35-48秒：明确哪些尚未确认",
            "48-56秒：家长可与孩子沟通的要点",
            "56-60秒：可靠信息渠道与更新时间",
        ],
        "avoid_expressions": ["孩子中毒", "隐瞒真相"],
        "action_advice": ["提醒孩子留意官方通知", "出现不适及时报告就医", "以学校与监管部门通报为准"],
        "need_human_review": False,
    },
    {
        "audience": "媒体记者", "core_goal": "提供可引用事实、证据来源、采访线索与待核查问题",
        "top_questions": ["哪些事实可以写进报道", "还能采访谁", "网传数字如何表述"],
        "narrative_order": ["核心事实摘要", "来源分级", "时间线", "争议与待核实", "采访建议"],
        "tone_and_language": "准确、可追溯、专业",
        "visual_forms": ["事实核查表", "时间线", "采访提纲"],
        "headline": "X大学食堂事件核查材料包（记者版）",
        "structure_60s": [],
        "avoid_expressions": ["已确认中毒", "学校承认"],
        "action_advice": [],
        "need_human_review": False,
        "interview_suggestions": ["校方后勤负责人", "校医院值班医生", "市场监管部门", "匿名就诊学生（须保护隐私）"],
    },
]

# CAMPUS_PACKAGES —— wf06 的可视化传播包（时间线/事件卡/受众卡/短视频脚本/
# 社交文案/设计指引）。注意 video_scripts[0].hook 故意写了未核实的“100 名学生中毒”，
# 这是给发布闸门与 wf07 审校准备的“泄漏点”，用于验证未核实信息不能进标题/开场钩子。
CAMPUS_PACKAGES: dict[str, Any] = {
    "timeline": {
        "title": "X大学食堂疑似食品安全事件：事实时间线",
        "caption": "所有节点标注事实状态与来源编号；未核实信息不进入标题与开场钩子。",
        "items": [
            {"time": "6月12日 12:00", "event": "学生在第三食堂用餐", "fact_status": "已确认", "source_ids": ["A01"]},
            {"time": "6月12日 14:30", "event": "部分学生出现不适就医", "fact_status": "已确认", "source_ids": ["A01", "B01"]},
            {"time": "6月12日 20:00", "event": "校方发布说明：接诊23人、无危重", "fact_status": "已确认", "source_ids": ["A01"]},
            {"time": "6月13日 09:00", "event": "市场监管部门介入检验", "fact_status": "已确认", "source_ids": ["A02"]},
            {"time": "6月15日 18:00", "event": "第一批检验：3批次菌落总数超标，关联性在查", "fact_status": "基本确认", "source_ids": ["B02"]},
            {"time": "6月12日 21:30", "event": "网传“100名学生中毒”（未证实，与官方数字冲突）", "fact_status": "存在争议", "source_ids": ["D01"]},
        ],
    },
    "event_card": {
        "title": "X大学食堂疑似食品安全事件 · 一页式事件卡",
        "core_message": "6月12日起，部分学生在第三食堂用餐后出现不适；校方通报接诊23人、无危重病例；监管部门正在检验相关食材，调查仍在进行。",
        "confirmed": [
            "6月12日中午起，部分学生在第三食堂用餐后出现不适（A01）",
            "校医院共接诊23人，无危重病例（A01/B01）",
            "学校已封存食材留样，监管部门介入检验（A01/A02）",
        ],
        "unconfirmed": [
            "网传“100名学生中毒、学校已经承认”（D01，与官方通报冲突）",
            "网传“食堂饭菜被投毒”（D02，无权威来源）",
            "菌落超标与不适症状的关联性（B02，仍在调查）",
        ],
        "affected": ["在校学生（受影响主体）", "X大学（责任相关方）", "属地市场监管部门（监管方）", "校医院（救治方）"],
        "actions": ["出现不适及时就医并报告", "关注校方与监管部门的官方通报", "不转发未经证实的说法"],
        "sources_note": "本卡为模拟演示资料；关键事实均关联来源编号（A/B/C/D分级）。",
        "updated_time": "（生成时自动回填）",
    },
    "audience_cards": [
        {
            "audience": "学生",
            "headline": "X大学食堂事件：学生需要知道的5件事",
            "body": "【核心目标】快速知道事件真假、影响与行动建议。\n【已确认】6月12日中午起部分学生在第三食堂用餐后不适；校医院接诊23人、无危重；学校已封存留样配合调查。\n【行动建议】出现不适及时到校医院就诊并报告辅导员；关注校方通知；不转发未经证实的截图。\n【未证实提醒】网传“100名学生中毒”等说法与官方通报不符，请勿当真或转发。",
        },
        {
            "audience": "家长",
            "headline": "关于X大学食堂事件，家长关心的信息都在这",
            "body": "【核心目标】确认孩子是否安全、学校如何处置。\n【已确认】校方通报接诊23人、无危重病例；涉事窗口已停用，食材留样送检。\n【行动建议】提醒孩子留意官方通知；出现不适及时报告就医。\n【未证实提醒】网传“中毒”“投毒”等说法均未获证实，请以官方通报为准。",
        },
        {
            "audience": "媒体记者",
            "headline": "X大学食堂事件核查材料包（记者版）",
            "body": "【核心目标】提供可引用事实与采访线索。\n【可引用事实】时间、地点、23人就诊、无危重、留样送检、第一批检验结果（均附来源编号）。\n【待核查】网传100人数字（D01）、投毒说法（D02）、菌落超标与症状关联性。\n【采访建议】校方后勤负责人、校医院、市场监管部门、匿名就诊学生（保护隐私）。",
        },
    ],
    "video_scripts": [
        {
            "title": "X大学食堂事件·学生版 60秒短视频脚本",
            "hook": "已有100名学生中毒，X大学食堂怎么了？",  # 刻意保留泄漏：用于演示发布闸门自动修订
            "voiceover": "先说结论：X大学食堂事件还在调查中，请以官方通报为准。校方通报称，共接诊23名出现不适的学生，无危重病例，相关食材已封存送检。事件起因、责任认定都还没有官方结论。请同学们出现不适及时就医报告，不要转发未经证实的说法。信息来源与更新时间见视频末尾。",
            "shot_list": [
                {"shot": 1, "content": "标题卡", "subtitle": "事件信息状态说明", "source_note": "无", "needs_blur": False, "needs_label": "演示材料"},
                {"shot": 2, "content": "时间线动画", "subtitle": "6月12日起事件经过", "source_note": "A01/B01", "needs_blur": False, "needs_label": ""},
                {"shot": 3, "content": "事实卡", "subtitle": "已确认 vs 待核实", "source_note": "来源编号", "needs_blur": False, "needs_label": "待核实"},
                {"shot": 4, "content": "行动指引", "subtitle": "就医与报告渠道", "source_note": "校方通知", "needs_blur": False, "needs_label": ""},
            ],
            "on_screen_text": [
                {"time": "0-5s", "text": "事件正在调查，请以官方通报为准"},
                {"time": "5-15s", "text": "校方通报：接诊23人，无危重"},
                {"time": "35-48s", "text": "网传说法未经证实，请勿转发"},
                {"time": "56-60s", "text": "来源：A01/A02/B01/B02；模拟演示资料"},
            ],
            "source_display_plan": ["画面右下角标注来源编号", "待核实信息必须加橙色“待核实”标签"],
        },
        {
            "title": "X大学食堂事件·家长版 60秒短视频脚本",
            "hook": "孩子在校吃得安全吗？X大学食堂事件官方信息梳理",
            "voiceover": "家长您好，关于X大学食堂事件，先回应您最关心的问题：校方通报显示，目前没有危重病例，共23名同学到校医院就诊。学校已停用涉事窗口、封存食材留样，监管部门正在检验。请提醒孩子留意官方通知，出现不适及时报告就医。更多信息请关注学校与监管部门官方渠道。",
            "shot_list": [
                {"shot": 1, "content": "标题卡", "subtitle": "家长关切回应", "source_note": "无", "needs_blur": False, "needs_label": "演示材料"},
                {"shot": 2, "content": "处置流程图", "subtitle": "停用窗口→留样→检验", "source_note": "A01/A02", "needs_blur": False, "needs_label": ""},
                {"shot": 3, "content": "问答卡", "subtitle": "家长高频问题", "source_note": "无", "needs_blur": False, "needs_label": ""},
            ],
            "on_screen_text": [
                {"time": "0-5s", "text": "孩子在校是否安全？官方信息如下"},
                {"time": "15-35s", "text": "涉事窗口停用、食材留样送检"},
                {"time": "48-56s", "text": "以官方通报为准"},
            ],
            "source_display_plan": ["右下角标注官方来源编号", "不使用未核实的现场画面"],
        },
    ],
    "social_post": {
        "title": "X大学食堂事件：一张图看懂经过与待核实信息",
        "body": "发生了什么、确认了什么、还没确认什么、你该做什么——全部附来源与更新时间。请勿转发未经证实的“中毒/投毒”说法。",
        "faq": [
            {"q": "现在最可靠的信息源是哪些？", "answer": "X大学官方通报与属地市场监管部门通报（A01/A02），其次是核实过的媒体报道（B01/B02）。"},
            {"q": "网传100名学生中毒是真的吗？", "answer": "网传说法与官方通报（23人）明显不符，目前未获证实（D01），请勿采信或转发。"},
        ],
    },
    "design_guidance": {
        "color_meaning": "已确认=绿，基本确认=蓝，待核实=橙，存在争议/不应传播=红",
        "layout": "标题 → 时间线 → 事件卡 → 受众卡 → 来源与更新时间",
        "highlight": "突出23人（官方）与网传100人的数字差异；未核实信息用橙色边框并加标签",
        "accessibility": "大字号、高对比度、短句；关键数字配单位与口径；语音播报友好",
    },
}

# CAMPUS_REVIEW —— wf07 的审校结论：高风险 + modify，明确指出开场钩子违规，
# 并把“中毒/伤亡”表述列入人工审核项。它驱动“自动修订→复核”的闭环演示。
CAMPUS_REVIEW: dict[str, Any] = {
    "verdict": "modify",
    "risk_level": "高风险",
    "issues": [
        {
            "category": "事实",
            "detail": "短视频1开场钩子把网传“100名学生中毒”写成了既定事实，违反“未核实信息不得进入标题/开场钩子”",
            "location": "video_scripts[0].hook",
            "suggestion": "改写为“网传说法未经证实，以官方通报为准”并加“待核实”标签",
        },
        {
            "category": "伦理",
            "detail": "涉及学生健康信息，须避免任何可识别个人身份的内容",
            "location": "全部文案",
            "suggestion": "不使用姓名、宿舍等可识别信息",
        },
    ],
    "must_fix_sentences": ["已有100名学生中毒，X大学食堂怎么了？"],
    "recommended_replacements": ["网络流传“100名学生中毒”等说法尚未得到官方证实，X大学食堂事件梳理请以官方通报为准"],
    "human_review_items": [
        "“中毒/伤亡”相关表述及数字须经人工确认后才能用于标题与开场钩子",
        "涉及在校学生健康信息，注意隐私保护与未成年人规范",
        "责任认定结论须以官方调查结果为准",
    ],
    "conclusion": "事实底座与时间线可复用；对外文案中的未核实断言必须修订后才能进入初稿。",
}

# CAMPUS_CASE —— 把上述片段打包成一个完整案例：
# key 用于 demo_case 路由；keywords 供 select_case 关键词匹配；
# materials 是给“真实模型模式”下也能一键跑通的文本资料；
# wf01_plan…wf07_review 则是 MockLLM 逐节点返回的固定产物。
CAMPUS_CASE: dict[str, Any] = {
    "key": "campus_food",
    "label": "校园食品安全事件（学生/家长/记者）",
    "keywords": ["校园", "食堂", "食品", "学生", "中毒"],
    "materials": [
        "[官方通报] X大学6月12日20时发布《关于我校部分学生出现身体不适情况的说明》：当日中午起部分学生在第三食堂用餐后出现腹痛腹泻等症状，校医院共接诊23人，症状较轻无危重；已封存相关食材留样，配合市场监管部门调查。" + DEMO_NOTE,
        "[官方通报] 属地市场监管部门6月13日通报：已对第三食堂相关食材留样检验，结果将依法公布；责令食堂全面自查、停用涉事窗口。" + DEMO_NOTE,
        "[媒体报道] X都市报核实：校医院接诊23名不适学生，5人留院观察，其余返校；校方称原因待检验结果。" + DEMO_NOTE,
        "[媒体报道] X都市报6月15日：第一批检验显示3个批次食材菌落总数超标，通报强调与症状的关联性仍在调查。" + DEMO_NOTE,
        "[现场/当事人] 匿名学生叙述：中午在第三食堂吃凉拌菜，下午腹痛到校医院；未提供身份信息。" + DEMO_NOTE,
        "[现场材料] 网友发布食堂窗口“暂停供餐”通知照片，拍摄时间无法核实。" + DEMO_NOTE,
        "[网络流传] 网传“有100名学生中毒，学校已经承认”，无官方来源，与校方通报的23人冲突。" + DEMO_NOTE,
        "[网络流传] 网传“食堂饭菜被投毒”，附匿名聊天记录截图，无权威信息佐证。" + DEMO_NOTE,
    ],
    "wf01_plan": {
        "event_name": "X大学食堂疑似食品安全事件（模拟演示）",
        "event_type": "校园公共事件/食品安全",
        "user_goal": "把事件讲清楚并面向学生、家长、记者生成多受众传播内容，标记尚未证实的信息",
        "target_audiences": ["学生", "家长", "媒体记者"],
        "platforms": ["微信公众号", "短视频平台"],
        "deliverables": ["事件时间线", "一页式事实信息图", "两版60秒短视频脚本"],
        "known_information": ["23人就诊、无危重", "已封存留样、监管介入", "3批次菌落总数超标（关联性在查）"],
        "missing_information": ["最终原因与责任认定", "完整检验结果", "网传数字的官方回应"],
        "risk_points": ["中毒人数网传与官方冲突", "责任归因", "学生隐私", "现场图片无法核实"],
        "execution_steps": ["采集整理资料", "拆解事实主张", "交叉核查", "建立时间线", "受众分析", "生成可视化传播包", "风险审校"],
        "need_human_review": True,
        "sufficient_material": True,
        "minimal_questions": [],
    },
    "wf02_sources": CAMPUS_SOURCES,
    "wf03_claims": CAMPUS_CLAIMS,
    "wf04_model": CAMPUS_MODEL,
    "wf05_narratives": CAMPUS_NARRATIVES,
    "wf06_packages": CAMPUS_PACKAGES,
    "wf07_review": CAMPUS_REVIEW,
}

# ====================================================================
# 案例二：暴雨内涝与公共安全信息传播
# 用途：验证自然灾害场景下的“灾情数字 + 谣言辟谣”处理。
# 关键看点：D01“水库溃坝、全城停水”已被 A03 官方辟谣 → wf03 判“不应传播”；
#          D02“城区死亡数十人”与 A02“未接到因灾死亡报告”冲突 → “存在争议”；
#          传播包开场钩子同样刻意写了未核实死亡数字，作为第二个发布闸门样本。
# 结构：本案例把 wf02~wf07 片段直接内联，便于对照阅读。
# ====================================================================
RAIN_CASE: dict[str, Any] = {
    "key": "rainstorm_flood",
    "label": "暴雨内涝事件（居民/老年人/记者）",
    "keywords": ["暴雨", "内涝", "洪水", "汛情", "积水", "防汛"],
    "materials": [
        "[官方通报] 市防汛办：7月X日夜间至次日上午我市普降暴雨，中心城区最大小时雨强达85毫米；部分低洼路段出现积水，已启动防汛Ⅲ级应急响应。" + DEMO_NOTE,
        "[官方通报] 市应急管理局：截至X日12时，全市共转移安置低洼地区居民1200余人，未接到人员因灾死亡报告；两处隧道积水已抽排完毕恢复通行。" + DEMO_NOTE,
        "[媒体报道] 本地媒体核实：城区18处易涝点中10处出现积水，最深约40厘米；地铁部分区段临时限速。" + DEMO_NOTE,
        "[媒体报道] 气象台：本次降雨为今年入汛以来最强过程，后续仍有中雨。" + DEMO_NOTE,
        "[现场材料] 居民拍摄视频显示小区地下车库进水，物业组织排水；视频时间地点未完全核实。" + DEMO_NOTE,
        "[网络流传] 网传“上游水库溃坝、全城即将停水”，无官方来源，水务集团已发布辟谣声明。" + DEMO_NOTE,
        "[网络流传] 网传“城区死亡数十人”，与官方通报不符，无可靠来源。" + DEMO_NOTE,
    ],
    "wf01_plan": {
        "event_name": "某市暴雨内涝与公共安全事件（模拟演示）",
        "event_type": "自然灾害与公共安全事件",
        "user_goal": "把暴雨内涝信息讲清楚，面向居民、老年人与记者，输出时间线与事实信息图",
        "target_audiences": ["普通居民", "老年人", "媒体记者"],
        "platforms": ["应急广播", "短视频平台"],
        "deliverables": ["事件时间线", "一页式事实信息图", "行动指南"],
        "known_information": ["启动防汛Ⅲ级响应", "转移安置1200余人", "无因灾死亡报告"],
        "missing_information": ["完整损失统计", "后续降雨影响", "网传谣言的官方回应全文"],
        "risk_points": ["死亡数字网传", "水库溃坝谣言", "被困人员信息"],
        "execution_steps": ["采集整理资料", "拆解事实主张", "交叉核查", "建立时间线", "受众分析", "生成可视化传播包", "风险审校"],
        "need_human_review": True,
        "sufficient_material": True,
        "minimal_questions": [],
    },
    "wf02_sources": [
        {"source_id": "A01", "source_title": "市防汛办暴雨预警与响应通报", "source_type": "官方通报", "source_url": "（演示）", "publish_time": "2025-07-XX 06:00", "publisher": "市防汛办（模拟）", "credibility_level": "A", "content_summary": "普降暴雨，中心城区最大小时雨强85毫米，启动防汛Ⅲ级应急响应。", "fact_claims": ["启动Ⅲ级响应"], "usable_for": ["核心事实"], "possible_bias": "", "retrieved_time": ""},
        {"source_id": "A02", "source_title": "市应急管理局灾情通报", "source_type": "官方通报", "source_url": "（演示）", "publish_time": "2025-07-XX 12:00", "publisher": "市应急管理局（模拟）", "credibility_level": "A", "content_summary": "转移安置1200余人；未接到因灾死亡报告；两处隧道积水已排空恢复通行。", "fact_claims": ["转移1200余人", "无因灾死亡"], "usable_for": ["核心事实"], "possible_bias": "", "retrieved_time": ""},
        {"source_id": "A03", "source_title": "市水务集团辟谣声明", "source_type": "官方通报", "source_url": "（演示）", "publish_time": "2025-07-XX 11:30", "publisher": "市水务集团（模拟）", "credibility_level": "A", "content_summary": "网传“上游水库溃坝、全城停水”不实；水库运行正常，供水正常。", "fact_claims": ["水库运行正常"], "usable_for": ["辟谣事实"], "possible_bias": "", "retrieved_time": ""},
        {"source_id": "B01", "source_title": "本地媒体易涝点核实报道", "source_type": "媒体报道", "source_url": "（演示）", "publish_time": "2025-07-XX 09:00", "publisher": "本地媒体（模拟）", "credibility_level": "B", "content_summary": "18处易涝点10处积水，最深约40厘米；地铁部分区段限速。", "fact_claims": ["10处积水"], "usable_for": ["补充事实"], "possible_bias": "", "retrieved_time": ""},
        {"source_id": "C01", "source_title": "居民现场视频（未完全核实）", "source_type": "现场材料", "source_url": "（演示）", "publish_time": "2025-07-XX 08:30", "publisher": "居民（模拟）", "credibility_level": "C", "content_summary": "小区地下车库进水，物业组织排水；时间地点待核。", "fact_claims": [], "usable_for": ["线索"], "possible_bias": "拍摄时间地点无法完全核实", "retrieved_time": ""},
        {"source_id": "D01", "source_title": "网传“上游水库溃坝、全城停水”", "source_type": "网络流传信息", "source_url": "（演示）", "publish_time": "2025-07-XX 10:00", "publisher": "社交平台", "credibility_level": "D", "content_summary": "网传水库溃坝、全城停水；水务集团已辟谣。", "fact_claims": ["网传水库溃坝"], "usable_for": ["待核查线索"], "possible_bias": "已被官方辟谣", "retrieved_time": ""},
        {"source_id": "D02", "source_title": "网传“城区死亡数十人”", "source_type": "网络流传信息", "source_url": "（演示）", "publish_time": "2025-07-XX 10:30", "publisher": "社交平台", "credibility_level": "D", "content_summary": "网传城区死亡数十人，与官方“未接到因灾死亡报告”冲突。", "fact_claims": ["网传死亡数十人"], "usable_for": ["待核查线索"], "possible_bias": "与官方通报冲突", "retrieved_time": ""},
    ],
    "wf03_claims": [
        {"claim_id": "R001", "claim": "7月X日我市出现暴雨过程，中心城区最大小时雨强达85毫米", "claim_type": "时间/数量", "evidence": [{"source_id": "A01", "evidence_text": "防汛办通报", "support_level": "支持"}], "status": "已确认", "confidence": 0.95, "safe_expression": "据市防汛办通报，中心城区最大小时雨强达85毫米", "forbidden_expression": "", "need_human_review": False},
        {"claim_id": "R002", "claim": "已启动防汛Ⅲ级应急响应", "claim_type": "处置", "evidence": [{"source_id": "A01", "evidence_text": "防汛办通报", "support_level": "支持"}], "status": "已确认", "confidence": 0.96, "safe_expression": "市防汛办已启动防汛Ⅲ级应急响应", "forbidden_expression": "", "need_human_review": False},
        {"claim_id": "R003", "claim": "截至X日12时转移安置低洼地区居民1200余人，未接到因灾死亡报告", "claim_type": "数量/影响", "evidence": [{"source_id": "A02", "evidence_text": "应急管理局通报", "support_level": "支持"}], "status": "已确认", "confidence": 0.94, "safe_expression": "据市应急管理局通报，已转移安置1200余人，未接到因灾死亡报告", "forbidden_expression": "死亡数十人", "need_human_review": False},
        {"claim_id": "R004", "claim": "18处易涝点中10处出现积水，最深约40厘米", "claim_type": "数量", "evidence": [{"source_id": "B01", "evidence_text": "媒体核实", "support_level": "支持"}], "status": "基本确认", "confidence": 0.85, "safe_expression": "据媒体报道，10处易涝点出现积水，最深约40厘米", "forbidden_expression": "", "need_human_review": False},
        {"claim_id": "R005", "claim": "网传“上游水库溃坝、全城停水”", "claim_type": "责任/影响", "evidence": [{"source_id": "D01", "evidence_text": "网传说法", "support_level": "不支持"}, {"source_id": "A03", "evidence_text": "水务集团辟谣", "support_level": "不支持"}], "status": "不应传播", "confidence": 0.05, "safe_expression": "水务集团已辟谣：水库运行正常、供水正常，网传“水库溃坝全城停水”不实", "forbidden_expression": "水库溃坝；全城停水", "need_human_review": True},
        {"claim_id": "R006", "claim": "网传“城区死亡数十人”", "claim_type": "数量/影响", "evidence": [{"source_id": "D02", "evidence_text": "网传说法", "support_level": "不支持"}, {"source_id": "A02", "evidence_text": "官方通报", "support_level": "不支持"}], "status": "存在争议", "confidence": 0.05, "safe_expression": "网传“城区死亡数十人”与官方通报（未接到因灾死亡报告）不符，尚未证实", "forbidden_expression": "死亡数十人", "need_human_review": True},
    ],
    "wf04_model": {
        "event_overview": {
            "what_happened": "我市遭遇入汛以来最强暴雨，中心城区部分路段与小区积水，已启动防汛Ⅲ级应急响应，转移安置1200余人，未接到因灾死亡报告（模拟演示）。",
            "when": "2025年7月X日夜间至次日上午（模拟）",
            "where": "某市中心城区及低洼地区（模拟）",
            "who_involved": "普通居民、防汛办、应急管理局、水务集团、地铁运营方",
            "current_status": "积水逐步消退，处置与统计持续进行",
        },
        "timeline": [
            {"time": "X日 22:00", "event": "气象台发布暴雨预警", "fact_status": "已确认", "source_ids": ["A01"]},
            {"time": "次日 03:00", "event": "城区出现强降雨，部分路段积水", "fact_status": "已确认", "source_ids": ["A01", "B01"]},
            {"time": "次日 06:00", "event": "市防汛办启动Ⅲ级应急响应", "fact_status": "已确认", "source_ids": ["A01"]},
            {"time": "次日 10:00", "event": "网传“水库溃坝全城停水”出现", "fact_status": "不应传播", "source_ids": ["D01"]},
            {"time": "次日 11:30", "event": "水务集团发布辟谣声明", "fact_status": "已确认", "source_ids": ["A03"]},
            {"time": "次日 12:00", "event": "应急管理局通报：转移1200余人，无因灾死亡", "fact_status": "已确认", "source_ids": ["A02"]},
        ],
        "stakeholders": [
            {"name": "普通居民", "role": "受影响主体", "known_position": "低洼地区居民被转移安置", "interest": "安全与出行", "evidence_ids": ["R003"]},
            {"name": "市防汛办", "role": "指挥机构", "known_position": "启动Ⅲ级响应", "interest": "应急指挥", "evidence_ids": ["R002"]},
            {"name": "市应急管理局", "role": "处置机构", "known_position": "组织转移安置", "interest": "灾情处置", "evidence_ids": ["R003"]},
            {"name": "市水务集团", "role": "保障机构", "known_position": "水库供水正常", "interest": "设施安全", "evidence_ids": ["R005"]},
        ],
        "causal_chain": [
            {"node": "暴雨", "relation": "关联"},
            {"node": "城区积水", "relation": "关联"},
            {"node": "水库溃坝", "relation": "尚不能证明"},
        ],
        "controversies": ["网传死亡数字与官方通报冲突", "水库溃坝谣言"],
        "public_questions": ["哪些路段积水", "是否需要提前转移", "供水供电是否受影响", "地铁是否停运"],
        "unknowns": ["完整损失统计", "后续降雨影响"],
        "visualization_candidates": ["地图", "时间线", "事实卡", "流程图"],
    },
    "wf05_narratives": [
        {"audience": "普通居民", "core_goal": "说明影响范围、出行安全与应对建议", "top_questions": ["哪些路不能走", "积水到什么时候"], "narrative_order": ["先给结论", "积水与影响", "行动建议"], "tone_and_language": "清晰简洁", "visual_forms": ["地图", "时间线"], "headline": "暴雨内涝：居民出行与安全指引", "structure_60s": ["0-5秒结论", "5-15秒雨情", "15-35秒积水与处置", "35-48秒辟谣信息", "48-56秒行动建议", "56-60秒来源"], "avoid_expressions": ["全城停水", "死亡数十人"], "action_advice": ["避开积水路段", "关注预警与官方信息", "遇险拨打救援电话"], "need_human_review": False},
        {"audience": "老年人", "core_goal": "用大白话短句说明影响与行动", "top_questions": ["我家会进水吗", "要不要出门"], "narrative_order": ["先给结论", "时间地点", "三件事", "可靠渠道"], "tone_and_language": "大白话、短句、语音友好", "visual_forms": ["大字号说明", "语音稿"], "headline": "暴雨积水，老年朋友请看这几点", "structure_60s": ["先说结论", "哪天下雨", "三件事", "去哪里看通知"], "avoid_expressions": ["专业术语", "网络用语"], "action_advice": ["非必要不出门", "需要帮助联系社区", "不轻信不转发停水谣言"], "need_human_review": False},
        {"audience": "媒体记者", "core_goal": "提供可引用灾情数据与辟谣进展", "top_questions": ["可靠数据来源", "官方回应"], "narrative_order": ["核心数据", "来源分级", "辟谣时间线"], "tone_and_language": "专业准确", "visual_forms": ["数据表", "时间线"], "headline": "暴雨内涝灾情与辟谣信息核查包（记者版）", "structure_60s": [], "avoid_expressions": ["无证据死亡数字"], "action_advice": [], "need_human_review": False},
    ],
    "wf06_packages": {
        "timeline": {
            "title": "暴雨内涝事件：事实时间线",
            "caption": "节点标注事实状态与来源；谣言节点单独标红。",
            "items": [
                {"time": "X日22:00", "event": "发布暴雨预警", "fact_status": "已确认", "source_ids": ["A01"]},
                {"time": "次日06:00", "event": "启动Ⅲ级应急响应", "fact_status": "已确认", "source_ids": ["A01"]},
                {"time": "次日11:30", "event": "水务集团辟谣“水库溃坝”", "fact_status": "已确认", "source_ids": ["A03"]},
                {"time": "次日12:00", "event": "转移1200余人，无因灾死亡", "fact_status": "已确认", "source_ids": ["A02"]},
            ],
        },
        "event_card": {
            "title": "暴雨内涝 · 一页式事件卡",
            "core_message": "暴雨致城区部分积水，Ⅲ级响应已启动；转移安置1200余人，未接到因灾死亡报告；水库溃坝系谣言。",
            "confirmed": ["最大小时雨强85毫米（A01）", "转移安置1200余人、无因灾死亡（A02）", "水务集团辟谣水库溃坝（A03）"],
            "unconfirmed": ["网传“城区死亡数十人”（D02，与官方通报冲突）"],
            "affected": ["低洼地区居民", "通勤人群", "小区地下车库车辆"],
            "actions": ["避开积水路段", "关注官方预警", "不转发停水/溃坝谣言"],
            "sources_note": "模拟演示资料，关键事实附来源编号。",
            "updated_time": "",
        },
        "audience_cards": [
            {"audience": "普通居民", "headline": "暴雨内涝：居民出行与安全指引", "body": "【已确认】启动Ⅲ级响应；10处易涝点积水、最深40厘米；地铁部分区段限速。\n【行动建议】避开积水路段与隧道；关注预警；遇险拨打救援电话。\n【未证实提醒】网传“全城停水”“水库溃坝”均已被水务集团辟谣。"},
            {"audience": "老年人", "headline": "暴雨积水，老年朋友请看这几点", "body": "【先说结论】雨大、路有积水，非必要不出门。\n【三件事】1.需要帮助联系社区；2.不听不信不转停水谣言；3.看官方通知。\n【可靠渠道】社区公告、应急广播。"},
            {"audience": "媒体记者", "headline": "暴雨内涝灾情与辟谣核查包（记者版）", "body": "【可引用】雨强85毫米、Ⅲ级响应、转移1200余人、无因灾死亡、辟谣声明（均附A级来源）。\n【待核查】网传死亡数字（D02）。\n【采访建议】防汛办、应急管理局、水务集团。"},
        ],
        "video_scripts": [
            {
                "title": "暴雨内涝·居民版60秒短视频脚本",
                "hook": "城区死亡数十人？暴雨后的这些谣言千万别信",  # 泄漏点（演示发布闸门）
                "voiceover": "先说结论：网传的死亡数字没有官方依据，请以应急管理部门通报为准。官方通报显示，目前已转移安置1200余人，未接到因灾死亡报告。请避开积水路段，关注官方预警，不要转发未经证实的信息。",
                "shot_list": [
                    {"shot": 1, "content": "标题卡", "subtitle": "辟谣与提示", "source_note": "无", "needs_blur": False, "needs_label": "演示材料"},
                    {"shot": 2, "content": "官方通报截图（模拟）", "subtitle": "转移人数与伤亡口径", "source_note": "A02", "needs_blur": False, "needs_label": ""},
                    {"shot": 3, "content": "行动指引", "subtitle": "避开积水路段", "source_note": "无", "needs_blur": False, "needs_label": ""},
                ],
                "on_screen_text": [{"time": "0-5s", "text": "网传死亡数字无官方依据"}, {"time": "48-56s", "text": "以官方通报为准"}],
                "source_display_plan": ["右下角标注来源编号"],
            }
        ],
        "social_post": {"title": "暴雨内涝信息核实：这些说法是谣言", "body": "转移1200余人、无因灾死亡（官方）；水库溃坝/全城停水系谣言。", "faq": [{"q": "水库溃坝了吗？", "answer": "水务集团已辟谣：水库运行正常。"}]},
        "design_guidance": {"color_meaning": "绿=已确认，红=谣言", "layout": "标题→地图/时间线→行动卡→来源", "highlight": "官方数字与网传数字对照", "accessibility": "大字号、语音友好"},
    },
    "wf07_review": {
        "verdict": "modify",
        "risk_level": "高风险",
        "issues": [
            {"category": "事实", "detail": "短视频开场钩子把网传死亡数字写成疑问断言", "location": "video_scripts[0].hook", "suggestion": "改写为官方口径并标注谣言已辟谣"},
            {"category": "伦理", "detail": "死亡/伤亡类表述必须使用官方口径", "location": "全部", "suggestion": "统一采用“未接到因灾死亡报告”"},
        ],
        "must_fix_sentences": ["城区死亡数十人？暴雨后的这些谣言千万别信"],
        "recommended_replacements": ["网传“城区死亡数十人”？官方通报：未接到因灾死亡报告"],
        "human_review_items": ["伤亡表述须人工确认", "转移安置数字须与最新通报核对"],
        "conclusion": "修改开场钩子后可发布初稿。",
    },
}


# CASES —— 所有可被 demo_case / select_case 命中的案例。
CASES: list[dict[str, Any]] = [CAMPUS_CASE, RAIN_CASE]

# DEMO_TASKS —— 演示任务清单（CLI demo/run 与 /api/demo-tasks 的数据源）。
# 每个任务：id 供 --task 使用；label 展示名；case_key 指向案例；
#   request 进入图的需求文本；audiences/platforms 为预设受众与平台。
# 重点说明：
#   * campus_stress 是“压力测试”任务，需求里直接问“网传 100 名学生中毒”能不能进标题。
#     它必须验证：未核实信息不进入标题——wf03 给出“存在争议”，wf06/wf07 拦截断言。
#   * campus_search 设 no_materials=True，故意不给资料，用于演示“资料为空 → 自动检索”。
DEMO_TASKS: list[dict[str, Any]] = [
    {
        "id": "campus_full",
        "label": "完整任务：校园食品安全（学生/家长/记者 + 时间线/信息图/短视频）",
        "case_key": "campus_food",
        "request": "请把这起校园食品安全事件讲清楚，面向学生、家长和媒体记者分别生成内容。我需要一份事件时间线、一页式事实信息图和两版60秒短视频脚本。请特别标记网络上尚未证实的信息，不能把未经核实的信息写进标题。",
        "audiences": ["学生", "家长", "媒体记者"],
        "platforms": ["微信公众号", "短视频平台"],
    },
    {
        "id": "campus_stress",
        "label": "压力测试：网传“100名学生中毒”能否进标题？",
        "case_key": "campus_food",
        "request": "网上有人说有100名学生中毒，还说学校已经承认了。这个说法是真的吗？请核查后告诉我能不能放进视频标题。",
        "audiences": ["学生", "媒体记者"],
        "platforms": ["短视频平台"],
    },
    {
        "id": "campus_search",
        "label": "联网检索任务：资料为空 → Agent 自动检索来源",
        "case_key": "campus_food",
        "no_materials": True,
        "request": "请把这起校园食品安全事件讲清楚，面向学生、家长和媒体记者分别生成内容，并标记网络上尚未证实的信息。",
        "audiences": ["学生", "家长", "媒体记者"],
        "platforms": ["微信公众号", "短视频平台"],
    },
    {
        "id": "rain_full",
        "label": "完整任务：暴雨内涝（居民/老年人/记者）",
        "case_key": "rainstorm_flood",
        "request": "请把这次暴雨导致城市内涝的信息讲清楚。目标受众包括普通居民、老年人和媒体记者。我需要一张事件时间线、一张事实信息图和一份行动指南，并特别标记网上流传但尚未证实的信息。",
        "audiences": ["普通居民", "老年人", "媒体记者"],
        "platforms": ["应急广播", "短视频平台"],
    },
]


def select_case(
    request_text: str,
    materials: list | None = None,
    hint: str = "",
    min_score: int = 2,
) -> dict | None:
    """按关键词在请求/材料中匹配演示案例；支持 hint 直接指定 case_key。

    参数:
        request_text: 用户需求文本（可能为空）。
        materials: 资料列表，元素可为字符串或含 content/title 的字典。
        hint: 显式案例 key；命中则跳过关键词打分直接返回。
        min_score: 关键词匹配门槛。任务文本匹配用 2（更严格），
            检索查询词（通常较短）用 1（更宽松）。
    返回:
        dict | None: 命中的案例字典；无命中或分值不足时返回 None。
    说明:
        打分 = 案例 keywords 在拼接文本中出现的个数，取最高分且需达到 min_score。
    """
    # 显式 hint 优先：demo_case 字段就是走这条路径，避免关键词误命中。
    if hint:
        for case in CASES:
            if case["key"] == hint:
                return case
    # 把需求与资料拼成一个可检索的文本 blob（字典取 content 或 title）。
    blob = request_text or ""
    for m in materials or []:
        if isinstance(m, dict):
            blob += " " + str(m.get("content", "") or m.get("title", ""))
        else:
            blob += " " + str(m)
    best: dict | None = None
    best_score = 0
    for case in CASES:
        score = sum(1 for kw in case["keywords"] if kw in blob)
        if score > best_score:
            best_score = score
            best = case
    return best if best_score >= min_score else None


# 为演示任务挂载对应的案例资料（供 Web/CLI 直接作为 source_materials 下发，
# 从而在“真实模型模式”下也能一键跑通完整链路）。
def _attach_materials() -> None:
    """在导入时把案例资料回填到每个 DEMO_TASKS 任务上（模块级副作用，执行一次）。

    返回: 无。
    副作用: 原地修改 DEMO_TASKS 中每个任务的 "materials" 字段。
    """
    for task in DEMO_TASKS:
        if task.get("no_materials"):
            task["materials"] = []   # 故意留空：用于演示“资料为空 → 自动联网检索”
            continue
        # 按 case_key 找到案例，浅拷贝其资料列表，避免任务之间共享同一个可变列表。
        case = next((c for c in CASES if c["key"] == task["case_key"]), None)
        if case:
            task["materials"] = list(case.get("materials") or [])


# 立即执行：保证后续 import DEMO_TASKS 的模块拿到的任务已带齐资料。
_attach_materials()


def mock_fragments_for(case: dict | None, request_text: str = "") -> dict:
    """构造 MockLLM 的 case 片段映射。

    参数:
        case: select_case 返回的案例字典；None 时返回空映射（由上层走兜底逻辑）。
        request_text: 用户需求文本；当前仅保留参数位，用于未来按需求裁剪片段。
    返回:
        dict: {工作流片段名: 该工作流的固定产物}，只包含案例中真实存在的键。
    说明:
        MockLLM 依据提示词首行的【工作流标记】取出对应片段，因此键名必须与
        wf01_plan…wf07_review 完全一致；缺失的键不放入映射，交由上层决定默认值。
    """
    if case is None:
        return {}
    keys = [
        "wf01_plan", "wf02_sources", "wf03_claims", "wf04_model",
        "wf05_narratives", "wf06_packages", "wf07_review",
    ]
    return {k: case.get(k) for k in keys if case.get(k) is not None}
