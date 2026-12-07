"""明鉴清源 · FastAPI 路由（案件/调查/证据/图表/复核/会话历史）。

职责：
* 暴露 /api/mj 下的案件创建、调查执行（含 SSE 流式）、材料补充、批次对比、
  档案查询、日志、人工复核与图表/报告下载接口；
* 用 Pydantic 模型做请求体校验，把业务错误转成 400/404。

在调查流程中的位置：
    浏览器 → [api 路由] → service.MingjianService → intake/claims/ingest/
    provenance/evidence/distortion/report/artifacts

与其他模块的关系：
* service 负责编排，api 只做协议层（参数、状态码、响应格式）；
* samples 提供演示示例，artifacts 产出的文件由 /artifacts/{name} 下载；
* 服务实例延迟创建并缓存，便于测试时 reset_service 切换数据库。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .samples import SAMPLES, sample_cards
from .service import MingjianService

logger = logging.getLogger("mingjian.api")
# 所有路由挂在 /api/mj 前缀下，与前端约定一致
router = APIRouter(prefix="/api/mj", tags=["明鉴清源"])

# 进程内单例：延迟创建，避免导入时就初始化数据库/模型
_service: MingjianService | None = None


def get_service() -> MingjianService:
    """获取（必要时创建）全局服务实例。

    输入：无；输出：MingjianService；副作用：首次调用会创建实例。
    """
    global _service
    if _service is None:
        _service = MingjianService()
    return _service


def reset_service() -> None:
    """测试用：重置服务实例（例如切换数据库路径后）。

    输入：无；输出：无；副作用：把全局实例置空，下次请求会重新创建。
    """
    global _service
    _service = None


# ---- 请求模型：字段约束由 Pydantic 在进入业务逻辑前统一校验 ----
class CaseIn(BaseModel):
    """创建案件的请求体：问题/材料/适用范围/高级选项。"""
    question: str = Field(..., min_length=2, description="待核实说法 / 事件问题")
    title: str = ""
    scope_time: str = ""
    scope_area: str = ""
    materials: list[Any] = Field(default_factory=list, description="材料（完整对象：文字/链接）")
    options: dict[str, Any] = Field(default_factory=dict)
    enable_search: Optional[bool] = None


class MaterialsIn(BaseModel):
    """补充材料请求体：新一轮材料会新建批次，历史结论保留。"""
    materials: list[Any] = Field(..., min_length=1)
    reason: str = Field(default="supplement", description="supplement（补充）或 correction（纠错）")
    note: str = ""


class ReviewIn(BaseModel):
    """人工复核请求体：结论必须附理由，便于审计。"""
    claim_id: str
    decision: str = Field(..., description="approve / rework / human")
    reason: str = Field(..., min_length=1)
    reviewer: str = "人工审核员"


@router.get("/samples")
def samples() -> dict:
    """示例卡片列表（仅摘要，不含完整材料）。"""
    return {"cards": sample_cards(), "note": "全部为模拟演示材料，不对应任何真实机构或个人。"}


@router.get("/samples/{sample_id}")
def sample_detail(sample_id: str) -> dict:
    """示例详情；不存在时返回 404。"""
    for item in SAMPLES:
        if item["id"] == sample_id:
            return item
    raise HTTPException(status_code=404, detail="示例不存在")


@router.get("/tools")
def tools() -> list[dict]:
    """工具清单：延迟导入，避免路由初始化时加载检索依赖。"""
    from .tools import tool_catalog

    return tool_catalog()


@router.post("/cases")
def create_case(payload: CaseIn) -> JSONResponse:
    """创建案件：校验输入并拆解主张，成功返回 201。"""
    data = payload.model_dump()
    # 顶层开关并入 options，兼容前端表单的两种传法
    if data.get("enable_search") is not None:
        data.setdefault("options", {})["enable_search"] = data["enable_search"]
    try:
        result = get_service().create_case(data)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse(result, status_code=201)


@router.get("/cases")
def list_cases(q: str = "", limit: int = 50) -> list[dict]:
    """会话历史 + 会话搜索。

    输入：关键词 q、条数上限；输出：会话列表。
    副作用：只读。limit 被夹到 1~200，防止一次拉取过多。
    """
    return get_service().list_sessions(q=q, limit=max(1, min(limit, 200)))


@router.get("/cases/{case_id}")
def get_case(case_id: str) -> dict:
    """案件详情（附带完整档案）；不存在返回 404。"""
    case = get_service().get_case(case_id)
    if not case:
        raise HTTPException(status_code=404, detail="案件不存在")
    case["archive"] = get_service().archive(case_id)
    return case


@router.post("/cases/{case_id}/materials")
def add_materials(case_id: str, payload: MaterialsIn) -> dict:
    """补充材料：新建批次，沿用历史快照与结论。"""
    try:
        return get_service().add_materials(case_id, payload.materials, reason=payload.reason, note=payload.note)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/cases/{case_id}/batches")
def batches(case_id: str) -> list[dict]:
    """批次列表（供版本对比选择批次）。"""
    case = get_service().get_case(case_id)
    if not case:
        raise HTTPException(status_code=404, detail="案件不存在")
    return case["batches"]


@router.get("/cases/{case_id}/diff")
def diff(case_id: str, batch_a: str = "", batch_b: str = "") -> dict:
    """两个批次的结论差异（展示新证据带来什么变化）。"""
    try:
        return get_service().diff(case_id, batch_a, batch_b)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/cases/{case_id}/archive")
def archive(case_id: str, batch_id: str = "") -> dict:
    """事实档案；batch_id 为空时覆盖全部批次。"""
    try:
        return get_service().archive(case_id, batch_id=batch_id or None)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/cases/{case_id}/run")
def run(case_id: str, batch_id: str = "") -> JSONResponse:
    """同步执行一次调查（阻塞直到完成），返回调查结果。"""
    try:
        result = get_service().investigate(case_id, batch_id=batch_id or None)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return JSONResponse(result)


@router.post("/cases/{case_id}/run/stream")
def run_stream(case_id: str, batch_id: str = "") -> StreamingResponse:
    """流式执行调查：以 SSE 逐条推送事件，便于前端展示进度。

    输出：text/event-stream；每个事件一行 `data: {json}`。
    副作用：与同步执行相同，只是把过程分块返回。
    """
    service = get_service()
    if not service.get_case(case_id):
        raise HTTPException(status_code=404, detail="案件不存在")

    def gen():
        """SSE 生成器：把 service 的事件迭代器编码成 data 行。"""
        for event in service.iter_investigate(case_id, batch_id=batch_id or None):
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


@router.get("/cases/{case_id}/log")
def log_view(case_id: str) -> dict:
    """调查日志视图：工具调用、智能体日志与复核记录。"""
    if not get_service().get_case(case_id):
        raise HTTPException(status_code=404, detail="案件不存在")
    return get_service().log_view(case_id)


@router.post("/cases/{case_id}/review")
def review(case_id: str, payload: ReviewIn) -> dict:
    """提交人工复核结论（approve / rework / human），必须附理由。"""
    try:
        return get_service().add_review_action(
            case_id, payload.claim_id, payload.decision, payload.reason, payload.reviewer
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/cases/{case_id}/artifacts/{name}")
def artifact(case_id: str, name: str):
    """导出图片（SVG）与报告（Markdown / HTML）。

    输入：案件编号、产物名（relation_graph / dual_timeline / evidence_matrix /
    report_markdown / report_html）；输出：文件下载响应。
    副作用：读取已生成的文件；按扩展名设置 Content-Type。
    """
    try:
        path = get_service().artifact_file(case_id, name)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    # 按后缀推断 MIME，未知后缀退回二进制流
    media = {
        ".svg": "image/svg+xml",
        ".md": "text/markdown; charset=utf-8",
        ".html": "text/html; charset=utf-8",
    }.get(path.suffix, "application/octet-stream")
    return FileResponse(str(path), media_type=media, filename=path.name)
