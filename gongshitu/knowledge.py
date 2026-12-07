"""知识库加载与检索（Agent 的“规范外脑”）。

职责：
  * 解析 `knowledge/` 目录下的规范文档（.md/.txt/.docx）；
  * 默认走 RAG：分块 → BGE embedding → FAISS/NumPy 向量索引 → BM25 hybrid → rerank；
    模型/向量库不可用时自动回退关键词检索，保证离线可跑。
  * 用最小依赖完成 docx 解析（标准库 zipfile + ElementTree）。

上下游调用者：
  * 上游：各工作流节点在构造 prompt 前调用 `KnowledgeBase.context_for()`；
    `app.py` 启动时用 `build_knowledge()` 构建并缓存实例。
  * 下游：标准库 + 可选 fastembed/faiss；不访问网络（模型已缓存时）。

关键概念：
  * 为什么用 zipfile 解析 docx：.docx 本质是一个 zip 包，正文在
    `word/document.xml` 中；项目不强制 python-docx。
  * hybrid：向量负责语义召回，BM25 负责关键词/专有名词召回，RRF 融合后规则 rerank。
  * 降级：RAG 关闭、模型下载失败或索引损坏时回退到旧的关键词切块，接口不变。
"""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from .config import get_settings

logger = logging.getLogger("gongshitu.knowledge")

# 把任意空白（换行/制表/多空格）压成单空格，按段检索时避免换行干扰匹配
_WS = re.compile(r"\s+")

# WordprocessingML 命名空间前缀：docx 内所有正文节点名都带它，如 w:p、w:t。
# 用常量拼接而非写死字符串，避免命名空间前缀写错导致解析为空。
W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def docx_to_text(path: Path) -> str:
    """提取 .docx 全部正文段落文本。

    输入：docx 文件路径。
    输出：按段落以换行连接的纯文本。
    副作用：读取磁盘文件；不修改原文件。
    实现要点：
      * 只读 `word/document.xml`（正文主体），忽略页眉/页脚/批注；
      * 一个 w:p 就是一个段落，段落内可能被拆成多个 w:t 文本节点
        （Word 会因格式变化把一句话切碎），因此要先 join 再判定是否为空。
    """
    # ZipFile 上下文管理器保证文件句柄释放
    with zipfile.ZipFile(path) as zf:
        xml_bytes = zf.read("word/document.xml")
    # ElementTree 直接解析字节串，无需先落地临时文件
    root = ET.fromstring(xml_bytes)
    paras = []
    for p in root.iter(W_NS + "p"):
        # 收集该段落内所有文本节点（w:t），缺失 text 时用空串占位
        texts = [t.text or "" for t in p.iter(W_NS + "t")]
        line = "".join(texts).strip()
        # 跳过空段落（Word 中常见，用于排版留白）
        if line:
            paras.append(line)
    return "\n".join(paras)


