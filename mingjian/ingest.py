"""明鉴清源 · 材料留存（快照、段落、发布时间、抓取时间、获取状态）。

设计文档要求：
* 材料按**完整对象**提交，不按换行拆成多个来源；
* 先保存原文，再拆解主张；**摘要与原文分开保存**，摘要默认只作线索；
* 快照写入**私有目录**（不经 Web 暴露），页面只展示必要摘录；
* 获取失败要**保留状态**（不可访问 ≠ 事实不存在），允许后续补文字；
* 最早记录只能表述为"本次收集范围内最早可见记录"。

职责：
* 抓取公开链接或接收用户提交的文字，统一生成不可变快照（snapshot）；
* 把快照正文切成带字符偏移的段落（paragraph），为证据五元组提供定位基础；
* 记录发布/抓取时间与获取状态，并列出“追溯缺口”。

在调查流程中的位置：
    intake.validate_intake → claims 拆主张 → [ingest.Ingestor] 存材料与快照
    → provenance 建出处关系 → evidence 校验引文 → distortion 查失真 → report 出档案

与其他模块的关系：
* 依赖 store.py 持久化，正文文本通过 load_snapshot_text 统一读取（含文件落盘）；
* evidence.py 的 verify_quote 依赖这里生成的段落 start/end 偏移；
* report.py 的 materials/timeline/retrieval_gaps 都直接取自本模块写入的数据；
* 为什么快照不可变、为什么失败也要留状态：只有保留“当时看到的原文”和
  “当时没看到的部分”，事后才能解释结论为什么变或为什么无法确定。
"""

from __future__ import annotations

import html
import logging
import re
import urllib.error
import urllib.request
from typing import Callable

from gongshitu.search import USER_AGENT, html_to_text

from .store import Store

logger = logging.getLogger("mingjian.ingest")

# 材料类型：text 为用户提交文字，url 为待抓取链接，abstract 为检索摘要/转述
MATERIAL_KINDS = {"text", "url", "abstract"}

# 网页标题与发布时间的元信息提取规则（两种属性顺序都要覆盖）
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.DOTALL | re.IGNORECASE)
_META_TIME_RES = [
    re.compile(r'<meta[^>]+(?:property|name)=["\'](?:article:published_time|og:published_time|pubdate|publishdate|date)["\'][^>]+content=["\']([^"\']+)', re.IGNORECASE),
    re.compile(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\'](?:article:published_time|og:published_time|pubdate|publishdate|date)["\']', re.IGNORECASE),
]
# 发布者/站点名：用于后面判断“谁转载了谁”
_PUBLISHER_RE = re.compile(
    r'<meta[^>]+(?:property|name)=["\'](?:og:site_name|publisher|author)["\'][^>]+content=["\']([^"\']+)',
    re.IGNORECASE,
)
# 正文里的日期兜底匹配（含可选时刻）
_TIME_TEXT_RE = re.compile(r"(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})日?(?:\s*(\d{1,2}):(\d{2}))?")

# 展示脱敏（设计文档 §六：涉及个人信息时进行展示脱敏）
# 注意：只影响“展示与导出”，快照原文保持完整，便于之后核对证据
_PII_PATTERNS = [
    (re.compile(r"1[3-9]\d{9}"), lambda m: m.group(0)[:3] + "****" + m.group(0)[-2:]),
    (re.compile(r"\b\d{17}[\dXx]\b"), lambda m: m.group(0)[:6] + "********" + m.group(0)[-4:]),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), lambda m: m.group(0)[0] + "***@" + m.group(0).split("@", 1)[1]),
    (re.compile(r"\b\d{16,19}\b"), lambda m: m.group(0)[:4] + " **** **** " + m.group(0)[-4:]),
]


def mask_pii(text: str) -> str:
    """展示层脱敏：手机号、身份证号、邮箱、银行卡号。

    输入：任意展示文本。
    输出：替换掉敏感片段后的文本；原文不受影响。
    副作用：无。仅用于页面摘录与报告导出。
    """
    out = text or ""
    for pattern, repl in _PII_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def display_excerpt(text: str, limit: int = 400) -> str:
    """页面只展示必要摘录（默认脱敏 + 截断）。

    输入：原始正文、最大长度。
    输出：空白折叠 + 脱敏 + 截断后的字符串。
    副作用：无。超长时补“……”提示内容被截断，避免读者误以为原文到此结束。
    """
    clean = re.sub(r"\s+", " ", mask_pii(text or "")).strip()
    return clean if len(clean) <= limit else clean[:limit] + "……"


