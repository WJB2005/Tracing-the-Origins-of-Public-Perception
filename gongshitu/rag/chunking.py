"""RAG：把知识库文档切成可检索、可引用的块。"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass

_HEADING = re.compile(
    r"^(?:#{1,6}\s+|第[一二三四五六七八九十百]+[章节部分]|[一二三四五六七八九十]+[、.．]|\(?[一二三四五六七八九十]+\))[^\n]{0,50}$"
)
_SENTENCE_END = re.compile(r"[。！？；!?;]")


@dataclass(frozen=True)
class Chunk:
    """一个检索单元。

    保留 doc/section/offset 是为了让回答能引用“来自哪份规范的哪一节”，
    而不是只给一段无法核对的文本。
    """

    chunk_id: str
    doc_id: str
    title: str
    section: str
    text: str
    start: int
    end: int

    def to_dict(self) -> dict:
        return asdict(self)


def _is_heading(paragraph: str) -> bool:
    if len(paragraph) > 60 or _SENTENCE_END.search(paragraph):
        return False
    return bool(_HEADING.match(paragraph.strip()))


def _tail_overlap(text: str, overlap: int) -> str:
    """取上一块末尾的重叠文本，尽量从句子边界开始，避免把一句话切成两半。"""
    if overlap <= 0 or not text:
        return ""
    tail = text[-overlap:]
    match = _SENTENCE_END.search(tail)
    if match and match.end() < len(tail):
        tail = tail[match.end():]
    return tail.lstrip()


def chunk_document(
    doc_id: str,
    title: str,
    text: str,
    max_chars: int = 360,
    overlap: int = 60,
) -> list[Chunk]:
    """把一篇文档按段落/标题切块。

    规则：
      * 识别 Markdown/中文序号标题，作为 section 元数据；
      * 块上限 max_chars，超出时在段落边界切分；
      * 块间保留 overlap 字重叠，减少“答案刚好跨块”导致的召回失败。
    """
    chunks: list[Chunk] = []
    section = ""
    buffer = ""
    buf_start = 0
    cursor = 0
    index = 0

    def flush(buf: str, start: int, end: int) -> None:
        nonlocal index
        content = buf.strip()
        if not content:
            return
        index += 1
        chunks.append(
            Chunk(
                chunk_id=f"{doc_id}-C{index:03d}",
                doc_id=doc_id,
                title=title,
                section=section,
                text=content,
                start=max(0, start),
                end=max(start, end),
            )
        )

    for raw in text.splitlines():
        paragraph = raw.strip()
        if not paragraph:
            continue
        pos = text.find(paragraph, cursor)
        if pos < 0:
            pos = cursor
        cursor = pos + len(paragraph)

        if _is_heading(paragraph):
            if buffer:
                flush(buffer, buf_start, cursor)
            section = paragraph
            buffer = paragraph
            buf_start = pos
            continue

        candidate_len = len(buffer) + (1 if buffer else 0) + len(paragraph)
        if buffer and candidate_len > max_chars:
            flush(buffer, buf_start, cursor)
            overlap_text = _tail_overlap(buffer, overlap)
            buffer = (overlap_text + " " + paragraph).strip() if overlap_text else paragraph
            buf_start = max(0, cursor - len(buffer))
        else:
            buffer = (buffer + "\n" + paragraph).strip() if buffer else paragraph
            if not buf_start:
                buf_start = pos

        # 单个段落本身超长（docx 里大段连写很常见）：按句号强制切分
        while len(buffer) > max_chars:
            cut = max_chars
            match = None
            for match in _SENTENCE_END.finditer(buffer[:max_chars]):
                pass
            if match:
                cut = match.end()
            flush(buffer[:cut], buf_start, buf_start + cut)
            buffer = buffer[cut:].strip()
            buf_start += cut

    if buffer:
        flush(buffer, buf_start, cursor)
    return chunks
