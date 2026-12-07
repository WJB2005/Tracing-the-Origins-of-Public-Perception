"""RAG：轻量 BM25（纯 Python，中文按字符 bigram，无需分词依赖）。"""

from __future__ import annotations

import math
import re
from collections import Counter

_WORD = re.compile(r"[a-zA-Z0-9_]+")
_CJK = re.compile(r"[\u4e00-\u9fff]+")
_STOP = {
    "的", "了", "是", "在", "和", "与", "及", "或", "为", "对", "将", "把",
    "被", "其", "也", "就", "都", "还", "一个", "我们", "你们", "他们",
}


def tokenize(text: str) -> list[str]:
    """中文用 bigram，英文/数字用词；过滤高频单字与停用词。"""
    lowered = text.lower()
    tokens = [w for w in _WORD.findall(lowered) if w not in _STOP]
    for run in _CJK.findall(lowered):
        if len(run) == 1:
            if run not in _STOP:
                tokens.append(run)
            continue
        for i in range(len(run) - 1):
            bigram = run[i:i + 2]
            if bigram not in _STOP:
                tokens.append(bigram)
    return tokens


class BM25Index:
    """Okapi BM25，参数 k1/b 针对短规范片段做保守取值。"""

    def __init__(self, documents: list[str], k1: float = 1.5, b: float = 0.75):
        self.k1 = k1
        self.b = b
        self._tokens = [tokenize(doc) for doc in documents]
        self._lengths = [len(t) for t in self._tokens]
        self._avgdl = sum(self._lengths) / max(1, len(self._lengths))
        self._df: Counter[str] = Counter()
        for tokens in self._tokens:
            self._df.update(set(tokens))
        self._n = len(self._tokens)
        self._idf = {
            term: math.log(1 + (self._n - freq + 0.5) / (freq + 0.5))
            for term, freq in self._df.items()
        }

    def search(self, query: str, k: int = 10) -> list[tuple[int, float]]:
        query_tokens = tokenize(query)
        if not query_tokens:
            return []
        scores: list[tuple[int, float]] = []
        for idx, tokens in enumerate(self._tokens):
            freq = Counter(tokens)
            length = self._lengths[idx] or 1
            score = 0.0
            for term in set(query_tokens):
                tf = freq.get(term, 0)
                if not tf:
                    continue
                idf = self._idf.get(term, 0.0)
                denom = tf + self.k1 * (1 - self.b + self.b * length / self._avgdl)
                score += idf * (tf * (self.k1 + 1)) / denom
            if score > 0:
                scores.append((idx, score))
        scores.sort(key=lambda item: item[1], reverse=True)
        return scores[: max(1, k)]
