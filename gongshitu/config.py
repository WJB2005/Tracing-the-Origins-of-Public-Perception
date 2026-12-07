"""应用配置（Agent 的“启动参数中枢”）。

职责：
  * 从系统环境变量 + 项目根目录 `.env` 读取全部配置，收敛成一个不可变的
    `Settings` 数据类，供 llm / search / 存储层 / FastAPI 启动处共享。
  * 负责“配置推断”，例如 LLM 无密钥时自动回退 mock、检索渠道 auto 判定。
  * 提供只读的 `public_summary()`，把配置安全地暴露给前端/接口。

上下游调用者：
  * 上游：`api/app.py`、`run_api.py`、CLI 启动时调用 `get_settings()`；
    `build_llm()`、检索工具、各工作流节点读取其中的字段。
  * 下游：`.env` 文件、`os.environ`、`Settings` 各路径解析方法。

关键概念：
  * 不可变配置（frozen dataclass）：配置在运行期不应被某个节点悄悄改掉，
    否则多工作流共享同一份配置时会出现难以复现的行为差异。
  * 相对路径 → 绝对路径：命令行与容器的工作目录可能不同，统一以
    PROJECT_ROOT 为基准解析，避免“找不到数据库/知识库”。
  * 密钥脱敏：任何对外输出只给掩码，绝不回传明文 Key。

安全约定（重要）：
  * API Key 只允许来自系统环境变量或项目根目录的 .env 文件；
    代码中不出现任何默认密钥，也不把密钥写入数据库/日志/接口响应。
  * `.env` 已被 .gitignore 忽略；请复制 `.env.example` 后填写。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

# gongshitu/config.py -> project1/
# 以本文件位置反推项目根目录，而不是依赖“当前工作目录”（os.getcwd()）：
# 无论从项目根、子目录还是 uvicorn 的模块路径启动，都能定位到同一根目录。
PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _strip_inline_comment(value: str) -> str:
    """剥离值末尾的 `# 注释`，同时保留引号内和 URL 锚点里的 `#`。

    规则与常见 dotenv 实现一致：只有“前面是空白字符”的 `#` 才视为注释起点，
    因此 `https://x/#section` 与 `"a#b"` 都不会被截断。
    """
    quote: str | None = None
    for index, char in enumerate(value):
        if quote:
            if char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == "#" and index > 0 and value[index - 1].isspace():
            return value[:index].rstrip()
    return value


def _load_dotenv(path: Path) -> None:
    """极简 .env 解析：仅写入尚未被系统环境变量占用的键。

    输入：.env 文件路径（不存在则静默返回）。
    输出：无（副作用是修改 os.environ）。
    设计意图：
      * 不引入 python-dotenv 依赖，保持零额外依赖，降低离线部署门槛。
      * “系统环境变量优先”——已存在的键不覆盖，方便 CI/生产注入的变量
        压过本地 .env，避免本地密钥盖掉线上配置。
    坑：只支持 KEY=VALUE 单行格式，不支持多行值、变量插值等高级语法。
    """
    # 文件缺失是正常情况（纯环境变量部署），直接返回而不是报错
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        # 跳过空行、注释行与不含 "=" 的非法行
        if not line or line.startswith("#") or "=" not in line:
            continue
        # partition 只按第一个 "=" 切分，值里带 "="（如 base64）也不会被截断
        key, _, value = line.partition("=")
        key = key.strip()
        # 去掉包裹值的成对引号，兼容 FOO="bar" / FOO='bar' 两种写法
        value = _strip_inline_comment(value.strip()).strip()
        value = value.strip('"').strip("'")
        # 仅当系统环境变量尚无该键时才注入（环境变量优先级高于 .env）
        if key and key not in os.environ:
            os.environ[key] = value


# frozen=True：实例创建后不可再赋值，防止运行期被某个节点篡改配置
@dataclass(frozen=True)
class Settings:
    """全局配置的不可变快照。

    由 `load_settings()` 从环境变量构造；各模块通过 `get_settings()` 拿到
    同一份实例（进程级单例），保证全流程配置一致。
    """
    # ---- LLM ----
    # provider 决定 build_llm 走真实接口还是离线 MockLLM；默认 mock 让项目开箱即跑
    llm_provider: str = "mock"          # mock | deepseek | openai
    llm_api_key: str = ""               # 从 env/.env 读取；绝不硬编码
    llm_base_url: str = "https://api.deepseek.com"
    llm_model: str = "deepseek-chat"
    # 低温（0.3）：叙事生成需要稳定可复现，过高温度会让同一事件产出漂移
    llm_temperature: float = 0.3
    llm_max_tokens: int = 4096
    llm_timeout: int = 120
    # 成本估算：每 1K tokens 的美元单价；默认 0（不显示金额，只统计 token）
    llm_input_price_per_1k: float = 0.0
    llm_output_price_per_1k: float = 0.0
    # ---- 存储 ----
    # 以下路径均为“相对 PROJECT_ROOT”的字符串，用 resolved_* 方法转成绝对路径
    db_path: str = "data/gongshitu.db"
    knowledge_dir: str = "knowledge"
    output_dir: str = "outputs"
    # ---- 联网检索工具 ----
    search_enabled: bool = True
    # 解析后的实际检索渠道：tavily | serper | brave | searxng | duckduckgo | mock
    # 注意这里是“渠道”，不是 "auto"——auto 只在 load_settings 里作为输入
    search_provider: str = "mock"
    search_api_key: str = ""        # 只从 env/.env 读取，绝不硬编码
    search_base_url: str = ""       # 仅用于 searxng 实例地址
    search_endpoint: str = ""       # API 渠道自定义端点（可选，默认各家官方地址）
    search_max_results: int = 6     # 单次检索返回条数上限（控制上下文长度/成本）
    search_max_queries: int = 3     # 单次任务最多发起的检索式数量
    search_fetch_top: int = 2       # 抓取正文的条数（0 = 只取摘要）
    search_timeout: int = 20
    search_max_rounds: int = 3                # 自主检索小循环的最大轮数
    # ---- RAG（知识库向量检索）----
    rag_enabled: bool = True
    rag_embed_backend: str = "auto"          # auto | fastembed | hash
    rag_embed_model: str = "BAAI/bge-small-zh-v1.5"
    rag_index_dir: str = "data/knowledge_index"
    rag_model_cache_dir: str = "data/models"
    rag_top_k: int = 4
    rag_hybrid_alpha: float = 0.6             # 向量分数权重（其余给 BM25）
    rag_rerank: bool = True
    rag_min_vector_score: float = 0.0
    # 资料不足时是否暂停并追问用户，而不是硬编内容（防幻觉开关）
    min_required_material: bool = True
    # ---- 明鉴清源（证据溯源子系统）----
    # 独立数据库与快照目录：溯源数据与主业务数据分离，便于单独审计/清理
    mingjian_db_path: str = "data/mingjian.db"
    mingjian_snapshots_dir: str = "data/mingjian_snapshots"
    mingjian_artifacts_dir: str = "data/mingjian_artifacts"
    # ---- Web ----
    # 默认只监听本机回环地址，避免开发机服务意外暴露到局域网
    host: str = "127.0.0.1"
    port: int = 8000
    # 跨域白名单：默认空 = 不启用 CORS 中间件（同源访问）；生产环境按需显式配置
    cors_origins: tuple[str, ...] = ()

    @property
    def project_root(self) -> Path:
        """暴露项目根目录，供调用方拼装临时文件/输出路径。"""
        return PROJECT_ROOT

    def _resolve(self, value: str) -> Path:
        """相对路径按 PROJECT_ROOT 展开；已是绝对路径则原样返回。"""
        p = Path(value)
        # is_absolute() 判断而非简单拼接：Windows 盘符路径与 /xxx 都视为绝对
        return p if p.is_absolute() else PROJECT_ROOT / p

    def resolved_db_path(self) -> Path:
        """主业务数据库的绝对路径（SQLite 文件首次连接时自动创建）。"""
        return self._resolve(self.db_path)

    def resolved_knowledge_dir(self) -> Path:
        """知识库目录绝对路径，交给 KnowledgeBase 加载规范文档。"""
        return self._resolve(self.knowledge_dir)

    def resolved_output_dir(self) -> Path:
        """生成产物（图/视频脚本/报告）的落盘目录绝对路径。"""
        return self._resolve(self.output_dir)

    def resolved_mingjian_db(self) -> Path:
        """明鉴清源（证据溯源）数据库绝对路径。"""
        return self._resolve(self.mingjian_db_path)

    def resolved_mingjian_snapshots(self) -> Path:
        """网页快照目录绝对路径：保存抓取证据的原始副本以便复核。"""
        return self._resolve(self.mingjian_snapshots_dir)

    def resolved_mingjian_artifacts(self) -> Path:
        """溯源中间产物目录绝对路径（解析结果、指纹等）。"""
        return self._resolve(self.mingjian_artifacts_dir)

    def resolved_rag_index_dir(self) -> Path:
        """向量索引缓存目录绝对路径。"""
        return self._resolve(self.rag_index_dir)

    def resolved_rag_model_cache(self) -> Path:
        """embedding 模型缓存目录绝对路径。"""
        return self._resolve(self.rag_model_cache_dir)

    @property
    def has_api_key(self) -> bool:
        """是否配置了 LLM 密钥；前端据此决定是否展示“离线演示”提示。"""
        return bool(self.llm_api_key)

    @property
    def has_search_key(self) -> bool:
        """是否配置了检索密钥；DuckDuckGo/SearXNG/mock 不需要密钥。"""
        return bool(self.search_api_key)

    def resolved_search_provider(self) -> str:
        """解析实际使用的检索渠道（load_settings 已解析；此处兜底）。

        兜底逻辑：search_provider 为空时，mock 环境继续 mock（离线不联网），
        否则退到免密钥的 duckduckgo。
        """
        if self.search_provider:
            return self.search_provider
        if self.llm_provider == "mock":
            return "mock"
        return "duckduckgo"

    @property
    def search_endpoint_or_default(self) -> str:
        """API 渠道端点（search_endpoint 优先，其次各家默认地址）。

        统一在此处维护默认域名，避免各检索实现里散落硬编码地址。
        """
        if self.search_endpoint:
            # rstrip("/") 防止与具体接口路径拼接时出现双斜杠
            return self.search_endpoint.rstrip("/")
        defaults = {
            "tavily": "https://api.tavily.com",
            "serper": "https://google.serper.dev",
            "brave": "https://api.search.brave.com",
        }
        # 无默认端点的渠道（searxng/duckduckgo/mock）返回空串，由调用方自行处理
        return defaults.get(self.resolved_search_provider(), "")

    def public_summary(self) -> dict:
        """对外可见配置（绝不包含密钥）。

        用于 /config 之类接口返回给前端：只给布尔“是否有 Key”和掩码，
        即使接口响应被日志/截图泄露，也无法还原真实密钥。
        """
        return {
            "llm_provider": self.llm_provider,
            "llm_model": self.llm_model,
            "llm_base_url": self.llm_base_url,
            "has_api_key": self.has_api_key,
            # 只留前 3 位 + ****：足以让用户辨认“填的是哪把 key”，不足以复原
            "api_key_masked": (self.llm_api_key[:3] + "****") if self.llm_api_key else "",
            "db_path": str(self.resolved_db_path()),
            "knowledge_dir": str(self.resolved_knowledge_dir()),
            "search_enabled": self.search_enabled,
            "search_provider": self.resolved_search_provider(),
            "search_endpoint": self.search_endpoint_or_default,
            "has_search_key": self.has_search_key,
            "search_key_masked": (self.search_api_key[:5] + "****") if self.search_api_key else "",
            "search_max_results": self.search_max_results,
        }

    # 以下三个静态方法把“环境变量 → 目标类型”的转换集中起来，
    # 转换失败一律回退默认值：配置写错不应让整个服务起不来。
    @staticmethod
    def _get(name: str, default: str = "") -> str:
        """读取字符串环境变量并去除首尾空白。"""
        return os.environ.get(name, default).strip()

    @staticmethod
    def _get_float(name: str, default: float) -> float:
        """读取浮点环境变量；非法值（空串/非数字）回退默认值。"""
        try:
            return float(os.environ.get(name, default))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _get_int(name: str, default: int) -> int:
        """读取整型环境变量；非法值（空串/非数字）回退默认值。"""
        try:
            return int(os.environ.get(name, default))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _get_bool(name: str, default: bool) -> bool:
        """读取布尔环境变量：兼容 true/1/yes/on/y 与 false/0/no/off/n。"""
        raw = os.environ.get(name)
        if raw is None or not str(raw).strip():
            return default
        return str(raw).strip().lower() in ("1", "true", "yes", "on", "y")


def load_settings() -> Settings:
    """读取系统环境变量与项目根目录 .env，构造不可变配置。

    输出：新的 `Settings` 实例（不复用缓存）。
    副作用：会把 .env 中的键注入 os.environ（仅缺失的键）。
    在 Agent 流程中的作用：服务启动第一步，决定后续是真实 LLM 还是离线 Mock、
    走哪个检索渠道、读写哪些数据库文件。
    """
    # 先加载 .env 再读环境变量，保证 .env 中的配置对下面所有读取可见
    _load_dotenv(PROJECT_ROOT / ".env")
    s = Settings._get
    # 密钥按“专用名 → 兼容名 → 通用名”的顺序查找，兼容 DeepSeek/OpenAI/自定义网关
    api_key = (
        s("DEEPSEEK_API_KEY") or s("OPENAI_API_KEY") or s("LLM_API_KEY")
    )
    provider = (s("LLM_PROVIDER", "mock") or "mock").lower()
    # 关键降级逻辑：选了真实渠道却没有密钥 → 回退 mock。
    # 这样“忘记配 Key”表现为可运行的离线演示，而不是启动即崩溃的报错页。
    if provider != "mock" and not api_key:
        # 允许通过 LLM_API_KEY 显式指定；否则回退 mock 并提示。
        provider = "mock"

    # ---- 联网检索渠道解析 ----
    # SEARCH_PROVIDER 默认 auto：让程序根据“有哪些密钥/是否配置自建实例”自动判定，
    # 初学者只填一个 Key 就能用，无需理解各渠道差异。
    search_provider = (s("SEARCH_PROVIDER", "auto") or "auto").lower()
    search_api_key = s("SEARCH_API_KEY")
    search_base_url = s("SEARCH_BASE_URL")
    search_endpoint = s("SEARCH_ENDPOINT")
    # 各渠道的专用密钥变量名不同，先统一收集，供判定与补齐复用
    provider_keys = {
        "tavily": s("TAVILY_API_KEY"),
        "serper": s("SERPER_API_KEY"),
        "brave": s("BRAVE_API_KEY"),
    }
    if search_provider == "auto":
        # 判定顺序很重要：先看各渠道专用密钥，再看通用密钥的格式线索，
        # 最后才考虑 SEARCH_BASE_URL（它只代表自建 SearXNG 实例）。
        if provider_keys["tavily"]:
            search_provider = "tavily"
        elif provider_keys["serper"]:
            search_provider = "serper"
        elif provider_keys["brave"]:
            search_provider = "brave"
        elif search_api_key.startswith("tvly-"):
            search_provider = "tavily"      # Tavily 密钥有固定前缀，可直接判定
        elif search_api_key and not search_base_url:
            search_provider = "tavily"      # 通用密钥 + 无自建实例 → 默认 Tavily
        elif search_base_url:
            search_provider = "searxng"
        elif provider == "mock":
            search_provider = "mock"        # 离线演示不误触网络
        else:
            search_provider = "duckduckgo"  # 免密钥检索（国内常不可达，仅作兜底）
    # 补齐密钥：渠道专用变量优先，其次通用 SEARCH_API_KEY
    # 这样两种配置方式都成立：只写 TAVILY_API_KEY，或只写 SEARCH_API_KEY。
    if not search_api_key:
        search_api_key = provider_keys.get(search_provider, "")
    # 布尔开关用宽松白名单解析，兼容 true/1/yes/on/y 多种写法
    enabled_raw = (s("SEARCH_ENABLED", "true") or "true").lower()
    search_enabled = enabled_raw in ("1", "true", "yes", "on", "y")

    # 一次性把所有字段显式列出（而不是 **locals() 展开），
    # 便于静态检查发现“新增配置项忘了接线”的问题。
    return Settings(
        llm_provider=provider,
        llm_api_key=api_key,
        llm_base_url=s("LLM_BASE_URL", "https://api.deepseek.com"),
        llm_model=s("LLM_MODEL", "deepseek-chat"),
        llm_temperature=Settings._get_float("LLM_TEMPERATURE", 0.3),
        llm_max_tokens=Settings._get_int("LLM_MAX_TOKENS", 4096),
        llm_timeout=Settings._get_int("LLM_TIMEOUT", 120),
        llm_input_price_per_1k=Settings._get_float("LLM_INPUT_PRICE_PER_1K", 0.0),
        llm_output_price_per_1k=Settings._get_float("LLM_OUTPUT_PRICE_PER_1K", 0.0),
        db_path=s("DB_PATH", "data/gongshitu.db"),
        knowledge_dir=s("KNOWLEDGE_DIR", "knowledge"),
        output_dir=s("OUTPUT_DIR", "outputs"),
        mingjian_db_path=s("MJ_DB_PATH", "data/mingjian.db"),
        mingjian_snapshots_dir=s("MJ_SNAPSHOTS_DIR", "data/mingjian_snapshots"),
        mingjian_artifacts_dir=s("MJ_ARTIFACTS_DIR", "data/mingjian_artifacts"),
        search_enabled=search_enabled,
        search_provider=search_provider,
        search_api_key=search_api_key,
        search_base_url=search_base_url,
        search_endpoint=search_endpoint,
        search_max_results=Settings._get_int("SEARCH_MAX_RESULTS", 6),
        search_max_queries=Settings._get_int("SEARCH_MAX_QUERIES", 3),
        search_fetch_top=Settings._get_int("SEARCH_FETCH_TOP", 2),
        search_timeout=Settings._get_int("SEARCH_TIMEOUT", 20),
        search_max_rounds=Settings._get_int("SEARCH_MAX_ROUNDS", 3),
        rag_enabled=Settings._get_bool("RAG_ENABLED", True),
        rag_embed_backend=(s("RAG_EMBED_BACKEND", "auto") or "auto").lower(),
        rag_embed_model=s("RAG_EMBED_MODEL", "BAAI/bge-small-zh-v1.5"),
        rag_index_dir=s("RAG_INDEX_DIR", "data/knowledge_index"),
        rag_model_cache_dir=s("RAG_MODEL_CACHE_DIR", "data/models"),
        rag_top_k=Settings._get_int("RAG_TOP_K", 4),
        rag_hybrid_alpha=Settings._get_float("RAG_HYBRID_ALPHA", 0.6),
        rag_rerank=Settings._get_bool("RAG_RERANK", True),
        rag_min_vector_score=Settings._get_float("RAG_MIN_VECTOR_SCORE", 0.0),
        host=s("HOST", "127.0.0.1"),
        port=Settings._get_int("PORT", 8000),
        cors_origins=tuple(
            item.strip() for item in s("CORS_ORIGINS").split(",") if item.strip()
        ),
    )


# 进程级单例缓存：避免每个请求都重新读磁盘 .env、重复解析
_settings: Settings | None = None


def get_settings() -> Settings:
    """获取全局配置单例（首次调用时加载，之后直接复用）。

    副作用：首次调用会读取 .env 并写入 os.environ。
    """
    global _settings
    if _settings is None:
        _settings = load_settings()
    return _settings


def reload_settings() -> Settings:
    """测试或热更新时重建配置。

    会丢弃旧单例（例如测试里改了环境变量后需要重新读取）。
    注意：其他地方若已持有旧的 Settings 引用，不会自动更新。
    """
    global _settings
    _settings = load_settings()
    return _settings
