"""HTTP 契约：页面入口与健康检查必须按约定可达。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from gongshitu.api.app import create_app


def test_health_and_dashboard(isolated_env):
    with TestClient(create_app()) as client:
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        assert health.json()["version"] == "1.1.0"

        home = client.get("/")
        assert home.status_code == 200
        # 静态文件响应头可能不含 charset，按 UTF-8 解码避免测试受客户端默认编码影响
        assert "共识图" in home.content.decode("utf-8")


def test_mingjian_without_trailing_slash_redirects(isolated_env):
    """回归：/mingjian 曾被根路径静态挂载捕获返回 404，浏览器书签直接失效。"""
    with TestClient(create_app()) as client:
        response = client.get("/mingjian", follow_redirects=False)
        assert response.status_code in (307, 308)
        assert response.headers["location"] == "/mingjian/"

        page = client.get("/mingjian/")
        assert page.status_code == 200
        assert "明鉴清源" in page.content.decode("utf-8")
