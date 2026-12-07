"""明鉴清源端到端自检脚本（离线可运行）。

用法：python scripts/mingjian_e2e_check.py

流程：创建案件 → 五智能体协作调查 → 事实档案 → 补充材料新批次 → 版本对比 → 复核留痕，
并打印图表/报告导出路径，用于人工核对功能是否一一落实。

与 pytest 测试的区别：
  tests/ 里的用例用“断言”保证行为不回归；本脚本用“打印”把全流程摊开给人看，
  适合初学者学习“一次调查从头到尾发生了什么”，也可以用来排查本机环境问题。

覆盖模块：mingjian.service（服务层门面）、mingjian.samples（内置样例）、
gongshitu.config（读取当前配置，仅用于打印）。

注意：不需要联网；检索在样例里已关闭（options.enable_search=False），
调查依赖样例自带的材料，因此结果可复现。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gongshitu.config import get_settings, reload_settings  # noqa: E402
from mingjian.samples import get_sample  # noqa: E402
from mingjian.service import MingjianService  # noqa: E402


def main() -> int:
    """跑一遍完整调查流程并逐阶段打印关键结果；返回退出码（0 表示自检完成）。

    各阶段对应系统中的“一个 Agent 能力”：
      [1] 建案 + 主张拆解、[2] 协作调查汇总、[3] 逐条结论与证据定位、
      [4] 产物导出、[5] 补充材料 → 新批次 + 版本对比、[6] 复核与协作日志。
    """
    # 兼容 GBK 控制台：脚本输出含 ⚠ 等符号，避免 UnicodeEncodeError 中断自检
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    reload_settings()
    settings = get_settings()
    print(f"配置：LLM={settings.llm_provider}｜检索={settings.resolved_search_provider()}")
    print(f"数据库：{settings.resolved_mingjian_db()}")

    service = MingjianService()
    sample = get_sample("range_check")  # 固定用“通知范围核查”样例，保证输出可复现
    created = service.create_case({
        "question": sample["question"],
        "title": sample["label"],
        "scope_time": sample["scope_time"],
        "scope_area": sample["scope_area"],
        "materials": sample["materials"],
        "options": {"enable_search": False, "max_rounds": 2},  # 离线：不开检索、最多两轮
    })
    case_id = created["case"]["case_id"]
    # [1] 主张拆解结果：主体/行为/时间/数量/范围正是后续失真检测的比对维度
    print(f"\n[1] 创建案件 {case_id}｜材料 {len(created['materials'])} 份｜原子主张 {len(created['claims'])} 条")
    for claim in created["claims"]:
        print(f"    - {claim['claim_id']}｜主体={claim['subject']} 行为={claim['action']} "
              f"时间={claim['time_ref']} 数量={claim['quantity']} 范围={claim['scope']}")

    archive = service.investigate(case_id)
    summary = archive["summary"]
    # [2] 调查汇总：原始来源与摘要线索分开计数，避免把“线索”混成“证据”
    print(f"\n[2] 调查完成：状态 {archive['case']['status']}｜轮数 {archive['run']['rounds']}")
    print(f"    主张 {summary['claims']}｜有依据支持 {summary['supported']}｜未解决 {summary['unresolved']}")
    print(f"    材料 {summary['materials']}（原始 {summary['original_sources']}｜摘要线索 {summary['abstract_clues']}）"
          f"｜独立来源簇 {summary['independent_groups']}")
    print(f"    出处关系：确定 {summary['confirmed_relations']}｜疑似同源候选 {summary['candidate_relations']}"
          f"｜失真提示 {summary['distortions']}")

    # [3] 逐条结论：每条证据都带 快照 + 段落 + 字符区间 + 位置校验结果，可回原文复核
    print("\n[3] 逐条结论与依据")
    for claim in archive["claims"]:
        print(f"    {claim['claim_id']}｜{claim['conclusion']['status']}｜{claim['conclusion']['detail']}")
        for ev in claim["evidence"]:
            print(f"        · {ev['snapshot_id']} {ev['paragraph_id']}[{ev['start']}:{ev['end']}]"
                  f" 判定={ev['judgement']}｜位置校验={'通过' if ev['quote_ok'] else '未通过'}｜权重={ev['weight']}")
        for d in claim["distortions"]:
            print(f"        ⚠ {d['category_label']}：{d['detail']}")

    # [4] 导出产物：关系图 / 双时间线 / 证据矩阵 / Markdown / HTML，同时打印字节数便于判断是否为空
    print("\n[4] 导出产物")
    for name, path in (archive.get("artifacts") or {}).items():
        exists = Path(path).exists()
        print(f"    {name}: {path}（{Path(path).stat().st_size if exists else 0} 字节）")

    # [5] 补充材料 → 新批次：新增主张与结论变化应出现在 diff，而旧批次保持不变
    print("\n[5] 补充材料 → 新批次与版本对比")
    added = service.add_materials(case_id, [
        {"kind": "text", "title": "补充说法", "text": "补充材料：另有说法称所有院系都要补课。"}
    ], reason="supplement", note="自检补充")
    diff = service.diff(case_id)
    print(f"    批次 {added['batch']['seq']}（{added['batch']['reason']}）｜新增主张 {len(diff['new_claims'])}"
          f"｜结论变化 {len(diff['changed_conclusions'])}｜{diff['note']}")

    # [6] 复核留痕：人工决策与工具调用都进日志，说明这套流程是可审计的
    print("\n[6] 复核留痕与协作记录")
    service.add_review_action(case_id, created["claims"][0]["claim_id"], "human", "范围表述需人工确认")
    log = service.log_view(case_id)
    print(f"    协作日志 {len(log['agent_log'])} 条｜工具调用 {len(log['tool_calls'])} 次"
          f"｜复核意见 {len(log['review_actions'])} 条｜白名单工具 {len(log['tools'])} 个")
    print("\n自检完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
