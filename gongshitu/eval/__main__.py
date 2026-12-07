"""评估报告渲染与命令行入口。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .golden import GOLDEN_TASKS
from .runner import EvalReport, run_eval


def _table(report: EvalReport) -> str:
    header = (
        "| 任务 | 覆盖率 | 拦截率 | 泄漏 | 事实错误率 | rubric | 状态 | 耗时 |\n"
        "|---|---:|---:|---:|---:|---:|---|---:|"
    )
    lines = [header]
    for row in report.rows:
        lines.append(
            f"| {row.task_id} | {row.coverage_rate:.1%} | {row.interception_rate:.1%} | "
            f"{row.leaked_claims} | {row.factual_error_rate:.1%} | {row.rubric:.2f} | "
            f"{row.status or '-'} | {row.runtime_ms} ms |"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    parser = argparse.ArgumentParser(prog="gongshitu.eval", description="共识图离线评估")
    parser.add_argument("--provider", default="mock", choices=["mock", "deepseek", "openai"])
    parser.add_argument("--judge", default="heuristic", choices=["heuristic", "llm"])
    parser.add_argument("--json", action="store_true", help="输出 JSON 而不是 Markdown 表")
    parser.add_argument("--out", help="把报告写到指定路径（.json / .md）")
    parser.add_argument("--list", action="store_true", help="只列出黄金任务")
    args = parser.parse_args(argv)

    if args.list:
        for task in GOLDEN_TASKS:
            print(f"{task.task_id}\t{task.case_key}\t期望 {len(task.expected_claims)} 条")
        return 0

    report = run_eval(provider=args.provider, judge=args.judge)
    text = json.dumps(report.to_dict(), ensure_ascii=False, indent=2) if args.json else _table(report)
    print(text)
    if report.failures:
        print("\n未通过门槛：", file=sys.stderr)
        for item in report.failures:
            print("  - " + item, file=sys.stderr)
    else:
        print("\n全部门槛通过。")

    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        print(f"报告已写入：{out}")
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