def load_text_file(path: Path) -> str:
    """读取知识库文件为文本，自动处理 docx 与多种编码。

    编码顺序 utf-8 → utf-8-sig → gb18030：
      覆盖无 BOM 的 UTF-8、带 BOM 的 UTF-8、以及国内常见的 GBK/GB18030。
    全部失败时用 utf-8 + errors="replace" 兜底，保证不因个别乱码字节丢整篇文档。
    """
    if path.suffix.lower() == ".docx":
        return docx_to_text(path)
    for enc in ("utf-8", "utf-8-sig", "gb18030"):
        try:
            return path.read_text(encoding=enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return path.read_text(encoding="utf-8", errors="replace")


class KnowledgeBase:
    """加载规范文档，提供 hybrid RAG 检索（失败时回退关键词）。

    实例创建时立即加载（__init__ 里调用 _load），适合“启动时构建一次”的用法；
    反复构建请用 `build_knowledge()` 走进程级缓存。
    """

    def __init__(
        self,
        directory: str | Path,
        max_chars_per_doc: int = 6000,
        settings: "object | None" = None,
        force_rebuild: bool = False,
    ):
        """初始化并加载知识库。

        参数：
          directory        —— 知识库目录；
          max_chars_per_doc —— 单篇文档保留的最大字符数，防止超长文档
                                挤占提示词预算（超出部分截断并标注）。
          settings         —— 配置对象；为空时读取全局配置。RAG 开关/模型/缓存目录都从这里来。
          force_rebuild    —— 忽略磁盘向量缓存，强制重新编码（换模型/调分块参数时使用）。
        """
        self.directory = Path(directory)
        self.max_chars_per_doc = max_chars_per_doc
        self.settings = settings or get_settings()
        self.docs: list[dict] = []  # {id, title, full_text}
        self.chunks: list[dict] = []  # {doc_id, title, section, text}
        self.index = None
        self.rag_note = ""
        self._load()
        if self.docs and self._rag_enabled():
            try:
                from .rag.index import KnowledgeIndex

                self.index = KnowledgeIndex(
                    self.docs, self.settings, force_rebuild=force_rebuild
                )
                self.chunks = [chunk.to_dict() for chunk in self.index.chunks]
                self.rag_note = self.index.backend_note
            except Exception as exc:  # noqa: BLE001
                logger.warning("RAG 索引构建失败，回退关键词检索：%s", exc)
                self._build_keyword_chunks()
        else:
            self._build_keyword_chunks()

    def _rag_enabled(self) -> bool:
        return bool(getattr(self.settings, "rag_enabled", False))

    def _build_keyword_chunks(self) -> None:
        """旧的轻量切块逻辑：RAG 关闭或初始化失败时的兜底。"""
        self.chunks = []
        for doc in self.docs:
            text = doc["full_text"]
            parts = re.split(r"[。！？；\n]", text)
            buf = ""
            for part in parts:
                part = part.strip()
                if not part:
                    continue
                if len(buf) + len(part) > 180 and buf:
                    self.chunks.append(
                        {"doc_id": doc["id"], "title": doc["title"], "section": "", "text": buf}
                    )
                    buf = ""
                buf = (buf + "。" + part).lstrip("。") if buf else part
            if buf:
                self.chunks.append(
                    {"doc_id": doc["id"], "title": doc["title"], "section": "", "text": buf}
                )


    def _load(self) -> None:
        """遍历目录、解析文档、切块建索引（私有初始化逻辑）。

        容错优先：单篇文档解析失败只记 warning 并跳过，
        不能让一个坏文件导致整个知识库不可用、服务起不来。
        """
        # 目录不存在是常见部署问题（忘记拷贝知识库），降级为空知识库
        if not self.directory.exists():
            logger.warning("知识库目录不存在: %s", self.directory)
            return
        # sorted 保证加载顺序稳定，进而让 doc_id（KB01、KB02……）可复现
        for path in sorted(self.directory.iterdir()):
            # 只处理受支持的文本类文件，跳过子目录与其他格式
            if not path.is_file() or path.suffix.lower() not in (".txt", ".md", ".docx"):
                continue
            try:
                text = load_text_file(path)
            except Exception as exc:  # noqa: BLE001
                logger.warning("知识库文档解析失败 %s: %s", path.name, exc)
                continue
            # 保留段落换行：分块器要靠标题/段落边界切分；段内多余空白再压成单空格
            text = "\n".join(
                _WS.sub(" ", line).strip()
                for line in text.splitlines()
                if line.strip()
            )
            if not text:
                continue
            # 超长文档截断：保留前 N 字符并明确标注，避免模型误以为文档到此结束
            if len(text) > self.max_chars_per_doc:
                text = text[: self.max_chars_per_doc] + "……（截断）"
            # doc_id 按加载顺序编号，便于检索结果回指原始文档
            doc_id = f"KB{len(self.docs) + 1:02d}"
            # 用文件名（去扩展名）作文档标题，规范文档通常命名即标题
            title = path.stem
            self.docs.append({"id": doc_id, "title": title, "full_text": text})
        logger.info("知识库加载完成：%d 篇文档", len(self.docs))

    @property
    def doc_count(self) -> int:
        """已加载文档数，供前端展示“知识库是否为空”。"""
        return len(self.docs)

    def document_list(self) -> list[dict]:
        """返回文档清单（只含 id/title，不含全文），用于前端选择与展示。"""
        return [{"id": d["id"], "title": d["title"]} for d in self.docs]

    def search(self, query: str, top_k: int = 4, min_score: int = 2) -> list[dict]:
        """检索规范片段：优先 hybrid RAG，失败/关闭时回退关键词。

        `min_score` 仅用于旧关键词路径的兼容参数；RAG 路径按向量/BM25 融合分排序。
        """
        if not query or not self.chunks:
            return []
        if self.index is not None:
            return self.index.search(query, top_k=top_k)
        # ---- 下面的逻辑保留给 RAG 关闭或索引构建失败的场景 ----
        terms = [t for t in re.split(r"[\s,，。；、/\\:：()（）\"'“”]+", query) if len(t) >= 2]
        if not terms:
            return []
        scored: list[tuple[int, dict]] = []
        for chunk in self.chunks:
            text = chunk["text"]
            score = sum(1 for t in terms if t in text)
            if score >= min_score:
                scored.append((score, chunk))
        scored.sort(key=lambda x: x[0], reverse=True)
        results = []
        for _, chunk in scored[:top_k]:
            results.append(
                {
                    "doc_id": chunk["doc_id"],
                    "title": chunk["title"],
                    "section": chunk.get("section", ""),
                    "snippet": chunk["text"][:220],
                    "score": 0.0,
                }
            )
        return results

    def context_for(self, query: str, top_k: int = 3, min_score: int = 2) -> str:
        """把检索结果拼成可直接注入提示词的上下文文本。

        输出：带“【知识库检索结果】”标题的多行文本；无命中时返回空串，
        调用方据此决定是否在 prompt 中省略知识库段落。
        """
        hits = self.search(query, top_k=top_k, min_score=min_score)
        if not hits:
            return ""
        lines = ["【知识库检索结果】"]
        for h in hits:
            location = f"{h['title']} / {h['section']}" if h.get("section") else h["title"]
            lines.append(f"[{location}] {h['snippet']}")
        return "\n".join(lines)


# 进程级缓存：{目录字符串: KnowledgeBase 实例}
# 知识库在运行期不变，重复解析 docx 既慢又无意义，因此按目录缓存。
_KB_CACHE: dict[str, "KnowledgeBase"] = {}


def build_knowledge(
    directory: str | Path,
    settings: object | None = None,
    force_rebuild: bool = False,
) -> KnowledgeBase:
    """带进程级缓存的构建器：同一目录 + 同一 RAG 配置只解析/编码一次。"""
    cfg = settings or get_settings()
    key = "|".join(
        [
            str(Path(directory)),
            str(getattr(cfg, "rag_embed_backend", "")),
            str(getattr(cfg, "rag_embed_model", "")),
            str(getattr(cfg, "rag_index_dir", "")),
            str(getattr(cfg, "rag_enabled", "")),
        ]
    )
    if key not in _KB_CACHE or force_rebuild:
        _KB_CACHE[key] = KnowledgeBase(directory, settings=cfg, force_rebuild=force_rebuild)
    return _KB_CACHE[key]

