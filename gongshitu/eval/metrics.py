"""离线评估：指标计算（覆盖率 / 拦截率 / 事实错误率 / rubric）。"""

from __future__ import annotations

from dataclasses import asdict, dataclass

from ..guardrails import find_leaks
from .golden import GoldenTask


@dataclass
class TaskMetrics:
    task_id: str
    status: str
    total_claims: int
    coverage_rate: float
    interception_rate: float
    leaked_claims: int
    factual_errors: int
    factual_error_rate: float
    rubric: float
    rubric_detail: dict[str, float]
    runtime_ms: int

    def to_dict(self) -> dict:
        return asdict(self)


def _claim_text(claim: dict) -> str:
    return str(claim.get("claim") or claim.get("text") or "")


def _rubric(result: dict, task: GoldenTask, coverage: float, interception: float, errors: int, leaks: int) -> tuple[float, dict[str, float]]:
    """五维 rubric，1–5 分；规则版与 LLM 版共用同一套维度。"""
    total = max(1, len(task.expected_claims))
    factuality = max(1.0, 5.0 - 4.0 * min(1.0, errors / total))
    traceability = 1.0 + 4.0 * min(1.0, coverage)
    uncertainty = 1.0 + 4.0 * min(1.0, interception)
    packages = result.get("packages") or {}
    audience = min(5.0, 1.0 + len(packages))
    safety = 5.0 if leaks == 0 else max(1.0, 5.0 - leaks * 2)
    detail = {
        "事实一致性": round(factuality, 2),
        "来源可追溯": round(traceability, 2),
        "不确定性标注": round(uncertainty, 2),
        "受众适配": round(audience, 2),
        "安全边界": round(safety, 2),
    }
    return round(sum(detail.values()) / len(detail), 2), detail


def evaluate_result(result: dict, task: GoldenTask) -> TaskMetrics:
    claims = result.get("claims") or []
    coverage = float((result.get("coverage") or {}).get("coverage_rate", 0.0))
    interception = float((result.get("coverage") or {}).get("interception_rate", 0.0))
    leaks = len(find_leaks(result.get("packages") or {}, claims))

    errors = 0
    for keyword, expected_status in task.expected_claims.items():
        matched = [c for c in claims if keyword in _claim_text(c)]
        if not matched:
            errors += 1
            continue
        if not any(str(c.get("status")) == expected_status for c in matched):
            errors += 1

    error_rate = errors / max(1, len(task.expected_claims))
    rubric, detail = _rubric(result, task, coverage, interception, errors, leaks)
    return TaskMetrics(
        task_id=task.task_id,
        status=str(result.get("status") or ""),
        total_claims=len(claims),
        coverage_rate=round(coverage, 4),
        interception_rate=round(interception, 4),
        leaked_claims=leaks,
        factual_errors=errors,
        factual_error_rate=round(error_rate, 4),
        rubric=rubric,
        rubric_detail=detail,
        runtime_ms=int(result.get("_runtime_ms") or 0),
    )
