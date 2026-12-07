"""展示层回归测试：状态徽标类名必须与 CSS 匹配，状态文本必须归一化。

背景（真实 bug）：模型可能输出复合状态文本（例如
"调休补课安排基本确认；新生不参与调休补课待核实"）。此前前端把该文本直接
拼进 class（`st-badge st-<全文>`），class 与 CSS 规则不匹配 → 徽标失去背景色，
只剩白字 → 页面不可见。这里同时锁定数据层归一化与前端类名映射。

测什么：
  * 数据层：复合状态按“最保守”原则归一化（含未核实时整体按待核实）；
  * 前端契约：JS 不得把原始状态拼进 class，CSS 必须覆盖全部状态；
  * 布局契约：输出内容与会折叠的“过程与依据”分区、编号连续、导出内容顺序。

覆盖模块：gongshitu.guardrails.canonical_status、gongshitu.workflows，
以及 gongshitu/api/static 下的 app.js / style.css（静态文本断言）。

为什么重要：“证据状态”是这套 Agent 的核心表达。状态显示错了，等于把
“未核实”展示成“已确认”，比不显示更危险。

如何运行：
  .venv\\Scripts\\python.exe -m pytest tests/contract/test_presentation.py -v
"""

from __future__ import annotations

import re
from pathlib import Path

from gongshitu.guardrails import canonical_status

STATIC_DIR = Path(__file__).resolve().parents[2] / "gongshitu" / "api" / "static"


# ---------------------------------------------------------------- 数据层
def test_canonical_status_composite_takes_most_conservative() -> None:
    """验证复合状态取“最保守”那个：只要含有未核实部分，整体就是“待核实”。

    业务含义：一条主张里一半确认、一半待核实，对外只能按更保守的讲，
    否则会把“待核实”的部分悄悄升级成事实。
    """
    composite = "调休补课安排基本确认；新生不参与调休补课待核实"
    assert canonical_status(composite) == "待核实"
    assert canonical_status(composite, "已确认") == "待核实"


def test_canonical_status_variants() -> None:
    """验证状态归一化的各种写法：带后缀、等级字母、无法识别时的保守默认值。

    业务含义：模型和上游数据可能写“基本确认（多来源）”“d”“A”，
    归一化后前端只需要处理 5 个固定状态；无法识别时不得乐观猜测。
    """
    assert canonical_status("已确认") == "已确认"
    assert canonical_status("基本确认（多来源）") == "基本确认"
    assert canonical_status("存在争议，来源冲突") == "存在争议"
    assert canonical_status("不应传播") == "不应传播"
    # 等级字母映射
    assert canonical_status("A") == "已确认"
    assert canonical_status("d") == "不应传播"
    # 无法识别 → 使用调用方给的保守默认值
    assert canonical_status("已公开", "待核实") == "待核实"
    assert canonical_status(None, "待核实") == "待核实"


def test_event_model_timeline_status_is_normalized() -> None:
    """工作流 04 必须把复合状态归一化后再进入 packages / Markdown。

    业务含义：归一化要发生在“数据进入下游之前”，而不是只在页面上补救；
    否则 Markdown 导出、API 返回里仍然是原始脏文本。
    """
    from gongshitu.llm import MockLLM
    from gongshitu.workflows import WorkflowRunner

    runner = WorkflowRunner(MockLLM({}))
    model = runner._normalize_event_model(  # noqa: SLF001
        {
            "event_overview": {"what_happened": "x"},
            "timeline": [
                {
                    "time": "2026-01-01",
                    "event": "调休补课安排公布",
                    "fact_status": "调休补课安排基本确认；新生不参与调休补课待核实",
                    "source_ids": ["S001", "S002", "S004"],
                }
            ],
        },
        {"claims": []},
    )
    assert model["timeline"][0]["fact_status"] == "待核实"


