"""知识库集成测试：确保交付包里的规范文档真的能被解析与检索。

回归背景：目录曾从 `知识库/` 迁移到 `knowledge/`，如果只改文档不改默认值，
运行时只会打印一条 warning 并退化为空库——功能悄悄失效，接口仍然 200。
"""

from __future__ import annotations

from gongshitu.config import PROJECT_ROOT
from gongshitu.knowledge import KnowledgeBase


def test_project_knowledge_base_loads_all_documents():
    kb = KnowledgeBase(PROJECT_ROOT / "knowledge")
    assert len(kb.docs) == 5, "knowledge/ 应包含 5 份规范文档"
    assert len(kb.chunks) > 0, "文档应被切分成可检索段落"
    assert all(doc["full_text"].strip() for doc in kb.docs), "不应出现空文档"


def test_knowledge_context_is_retrievable():
    kb = KnowledgeBase(PROJECT_ROOT / "knowledge")
    # 用规范文档中确定出现的关键词，避免测试依赖分词/打分的具体阈值
    context = kb.context_for("来源", min_score=1)
    assert context.startswith("【知识库检索结果】")
    assert "来源" in context
