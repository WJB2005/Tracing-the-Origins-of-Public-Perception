"""RAG：向量索引（NumPy 为默认，FAISS 可用时自动启用）。"""

from __future__ import annotations

import logging
from pathlib import Path

import numpy as np

logger = logging.getLogger("gongshitu.rag.vector_store")


def _normalize(matrix: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return matrix / norms


class NumpyVectorStore:
    """内存向量索引：暴力余弦检索。

    规范文档只有几十个块，暴力检索比引入向量数据库更透明、更稳定；
    数据量上来后可无缝换成 FAISS/Chroma（接口一致）。
    """

    backend = "numpy"

    def __init__(self, vectors: np.ndarray | None = None):
        self.vectors = _normalize(vectors.astype(np.float32)) if vectors is not None else None

    def build(self, vectors: list[list[float]]) -> None:
        self.vectors = _normalize(np.asarray(vectors, dtype=np.float32))

    def search(self, query: list[float], k: int) -> list[tuple[int, float]]:
        if self.vectors is None or not len(self.vectors):
            return []
        q = np.asarray(query, dtype=np.float32)
        q = q / (np.linalg.norm(q) or 1.0)
        scores = self.vectors @ q
        top = np.argsort(-scores)[: max(1, k)]
        return [(int(i), float(scores[i])) for i in top]

    def save(self, path: str | Path) -> None:
        if self.vectors is not None:
            np.savez_compressed(path, vectors=self.vectors)

    def load(self, path: str | Path) -> bool:
        try:
            data = np.load(path)
            self.vectors = data["vectors"].astype(np.float32)
            return True
        except (OSError, KeyError, ValueError):
            return False


class FaissVectorStore(NumpyVectorStore):
    """FAISS IndexFlatIP 后端；不可用时由 build_vector_store 回退 NumPy。"""

    backend = "faiss"

    def __init__(self, vectors: np.ndarray | None = None):
        self._index = None
        super().__init__(vectors)
        if self.vectors is not None:
            self._build_index()

    def _build_index(self) -> None:
        import faiss

        index = faiss.IndexFlatIP(self.vectors.shape[1])
        index.add(self.vectors)
        self._index = index

    def build(self, vectors: list[list[float]]) -> None:
        super().build(vectors)
        self._build_index()

    def search(self, query: list[float], k: int) -> list[tuple[int, float]]:
        if self._index is None:
            return []
        q = np.asarray([query], dtype=np.float32)
        q = q / (np.linalg.norm(q) or 1.0)
        scores, indices = self._index.search(q, max(1, k))
        return [(int(i), float(s)) for i, s in zip(indices[0], scores[0]) if i >= 0]

    def save(self, path: str | Path) -> None:
        if self._index is not None:
            import faiss

            faiss.write_index(self._index, str(path))

    def load(self, path: str | Path) -> bool:
        try:
            import faiss

            self._index = faiss.read_index(str(path))
            self.vectors = faiss.rev_swig_ptr(
                self._index.get_xb(), self._index.ntotal * self._index.d
            ).reshape(self._index.ntotal, self._index.d).copy()
            return True
        except Exception:  # noqa: BLE001
            return False


def build_vector_store(vectors: list[list[float]], prefer_faiss: bool = True) -> NumpyVectorStore:
    if prefer_faiss:
        try:
            import faiss  # noqa: F401

            logger.info("向量索引后端：FAISS")
            return FaissVectorStore(np.asarray(vectors, dtype=np.float32))
        except Exception as exc:  # noqa: BLE001
            logger.info("FAISS 不可用，回退 NumPy：%s", exc)
    logger.info("向量索引后端：NumPy")
    return NumpyVectorStore(np.asarray(vectors, dtype=np.float32))
