"""RAG：hybrid 检索 + 轻量 rerank。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .bm25 import BM25Index, tokenize
from .chunking import Chunk
from .embedder import Embedder
from .vector_store import NumpyVectorStore

_QUERY_SPLIT = re.compile(r"[\s,，。；、/\\:：()（）\"'“”]+")


@dataclass
class HybridRetriever:
    """向量召回 + BM25 召回 → RRF 融合 → 规则 rerank。

    RRF 不依赖两路分数的量纲，适合“向量相似度”和“关键词分”尺度不同的场景；
    rerank 只做可解释的特征加权，避免为了 rerank 再引入一个大模型。
    """

    chunks: list[Chunk]
    embedder: Embedder
    store: NumpyVectorStore
    bm25: BM25Index
    alpha: float = 0.6
    rerank: bool = True

    def _query_terms(self, query: str) -> set[str]:
        terms = {t for t in _QUERY_SPLIT.split(query) if len(t) >= 2}
        terms.update(tokenize(query))
        return {t for t in terms if len(t) >= 2}

    def search(self, query: str, top_k: int = 4, min_score: float = 0.0) -> list[dict]:
        if not query or not self.chunks:
            return []
        pool = max(top_k * 4, 8)
        vector_hits = self.store.search(self.embedder.embed_query(query), pool)
        keyword_hits = self.bm25.search(query, pool)

        fused: dict[int, dict] = {}
        for rank, (idx, raw) in enumerate(vector_hits):
            fused.setdefault(idx, {"vector": 0.0, "keyword": 0.0})["vector"] = 1.0 / (60 + rank + 1)
            fused[idx]["vector_raw"] = raw
        for rank, (idx, raw) in enumerate(keyword_hits):
            fused.setdefault(idx, {"vector": 0.0, "keyword": 0.0})["keyword"] = 1.0 / (60 + rank + 1)
            fused[idx]["keyword_raw"] = raw

        terms = self._query_terms(query)
        max_fused = max((v["vector"] * self.alpha + v["keyword"] * (1 - self.alpha) for v in fused.values()), default=1.0)
        scored: list[dict] = []
        for idx, scores in fused.items():
            chunk = self.chunks[idx]
            fused_score = scores["vector"] * self.alpha + scores["keyword"] * (1 - self.alpha)
            base = fused_score / max_fused if max_fused else 0.0
            if self.rerank:
                coverage = (sum(1 for t in terms if t in chunk.text) / len(terms)) if terms else 0.0
                meta = 1.0 if (chunk.title in query or chunk.section in query) else 0.0
                score = 0.65 * base + 0.25 * coverage + 0.10 * meta
            else:
                coverage = 0.0
                score = base
            if score < min_score:
                continue
            scored.append(
                {
                    "chunk_id": chunk.chunk_id,
                    "doc_id": chunk.doc_id,
                    "title": chunk.title,
                    "section": chunk.section,
                    "text": chunk.text,
                    "snippet": chunk.text[:260],
                    "score": round(float(score), 4),
                    "vector_score": round(float(scores.get("vector_raw", 0.0)), 4),
                    "keyword_score": round(float(scores.get("keyword_raw", 0.0)), 4),
                    "query_coverage": round(float(coverage), 4),
                }
            )
        scored.sort(key=lambda item: item["score"], reverse=True)
        return scored[: max(1, top_k)]
