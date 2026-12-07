"""RAG 单元/集成测试：分块、hash 向量、BM25 与 hybrid 检索。"""

from __future__ import annotations

from gongshitu.config import Settings
from gongshitu.rag.bm25 import BM25Index
from gongshitu.rag.chunking import chunk_document
from gongshitu.rag.embedder import HashEmbedder
from gongshitu.rag.index import KnowledgeIndex


def test_chunking_splits_long_document_and_keeps_sections():
    text = "一、总则\n" + "这是一段关于事实核查的说明。" * 30 + "\n二、来源分级\n" + "官方通报优先。" * 20
    chunks = chunk_document("KB01", "核查规范", text, max_chars=120, overlap=20)
    assert len(chunks) > 2
    assert any(c.section for c in chunks)
    assert len({c.chunk_id for c in chunks}) == len(chunks)


def test_hash_embedder_is_deterministic_and_normalized():
    embedder = HashEmbedder()
    first = embedder.embed_documents(["来源分级", "标题规范"])
    second = embedder.embed_documents(["来源分级", "标题规范"])
    assert first == second
    assert len(first[0]) == embedder.dim
    norm = sum(v * v for v in first[0]) ** 0.5
    assert abs(norm - 1.0) < 1e-6


def test_bm25_ranks_relevant_chunk_first():
    index = BM25Index(["官方通报优先，媒体转载需交叉核验", "短视频脚本的字幕规范"])
    hits = index.search("来源 交叉核验", k=2)
    assert hits
    assert hits[0][0] == 0


def test_hybrid_index_returns_chunks(tmp_path):
    settings = Settings(
        rag_embed_backend="hash",
        rag_index_dir=str(tmp_path / "index"),
        rag_model_cache_dir=str(tmp_path / "models"),
        rag_top_k=3,
    )
    docs = [
        {
            "id": "KB01",
            "title": "事实核查规范",
            "full_text": "一、来源分级\n官方通报属于一级来源，媒体转载需要交叉核验。\n二、标题规范\n标题不得写入未经核实的数字。",
        },
        {
            "id": "KB02",
            "title": "优秀案例库",
            "full_text": "一、校园事件\n用时间线呈现经过，并标注待核实信息。",
        },
    ]
    index = KnowledgeIndex(docs, settings)
    hits = index.search("标题里的数字怎么处理", top_k=2)
    assert hits
    assert {"doc_id", "section", "snippet", "score"} <= set(hits[0])
