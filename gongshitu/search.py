"""联网检索工具（workflow 02 的“多源资料采集”子能力）。

设计要点：
* **多渠道**：tavily / serper / brave / searxng / duckduckgo（免密钥）/ mock（离线演示）；
* **密钥安全**：检索密钥只从 env/.env 读取（SEARCH_API_KEY 或各家专用变量），
  不写入代码、日志、数据库与接口响应；
* **来源分级先验**：按域名给出 A/B/C/D 先验等级，最终等级仍由事实核查工作流判定；
* **检索结果 ≠ 事实**：所有来自网络的来源都带 `via_search=True`，后续核查阶段
  不允许仅凭网络来源标记为“已确认”；
* **纯标准库实现**：urllib 调用 + 正则提取正文，不引入额外依赖。
"""

from __future__ import annotations

import html
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .config import Settings
from .demo_cases import select_case

logger = logging.getLogger("gongshitu.search")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 GongShiTuBot/0.1"
)

# 域名 → 来源等级先验
_GOV_PATTERNS = (
    ".gov.cn", ".gov.", "gov.cn", ".court.gov", "12309.gov", ".mil.cn", "gov.hk",
)
_MEDIA_DOMAINS = (
    "people.com.cn", "xinhuanet.com", "news.cn", "cctv.com", "china.com.cn",
    "chinanews.com", "thepaper.cn", "caixin.com", "bjnews.com.cn", "yicai.com",
    "jiemian.com", "nbd.com.cn", "stdaily.com", "gmw.cn", "12377.cn",
    "reuters.com", "apnews.com", "bbc.com", "nytimes.com", "xinhua",
)
_SOCIAL_DOMAINS = (
    "weibo.com", "tieba.baidu.com", "zhihu.com", "douyin.com", "kuaishou.com",
    "xiaohongshu.com", "bilibili.com", "twitter.com", "x.com", "facebook.com",
    "youtube.com", "reddit.com", "tiktok.com", "wechat", "mp.weixin.qq.com",
)


def domain_of(url: str) -> str:
    try:
        host = urllib.parse.urlparse(url).netloc.lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def default_source_level(url: str) -> str:
    """按域名给出可信度先验等级（A 官方 / B 主流媒体 / C 其他 / D 社交平台）。"""
    host = domain_of(url)
    if not host:
        return "C"
    if any(pat in host for pat in _GOV_PATTERNS):
        return "A"
    if any(dom in host for dom in _MEDIA_DOMAINS):
        return "B"
    if any(dom in host for dom in _SOCIAL_DOMAINS):
        return "D"
    return "C"


# ------------------------------------------------------------------ #
# HTML → 纯文本
# ------------------------------------------------------------------ #
_SCRIPT_RE = re.compile(r"<(script|style|noscript)[^>]*>.*?</\1>", re.DOTALL | re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t\r\f\v]+")
_NL_RE = re.compile(r"\n{2,}")


def html_to_text(raw: str, limit: int = 4000) -> str:
    text = _SCRIPT_RE.sub(" ", raw or "")
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</(p|div|li|h\d|tr)>", "\n", text, flags=re.IGNORECASE)
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    text = _WS_RE.sub(" ", text)
    text = _NL_RE.sub("\n", text)
    text = "\n".join(line.strip() for line in text.splitlines() if line.strip())
    return text[:limit]


def _http_get(url: str, timeout: int, headers: dict | None = None) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


def _http_post_json(url: str, payload: dict, timeout: int, headers: dict | None = None) -> Any:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT, **(headers or {})},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _http_post_form(url: str, form: dict, timeout: int, headers: dict | None = None) -> str:
    body = urllib.parse.urlencode(form).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": USER_AGENT,
            **(headers or {}),
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


# ------------------------------------------------------------------ #
# 各检索渠道
# ------------------------------------------------------------------ #
class BaseSearchProvider:
    name = "base"
    requires_key = False

    def __init__(self, settings: Settings):
        self.settings = settings

    def search(self, query: str, max_results: int) -> list[dict[str, Any]]:
        raise NotImplementedError

    # 统一结果结构
    @staticmethod
    def _item(
        title: str, url: str, snippet: str = "", source_name: str = "",
        published_time: str = "", provider: str = "", **extra: Any,
    ) -> dict[str, Any]:
        return {
            "title": (title or "").strip()[:200],
            "url": (url or "").strip(),
            "snippet": re.sub(r"\s+", " ", (snippet or "")).strip()[:500],
            "source_name": (source_name or domain_of(url)).strip()[:120],
            "published_time": (published_time or "").strip(),
            "provider": provider,
            "level_hint": default_source_level(url),
            "simulated": False,
            **extra,
        }


