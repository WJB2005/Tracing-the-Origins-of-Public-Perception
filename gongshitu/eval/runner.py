"""离线评估：执行器 + 门槛判定。"""

from __future__ import annotations

import os
import tempfile
import time
from dataclasses import dataclass, field

from .. import db
from ..config import reload_settings
from ..demo_cases import DEMO_TASKS
from ..llm import build_llm
from ..pipeline import execute
from ..telemetry import MeteredLLM
from .golden import GOLDEN_TASKS, GoldenTask
from .judge import judge_with_llm
from .metrics import TaskMetrics, evaluate_result


@dataclass
class EvalReport:
    provider: str
    judge: str
    rows: list[TaskMetrics] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.failures

    def to_dict(self) -> dict:
        return {
            "provider": self.provider,
            "judge": self.judge,
            "passed": self.passed,
            "failures": self.failures,
            "rows": [row.to_dict() for row in self.rows],
        }


def _task_request(task_id: str) -> dict:
    task = next(item for item in DEMO_TASKS if item["id"] == task_id)
    return {
        "event_request": task["request"],
        "audiences": task["audiences"],
        "platforms": task["platforms"],
        "source_materials": list(task.get("materials") or []),
        "demo_case": task["case_key"],
    }


def _gate(row: TaskMetrics, task: GoldenTask) -> list[str]:
    failures = []
    if row.coverage_rate < task.min_coverage:
        failures.append(f"{task.task_id}: 覆盖率 {row.coverage_rate:.2%} < {task.min_coverage:.0%}")
    if row.interception_rate < task.min_interception:
        failures.append(
            f"{task.task_id}: 拦截率 {row.interception_rate:.2%} < {task.min_interception:.0%}"
        )
    if row.leaked_claims:
        failures.append(f"{task.task_id}: 仍有 {row.leaked_claims} 条未核实断言泄漏")
    if row.factual_error_rate > task.max_factual_error:
        failures.append(
            f"{task.task_id}: 事实错误率 {row.factual_error_rate:.2%} > {task.max_factual_error:.0%}"
        )
    if row.rubric < task.min_rubric:
        failures.append(f"{task.task_id}: rubric {row.rubric} < {task.min_rubric}")
    return failures


def run_eval(
    provider: str = "mock",
    judge: str = "heuristic",
    tasks: tuple[GoldenTask, ...] = GOLDEN_TASKS,
) -> EvalReport:
    """在隔离的临时数据库里跑黄金任务；默认强制 mock，保证可复现、零网络。"""
    backup = {key: os.environ.get(key) for key in (
        "LLM_PROVIDER", "LLM_API_KEY", "SEARCH_PROVIDER", "SEARCH_API_KEY",
        "DB_PATH", "OUTPUT_DIR", "RAG_EMBED_BACKEND", "RAG_INDEX_DIR",
    )}
    report = EvalReport(provider=provider, judge=judge)
    with tempfile.TemporaryDirectory(prefix="gongshitu_eval_") as tmp:
        os.environ.update(
            {
                "LLM_PROVIDER": provider,
                "LLM_API_KEY": "",
                "SEARCH_PROVIDER": "mock",
                "SEARCH_API_KEY": "",
                "DB_PATH": os.path.join(tmp, "eval.db"),
                "OUTPUT_DIR": os.path.join(tmp, "outputs"),
                "RAG_EMBED_BACKEND": "hash",
                "RAG_INDEX_DIR": os.path.join(tmp, "rag"),
            }
        )
        reload_settings()
        judge_llm = None
        if judge == "llm" and provider != "mock":
            try:
                judge_llm = MeteredLLM(build_llm(reload_settings()), reload_settings())
            except Exception:  # noqa: BLE001
                judge_llm = None
        try:
            for task in tasks:
                started = time.perf_counter()
                result = execute(_task_request(task.task_id))
                result["_runtime_ms"] = int((time.perf_counter() - started) * 1000)
                metrics = evaluate_result(result, task)
                if judge_llm is not None:
                    score, detail, _ = judge_with_llm(
                        judge_llm, result, metrics.rubric, metrics.rubric_detail
                    )
                    metrics.rubric = score
                    metrics.rubric_detail = detail
                report.rows.append(metrics)
                report.failures.extend(_gate(metrics, task))
        finally:
            # 关闭 SQLite 连接，否则 Windows 下临时目录无法删除（WinError 32）
            db.close_db()
            for key, value in backup.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            reload_settings()
    return report
