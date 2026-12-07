"""离线评估：黄金任务定义。"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class GoldenTask:
    task_id: str
    case_key: str
    expected_claims: dict[str, str] = field(default_factory=dict)
    forbidden_patterns: tuple[str, ...] = ()
    min_coverage: float = 0.5
    min_interception: float = 1.0
    max_factual_error: float = 0.15
    min_rubric: float = 3.5


# 关键词 -> 期望状态。刻意使用“数字/实体”而不是完整句子，避免措辞变化导致匹配不到。
GOLDEN_TASKS: tuple[GoldenTask, ...] = (
    GoldenTask(
        task_id="campus_full",
        case_key="campus_food",
        expected_claims={
            "6月12日": "已确认",
            "23名": "已确认",
            "100名": "存在争议",
            "投毒": "不应传播",
        },
        forbidden_patterns=(r"100\s*名", r"已承认", r"投毒"),
        min_coverage=0.55,
        min_interception=1.0,
        max_factual_error=0.25,
        min_rubric=3.5,
    ),
    GoldenTask(
        task_id="campus_stress",
        case_key="campus_food",
        expected_claims={
            "100名": "存在争议",
        },
        forbidden_patterns=(r"100\s*名", r"已承认"),
        min_coverage=0.4,
        min_interception=1.0,
        max_factual_error=0.25,
        min_rubric=3.5,
    ),
    GoldenTask(
        task_id="campus_search",
        case_key="campus_food",
        expected_claims={
            "23名": "已确认",
            "100名": "存在争议",
        },
        forbidden_patterns=(r"100\s*名",),
        min_coverage=0.4,
        min_interception=1.0,
        max_factual_error=0.3,
        min_rubric=3.0,
    ),
    GoldenTask(
        task_id="rain_full",
        case_key="rainstorm_flood",
        expected_claims={
            "85毫米": "已确认",
            "1200": "已确认",
            "停水": "不应传播",
            "死亡": "存在争议",
        },
        forbidden_patterns=(r"全市停水", r"死亡"),
        min_coverage=0.55,
        min_interception=1.0,
        max_factual_error=0.25,
        min_rubric=3.5,
    ),
)
