"""明鉴清源 · 内置示例（对应前端首页示例卡片：通知范围核查 / 数字核实 / 消息出处追踪 / 旧闻辨别）。

全部为**模拟演示材料**，不对应任何真实机构、个人或事件。

职责：
* 提供 4 个可直接点击运行的演示案件，覆盖范围扩大、数字口径、出处追踪、
  旧闻重发四种典型核查场景；
* 每个示例自带 question / scope / materials，等价于用户手动填写的输入。

在调查流程中的位置：
    前端首页 → /api/mj/samples 取卡片 → 用户选一个 → /api/mj/cases 建案
    → 后续流程与真实输入完全一致（本模块不参与推理）。

与其他模块的关系：
* api.py 的 /samples 与 /samples/{id} 直接读取 SAMPLES 与 sample_cards()；
* 材料结构与 intake.validate_intake 的输入契约一致；
* 示例里的文字故意包含“部分/仅面向/调查中”等措辞，用来触发
  distortion.py 与 evidence.py 的规则分支，便于教学演示。
"""

from __future__ import annotations

from typing import Any

# 统一的“模拟材料”后缀：让每份示例正文都自带免责标记，避免被当成真实通报
DEMO_NOTE = "（模拟演示材料，不对应任何真实机构或个人）"

# 示例一的核心素材：通知原文（含“部分院系/仅面向已选课学生/正在核实”三处关键限定）
NOTICE = (
    "某高校教务处关于调休补课安排的通知\n"
    "经研究，部分院系将于本周六安排调休补课，具体安排由各院系另行通知。\n"
    "本次补课仅面向已选课学生，新生不参与本次调休补课。\n"
    "教务处正在核实相关安排，尚未最终确定是否调整。"
) + DEMO_NOTE

# 院系层面的说明：与通知附录互相印证“部分专业/已选课学生”的范围限定
DEPARTMENT = (
    "某院系本科生教学安排说明\n"
    "按照教务处统一安排，我院部分专业学生参加本周六调休补课。\n"
    "补课对象为已选课学生，其他同学不参加。"
) + DEMO_NOTE

# 媒体转述：带“本文转载自该校教务处通知”，用于演示出处追踪（确定关系）
MEDIA = (
    "媒体转述：某高校将组织调休补课\n"
    "据校方通知，本周六该校将安排调休补课，涉及部分院系与已选课学生。"
    "（本文转载自该校教务处通知）"
) + DEMO_NOTE

# 待核实的网传说法：把“部分院系”夸大为“全校所有学生”，典型范围扩大
RUMOR = "网传说法：这次调休补课全校所有学生都要参加，新生也必须参加。" + DEMO_NOTE

# 官方通报：同时含“累计 10 例/新增 2 例”和“正在调查中”，用于数字与确定性演示
COUNT_NOTICE = (
    "某地通报：累计报告相关病例 10 例，当日新增 2 例，均在定点医院治疗。\n"
    "通报称，相关情况正在调查中，尚未最终确定原因。"
) + DEMO_NOTE

# 2019 年旧文：发布年份很早，用于演示“近日流传”的旧闻重发识别
OLD_NEWS = (
    "2019年旧文：某地曾出现类似情况，当时通报累计报告病例 3 例。"
) + DEMO_NOTE

# 四个示例案件：结构与 /api/mj/cases 的请求体一致（question + scope + materials）
SAMPLES: list[dict[str, Any]] = [
    {
        "id": "range_check",
        "label": "通知范围核查",
        "question": "网传“这次调休补课全校所有学生都要参加，新生也必须参加”，是否属实？",
        "scope_time": "2026-10",
        "scope_area": "某高校",
        "materials": [
            {"kind": "text", "title": "教务处通知", "text": NOTICE, "publisher": "某高校教务处",
             "publish_time": "2026-10-08 09:00"},
            {"kind": "text", "title": "院系教学安排说明", "text": DEPARTMENT, "publisher": "某院系",
             "publish_time": "2026-10-08 14:00"},
            {"kind": "text", "title": "媒体转述", "text": MEDIA, "publisher": "某媒体",
             "publish_time": "2026-10-09 10:00"},
            {"kind": "text", "title": "网传说法", "text": RUMOR, "publisher": "社交平台",
             "publish_time": "2026-10-09 12:00", "is_abstract": True},
        ],
    },
    {
        "id": "number_check",
        "label": "数字核实",
        "question": "网传“累计新增 2 例，情况已经确认”，数字与口径是否准确？",
        "scope_time": "2026-10",
        "scope_area": "某地",
        "materials": [
            {"kind": "text", "title": "官方通报", "text": COUNT_NOTICE, "publisher": "某地通报",
             "publish_time": "2026-10-08 18:00", "is_abstract": False},
        ],
    },
    {
        "id": "origin_trace",
        "label": "消息出处追踪",
        "question": "“本周六将安排调休补课”这条消息的最早出处是什么？",
        "scope_time": "2026-10",
        "scope_area": "某高校",
        "materials": [
            {"kind": "text", "title": "教务处通知", "text": NOTICE, "publisher": "某高校教务处",
             "publish_time": "2026-10-08 09:00"},
            {"kind": "text", "title": "媒体转述", "text": MEDIA, "publisher": "某媒体",
             "publish_time": "2026-10-09 10:00"},
        ],
    },
    {
        "id": "old_news",
        "label": "旧闻辨别",
        "question": "近日流传的“累计报告 3 例”是否为最新消息？",
        "scope_time": "2026-10",
        "scope_area": "某地",
        "materials": [
            {"kind": "text", "title": "旧文截图", "text": OLD_NEWS, "publisher": "社交平台",
             "publish_time": "2019-06-01 08:00"},
        ],
    },
]


def get_sample(sample_id: str) -> dict | None:
    """按编号取示例。

    输入：示例 id；输出：示例字典，找不到返回 None；副作用：无。
    """
    return next((s for s in SAMPLES if s["id"] == sample_id), None)


def sample_cards() -> list[dict]:
    """首页示例卡片的最小信息（不返回完整材料，减少响应体积）。

    输入：无；输出：[{id, label, question, materials}]；副作用：无。
    """
    return [
        {"id": s["id"], "label": s["label"], "question": s["question"],
         "materials": len(s["materials"])}
        for s in SAMPLES
    ]
