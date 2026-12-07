"""RAG：知识库索引构建、缓存与检索入口。"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any

import numpy as np

from ..config import Settings, get_settings
from .bm25 import BM25Index
from .chunking import Chunk, chunk_document
from .embedder import Embedder, build_embedder
from .retriever import HybridRetriever
from .vector_store import NumpyVectorStore, build_vector_store

logger = logging.getLogger("gongshitu.rag.index")


def _fingerprint(documents: list[dict], embedder_name: str, max_chars: int, overlap: int) -> str:
    digest = hashlib.sha256()
    for doc in documents:
        digest.update(doc["id"].encode())
        digest.update(doc["title"].encode())
        digest.update(doc["full_text"].encode("utf-8"))
    digest.update(f"{embedder_name}|{max_chars}|{overlap}".encode())
    return digest.hexdigest()[:16]


class KnowledgeIndex:
    """文档 → 分块 → embedding → 向量库 + BM25 的完整索引。"""

    def __init__(
        self,
        documents: list[dict],
        settings: Settings | None = None,
        max_chars: int = 360,
        overlap: int = 60,
        force_rebuild: bool = False,
    ):
        self.settings = settings or get_settings()
        self.documents = documents
        self.max_chars = max_chars
        self.overlap = overlap
        self.chunks: list[Chunk] = []
        self.embedder: Embedder
        self.store: NumpyVectorStore
        self.bm25: BM25Index
        self.backend_note = ""
        self.cache_hit = False
        self._build(force_rebuild)

    def _chunks(self) -> list[Chunk]:
        chunks: list[Chunk] = []
        for doc in self.documents:
            chunks.extend(
                chunk_document(
                    doc["id"],
                    doc["title"],
                    doc["full_text"],
                    max_chars=self.max_chars,
                    overlap=self.overlap,
                )
            )
        return chunks

    def _cache_paths(self, fingerprint: str) -> tuple[Path, Path, Path]:
        cache_dir = self.settings.resolved_rag_index_dir()
        cache_dir.mkdir(parents=True, exist_ok=True)
        return (
            cache_dir / f"{fingerprint}.json",
            cache_dir / f"{fingerprint}.npz",
            cache_dir / f"{fingerprint}.faiss",
        )

    def _load_cache(self, meta_path: Path, npz_path: Path, faiss_path: Path) -> tuple[list[Chunk], list[list[float]]] | None:
        if not (meta_path.exists() and npz_path.exists()):
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            chunks = [Chunk(**item) for item in meta["chunks"]]
            data = np.load(npz_path)
            vectors = data["vectors"].tolist()
            return chunks, vectors
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _save_cache(
        self,
        meta_path: Path,
        npz_path: Path,
        vectors: list[list[float]],
    ) -> None:
        meta = {
            "backend": self.embedder.name,
            "dim": self.embedder.dim,
            "chunks": [c.to_dict() for c in self.chunks],
        }
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        np.savez_compressed(npz_path, vectors=np.asarray(vectors, dtype=np.float32))

    def _build(self, force_rebuild: bool) -> None:
        self.chunks = self._chunks()
        # 先用默认后端计算 fingerprint，再按实际后端重建缓存键
        self.embedder, default_note = build_embedder(
            self.settings.rag_embed_backend,
            self.settings.rag_embed_model,
            self.settings.resolved_rag_model_cache(),
        )
        fingerprint = _fingerprint(self.documents, self.embedder.name, self.max_chars, self.overlap)
        meta_path, npz_path, faiss_path = self._cache_paths(fingerprint)
        cached = None if force_rebuild else self._load_cache(meta_path, npz_path, faiss_path)

        if cached:
            self.chunks, vectors = cached
            self.cache_hit = True
            self.store = NumpyVectorStore(np.asarray(vectors, dtype=np.float32))
        else:
            texts = [c.text for c in self.chunks]
            vectors = self.embedder.embed_documents(texts) if texts else []
            self.store = build_vector_store(vectors)
            if texts:
                self._save_cache(meta_path, npz_path, vectors)
                # 有 FAISS 时额外落一份索引文件，下次启动直接加载
                if getattr(self.store, "backend", "") == "faiss":
                    try:
                        self.store.save(faiss_path)
                    except Exception as exc:  # noqa: BLE001
                        logger.info("FAISS 索引保存失败，保留 NumPy 缓存：%s", exc)
            self.cache_hit = False

        # FAISS 索引可选：存在就优先加载，失败则保持 NumPy
        if faiss_path.exists():
            try:
                from .vector_store import FaissVectorStore

                faiss_store = FaissVectorStore()
                if faiss_store.load(faiss_path):
                    self.store = faiss_store
            except Exception:  # noqa: BLE001
                pass

        self.bm25 = BM25Index([c.text for c in self.chunks])
        self.backend_note = default_note
        logger.info(
            "RAG 索引就绪：%d chunks，backend=%s，cache=%s",
            len(self.chunks),
            self.embedder.name,
            "hit" if self.cache_hit else "build",
        )

    def search(self, query: str, top_k: int | None = None) -> list[dict]:
        retriever = HybridRetriever(
            chunks=self.chunks,
            embedder=self.embedder,
            store=self.store,
            bm25=self.bm25,
            alpha=self.settings.rag_hybrid_alpha,
            rerank=self.settings.rag_rerank,
        )
        return retriever.search(
            query,
            top_k=top_k or self.settings.rag_top_k,
            min_score=self.settings.rag_min_vector_score,
        )

    def stats(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "chunks": len(self.chunks),
            "embedder": self.embedder.name,
            "dim": self.embedder.dim,
            "vector_backend": getattr(self.store, "backend", "numpy"),
            "cache_hit": self.cache_hit,
        }
