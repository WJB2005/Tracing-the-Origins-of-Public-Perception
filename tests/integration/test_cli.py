"""CLI 集成测试：入口命令必须能真正跑通，而不只是单元函数。"""

from __future__ import annotations

from gongshitu.cli import main
from gongshitu.demo_cases import DEMO_TASKS


def test_demo_command_runs_all_tasks(isolated_env, capsys):
    """回归：cmd_demo 曾因缺少 args.stream 等属性直接 AttributeError。

    演示命令是用户第一眼会执行的入口，必须在隔离环境里完整跑完所有任务。
    """
    assert main(["demo"]) == 0
    out = capsys.readouterr().out
    assert out.count("演示任务：") == len(DEMO_TASKS)
    assert out.count("event_id=") == len(DEMO_TASKS)
