"""离线评估回归门槛：4 个黄金任务必须全部通过。"""

from __future__ import annotations

from gongshitu.eval import run_eval


def test_eval_gate_passes_on_mock():
    report = run_eval()
    assert report.passed, report.failures
    assert len(report.rows) == 4
    assert all(row.interception_rate == 1.0 for row in report.rows)
    assert all(row.leaked_claims == 0 for row in report.rows)
    assert all(row.rubric >= 3.0 for row in report.rows)
