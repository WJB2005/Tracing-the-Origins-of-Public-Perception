"""可视化传播包字段稳健性测试：「高频问答」与「短视频分镜」不得出现空白。

背景（真实 bug）：
  * 模型返回的 social_post.faq 可能缺 Q 或缺 A、或使用 question/answer、问答成段文本等形态；
  * 模型返回的 video_scripts 可能 shot_list 为空，或使用 shots/storyboard/分镜 等键名。
  旧实现直接用模型结果整体覆盖兜底内容，前端又直读 f.q/f.answer 与 vs.shot_list，
  于是社交文案出现空问答、短视频分镜整段为空。

测什么：
  * 归一化函数（_normalize_faq / _normalize_shot_list / _synthesize_shots）能否吃下各种模型输出形态；
  * 组装传播包（_assemble_packages）时“模型结果优先、缺失才兜底”的优先级是否正确。

覆盖模块：gongshitu.workflows（传播包组装与兜底）、gongshitu.demo_cases（内置案例）。

为什么重要：Agent 的输出约定（schema）必须稳定。模型千变万化，但下游前端只认一种结构；
这里的用例是 Agent 与 UI 之间的“合同”。

如何运行：
  .venv\\Scripts\\python.exe -m pytest tests/contract/test_packages_output.py -v
"""

from __future__ import annotations

from gongshitu.llm import MockLLM
from gongshitu.workflows import (
    WorkflowRunner,
    _normalize_faq,
    _normalize_shot_list,
    _synthesize_shots,
)

CLAIMS = [
    {"claim_id": "C001", "claim": "6月12日中午起部分学生出现不适", "status": "已确认",
     "safe_expression": "6月12日中午起部分学生出现不适", "evidence": [{"source_id": "A01"}]},
    {"claim_id": "C002", "claim": "网传100名学生中毒", "status": "存在争议",
     "safe_expression": "网传说法尚未证实", "evidence": [{"source_id": "D01"}]},
]

NARRATIVES = [
    {"audience": "学生", "headline": "学生版标题", "structure_60s": ["0-5秒：结论", "5-15秒：事实"]},
    {"audience": "家长", "headline": "家长版标题", "structure_60s": ["0-5秒：回应关切"]},
]


def _state() -> dict:
    """构造组装传播包所需的最小状态：计划、事实底座、受众叙事、事件模型。

    这是“上游节点已经产出的事实”，用于验证组装阶段只做格式稳健性，不重新造事实。
    """
    return {
        "plan": {"event_name": "X大学食堂事件"},
        "claims": CLAIMS,
        "narratives": NARRATIVES,
        "created_time": "2026-06-16T10:00:00+08:00",
        "event_model": {"timeline": [{"time": "6月12日", "event": "学生出现不适", "fact_status": "已确认"}]},
    }


# ---------------------------------------------------------------- FAQ 归一化
def test_normalize_faq_accepts_many_shapes() -> None:
    """验证问答归一化能兼容模型常见的 8 种输出形态，且统一成 q/answer 两个字段。

    业务含义：不管模型这次怎么“发挥”，下游拿到的永远是可渲染的问答条目，
    前端不会因为字段名不同而显示空白。
    """
    cases = [
        ([{"q": "问题一？", "answer": "答案一"}], 1),
        ([{"question": "问题二？", "answer": "答案二"}], 1),
        ([{"问": "问题三？", "答": "答案三"}], 1),
        ([{"q": "问题四？", "a": "答案四"}], 1),
        ({"q": "问题五？", "answer": "答案五"}, 1),
        ({"问题六？": "答案六"}, 1),
        (["Q：问题七？\nA：答案七"], 1),
        (["问：问题八？答：答案八"], 1),
    ]
    for raw, expected in cases:
        items = _normalize_faq(raw)
        assert len(items) == expected, f"未正确解析：{raw}"
        for item in items:
            assert item["q"].strip() and item["answer"].strip(), f"问答存在缺项：{item}"


