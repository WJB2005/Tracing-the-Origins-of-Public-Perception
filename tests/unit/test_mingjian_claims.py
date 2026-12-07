"""P2：待核实说法输入与原子主张拆解自测。

测什么：
  * 输入校验（validate_intake）：只有一句话也能开工但要给出警告；材料过多要截断；
  * 复合说法拆解（split_compound）：把“网传 A，而且说 B”拆成可分别核查的原子主张；
  * 六要素提取（extract_elements）：主体/行为/时间/地点/数量/范围/条件；
  * 拆解策略：优先用模型，模型失败或无模型时回退到规则；
  * 主张落库时保留父子关系与顺序。

覆盖模块：mingjian.claims、mingjian.intake、mingjian.store。

为什么重要：“原子主张”是后续所有核查的输入单位。拆得越准，
证据比对、失真识别、结论表述才能越精确；把一句话整体核查只会得到模糊结论。

如何运行：
  .venv\\Scripts\\python.exe -m pytest tests/unit/test_mingjian_claims.py -v
"""

from __future__ import annotations

import pytest

from mingjian.claims import (
    claim_query,
    decompose_claims,
    extract_elements,
    missing_dimensions,
    save_claims,
    split_compound,
)
from mingjian.intake import DEFAULT_OPTIONS, validate_intake
from mingjian.store import Store

QUESTION = "网传“新生也要参加本周六的调休补课”，而且说“全校所有学生都要补课”，是否属实？"


class FakeLLM:
    """最小可用的假模型：只返回预置 JSON，用于验证“模型输出 + 规则补齐”的合并逻辑。"""

    provider = "fake"

    def __init__(self, payload):
        self.payload = payload

    def chat_json(self, system: str, user: str, hint: str = ""):
        # 确认调用的是主张拆解提示词，防止测试串到别的 Agent 提示词上
        assert "mj_claims" in system
        return self.payload


@pytest.fixture()
def store(tmp_path) -> Store:
    """提供指向临时目录的 Store（SQLite + 快照目录）。

    作用域：function；副作用：仅在 pytest 临时目录内建库，测试结束自动清理。
    """
    return Store(tmp_path / "mingjian.db", tmp_path / "snapshots")


# ------------------------------------------------------------------ 输入
def test_validate_intake_with_question_only_warns() -> None:
    """验证“只给一个问题”也能受理，但必须警告缺材料与时间范围。

    业务含义：不建议阻断用户，但要让用户知道“只凭一句话核查，结论会偏弱”；
    警告会随档案一起展示，避免误以为结论很扎实。
    """
    result = validate_intake({"question": "某高校食堂疑似食品安全事件是否属实？"})
    assert result["question"].startswith("某高校食堂")
    assert result["materials"] == []
    assert result["options"] == DEFAULT_OPTIONS
    assert any("尚未提交任何材料" in w for w in result["warnings"])
    assert any("适用时间范围" in w for w in result["warnings"])


def test_validate_intake_accepts_string_material_and_overrides() -> None:
    """验证输入容错：材料可以是单个字符串，选项可覆盖默认值，且顶层开关优先。

    业务含义：调用方（前端、脚本、API）不必严格按嵌套结构提交；
    但“顶层 enable_search”代表用户本次的明确意图，必须压过 options 里的旧值。
    """
    result = validate_intake(
        {
            "question": "新生是否参加补课？",
            "materials": "校方通知：本次补课仅面向已选课学生，新生不参与。",
            "scope_time": "2026-10",
            "scope_area": "某高校",
            "options": {"max_claims": 3, "enable_search": False},
            "enable_search": True,
        }
    )
    assert len(result["materials"]) == 1
    assert result["materials"][0]["kind"] == "text"
    assert result["options"]["max_claims"] == 3
    assert result["options"]["enable_search"] is True   # 顶层开关优先级更高
    assert result["warnings"] == []


def test_validate_intake_rejects_empty_and_caps_materials() -> None:
    """验证空问题直接报错、材料超过 30 份截断并警告。

    业务含义：没有“要核查什么”就无法开始；材料上限防止一次提交把系统拖垮，
    截断必须告诉用户，避免用户以为全部材料都被用了。
    """
    with pytest.raises(ValueError):
        validate_intake({})
    many = [{"kind": "text", "text": f"材料{i}"} for i in range(40)]
    result = validate_intake({"question": "核查", "materials": many})
    assert len(result["materials"]) == 30
    assert any("超过上限" in w for w in result["warnings"])


def test_validate_intake_skips_invalid_material_objects() -> None:
    """验证无效材料（缺 url 的链接、空白文本）被静默跳过，只保留有效材料。

    业务含义：一条脏数据不该让整个提交失败；但也不能把空文本当材料存下来，
    否则后续“有材料”的统计会失真。
    """
    result = validate_intake(
        {"question": "核查", "materials": [{"kind": "url"}, {"kind": "text", "text": "  "}, {"kind": "text", "text": "有效材料"}]}
    )
    assert len(result["materials"]) == 1 and result["materials"][0]["text"] == "有效材料"


