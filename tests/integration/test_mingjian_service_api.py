"""P8–P9：可视化与导出、服务层与 HTTP 接口自测（离线 mock，不触网）。

测什么：
  * P8 产物：来源关系图 / 双时间线 / 证据矩阵 SVG、Markdown 与 HTML 报告能否生成并落盘；
  * P9 接口：案件创建/调查/详情、产物下载、样例与工具清单、复核、日志、
    补充材料新批次与版本对比、输入校验错误码。

覆盖模块：mingjian.artifacts、mingjian.service、mingjian.samples，
以及 gongshitu.api.app 里挂载的 /api/mj/* 路由。

为什么重要：这是“明鉴清源”对外的完整契约 —— 前端只依赖这些接口与字段。
接口稳定，才谈得上让初学者在此基础上改造 UI 或接入别的数据源。

如何运行：
  .venv\\Scripts\\python.exe -m pytest tests/integration/test_mingjian_service_api.py -v
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mingjian.artifacts import (
    archive_html,
    archive_markdown,
    dual_timeline_svg,
    evidence_matrix_svg,
    relation_graph_svg,
    write_artifacts,
)
from mingjian.samples import get_sample

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """启动一个“完全离线”的 FastAPI 测试客户端。

    作用域：function。每个用例一套独立的临时库/快照/产物目录。
    副作用：通过 monkeypatch 改环境变量（测试后自动还原）；
            会重置服务单例（前一个用例的 Store 不能泄漏到下一个）。
    产出：TestClient 实例，支持 client.get/post 直接调接口，不监听真实端口。
    """
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.setenv("LLM_API_KEY", "")
    monkeypatch.setenv("SEARCH_PROVIDER", "mock")
    monkeypatch.setenv("SEARCH_API_KEY", "")
    monkeypatch.setenv("MJ_DB_PATH", str(tmp_path / "mj.db"))
    monkeypatch.setenv("MJ_SNAPSHOTS_DIR", str(tmp_path / "snap"))
    monkeypatch.setenv("MJ_ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    from gongshitu.config import reload_settings

    reload_settings()
    from mingjian.api import reset_service

    reset_service()
    from gongshitu.api.app import create_app

    with TestClient(create_app()) as c:
        yield c
    reset_service()


def _create_from_sample(client, sample_id="range_check", enable_search=False):
    """用内置样例通过 HTTP 创建案件，返回创建响应（含 case / batch / claims / materials）。

    断言 201 是为了让后续用例的失败点更清晰：如果创建就失败，不必往下排查。
    """
    sample = get_sample(sample_id)
    payload = {
        "question": sample["question"],
        "title": sample["label"],
        "scope_time": sample["scope_time"],
        "scope_area": sample["scope_area"],
        "materials": sample["materials"],
        "enable_search": enable_search,
    }
    res = client.post("/api/mj/cases", json=payload)
    assert res.status_code == 201, res.text
    return res.json()


# ------------------------------------------------------------------ P8 图表与报告
def test_svg_and_report_generation(client) -> None:
    """验证四类可视化产物与两种报告都能从档案生成，且文件真实落盘。

    断言的业务含义：
      * SVG 里出现“来源关系图 / 疑似同源 / 双时间线”等标题 —— 图不是空壳；
      * Markdown 必含“结论限制”与“不等于已有证据证明该说法错误” —— 导出件同样带边界声明，
        不能因为换个格式就丢掉免责说明；
      * write_artifacts 返回五个文件且体积 > 100 字节 —— 产物完整、不是 0 字节占位。
    """
    created = _create_from_sample(client)
    case_id = created["case"]["case_id"]
    archive = client.post(f"/api/mj/cases/{case_id}/run").json()

    graph = relation_graph_svg(archive)
    assert graph.startswith("<svg") and "来源关系图" in graph and "疑似同源" in graph
    timeline = dual_timeline_svg(archive)
    assert "双时间线" in timeline and "本次收集范围内最早可见记录" in timeline
    matrix = evidence_matrix_svg(archive)
    assert "主张 — 证据矩阵" in matrix

    md = archive_markdown(archive)
    assert "## 一、结论概览" in md and "## 七、结论限制" in md
    assert "不等于已有证据证明该说法错误" in md
    html = archive_html(archive)
    assert "<svg" in html and "事实档案" in html

    files = write_artifacts(archive, Path(archive["case"]["case_id"]) if False else __import__("tempfile").mkdtemp())
    assert set(files) == {"relation_graph", "dual_timeline", "evidence_matrix", "report_markdown", "report_html"}
    for path in files.values():
        assert Path(path).exists() and Path(path).stat().st_size > 100


def test_artifact_endpoints(client) -> None:
    """验证产物下载接口：SVG 返回正确 content-type、HTML 可读、未知产物名返回 404。

    业务含义：前端用 <img>/<iframe> 直接引用这些 URL，类型头错了浏览器就不渲染；
    未知名称必须 404 而不是返回空内容，便于定位配置错误。
    """
    created = _create_from_sample(client)
    case_id = created["case"]["case_id"]
    client.post(f"/api/mj/cases/{case_id}/run")

    svg = client.get(f"/api/mj/cases/{case_id}/artifacts/relation_graph")
    assert svg.status_code == 200 and "image/svg+xml" in svg.headers["content-type"]
    assert "<svg" in svg.text

    report = client.get(f"/api/mj/cases/{case_id}/artifacts/report_html")
    assert report.status_code == 200 and "事实档案" in report.text

    missing = client.get(f"/api/mj/cases/{case_id}/artifacts/unknown_name")
    assert missing.status_code == 404


# ------------------------------------------------------------------ P9 接口
def test_samples_endpoint_and_home_page(client) -> None:
    """验证样例卡片、工具清单与两个前端页面（明鉴清源主页 + 共识图仪表盘）都能访问。

    业务含义：对初学者来说，打开页面就能点四个样例跑通全流程，是第一印象；
    同时锁定前端脚本里新的输出布局标记，防止页面改版后接口/布局脱节。
    """
    samples = client.get("/api/mj/samples").json()
    labels = {c["label"] for c in samples["cards"]}
    assert {"通知范围核查", "数字核实", "消息出处追踪", "旧闻辨别"} <= labels

    tools = client.get("/api/mj/tools").json()
    assert any(t["name"] == "web_search" for t in tools)

    home = client.get("/mingjian/")
    assert home.status_code == 200 and "明鉴清源" in home.text
    assert "高级选项" in home.text and "材料（按完整对象提交" in home.text

    # 共识图仪表盘（输出视图）与前端脚本均需可访问，且包含新的输出布局
    dashboard = client.get("/")
    assert dashboard.status_code == 200 and "/app.js" in dashboard.text
    app_js = client.get("/app.js")
    assert app_js.status_code == 200
    assert "OUTPUT_SECTIONS" in app_js.text and "PROCESS_SECTIONS" in app_js.text
    assert "传播文案生成" in app_js.text and "可视化传播包" in app_js.text
    assert "受众内容匹配" not in app_js.text
    assert 'class="proc-wrap"' in app_js.text


def test_case_run_and_archive_flow(client) -> None:
    """验证“建案 → 调查 → 拿档案”的主链路返回结构完整。

    断言的业务含义：
      * 每条主张都带 conclusion.status 与 limitation —— 档案里不允许出现“没有限制说明的结论”；
      * 双时间线含 publish_line、出处说明含“候选不算确定边” —— 时间与来源两条线索都在；
      * limits 里含“不等同于司法鉴定”“脱敏” —— 系统对自己的能力边界有明确交代。
    """
    created = _create_from_sample(client)
    case_id = created["case"]["case_id"]
    assert created["case"]["active_batch"] == created["batch"]["batch_id"]
    assert created["claims"], "创建案件应完成原子主张拆解"
    assert any(m["kind"] == "text" for m in created["materials"])

    archive = client.post(f"/api/mj/cases/{case_id}/run").json()
    assert archive["claims"] and archive["conclusions"]
    assert archive["summary"]["materials"] >= 1
    # 每主张都带结论、依据与限制
    for claim in archive["claims"]:
        assert claim["conclusion"]["status"]
        assert claim["conclusion"]["limitation"]
    # 档案包含双时间线与出处限制
    assert archive["timeline"]["publish_line"]
    assert "疑似同源候选不作为确定传播边" in archive["provenance"]["limitation"]
    # 结论限制必须包含边界表述
    joined = " ".join(archive["limits"])
    assert "不等同于司法鉴定" in joined and "脱敏" in joined


def test_unknown_items_are_deduplicated_per_claim(client) -> None:
    """未知项按主张合并（要素缺失只记一条），避免重复。

    业务含义：同一条主张缺三个要素时，如果分别报三条，用户会以为有三个问题；
    按主张合并后，复核清单才是“待办事项”，而不是重复噪音。
    """
    created = _create_from_sample(client)
    case_id = created["case"]["case_id"]
    archive = client.post(f"/api/mj/cases/{case_id}/run").json()
    missing_entries = [u for u in archive["unknowns"] if u["status"] == "要素缺失"]
    claim_ids = [u["claim_id"] for u in missing_entries]
    assert len(claim_ids) == len(set(claim_ids)), "同一主张不应重复出现要素缺失条目"


def test_claims_have_clean_subject_without_quotes(client) -> None:
    """验证拆解出的主体/行为/范围/数量不残留中文引号等标点。

    业务含义：带引号的““新生””会让检索与原文比对失配，
    也会在档案里显得不专业；清洗应在入库前完成。
    """
    created = _create_from_sample(client)
    for claim in created["claims"]:
        for field in ("subject", "action", "scope", "quantity"):
            value = claim.get(field) or ""
            assert not value.startswith(("“", "\"", "‘")), f"{field} 不应残留引号：{value}"


def test_case_detail_returns_archive(client) -> None:
    """验证案件详情接口会带上已生成的档案与统计。

    业务含义：刷新页面后应能直接看到完整结果，而不是只显示“已创建”；
    stats 则是列表页显示“几条主张”的来源。
    """
    created = _create_from_sample(client)
    case_id = created["case"]["case_id"]
    client.post(f"/api/mj/cases/{case_id}/run")
    detail = client.get(f"/api/mj/cases/{case_id}").json()
    assert detail["archive"]["case"]["case_id"] == case_id
    assert detail["stats"]["claims"] >= 1


def test_supplement_creates_new_batch_and_diff(client) -> None:
    """验证通过接口补充材料：生成第 2 批次、返回版本对比，且历史保持不变。

    断言的业务含义：
      * batch.seq == 2 且 reason == "supplement" —— 新批次是追加而非覆盖；
      * note 明确写“历史批次与结论保持不变” —— 接口自身也向用户承诺不可变；
      * batches 返回 2 条 —— 版本历史可枚举，复盘时能逐版对照。
    """
    created = _create_from_sample(client)
    case_id = created["case"]["case_id"]
    client.post(f"/api/mj/cases/{case_id}/run")

    res = client.post(f"/api/mj/cases/{case_id}/materials", json={
        "materials": [{"kind": "text", "text": "补充材料：另有说法称所有院系都要补课。",
                       "title": "补充材料"}],
        "reason": "supplement", "note": "用户补充",
    })
    assert res.status_code == 200
    data = res.json()
    assert data["batch"]["seq"] == 2 and data["batch"]["reason"] == "supplement"
    assert "历史批次与结论保持不变" in data["note"]
    assert data["diff"] is not None

    diff = client.get(f"/api/mj/cases/{case_id}/diff").json()
    assert diff["batch_b"] == data["batch"]["batch_id"]
    assert "不可变" in diff["note"]

    batches = client.get(f"/api/mj/cases/{case_id}/batches").json()
    assert len(batches) == 2


def test_correction_material_goes_to_review_flow(client) -> None:
    """验证“纠错”类材料走的是待复核流程，而不是悄悄改掉旧结论。

    业务含义：纠正错误本身也需要留下复核记录，否则无法知道
    “原来的结论是谁、什么时候、因为什么被推翻的”。
    """
    created = _create_from_sample(client)
    case_id = created["case"]["case_id"]
    client.post(f"/api/mj/cases/{case_id}/run")
    res = client.post(f"/api/mj/cases/{case_id}/materials", json={
        "materials": [{"kind": "text", "text": "纠错材料：先前数字写错了。", "title": "纠错"}],
        "reason": "correction",
    })
    assert res.status_code == 200
    assert res.json()["batch"]["reason"] == "correction"
    assert "待复核流程" in res.json()["note"]


def test_review_action_and_log(client) -> None:
    """验证复核接口只接受合法决策值（非法值 400），并把动作写进日志。

    业务含义：人工复核是结论生效的最后一道门，
    因此既要拒绝拼错的决策值（避免“以为批了其实没记上”），也要保证每次动作可查。
    """
    created = _create_from_sample(client)
    case_id = created["case"]["case_id"]
    archive = client.post(f"/api/mj/cases/{case_id}/run").json()
    claim_id = archive["claims"][0]["claim_id"]

    bad = client.post(f"/api/mj/cases/{case_id}/review",
                      json={"claim_id": claim_id, "decision": "unknown", "reason": "x"})
    assert bad.status_code == 400

    res = client.post(f"/api/mj/cases/{case_id}/review",
                      json={"claim_id": claim_id, "decision": "human", "reason": "数字口径需人工确认"})
    assert res.status_code == 200 and res.json()["decision"] == "human"

    log = client.get(f"/api/mj/cases/{case_id}/log").json()
    assert any(a["decision"] == "human" for a in log["review_actions"])
    assert log["tool_calls"] is not None and log["tools"]


def test_session_history_and_search(client) -> None:
    """验证案件列表与关键词检索：建两条能查到两条，按“数字”能精确命中一条。

    业务含义：调查是长期积累的，历史案件的检索能力决定了这套系统
    能不能当作“事实核查台账”长期使用。
    """
    _create_from_sample(client, "range_check")
    _create_from_sample(client, "number_check")
    all_rows = client.get("/api/mj/cases").json()
    assert len(all_rows) == 2
    hit = client.get("/api/mj/cases", params={"q": "数字"}).json()
    assert len(hit) == 1 and "数字" in hit[0]["title"]


def test_validation_errors(client) -> None:
    """验证输入校验的三种表现：空问题 422、无材料 201 但带警告、只有一个批次时 diff 400。

    业务含义：空问题是不可受理的硬错误；没材料属于“可做但结论弱”的软警告；
    只有一个批次时没有可比较对象，应返回 400 而不是给一个空的差异结果。
    """
    empty = client.post("/api/mj/cases", json={"question": ""})
    assert empty.status_code == 422
    no_material = client.post("/api/mj/cases", json={"question": "某说法是否属实"})
    assert no_material.status_code == 201
    assert no_material.json()["warnings"]

    one_batch = client.post("/api/mj/cases", json={"question": "核查"})
    case_id = one_batch.json()["case"]["case_id"]
    diff = client.get(f"/api/mj/cases/{case_id}/diff")
    assert diff.status_code == 400