def normalize_text(text: str) -> str:
    """规范化正文：统一换行、去掉行尾空白、压缩多余空行。

    输入：抓取或用户提交的原始文本。
    输出：用于快照存储的规范正文。
    副作用：无。

    为什么必须规范化：快照的字符偏移（start/end）是在这个结果上计算的，
    如果存库前后正文发生变化，之前记录的偏移就会全部失效。
    """
    out = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    out = "\n".join(line.rstrip() for line in out.split("\n"))
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


def normalize_for_compare(text: str) -> str:
    """引文比对用规范化：所有空白折叠为单个空格。

    输入：正文或引文。
    输出：仅把连续空白压成一个空格，不做其他改写。
    副作用：无。

    设计意图：OCR/换行差异不应让证据校验失败，但除此之外一个字都不能放宽，
    否则“改写过的引文”就可能被误判为原文。
    """
    return re.sub(r"\s+", " ", text or "").strip()


def split_paragraphs(text: str, max_len: int = 1200) -> list[dict]:
    """按行切段落，返回带原文偏移的段落（text[start:end] 即段落原文）。

    超长行再按句末标点切分，保证段落粒度可定位、可引用。

    输入：已规范化的快照正文、单段最大长度。
    输出：[{paragraph_id, idx, start, end, text}]，start/end 是相对整篇正文的
    字符下标，可直接用于 evidence.verify_quote 的切片校验。
    副作用：无。
    流程位置：快照写入后立刻执行；偏移一旦生成就不再随正文变化而改动。

    边界说明：切分只按换行与句末标点，不重排、不改写任何字符，因此
    text[start:end] 与段落 text 严格对应（空白行的换行符也计入偏移）。
    """
    paragraphs: list[dict] = []
    idx = 0
    cursor = 0
    for raw_line in (text or "").split("\n"):
        line_start = cursor
        cursor += len(raw_line) + 1  # +1 为换行符
        stripped = raw_line.strip()
        if not stripped:
            continue
        # 行首可能有缩进空白，段落起点要跳过这些空白字符
        offset = line_start + (len(raw_line) - len(raw_line.lstrip()))
        if len(stripped) <= max_len:
            paragraphs.append(_para(idx, offset, stripped))
            idx += 1
            continue
        # 超长行：在句末标点后切开（保留标点在原片段内），再逐段记录偏移
        pos = 0
        for piece in re.split(r"(?<=[。！？；!?;])", stripped):
            if not piece:
                continue
            piece_len = len(piece)
            paragraphs.append(_para(idx, offset + pos, piece.strip()))
            idx += 1
            pos += piece_len
    return paragraphs


def _para(idx: int, start: int, text: str) -> dict:
    """构造单条段落记录。

    输入：段落序号、段落在正文中的起始偏移、段落文本。
    输出：段落字典。end 由 start + 文本长度推出，保证与 start 自洽。
    副作用：无。
    """
    return {
        "paragraph_id": f"P{idx + 1:03d}",
        "idx": idx,
        "start": start,
        "end": start + len(text),
        "text": text,
    }


# ------------------------------------------------------------------ #
# URL 抓取
# ------------------------------------------------------------------ #
def default_fetch(url: str, timeout: int = 20) -> dict:
    """抓取公开网页：返回 status/text/title/publisher/publish_time/error。

    输入：公网 URL、超时秒数。
    输出：固定结构的字典；status 取值 ok/unreachable/http_error/empty。
    副作用：发起一次网络请求（运行时唯一的外部副作用）。

    为什么失败也返回字典而不是抛异常：失败状态本身就是调查结果的一部分，
    报告要如实写出“这条来源没取到”，而不是让整次调查中断。
    """
    result = {"status": "unreachable", "text": "", "title": "", "publisher": "",
              "publish_time": "", "error": ""}
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            charset = resp.headers.get_content_charset() or "utf-8"
            raw = resp.read().decode(charset, errors="replace")
    except urllib.error.HTTPError as exc:
        # HTTP 层错误（403/404 等）：页面存在但拒绝提供内容
        result["status"] = "http_error"
        result["error"] = f"HTTP {exc.code}"
        return result
    except Exception as exc:  # noqa: BLE001
        # 网络不可达、DNS 失败、超时等：记录错误类型但不中断流程
        result["status"] = "unreachable"
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result

    # 标题：压缩空白并截断，避免超长标题撑破报告与图表
    title_match = _TITLE_RE.search(raw)
    if title_match:
        result["title"] = html.unescape(re.sub(r"\s+", " ", title_match.group(1))).strip()[:200]
    # 发布时间：优先取 meta 标签，取不到再看正文前 500 字
    for pattern in _META_TIME_RES:
        m = pattern.search(raw)
        if m:
            result["publish_time"] = m.group(1).strip()[:40]
            break
    pub = _PUBLISHER_RE.search(raw)
    if pub:
        result["publisher"] = html.unescape(pub.group(1)).strip()[:80]
    text = html_to_text(raw, 200000)
    # 抽取不到正文通常意味着登录墙/反爬拦截，这也要作为状态保留
    if not text.strip():
        result["status"] = "empty"
        result["error"] = "页面无可用正文（可能需登录或被拦截）"
        return result
    if not result["publish_time"]:
        m = _TIME_TEXT_RE.search(text[:500])
        if m:
            # 正文日期只精确到日时，时刻补 00:00，保证字符串排序可用
            y, mo, d = m.group(1), int(m.group(2)), int(m.group(3))
            hh = m.group(4) or "00"
            mm = m.group(5) or "00"
            result["publish_time"] = f"{y}-{mo:02d}-{d:02d} {hh}:{mm}"
    result["status"] = "ok"
    result["text"] = normalize_text(text)
    return result