# ---------------------------------------------------------------- 前端契约
def test_js_never_concatenates_raw_status_into_class() -> None:
    """静态扫描前端脚本，禁止“把原始状态文本拼进 class”的写法（本次 bug 的根因）。

    业务含义：这条断言是防止同一个 bug 复发的护栏 —— 只能通过 statusBadge/canonicalStatus
    生成类名，原始文本必须经过映射。
    """
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    # 禁止把原始状态文本直接拼进 class 名（本次 bug 的根因写法）
    assert '"st-badge st-" +' not in js
    assert "statusBadge(" in js
    assert "canonicalStatus(" in js
    # 时间线的“来源：”必须是块级元素（单独一行），避免与正文挤在一起看不清
    assert 'el("div", "tl-src", "来源：" + sids)' in js
    # 不应存在 TDZ 式先使用后声明的写法（运行时才会报错的那种）
    assert "li.appendChild(st);" not in js


def test_css_badge_classes_cover_all_statuses() -> None:
    """验证 CSS 对每个状态都有对应样式，且默认徽标自身就带背景色。

    业务含义：即使出现未识别状态，也必须有可读的兜底样式，不能变成白字白底。
    """
    css = (STATIC_DIR / "style.css").read_text(encoding="utf-8")
    badge_rule = next(line for line in css.splitlines() if line.startswith(".st-badge {"))
    # 默认徽标必须自带背景色与深色文字，保证任何未识别状态都可读
    assert "background" in badge_rule and "color" in badge_rule
    for status in ("已确认", "基本确认", "待核实", "存在争议", "不应传播"):
        assert f".st-{status} " in css, f"缺少 .st-{status} 样式"
    assert ".st-unknown" in css
    assert ".tl-src " in css and "display: block" in css


# ---------------------------------------------------------------- 输出内容布局
def _dashboard() -> tuple[str, str]:
    """读取前端仪表盘的 JS/CSS 源码文本，供布局契约做静态断言。"""
    base = Path(__file__).resolve().parents[2] / "gongshitu" / "api" / "static"
    return (base / "app.js").read_text(encoding="utf-8"), (base / "style.css").read_text(encoding="utf-8")


def _block(js: str, name: str, terminator: str = "];") -> str:
    """从 JS 源码里截取某个常量定义块（从 `const <name> = ` 到终止符），用于精确断言。"""
    start = js.index(f"const {name} = ")
    end = js.index(terminator, start) + len(terminator)
    return js[start:end]


def test_dashboard_output_layout_contract() -> None:
    """只有「五、受众内容匹配」与「六、可视化传播包」作为输出内容，
    其余区块必须放进默认折叠的「过程与依据」。

    业务含义：Agent 的“证据链”（检索、事实表、时间线、风险、信源、日志）很重要，
    但普通用户先要的是成品。分区保证成品在首屏、过程可追溯但不干扰阅读。
    """
    js, css = _dashboard()

    output_block = _block(js, "OUTPUT_SECTIONS")
    process_block = _block(js, "PROCESS_SECTIONS")
    sections = js[js.index("const SECTIONS_HTML ="):]
    end_marker = "'</details>';"
    sections = sections[: sections.index(end_marker) + len(end_marker)]

    # 输出区恰好两项，且不带文档编号
    assert "传播文案生成" in output_block and "可视化传播包" in output_block
    assert output_block.count('  ["') == 2, "输出内容必须恰好是两项"
    for num in ("五、", "六、", "五：", "六："):
        assert num not in output_block, f"输出内容不应保留编号：{num}"
    assert "受众内容匹配" not in output_block and "受众适配内容" not in output_block

    # 过程区包含其余区块（已从「一」重新连续编号），且不再包含输出两项
    for title in ("一、任务理解与执行计划", "二、联网检索（工具调用）", "三、事实与证据表（事实底座）",
                  "四、事件时间线", "五、风险审校与质量指标", "六、信源分级", "七、执行日志与人工审核事项"):
        assert title in process_block, f"折叠区应包含：{title}"
    assert "传播文案生成" not in process_block and "可视化传播包" not in process_block

    # 每个过程区块的 data-f 都位于 PROCESS_SECTIONS 内
    for field in ("taskUnderstanding", "searchBlock", "factTable", "timelineBlock",
                  "riskBlock", "sourceTable", "reviewItems", "logsBlock"):
        assert f'data-f="{field}"' in process_block, f"{field} 应位于折叠的「过程与依据」中"
    for field in ("audienceTabs", "audienceContent", "packagesBlock"):
        assert f'data-f="{field}"' in output_block, f"{field} 应位于输出内容中"

    # 组装顺序：输出包裹层 → 输出区块 → 过程包裹层（默认折叠）→ 过程区块
    order = [
        sections.index('class="output-wrap"'),
        sections.index("OUTPUT_SECTIONS.map("),
        sections.index('class="proc-wrap"'),
        sections.index("PROCESS_SECTIONS.map("),
    ]
    assert order == sorted(order), "输出内容必须排在「过程与依据」之前"
    assert "<details open>" not in sections, "过程区块必须默认折叠"
    assert '<details class="proc-wrap">' in sections
    assert "<details>" in sections

    # 输出内容可独立导出
    assert 'data-f="exportOutput"' in sections
    assert "function outputDigest(" in js and "function bindOutputExport(" in js
    assert "bindOutputExport(node.result, msg);" in js

    assert ".output-wrap" in css and ".proc-wrap" in css and ".proc-wrap > summary" in css


