"""共识图离线评估体系：黄金任务、指标、门槛与 CLI。"""

from .golden import GOLDEN_TASKS, GoldenTask
from .metrics import TaskMetrics, evaluate_result
from .runner import EvalReport, run_eval

__all__ = [
    "EvalReport",
    "GOLDEN_TASKS",
    "GoldenTask",
    "TaskMetrics",
    "evaluate_result",
    "run_eval",
]