def test_normalize_faq_drops_incomplete_items() -> None:
    """验证半成品问答（只有问/只有答/全空）会被丢弃，而不是带着空字段进入成品。

    业务含义：宁可少一条问答，也不能让用户看到“有问无答”的残缺内容。
    """
    items = _normalize_faq([
        {"q": "只有问题没有答案？"},
        {"answer": "只有答案没有问题"},
        {"q": "完整的问题？", "answer": "完整的答案"},
        {"q": "", "answer": ""},
    ])
    assert len(items) == 1 and items[0]["q"] == "完整的问题？"
    assert _normalize_faq(None) == [] and _normalize_faq([]) == []
    # 列表型答案也能拼接为文本
    merged = _normalize_faq([{"question": "多个答案？", "answers": ["要点一", "要点二"]}])
    assert merged and "要点一" in merged[0]["answer"] and "要点二" in merged[0]["answer"]


# ---------------------------------------------------------------- 分镜归一化
def test_normalize_shot_list_accepts_many_shapes() -> None:
    """验证分镜归一化兼容字符串、content/画面/desc 等键名，并强制镜头号连续。

    业务含义：分镜是短视频脚本的骨架；镜头号连续（1,2,3…）才能被播放器/编辑器正确排序。
    """
    assert len(_normalize_shot_list(["开场画面", "时间线动画"])) == 2
    assert len(_normalize_shot_list([{"content": "标题卡", "subtitle": "信息状态"}])) == 1
    assert len(_normalize_shot_list([{"画面": "事实卡", "字幕": "已确认"}])) == 1
    assert len(_normalize_shot_list([{"desc": "行动指引"}])) == 1
    shots = _normalize_shot_list([])
    assert shots == []
    numbered = _normalize_shot_list([{"content": "A"}, {"content": "B"}, {"content": "C"}])
    assert [s["shot"] for s in numbered] == [1, 2, 3], "镜头序号必须连续"
    assert all(s["content"] for s in numbered)


def test_synthesize_shots_never_empty() -> None:
    """验证分镜兜底合成：没有模型分镜时，也要从字幕/结构/默认模板生成可用镜头。

    业务含义：宁可用“结论先行”这类通用分镜，也不给用户一段空白脚本。
    优先级依次为：屏幕字幕 → 60 秒结构 → 调用方给的兜底 → 内置默认。
    """
    shots = _synthesize_shots({"on_screen_text": [{"time": "0-5s", "text": "结论先行"}]})
    assert shots and shots[0]["content"] and "结论先行" in shots[0]["content"]

    from_structure = _synthesize_shots({"structure_60s": ["0-5秒：结论", "5-15秒：事实"]})
    assert len(from_structure) == 2

    fallback = _synthesize_shots({}, fallback=[{"shot": 1, "content": "兜底镜头"}])
    assert len(fallback) == 1 and fallback[0]["content"] == "兜底镜头"

    default = _synthesize_shots({})
    assert len(default) >= 3 and all(s["content"] for s in default)


# ---------------------------------------------------------------- 组装兜底
def _assemble(raw: dict) -> dict:
    """用假的模型原始输出驱动传播包组装，返回最终合并后的 packages。"""
    runner = WorkflowRunner(MockLLM({}))
    return runner._assemble_packages(raw, _state())  # noqa: SLF001


def test_empty_shot_list_is_filled_and_faq_gaps_are_repaired() -> None:
    """模型返回空分镜与缺项问答时，输出必须完整。

    断言的业务含义：
      * 空 shot_list 被补齐到 >=3 且镜头号连续 —— 前端不会渲染出空脚本；
      * 缺项问答被丢弃、由事实补齐到 >=2 且不重复 —— 成品可用且不注水；
      * title/hook/voiceover/on_screen_text/source_display_plan 都有值 —— 每个字段都有兜底来源。
    """
    raw = {
        "video_scripts": [
            {"title": "学生版脚本", "hook": "钩子", "voiceover": "旁白", "shot_list": []},
            {"title": "家长版脚本", "hook": "钩子", "shot_list": [{"content": "标题卡"}]},
        ],
        "social_post": {
            "title": "", "body": "",
            "faq": [{"q": "只有问题的问答？"}, {"answer": "只有答案"}, "Q：整段问答？\nA：整段答案"],
        },
    }
    merged = _assemble(raw)

    scripts = merged["video_scripts"]
    assert len(scripts) == 2
    for script in scripts:
        shots = script["shot_list"]
        assert len(shots) >= 3, f"分镜不得为空：{script['title']}"
        assert all(s["content"].strip() for s in shots), "每个镜头必须有画面内容"
        assert [s["shot"] for s in shots] == list(range(1, len(shots) + 1))
        assert script["title"] and script["hook"] and script["voiceover"]
        assert script["on_screen_text"] and script["source_display_plan"]

    sp = merged["social_post"]
    assert sp["title"] and sp["body"], "标题与正文必须有兜底"
    assert len(sp["faq"]) >= 2, "问答不足时必须由事实补齐"
    for item in sp["faq"]:
        assert item["q"].strip() and item["answer"].strip(), f"问答缺项：{item}"
    questions = [item["q"] for item in sp["faq"]]
    assert len(questions) == len(set(questions)), "问答不得重复"
    assert "只有问题的问答？" not in questions, "缺项问答应被丢弃"