def test_output_header_has_no_redundant_hint() -> None:
    """输出区标题旁不得再出现过长的说明文字。

    业务含义：标题区已有“导出”按钮，再堆说明会挤压正文；这里锁定简洁的标题契约。
    """
    js, _ = _dashboard()
    sections = js[js.index("const SECTIONS_HTML ="):]
    sections = sections[: sections.index("'</details>';") + len("'</details>';")]
    head = sections[sections.index('class="output-head"'): sections.index('data-f="exportOutput"')]
    assert "输出内容" in head
    assert "已折叠" not in head and "仅呈现" not in head
    assert 'class="hint"' not in head


def test_process_sections_are_renumbered_consecutively() -> None:
    """输出内容单独呈现后，折叠的「过程与依据」必须从「一」重新连续编号，不得跳号。

    业务含义：跳号（例如从“六”直接跳到“八”）会让读者以为中间漏了内容，
    破坏“证据链完整”的可信印象。
    """
    js, _ = _dashboard()
    block = _block(js, "PROCESS_SECTIONS")
    titles = re.findall(r'\["([^"]+)"', block)
    assert titles, "未解析到过程区条目"

    numerals = []
    for title in titles:
        m = re.match(r"^([一二三四五六七八九十]+)、", title)
        assert m, f"折叠区每个条目都必须带编号：{title}"
        numerals.append(m.group(1))
    assert numerals == ["一", "二", "三", "四", "五", "六", "七"], f"编号必须连续从一：{numerals}"
    # 不得残留原文档中被剔除的「七、/八、」或输出两项
    assert not any(t.startswith(("八、", "九、")) for t in titles)
    assert not any(("受众内容匹配" in t or "可视化传播包" in t or "传播文案生成" in t) for t in titles)


def test_digest_is_output_first() -> None:
    """导出文本也必须先给「五、六」，过程材料归入「过程与依据」。

    业务含义：导出件往往是“发给别人”的最终形态，顺序与页面一致才不会让人误解重点。
    """
    js, _ = _dashboard()
    digest_body = js[js.index("function digest(ev)"):]
    digest_body = digest_body[: digest_body.index("\n}")]
    assert "outputSectionsMd(ev)" in digest_body
    assert '"## 过程与依据（供核对，非交付输出）"' in digest_body
    assert digest_body.index("outputSectionsMd(ev)") < digest_body.index("## 过程与依据")
