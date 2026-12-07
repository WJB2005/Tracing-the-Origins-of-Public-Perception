"""配置层单元测试：.env 解析与配置推断。

重点覆盖两个容易出错、且线上不报错只“静默回退”的地方：
1. 内联注释（`KEY=6  # 说明`）必须被剥离，否则 int() 解析失败会悄悄用默认值；
2. CORS 白名单必须可按环境变量配置，而不是写死 `*`。
"""

from __future__ import annotations

import os

from gongshitu.config import Settings, _load_dotenv, load_settings


def _write_env(tmp_path, text: str):
    path = tmp_path / ".env"
    path.write_text(text, encoding="utf-8")
    return path


def test_inline_comment_is_stripped(tmp_path, monkeypatch):
    monkeypatch.delenv("DEMO_SEARCH_MAX_RESULTS", raising=False)
    path = _write_env(tmp_path, "DEMO_SEARCH_MAX_RESULTS=6   # 单次检索条数\n")
    _load_dotenv(path)
    assert os.environ["DEMO_SEARCH_MAX_RESULTS"] == "6"


def test_hash_inside_quotes_is_preserved(tmp_path, monkeypatch):
    monkeypatch.delenv("DEMO_ENDPOINT", raising=False)
    path = _write_env(tmp_path, 'DEMO_ENDPOINT="https://example.com/a#b"  # 带锚点\n')
    _load_dotenv(path)
    assert os.environ["DEMO_ENDPOINT"] == "https://example.com/a#b"


def test_hash_without_leading_space_is_part_of_value(tmp_path, monkeypatch):
    monkeypatch.delenv("DEMO_URL", raising=False)
    path = _write_env(tmp_path, "DEMO_URL=https://example.com/page#section\n")
    _load_dotenv(path)
    assert os.environ["DEMO_URL"] == "https://example.com/page#section"


def test_system_env_wins_over_dotenv(tmp_path, monkeypatch):
    monkeypatch.setenv("DEMO_KEEP", "from-system")
    path = _write_env(tmp_path, "DEMO_KEEP=from-file\n")
    _load_dotenv(path)
    assert os.environ["DEMO_KEEP"] == "from-system"


def test_empty_value_and_comment_lines_are_ignored(tmp_path, monkeypatch):
    monkeypatch.delenv("DEMO_EMPTY", raising=False)
    path = _write_env(tmp_path, "# comment\nDEMO_EMPTY=\nnot-a-pair\n")
    _load_dotenv(path)
    assert os.environ.get("DEMO_EMPTY") == ""


def test_cors_origins_are_parsed_from_env(monkeypatch):
    monkeypatch.setenv("CORS_ORIGINS", "https://a.example, https://b.example")
    settings = load_settings()
    assert settings.cors_origins == ("https://a.example", "https://b.example")


def test_cors_origins_default_to_empty(monkeypatch):
    monkeypatch.delenv("CORS_ORIGINS", raising=False)
    settings = load_settings()
    assert settings.cors_origins == ()


def test_knowledge_dir_defaults_to_ascii_path():
    assert Settings().knowledge_dir == "knowledge"