# ------------------------------------------------------------------ 拆解
def test_split_compound_and_drop_interrogatives() -> None:
    """验证复合说法被拆成多条，且丢掉“是否属实”这类问句尾巴，同时去重。

    业务含义：用户常把多个说法塞进一句问句里；拆分后才能各自找证据，
    “是否属实”不是主张内容，留着会污染检索与比对。
    """
    parts = split_compound(QUESTION)
    assert any("新生" in p for p in parts)
    assert any("全校所有学生" in p for p in parts)
    assert all("是否属实" not in p for p in parts)
    assert len(parts) == len(set(parts))


def test_extract_elements_six_dimensions() -> None:
    """验证六要素抽取能从一句话里同时拿到时间、数量、地点、范围与附加条件。

    业务含义：这五个维度正是“转述失真”的检查维度 ——
    把“3个批次”说成“全部”、把“仅面向已选课学生”删掉，都属于失真；
    抽不出来就无法检测。
    """
    elements = extract_elements("2026年10月8日，某高校食堂有3个批次食材被检出问题，所有窗口全部停用，仅面向已选课学生开放补课。")
    assert elements["time_ref"] == "2026年10月8日"
    assert elements["quantity"] == "3个批次"
    assert elements["place"] == "某高校食堂"
    assert elements["scope"] == "全部"
    assert "仅面向已选课学生" in elements["conditions"]


def test_extract_elements_subject_action_and_lead_strip() -> None:
    """验证主体与行为能被分开，并去掉“网传”这类引导语（它不是主张的一部分）。

    业务含义：主体=新生、行为=参加，才能与官方通知里的“新生不参与”做精确比对；
    保留“网传”会让匹配永远失败。
    """
    elements = extract_elements("网传新生也要参加调休补课")
    assert elements["subject"] == "新生"
    assert elements["action"] == "参加"


def test_decompose_claims_rule_based_without_llm() -> None:
    """验证没有模型时，纯规则也能完成拆解，且每条都带齐七个要素字段。

    业务含义：拆解不能依赖外部服务可用性。规则兜底保证离线/无密钥也能跑通，
    字段齐全则保证下游（检索、比对、生成）不用做空值防御。
    """
    claims = decompose_claims(QUESTION, llm=None, max_claims=8)
    assert len(claims) >= 2
    for row in claims:
        for dim in ("subject", "action", "time_ref", "place", "quantity", "scope", "conditions"):
            assert dim in row
    assert any(row["time_ref"] for row in claims)


def test_decompose_claims_merges_llm_output_and_fills_from_rules() -> None:
    """验证模型输出与规则提取是“合并”而非二选一：模型漏掉的要素由规则补上。

    业务含义：模型更懂语义、规则更稳更全。只信模型会漏要素，只信规则会漏语义；
    合并后既保留“新生/参加”，又能补出模型没写的“本周六”。
    """
    fake = FakeLLM([
        {"text": "新生需要参加本周六的调休补课", "subject": "新生", "action": "参加",
         "time_ref": "", "place": "", "quantity": "", "scope": "", "conditions": "", "parent_index": -1},
    ])
    claims = decompose_claims(QUESTION, llm=fake, max_claims=4)
    assert len(claims) == 1
    assert claims[0]["subject"] == "新生"
    # 模型未给时间，规则补齐
    assert claims[0]["time_ref"] == "本周六"


def test_decompose_claims_falls_back_when_llm_fails() -> None:
    """验证模型抛异常时回退到规则拆解，而不是让整条流程失败。

    业务含义：外部模型是“可降级依赖”。它挂了，系统应退化成能力较弱的规则版，
    而不是直接不可用；同时明细里应能看出这次是降级运行。
    """
    class BrokenLLM:
        provider = "fake"

        def chat_json(self, *args, **kwargs):
            raise RuntimeError("模型不可用")

    claims = decompose_claims(QUESTION, llm=BrokenLLM(), max_claims=4)
    assert claims, "模型失败时必须回退到规则拆解"


def test_save_claims_persists_parent_relation(store: Store) -> None:
    """验证主张落库时保留父子关系与展示顺序。

    业务含义：复合说法拆出的子主张要挂在父主张下，读者才能理解
    “这句话原本是一句话里的两个分句”；seq 有序则保证 UI 展示与原始语序一致。
    """
    case = store.create_case(question=QUESTION, title="补课范围核查")
    claims = decompose_claims(QUESTION, llm=None, max_claims=8)
    claims[1]["parent_index"] = 0   # 第二条属于第一条复合说法
    saved = save_claims(store, case["case_id"], case["active_batch"], claims)

    rows = store.list_claims(case["case_id"])
    assert len(rows) == len(saved)
    assert rows[0]["claim_id"] == saved[0]["claim_id"]
    assert rows[1]["parent_id"] == saved[0]["claim_id"], "复合说法的父子关系必须保留"
    assert [r["seq"] for r in rows] == sorted(r["seq"] for r in rows)


def test_claim_query_and_missing_dimensions() -> None:
    """验证检索词生成（主体 + 官方通报）与缺失要素清单。

    业务含义：查询词要带“官方通报”这类通道词，才能优先命中权威来源；
    missing_dimensions 告诉采集阶段“还该问什么”，是闭环采集的输入。
    """
    claim = {"text": "新生需要参加调休补课", "subject": "新生", "action": "参加", "time_ref": ""}
    query = claim_query(claim)
    assert "新生" in query and "官方通报" in query
    assert set(missing_dimensions(claim)) >= {"time_ref", "quantity", "scope"}