class TavilyProvider(BaseSearchProvider):
    """Tavily（https://tavily.com）：专为 LLM 设计的搜索 API。

    鉴权同时使用官方推荐的 `Authorization: Bearer <key>` 与兼容用的 body
    `api_key` 字段（旧版接口），避免因鉴权方式不匹配出现 401。
    """

    name = "tavily"
    requires_key = True

    def search(self, query: str, max_results: int) -> list[dict[str, Any]]:
        endpoint = (self.settings.search_endpoint or "https://api.tavily.com").rstrip("/")
        body: dict[str, Any] = {
            "query": query,
            "max_results": max_results,
            "search_depth": "basic",
            "include_answer": False,
        }
        if self.settings.search_api_key:
            body["api_key"] = self.settings.search_api_key   # 旧版接口兼容字段
        data = _http_post_json(
            endpoint + "/search",
            body,
            timeout=self.settings.search_timeout,
            headers={"Authorization": f"Bearer {self.settings.search_api_key}"},
        )
        out = []
        for r in (data or {}).get("results", []) or []:
            out.append(self._item(
                r.get("title", ""), r.get("url", ""), r.get("content", ""),
                provider=self.name, published_time=r.get("published_date", "") or "",
                content=(r.get("content") or "")[:2000],
            ))
        return out


class SerperProvider(BaseSearchProvider):
    """Serper.dev（Google 结果）。"""

    name = "serper"
    requires_key = True

    def search(self, query: str, max_results: int) -> list[dict[str, Any]]:
        data = _http_post_json(
            (self.settings.search_endpoint or "https://google.serper.dev").rstrip("/") + "/search",
            {"q": query, "num": max_results, "gl": "cn", "hl": "zh-cn"},
            timeout=self.settings.search_timeout,
            headers={"X-API-KEY": self.settings.search_api_key},
        )
        out = []
        for r in (data or {}).get("organic", []) or []:
            out.append(self._item(
                r.get("title", ""), r.get("link", ""), r.get("snippet", ""),
                provider=self.name, published_time=r.get("date", "") or "",
            ))
        return out


class BraveProvider(BaseSearchProvider):
    """Brave Search API。"""

    name = "brave"
    requires_key = True

    def search(self, query: str, max_results: int) -> list[dict[str, Any]]:
        url = (
            (self.settings.search_endpoint or "https://api.search.brave.com").rstrip("/")
            + "/res/v1/web/search?"
            + urllib.parse.urlencode({"q": query, "count": max_results})
        )
        raw = _http_get(
            url, timeout=self.settings.search_timeout,
            headers={
                "Accept": "application/json",
                "X-Subscription-Token": self.settings.search_api_key,
            },
        )
        data = json.loads(raw)
        out = []
        for r in ((data or {}).get("web", {}) or {}).get("results", []) or []:
            out.append(self._item(
                r.get("title", ""), r.get("url", ""), r.get("description", ""),
                provider=self.name, published_time=r.get("age", "") or "",
            ))
        return out


class SearxngProvider(BaseSearchProvider):
    """自建 SearXNG 实例（需提供 SEARCH_BASE_URL）。"""

    name = "searxng"

    def search(self, query: str, max_results: int) -> list[dict[str, Any]]:
        base = (self.settings.search_base_url or "").rstrip("/")
        if not base:
            raise RuntimeError("searxng 需要配置 SEARCH_BASE_URL")
        url = base + "/search?" + urllib.parse.urlencode(
            {"q": query, "format": "json", "language": "zh-CN", "safesearch": 1}
        )
        raw = _http_get(url, timeout=self.settings.search_timeout)
        data = json.loads(raw)
        out = []
        for r in (data or {}).get("results", [])[:max_results]:
            out.append(self._item(
                r.get("title", ""), r.get("url", ""), r.get("content", ""),
                source_name=r.get("engine", ""), provider=self.name,
                published_time=r.get("publishedDate", "") or "",
            ))
        return out


class DuckDuckGoProvider(BaseSearchProvider):
    """免密钥检索（DuckDuckGo HTML 端点），无需任何 API Key。"""

    name = "duckduckgo"

    _RESULT_RE = re.compile(
        r'<a[^>]+class="result__a"[^>]+href="(?P<url>[^"]+)"[^>]*>(?P<title>.*?)</a>',
        re.DOTALL | re.IGNORECASE,
    )
    _SNIPPET_RE = re.compile(
        r'class="result__snippet"[^>]*>(?P<snippet>.*?)</a>', re.DOTALL | re.IGNORECASE
    )

    def _clean_url(self, url: str) -> str:
        url = html.unescape(url)
        if url.startswith("//duckduckgo.com/l/") or "duckduckgo.com/l/" in url:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            if qs.get("uddg"):
                return qs["uddg"][0]
        return url

    def search(self, query: str, max_results: int) -> list[dict[str, Any]]:
        raw = _http_post_form(
            "https://html.duckduckgo.com/html/",
            {"q": query, "kl": "cn-zh"},
            timeout=self.settings.search_timeout,
        )
        out: list[dict[str, Any]] = []
        snippets = [html_to_text(m.group("snippet"), 300) for m in self._SNIPPET_RE.finditer(raw)]
        for i, m in enumerate(self._RESULT_RE.finditer(raw)):
            if len(out) >= max_results:
                break
            url = self._clean_url(m.group("url"))
            if not url.startswith("http"):
                continue
            out.append(self._item(
                html_to_text(m.group("title"), 200), url,
                snippets[i] if i < len(snippets) else "",
                provider=self.name,
            ))
        return out


