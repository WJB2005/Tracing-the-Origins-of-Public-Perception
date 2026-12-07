"""FastAPI 应用：REST + SSE 流式执行 + 静态演示台。

职责：对外暴露 HTTP/SSE 接口，把请求送入 gongshitu.pipeline 的 Agent 图，
      并把节点进度以 Server-Sent Events 形式实时推送给浏览器仪表盘。
被谁调用：run_api.py 与 gongshitu/cli.py 的 server 子命令通过 uvicorn 加载本模块的 app；
          前端静态页面（gongshitu/api/static）与 mingjian 子系统页面调用下列路由。
与其他模块的关系：
  * gongshitu.pipeline：execute（同步跑完整图）、iter_run（逐节点产出 SSE 事件）、
    normalize_request（执行前校验）、RequestError（请求不合法）；
  * gongshitu.db：事件与用户反馈的 SQLite 持久化；
  * gongshitu.demo_cases：演示任务清单；
  * mingjian.api：独立子系统路由，统一挂在 /api/mj 前缀下；
  * gongshitu.config：读取数据库路径、provider 等运行时配置。

安全：配置摘要接口绝不返回 API Key；密钥仅存在于 env/.env。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .. import APP_DESC, APP_NAME, __version__
from .. import db as database
from .. import pipeline as pl
from ..config import get_settings
from ..demo_cases import DEMO_TASKS
from ..pipeline import RequestError, execute, iter_run, normalize_request

logger = logging.getLogger("gongshitu.api")
# 前端构建产物目录：存在时以 StaticFiles 挂到根路径，作为默认仪表盘。
STATIC_DIR = Path(__file__).resolve().parent / "static"


# ------------------------------------------------------------ 请求模型
class EventRunIn(BaseModel):
    """执行事件流水线（/api/events/run 与 /run/stream）的请求体。

    字段:
        event_request: 用户原始需求，最短 2 个字符，缺失即 422。
        audiences / platforms: 目标受众与发布平台，可为空由 Agent 推断。
        deadline: 可选截止时间，仅作为提示词上下文。
        source_materials: 用户提供资料，允许字符串或 {title,content,url} 字典。
        demo_case: 离线演示案例 key，空字符串表示不使用案例。
        enable_search: 是否允许联网检索，None 表示跟随配置。
        use_case_materials: 是否加载案例内置资料，False 用于演示“资料为空→自动检索”。
    """
    event_request: str = Field(..., min_length=2, description="用户原始需求（复杂传播目标）")
    audiences: list[str] = Field(default_factory=list, description="目标受众，可为空由 Agent 推断")
    platforms: list[str] = Field(default_factory=list)
    deadline: Optional[str] = None
    source_materials: list[Any] = Field(default_factory=list, description="用户提供的资料（字符串或 {title,content,url}）")
    demo_case: str = Field(default="", description="离线演示案例 key（可选）")
    enable_search: Optional[bool] = Field(
        default=None, description="是否允许联网检索（资料为空时自动搜索）；None=跟随配置"
    )
    use_case_materials: Optional[bool] = Field(
        default=None, description="是否使用演示案例内置资料（False 用于演示“资料为空→自动检索”）"
    )


class SearchIn(BaseModel):
    """检索验证接口（/api/search）的请求体。

    字段:
        query: 检索关键词，至少 2 个字符。
        max_results: 覆盖本次返回条数（1~20），None 表示用配置值。
        fetch_top: 抓取正文的条数（0~5），None 表示不覆盖配置。
    """
    query: str = Field(..., min_length=2, description="检索关键词")
    max_results: Optional[int] = Field(default=None, ge=1, le=20)
    fetch_top: Optional[int] = Field(default=None, ge=0, le=5, description="抓取正文的条数")


class FeedbackIn(BaseModel):
    """用户反馈请求体（POST /api/events/{event_id}/feedback）。

    字段:
        platform: 反馈来自哪个平台，可为空。
        comment: 反馈内容，必填。
        question_type: 问题分类（如事实/来源/表达），可为空。
        misinformation: 是否认为存在误导信息。
        suggested_update: 建议修改内容，可为空。
    """
    platform: str = ""
    comment: str = Field(..., min_length=1)
    question_type: str = ""
    misinformation: bool = False
    suggested_update: str = ""


def create_app() -> FastAPI:
    """构建并返回 FastAPI 应用实例（模块末尾以 app = create_app() 执行一次）。

    返回:
        FastAPI: 已注册中间件、明鉴路由、业务路由与静态目录的应用对象。
    副作用:
        读取配置、尝试导入 mingjian 子系统路由；无数据库写入。
    """
    settings = get_settings()
    app = FastAPI(
        title=f"{APP_NAME} API",
        description=APP_DESC + "—— LangGraph + FastAPI 实现的公共事件叙事可视化 Agent。",
        version=__version__,
    )
    # 跨域默认关闭（同源访问）；需要前后端分域部署时通过 CORS_ORIGINS 显式配置白名单，
    # 避免生产环境沿用 `*` 把接口暴露给任意站点。
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(settings.cors_origins),
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["*"],
        )

    # ------------------------------------------------------------ 明鉴清源子系统
    # 子系统是可选的：导入失败（依赖缺失等）只告警，不影响主应用启动。
    try:
        from mingjian.api import router as mingjian_router

        app.include_router(mingjian_router)
    except Exception:  # noqa: BLE001
        logger.warning("明鉴清源路由挂载失败", exc_info=True)

    # ------------------------------------------------------------ 基础
    @app.get("/api/health")
    def health() -> dict:
        """健康检查：返回版本、当前模型 provider 与数据库文件状态（不含密钥）。"""
        db_path = settings.resolved_db_path()
        return {
            "status": "ok",
            "app": APP_NAME,
            "version": __version__,
            "llm_provider": settings.llm_provider,
            "database": str(db_path),
            "database_exists": db_path.exists(),
        }

    @app.get("/api/config")
    def config() -> dict:
        """配置摘要：供前端展示运行环境。

        调用 public_summary() 而非完整配置，确保不会把 API Key 暴露给浏览器；
        顺带探测知识库文档列表，失败时降级为空列表。
        """
        try:
            # 借助 pipeline.Context 构建一次只读知识库视图，用于列出文档名。
            kb = pl.Context(settings, normalize_request({"event_request": "配置探测"}))
            docs = kb.kb.document_list()
            rag = kb.kb.index.stats() if getattr(kb.kb, "index", None) else {"enabled": False}
        except Exception:  # noqa: BLE001
            docs = []
            rag = {"enabled": False}
        return {
            **settings.public_summary(),
            "knowledge_docs": docs,
            "rag": rag,
            "env_key_hint": "LLM_API_KEY 请放入 .env（勿提交仓库）",
        }

    @app.get("/api/demo-tasks")
    def demo_tasks() -> list[dict]:
        """返回演示任务清单，字段与 CLI 的 DEMO_TASKS 对应，供仪表盘一键填充表单。"""
        return [
            {
                "id": t["id"],
                "label": t["label"],
                "request": t["request"],
                "audiences": t["audiences"],
                "platforms": t["platforms"],
                "case_key": t["case_key"],
                "materials": t.get("materials", []),
                "no_materials": bool(t.get("no_materials")),
            }
            for t in DEMO_TASKS
        ]

    # ------------------------------------------------------------ 检索工具
    @app.post("/api/search")
    def search_tool(payload: SearchIn) -> dict:
        """直接调用联网检索工具（便于验证渠道与密钥是否可用）。

        参数:
            payload: SearchIn 请求体，可临时覆盖返回条数与抓取条数。
        返回:
            dict: 渠道名、端点、是否有密钥、结果列表与失败原因。
        异常:
            HTTPException 400：配置中已关闭联网检索。
        """
        from dataclasses import replace

        from ..search import build_search_tool

        # 用 dataclasses.replace 生成局部配置副本，不污染全局 settings。
        settings_local = settings
        if payload.fetch_top is not None:
            settings_local = replace(settings, search_fetch_top=payload.fetch_top)
        if payload.max_results is not None:
            settings_local = replace(settings_local, search_max_results=payload.max_results)
        tool = build_search_tool(settings_local)
        if tool is None:
            raise HTTPException(status_code=400, detail="联网检索已在配置中关闭（SEARCH_ENABLED=false）")
        results = tool.search_many([payload.query], per_query=payload.max_results)
        # 该接口默认抓取正文，便于端到端验证“检索 + 正文解析”链路。
        results = tool.enrich(results)
        return {
            "provider": tool.name,
            "endpoint": settings_local.search_endpoint_or_default,
            "has_key": settings_local.has_search_key,
            "query": payload.query,
            "count": len(results),
            "errors": tool.last_errors,
            "results": results,
        }

    # ------------------------------------------------------------ 执行
    @app.post("/api/events/run")
    def run_event(payload: EventRunIn) -> JSONResponse:
        """同步执行完整流水线（便于 curl / 测试）。

        会阻塞直到整张图执行完毕；请求不合法映射为 400，结果为 error 时返回 500。
        """
        try:
            result = execute(payload.model_dump())
        except RequestError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        status = 200 if not result.get("error") else 500
        return JSONResponse(result, status_code=status)

    @app.post("/api/events/run/stream")
    def run_event_stream(payload: EventRunIn) -> StreamingResponse:
        """SSE 流式执行：逐节点返回进度，最后返回完整结果。

        事件格式为 `data: <json>\\n\\n`，与 CLI 的 --stream 共用 iter_run 的同源事件。
        """
        try:
            req = payload.model_dump()
            # 在建立流之前先校验一次，避免错误被埋进 SSE 流里难以定位。
            normalize_request(req)  # 提前校验
        except RequestError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        def gen():
            # 生成器惰性执行：客户端断开时 iter_run 也随之停止，不会继续跑整张图。
            for ev in iter_run(req):
                yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={
                # 关闭各级缓存与代理缓冲，确保进度能即时到达浏览器。
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # ------------------------------------------------------------ 查询
    @app.get("/api/events")
    def list_events(limit: int = 30) -> list[dict]:
        """列出最近事件（limit 被夹在 1~200 之间，防止一次拉取过多）。"""
        return database.list_events(settings.resolved_db_path(), limit=max(1, min(limit, 200)))

    @app.get("/api/events/{event_id}")
    def get_event(event_id: str) -> dict:
        """按 id 获取事件详情：把数据库行中的 payload 展开后与元数据合并返回。"""
        row = database.get_event(settings.resolved_db_path(), event_id)
        if not row:
            raise HTTPException(status_code=404, detail="事件不存在")
        payload = row.pop("payload", {})
        return {**payload, **row}

    # ------------------------------------------------------------ 反馈
    @app.post("/api/events/{event_id}/feedback")
    def add_feedback(event_id: str, payload: FeedbackIn) -> dict:
        """为指定事件新增一条反馈；事件不存在时返回 404。"""
        if not database.get_event(settings.resolved_db_path(), event_id):
            raise HTTPException(status_code=404, detail="事件不存在")
        return database.add_feedback(
            settings.resolved_db_path(), event_id, payload.model_dump()
        )

    @app.get("/api/events/{event_id}/feedback")
    def list_feedback(event_id: str) -> list[dict]:
        """列出指定事件的全部反馈（不校验事件是否存在，直接按 id 查询）。"""
        return database.list_feedback(settings.resolved_db_path(), event_id)

    # ------------------------------------------------------------ 静态
    # 明鉴子系统页面以 /mingjian 前缀挂载；主仪表盘挂到根路径 "/"。
    # 先注册不带斜杠的入口：否则会被根路径的静态挂载捕获并返回 404。
    @app.get("/mingjian", include_in_schema=False)
    def mingjian_entry() -> RedirectResponse:
        return RedirectResponse(url="/mingjian/")

    mingjian_static = Path(__file__).resolve().parent.parent.parent / "mingjian" / "static"
    if mingjian_static.exists():
        app.mount("/mingjian", StaticFiles(directory=str(mingjian_static), html=True), name="mingjian")
    if STATIC_DIR.exists():
        # html=True 让 "/" 自动返回 index.html。
        app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="dashboard")
    else:
        # 前端未构建时的兜底：仅提供一条 JSON 提示，保证服务仍可启动。
        @app.get("/")
        def index() -> dict:
            return {"message": f"{APP_NAME} API 运行中，缺少前端静态目录"}

    return app


# 模块级实例：uvicorn 通过 "gongshitu.api.app:app" 加载它。
app = create_app()
