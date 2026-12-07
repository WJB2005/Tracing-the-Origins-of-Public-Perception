"""RAG：embedding 后端。

默认优先使用 fastembed + BGE-small-zh（ONNX，CPU 友好）；没有安装或模型下载
失败时自动退回确定性 hash embedding，保证离线环境和 CI 仍然可跑。
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Iterable

logger = logging.getLogger("gongshitu.rag.embedder")

_WORD = re.compile(r"[a-zA-Z0-9_]+")
_CJK = re.compile(r"[\u4e00-\u9fff]+")


class Embedder(ABC):
    """embedding 后端的最小接口。"""

    name = "base"
    dim = 0

    @abstractmethod
    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        raise NotImplementedError

    def embed_query(self, text: str) -> list[float]:
        """默认与文档共用编码器；支持 query prompt 的后端可覆写。"""
        return self.embed_documents([text])[0]


class HashEmbedder(Embedder):
    """确定性字符 n-gram 哈希向量。

    不是语义模型，但把“文本 → 稠密向量 → 余弦检索”的链路跑通，
    在无模型、无网络时保证 hybrid 检索仍可用，且结果完全可复现。
    """

    name = "hash"
    dim = 512

    def _features(self, text: str) -> Iterable[tuple[str, float]]:
        lowered = text.lower()
        for word in _WORD.findall(lowered):
            yield word, 1.0
        for run in _CJK.findall(lowered):
            for n in (2, 3):
                if len(run) >= n:
                    for i in range(len(run) - n + 1):
                        yield run[i:i + n], 0.5

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for text in texts:
            vec = [0.0] * self.dim
            for feature, weight in self._features(text):
                digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
                idx = int.from_bytes(digest, "big") % self.dim
                sign = 1.0 if digest[0] % 2 == 0 else -1.0
                vec[idx] += sign * weight
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            vectors.append([v / norm for v in vec])
        return vectors


class FastEmbedEmbedder(Embedder):
    """fastembed（ONNX）后端，默认 BGE-small-zh。"""

    def __init__(self, model_name: str, cache_dir: str | Path, threads: int | None = None):
        from fastembed import TextEmbedding

        # fastembed 走 huggingface_hub；xet 在部分 Windows 沙箱会报 I/O error
        os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
        Path(cache_dir).mkdir(parents=True, exist_ok=True)
        kwargs = {"cache_dir": str(cache_dir)}
        if threads:
            kwargs["threads"] = threads
        self._model = TextEmbedding(model_name=model_name, **kwargs)
        self.name = model_name
        self.dim = 0
        # 从模型元数据读取维度，避免启动时多跑一次推理
        for item in TextEmbedding.list_supported_models():
            if item["model"] == model_name:
                self.dim = int(item["dim"])
                break

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [list(map(float, vector)) for vector in self._model.embed(texts)]

    def embed_query(self, text: str) -> list[float]:
        # fastembed 对 BGE 提供 query_embed（带查询指令），语义检索效果更好
        if hasattr(self._model, "query_embed"):
            return list(map(float, next(iter(self._model.query_embed([text])))))
        return self.embed_documents([text])[0]


def build_embedder(
    backend: str = "auto",
    model_name: str = "BAAI/bge-small-zh-v1.5",
    cache_dir: str | Path = "data/models",
) -> tuple[Embedder, str]:
    """返回 (embedder, note)。note 用于日志/接口展示实际生效的后端。"""
    backend = (backend or "auto").lower()
    if backend == "hash":
        return HashEmbedder(), "hash（离线确定性向量）"

    if backend in ("auto", "fastembed"):
        try:
            embedder = FastEmbedEmbedder(model_name, cache_dir)
            return embedder, f"{model_name}（fastembed/ONNX）"
        except Exception as exc:  # noqa: BLE001
            logger.warning("加载 embedding 模型失败，回退 hash：%s", exc)
            if backend == "fastembed":
                return HashEmbedder(), f"hash（fastembed 加载失败：{exc}）"
    return HashEmbedder(), "hash（离线确定性向量）"