class Ingestor:
    """把用户提交的材料对象变为不可变快照 + 段落。

    输入：store（持久化层）、可替换的 fetcher（便于测试离线跑）、超时时间。
    副作用：写 materials / snapshots / paragraphs 表，并可能落盘正文文件。
    流程位置：调查流程中“存材料”环节，位于主张拆解之后、出处分析之前。

    关键设计：fetcher 可注入，因此单元测试可以完全离线地验证“抓取失败也留状态”
    的行为——这正是规则与外部依赖解耦的体现。
    """

    def __init__(
        self,
        store: Store,
        fetcher: Callable[[str, int], dict] | None = None,
        timeout: int = 20,
    ):
        self.store = store
        self.fetcher = fetcher or default_fetch
        self.timeout = timeout

    # ------------------------------------------------------------ 提交
    def submit_materials(self, case_id: str, batch_id: str, materials: list[dict]) -> list[dict]:
        """批量提交材料。

        输入：案件/批次编号、材料对象列表。
        输出：每份材料的提交结果（含 snapshot_id、段落数、状态）。
        副作用：逐条调用 submit_material，写库并可能联网抓取。
        """
        results: list[dict] = []
        for item in materials or []:
            results.append(self.submit_material(case_id, batch_id, item))
        return results

    def submit_material(self, case_id: str, batch_id: str, material: dict) -> dict:
        """提交单份材料：建材料记录 → 建快照 → 切段落 → 关联。

        输入：案件/批次编号、单条材料对象（kind/title/url/text/…）。
        输出：提交摘要（material_id、snapshot_id、status、paragraphs 等）。
        副作用：写库；url 类材料会触发一次抓取。

        为什么摘要/转述要单独标状态：它们只是“别人转述的线索”，
        evidence.py 会据此把证据权重压到 0.3 以下，不能当原始证据用。
        """
        kind = (material.get("kind") or "text").lower()
        if kind not in MATERIAL_KINDS:
            kind = "text"
        title = (material.get("title") or "").strip()
        url = (material.get("url") or "").strip()
        text = normalize_text(material.get("text") or "")
        is_abstract = bool(material.get("is_abstract")) or kind == "abstract"

        # 先建材料记录（材料是“用户在做什么”的层面，快照是“看到了什么”的层面）
        record = self.store.add_material(
            case_id, batch_id, kind, title=title, url=url, submitted_text=text,
            is_abstract=is_abstract,
        )

        if kind == "url" and url:
            # 链接材料：抓取结果无论成败都存成快照，失败时 text 为空但保留错误信息
            fetched = self.fetcher(url, self.timeout)
            status = fetched.get("status", "unreachable")
            snapshot = self.store.add_snapshot(
                case_id, record["material_id"], batch_id,
                text=fetched.get("text", ""),
                status=status,
                url=url,
                title=title or fetched.get("title", ""),
                publisher=fetched.get("publisher", ""),
                publish_time=str(fetched.get("publish_time", "")),
                error=fetched.get("error", ""),
                note="联网抓取" if status == "ok" else "抓取未成功，已保留状态，可补充文字材料",
            )
        else:
            # 文字/摘要材料：不联网，直接用用户提交的文本造快照
            status = "abstract" if is_abstract else "manual"
            snapshot = self.store.add_snapshot(
                case_id, record["material_id"], batch_id,
                text=text,
                status=status,
                url=url,
                title=title,
                publisher=(material.get("publisher") or "").strip(),
                publish_time=(material.get("publish_time") or "").strip(),
                note="检索摘要/转述，仅作线索，不作为原始证据" if is_abstract else "用户提交文字材料",
            )

        # 段落必须基于“已入库的正文”切分，保证偏移与 store 中的正文完全一致
        paragraphs = split_paragraphs(self.store.load_snapshot_text(snapshot["snapshot_id"]))
        self.store.add_paragraphs(snapshot["snapshot_id"], paragraphs)
        self.store.link_material_snapshot(record["material_id"], snapshot["snapshot_id"])

        return {
            "material_id": record["material_id"],
            "snapshot_id": snapshot["snapshot_id"],
            "kind": kind,
            "status": status,
            "paragraphs": len(paragraphs),
            "text_len": snapshot["text_len"],
            "url": url,
            "title": snapshot["title"],
            "error": snapshot["error"],
            "is_abstract": is_abstract,
        }

    # ------------------------------------------------------------ 补文字
    def attach_manual_text(
        self, case_id: str, batch_id: str, material_id: str, text: str, note: str = "抓取失败后补充文字"
    ) -> dict:
        """抓取失败后补充文字：生成新快照（旧快照保持不变）。

        输入：案件/批次编号、原材料编号、用户粘贴的文字、说明。
        输出：新快照的摘要信息。
        副作用：新增快照与段落，旧快照与其偏移完全不变。

        为什么另建快照而不是改原快照：快照不可变是证据链可复核的前提，
        旧快照代表“当时网页的样子”，新快照代表“用户后来补充的内容”，
        两者必须能分开追溯。
        """
        material = self.store.get_material(material_id)
        if not material:
            raise ValueError(f"材料不存在: {material_id}")
        clean = normalize_text(text)
        snapshot = self.store.add_snapshot(
            case_id, material_id, batch_id, text=clean, status="manual",
            url=material.get("url", ""), title=material.get("title", ""),
            note=note,
        )
        paragraphs = split_paragraphs(clean)
        self.store.add_paragraphs(snapshot["snapshot_id"], paragraphs)
        self.store.link_material_snapshot(material_id, snapshot["snapshot_id"])
        return {
            "material_id": material_id,
            "snapshot_id": snapshot["snapshot_id"],
            "status": "manual",
            "paragraphs": len(paragraphs),
            "text_len": snapshot["text_len"],
        }

    # ------------------------------------------------------------ 追溯缺口
    def retrieval_gaps(self, case_id: str) -> list[dict]:
        """列出获取失败/受限的来源状态（报告中用于说明追溯缺口）。

        输入：案件编号。
        输出：失败快照列表（快照编号、URL、状态、错误、说明）。
        副作用：只读。

        为什么要报“缺口”：没抓到不等于事实不存在，也不等于说法错误。
        把缺口写进档案，读者才知道本次结论的覆盖范围到哪里为止。
        """
        gaps = []
        for snap in self.store.list_snapshots(case_id):
            if snap["status"] in ("unreachable", "http_error", "empty"):
                gaps.append(
                    {
                        "snapshot_id": snap["snapshot_id"],
                        "url": snap["url"],
                        "title": snap["title"],
                        "status": snap["status"],
                        "error": snap["error"],
                        "note": "未能获取原文，仅记录状态；不代表事实不存在",
                    }
                )
        return gaps

    def earliest_visible_record(self, case_id: str) -> dict | None:
        """本次收集范围内最早可见记录（不得表述为'全网首发'）。

        输入：案件编号。
        输出：最早一条带发布时间的快照摘要；没有可比较记录时返回 None。
        副作用：只读。

        边界：按字符串排序比较 publish_time，因此要求时间格式统一（YYYY-MM-DD…）；
        排序结果只在“本次收集到的材料”里成立，不能推断全网首发。
        """
        candidates = [
            s for s in self.store.list_snapshots(case_id)
            if (s.get("publish_time") or "").strip()
        ]
        if not candidates:
            return None
        first = sorted(candidates, key=lambda s: str(s["publish_time"]))[0]
        return {
            "snapshot_id": first["snapshot_id"],
            "title": first["title"],
            "url": first["url"],
            "publish_time": first["publish_time"],
            "wording": "本次收集范围内最早可见记录",
            "limitation": "不承诺找到全网首发；已删除内容与封闭平台可能存在更早记录。",
        }