def test_alias_keys_are_accepted_for_shots_and_faq() -> None:
    """验证模型用别名键（shots / 问答 / 画面）时也能被正确识别，且内容顺序不被破坏。

    业务含义：兼容性只影响“怎么读”，不影响“读出什么”——模型给的真实内容必须原样保留。
    """
    raw = {
        "video_scripts": [{"title": "别名脚本", "shots": [{"画面": "标题卡", "字幕": "信息状态"},
                                                        {"画面": "事实卡"}]}],
        "social_post": {"title": "标题", "body": "正文", "问答": [{"question": "问题？", "answer": "答案"}]},
    }
    merged = _assemble(raw)
    shots = merged["video_scripts"][0]["shot_list"]
    # 模型给的两个镜头必须保留且顺序不变；不足 3 个时自动补足
    assert [s["content"] for s in shots[:2]] == ["标题卡", "事实卡"]
    assert len(shots) >= 3 and all(s["content"] for s in shots)
    assert merged["social_post"]["faq"][0]["q"] == "问题？"


def test_complete_model_output_is_preserved() -> None:
    """模型已给出完整分镜与问答时，不应被兜底内容覆盖。

    业务含义：兜底只在“缺”时出手。这是防止“兜底把模型的好内容顶掉”的回归保护。
    """
    raw = {
        "video_scripts": [{
            "title": "完整脚本", "hook": "钩子", "voiceover": "旁白",
            "shot_list": [{"shot": 1, "content": "模型镜头一", "subtitle": "字幕一"},
                          {"shot": 2, "content": "模型镜头二", "subtitle": "字幕二"},
                          {"shot": 3, "content": "模型镜头三", "subtitle": "字幕三"}],
            "on_screen_text": [{"time": "0-5s", "text": "模型字幕"}],
        }],
        "social_post": {"title": "模型标题", "body": "模型正文",
                        "faq": [{"q": "模型问题一？", "answer": "模型答案一"},
                                {"q": "模型问题二？", "answer": "模型答案二"}]},
    }
    merged = _assemble(raw)
    script = merged["video_scripts"][0]
    assert script["title"] == "完整脚本"
    assert [s["content"] for s in script["shot_list"]] == ["模型镜头一", "模型镜头二", "模型镜头三"]
    assert [f["q"] for f in merged["social_post"]["faq"]] == ["模型问题一？", "模型问题二？"]


def test_default_mock_case_packages_are_complete() -> None:
    """内置演示案例（校园/暴雨）也必须满足同样的完整性要求。

    业务含义：演示数据是初学者第一次看到的效果，它不能比真实链路更“糙”；
    否则会出现“demo 里问答是空的，但测试却全绿”的假象。
    """
    from gongshitu.demo_cases import CASES, mock_fragments_for

    for case in CASES:
        runner = WorkflowRunner(MockLLM(mock_fragments_for(case)))
        state = dict(_state())
        state["claims"] = case.get("wf03_claims") or CLAIMS
        state["narratives"] = case.get("wf05_narratives") or NARRATIVES
        state["created_time"] = "2026-06-16T10:00:00+08:00"
        state["plan"] = {"event_name": (case.get("wf01_plan") or {}).get("event_name", case["label"])}
        merged = runner._assemble_packages(case.get("wf06_packages") or {}, state)  # noqa: SLF001

        assert merged["social_post"]["faq"], f"{case['key']} 缺少问答"
        for item in merged["social_post"]["faq"]:
            assert item["q"].strip() and item["answer"].strip(), f"{case['key']} 问答缺项：{item}"
        for script in merged["video_scripts"]:
            assert script["shot_list"], f"{case['key']} 分镜为空：{script.get('title')}"
            assert all(s["content"].strip() for s in script["shot_list"])
