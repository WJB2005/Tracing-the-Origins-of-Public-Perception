"""pytest 全局配置与共享夹具（pytest 会自动加载本文件，无需在测试里 import）。

测什么：
  * 为整个 tests/ 目录提供“完全离线、结果确定”的运行环境；
  * 让测试可以直接 `from gongshitu...` 导入源码（把项目根目录插到 sys.path 首位）。

为什么要这样隔离：
  Agent 流水线会调用大模型与联网检索。真实调用既慢、又要密钥、结果还不稳定。
  因此这里统一把提供商切成 mock（假模型 + 假检索），并把数据库指向 pytest 的临时目录，
  保证每次运行都得到同样的结果，且不污染开发用的真实数据库。

如何运行（在项目根目录）：
  .venv\\Scripts\\python.exe -m pytest tests -q
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# 放在 sys.path 首位，保证测试导入的是本仓库源码，而不是 site-packages 里的同名包
sys.path.insert(0, str(ROOT))

# 测试默认不下载 embedding 模型：hash 后端让 RAG 链路可复现、零网络。
# 需要验证真实 BGE 时，单独设置 RAG_EMBED_BACKEND=fastembed 运行对应测试。
os.environ.setdefault("RAG_EMBED_BACKEND", "hash")

import pytest  # noqa: E402


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    """隔离环境：mock 提供商 + mock 检索 + 临时数据库（不触发任何网络请求）。

    作用域：function（默认）。每个测试函数拿到一套全新的环境，测试之间互不影响。
    副作用（全部自动回滚，不会泄漏到其他测试或真实环境）：
      * 环境变量：通过 monkeypatch 修改，测试结束后自动还原；
      * 数据库：写到 pytest 提供的 tmp_path（测试后由 pytest 清理）；
      * 全局连接：yield 之后把 db._conn 置空，避免下一个测试复用已失效的连接。
    产出：字典 {"db_path": 临时数据库路径, "settings": 本次加载的配置对象}。
    """
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    # 不配置真实密钥：即使代码误走真实分支，也会因缺密钥而失败，而不是偷偷联网
    monkeypatch.setenv("LLM_API_KEY", "")
    # 测试必须离线确定性：强制使用 mock 检索渠道，并屏蔽真实检索密钥
    monkeypatch.setenv("SEARCH_PROVIDER", "mock")
    monkeypatch.setenv("SEARCH_API_KEY", "")
    monkeypatch.setenv("TAVILY_API_KEY", "")
    monkeypatch.setenv("SERPER_API_KEY", "")
    monkeypatch.setenv("BRAVE_API_KEY", "")
    monkeypatch.setenv("SEARCH_BASE_URL", "")
    monkeypatch.setenv("SEARCH_ENABLED", "true")
    db_path = tmp_path / "test_gongshitu.db"
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.setenv("KNOWLEDGE_DIR", str(tmp_path / "no_kb"))
    from gongshitu import db
    from gongshitu.config import reload_settings

    settings = reload_settings()
    db.init_db(db_path)
    yield {"db_path": db_path, "settings": settings}
    db._conn = None  # noqa: SLF001 复位连接