class MockSearchProvider(BaseSearchProvider):
    """离线演示检索：从内置演示案例生成“模拟检索命中”。

    仅当查询命中演示案例关键词时返回结果，否则返回空列表
    （从而在离线模式下仍然诚实地区分“检索不到”与“编造”）。
    """

    name = "mock"

    def search(self, query: str, max_results: int) -> list[dict[str, Any]]:
        # 检索查询词通常较短，命中 1 个案例关键词即可（任务文本匹配用更严格的门槛）
        case = select_case(query, [], hint="", min_score=1)
        if case is None:
            logger.info("mock 检索未命中演示案例：%s", query)
            return []
        out: list[dict[str, Any]] = []
        for src in (case.get("wf02_sources") or [])[:max_results]:
            sid = src.get("source_id", "")
            level = src.get("credibility_level", "C")
            if level == "A":
                url = f"https://www.example.gov.cn/notice/{sid.lower()}"
            elif level == "B":
                url = f"https://news.example.com/article/{sid.lower()}"
            elif level == "C":
                url = f"https://site.example.org/post/{sid.lower()}"
            else:
                url = f"https://social.example.net/thread/{sid.lower()}"
            out.append(self._item(
                src.get("source_title", ""), url, src.get("content_summary", ""),
                source_name=src.get("publisher", ""),
                published_time=src.get("publish_time", ""),
                provider=self.name,
                matched_source_id=sid,
                simulated=True,
                level_hint=level,
            ))
        return out


_PROVIDERS: dict[str, type[BaseSearchProvider]] = {
    "tavily": TavilyProvider,
    "serper": SerperProvider,
    "brave": BraveProvider,
    "searxng": SearxngProvider,
    "duckduckgo": DuckDuckGoProvider,
    "mock": MockSearchProvider,
}


# ------------------------------------------------------------------ #
# 工具门面
# ------------------------------------------------------------------ #
class SearchTool:
    """检索工具：多查询检索 → 去重 → 可选抓取正文 → 形成候选来源。"""

    def __init__(self, settings: Settings):
        name = settings.resolved_search_provider()
        cls = _PROVIDERS.get(name, DuckDuckGoProvider)
        self.provider_error = ""
        if cls.requires_key and not settings.search_api_key:
            self.provider_error = (
                f"渠道 {name} 需要密钥，但未读取到 SEARCH_API_KEY"
                f"（或 {name.upper()}_API_KEY）"
            )
            logger.warning(self.provider_error)
        self.settings = settings
        self.provider = cls(settings)
        self.last_errors: list[str] = [self.provider_error] if self.provider_error else []

    @property
    def name(self) -> str:
        return self.provider.name

    # ---------------- 查询构造 ----------------
    def queries_for_plan(self, plan: dict[str, Any], limit: int | None = None) -> list[str]:
        name = (plan.get("event_name") or "").strip()
        if not name or name.startswith("（"):
            goal = (plan.get("user_goal") or "").strip()
            name = goal[:24] if goal else "公共事件"
        when = ""
        model = plan.get("_when") or ""
        if isinstance(model, str) and model:
            when = model
        queries = [
            f"{name} 官方通报 情况说明",
            f"{name} 最新进展 {when}".strip(),
            f"{name} 网传 谣言 核实",
        ]
        missing = plan.get("missing_information") or []
        if missing and isinstance(missing[0], str):
            queries.append(f"{name} {missing[0][:16]}")
        limit = limit or self.settings.search_max_queries
        out: list[str] = []
        for q in queries:
            q = re.sub(r"\s+", " ", q).strip()
            if q and q not in out:
                out.append(q)
        return out[:limit]

    # ---------------- 检索 ----------------
    def _note_error(self, message: str, query: str) -> None:
        text = f"{message}（{query}）"
        self.last_errors.append(text)
        logger.warning("检索失败(%s)：%s", self.name, text)
        if len(self.last_errors) > 8:
            del self.last_errors[:-8]

    def errors_summary(self, limit: int = 2) -> str:
        """最近失败原因摘要（用于写入 search_note，便于区分“渠道故障”与“确实无资料”）。"""
        if not self.last_errors:
            return ""
        head = self.last_errors[:limit]
        more = len(self.last_errors) - len(head)
        return "；".join(head) + (f"；另有 {more} 条同类错误" if more > 0 else "")

    def search_one(self, query: str, max_results: int | None = None) -> list[dict[str, Any]]:
        max_results = max_results or self.settings.search_max_results
        # 前置检查：配置层面的问题不发起注定失败的请求（例如密钥缺失导致 401）
        if self.provider_error:
            self._note_error(self.provider_error, query)
            return []
        if self.name == "searxng" and not self.settings.search_base_url:
            self._note_error("searxng 渠道需要配置 SEARCH_BASE_URL（自建实例地址）", query)
            return []
        try:
            results = self.provider.search(query, max_results) or []
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:200].replace("\n", " ")
            except Exception:  # noqa: BLE001
                pass
            hints = {
                400: "；400 = 请求参数不被接受（渠道判定可能与密钥类型不匹配）",
                401: "；401 = 鉴权失败：请确认 SEARCH_API_KEY/TAVILY_API_KEY 是该渠道的有效密钥"
                     "（Tavily 形如 tvly-…），且 SEARCH_PROVIDER 与实际渠道一致",
                403: "；403 = 密钥无权限、额度用尽或来源未在白名单",
                429: "；429 = 触发限流，请降低频率或提升额度",
            }
            self._note_error(f"HTTP {exc.code}{hints.get(exc.code, '')} {detail}".strip(), query)
            return []
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError) as exc:
            self._note_error(
                f"{type(exc).__name__}: {exc}；可能是网络不可达（DNS 污染/被墙/需要代理）", query
            )
            return []
        except Exception as exc:  # noqa: BLE001  渠道实现异常不应中断流水线
            logger.warning("检索异常(%s)：%s", self.name, query, exc_info=True)
            self._note_error(f"{type(exc).__name__}（渠道实现异常，详见服务日志）", query)
            return []
        for r in results:
            r["query"] = query
        return results

    def search_many(self, queries: list[str], per_query: int | None = None) -> list[dict[str, Any]]:
        merged: list[dict[str, Any]] = []
        seen: set[str] = set()
        for q in queries:
            for r in self.search_one(q, per_query):
                key = r.get("url") or r.get("title")
                if not key or key in seen:
                    continue
                seen.add(key)
                merged.append(r)
        # 官方来源优先
        order = {"A": 0, "B": 1, "C": 2, "D": 3}
        merged.sort(key=lambda r: order.get(r.get("level_hint", "C"), 2))
        return merged

    # ---------------- 正文抓取 ----------------
    def fetch(self, url: str) -> str:
        try:
            raw = _http_get(url, timeout=self.settings.search_timeout)
        except Exception as exc:  # noqa: BLE001
            logger.info("正文抓取失败：%s（%s）", url, exc)
            return ""
        if "<html" in raw[:500].lower() or "<body" in raw[:2000].lower():
            return html_to_text(raw, 3000)
        return re.sub(r"\s+", " ", raw)[:3000]

    def enrich(self, results: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """抓取前 N 条正文，供事实核查使用（抓取失败保持摘要；离线模拟结果跳过）。"""
        top = max(0, self.settings.search_fetch_top)
        fetched = 0
        for r in results:
            if fetched >= top:
                break
            if r.get("content") or r.get("simulated"):
                continue
            text = self.fetch(r.get("url", ""))
            if text:
                r["content"] = text
                fetched += 1
        return results

    # ---------------- 候选来源 ----------------
    @staticmethod
    def to_material(result: dict[str, Any]) -> dict[str, Any]:
        """把检索结果转为“用户提供资料”同构的条目，供工作流 02 分级。"""
        body = result.get("content") or result.get("snippet") or ""
        return {
            "title": result.get("title", ""),
            "content": body[:1500],
            "url": result.get("url", ""),
            "publisher": result.get("source_name", ""),
            "publish_time": result.get("published_time", ""),
            "source_type": "联网检索",
            "credibility_level": result.get("level_hint", "C"),
            "via_search": True,
            "query": result.get("query", ""),
            "provider": result.get("provider", ""),
            "simulated": bool(result.get("simulated")),
            "matched_source_id": result.get("matched_source_id", ""),
        }


def build_search_tool(settings: Settings) -> SearchTool | None:
    """按配置构建检索工具；SEARCH_ENABLED=false 时返回 None。"""
    if not settings.search_enabled:
        return None
    tool = SearchTool(settings)
    logger.info("联网检索工具已就绪：provider=%s max_results=%d",
                tool.name, settings.search_max_results)
    return tool
