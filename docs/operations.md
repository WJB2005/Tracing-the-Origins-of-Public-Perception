# 运维手册

## 1. 运行环境

| 项 | 要求 |
|---|---|
| Python | 3.11+（开发与 CI 覆盖 3.11 / 3.12） |
| 操作系统 | Windows 10/11、Linux、macOS |
| 内存 | 演示模式 < 200 MB；真实模型取决于并发 |
| 磁盘 | 代码 < 5 MB；运行时数据取决于快照与导出物 |
| 网络 | 仅真实 LLM / 联网检索需要；默认 mock 完全离线 |

## 2. 本地启动

```bash
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
python run_api.py
```

访问：

- 共识图：<http://127.0.0.1:8000>
- 明鉴清源：<http://127.0.0.1:8000/mingjian>
- 接口文档：<http://127.0.0.1:8000/docs>

## 3. 环境变量

完整模板见 [`.env.example`](../.env.example)。

| 变量 | 默认 | 说明 |
|---|---|---|
| `LLM_PROVIDER` | `mock` | `mock` / `deepseek` / `openai` |
| `LLM_API_KEY` | 空 | 本处填写 LLM 服务商的 API Key；留空则使用 mock |
| `LLM_BASE_URL` | `https://api.deepseek.com` | OpenAI 兼容端点 |
| `LLM_MODEL` | `deepseek-chat` | 模型名 |
| `LLM_TEMPERATURE` | `0.3` | 低温保证可复现 |
| `LLM_MAX_TOKENS` | `4096` | 单次生成上限 |
| `LLM_TIMEOUT` | `120` | 秒 |
| `SEARCH_ENABLED` | `true` | 资料为空时是否自动检索 |
| `SEARCH_PROVIDER` | `auto` | `auto/tavily/serper/brave/searxng/duckduckgo/mock` |
| `SEARCH_API_KEY` | 空 | 本处填写检索服务的 API Key；留空则用免密钥渠道 |
| `SEARCH_BASE_URL` | 空 | 仅 SearXNG 自建实例 |
| `SEARCH_ENDPOINT` | 空 | API 渠道自定义端点（默认各家官方地址） |
| `SEARCH_MAX_RESULTS` | `6` | 单次返回条数 |
| `SEARCH_MAX_QUERIES` | `3` | 单任务查询数 |
| `SEARCH_FETCH_TOP` | `2` | 抓取正文条数（0 = 仅摘要） |
| `SEARCH_TIMEOUT` | `20` | 检索超时（秒） |
| `SEARCH_MAX_ROUNDS` | `3` | 自主检索循环最大轮数 |
| `LLM_INPUT_PRICE_PER_1K` | `0` | 输入 token 单价（美元/1K，用于成本估算） |
| `LLM_OUTPUT_PRICE_PER_1K` | `0` | 输出 token 单价（美元/1K） |
| `RAG_ENABLED` | `true` | 是否启用向量检索 |
| `RAG_EMBED_BACKEND` | `auto` | `auto/fastembed/hash` |
| `RAG_EMBED_MODEL` | `BAAI/bge-small-zh-v1.5` | embedding 模型 |
| `RAG_INDEX_DIR` | `data/knowledge_index` | 向量索引缓存 |
| `RAG_MODEL_CACHE_DIR` | `data/models` | 模型缓存（不入库） |
| `RAG_TOP_K` | `4` | 默认返回片段数 |
| `RAG_HYBRID_ALPHA` | `0.6` | 向量分数权重 |
| `RAG_RERANK` | `true` | 是否启用规则 rerank |
| `DB_PATH` | `data/gongshitu.db` | 主数据库 |
| `KNOWLEDGE_DIR` | `knowledge` | 规范文档目录 |
| `OUTPUT_DIR` | `outputs` | CLI 产物目录 |
| `MJ_DB_PATH` | `data/mingjian.db` | 明鉴清源数据库 |
| `MJ_SNAPSHOTS_DIR` | `data/mingjian_snapshots` | 私有快照 |
| `MJ_ARTIFACTS_DIR` | `data/mingjian_artifacts` | 图表/报告导出 |
| `HOST` / `PORT` | `127.0.0.1` / `8000` | 监听地址 |
| `CORS_ORIGINS` | 空 | 逗号分隔白名单；空 = 同源 |

> `.env` 支持行尾注释；引号内的 `#` 不会被截断（`URL="https://x/#a"`）。

## 4. Docker

> 需要 Docker Compose v2.24+（compose 文件使用了可选的 `env_file` 语法）。

```bash
docker compose -f deploy/compose.yaml up --build
```

- 镜像基于 `python:3.12-slim`，非 root 用户运行；
- 端口 `8000`，健康检查 `GET /api/health`；
- 数据卷：`../data` → `/app/data`（SQLite、快照、导出物），`../outputs` → `/app/outputs`（CLI 导出）；
- 环境变量通过 `env_file: ../.env` 注入；没有 `.env` 时以 mock 模式启动。

单独构建：

```bash
docker build -f deploy/Dockerfile -t gongshitu:1.1.0 .
docker run --rm -p 8000:8000 --env-file .env -v "$PWD/data:/app/data" gongshitu:1.1.0
```

## 5. 数据与备份

| 路径 | 内容 | 是否入库 |
|---|---|---|
| `data/gongshitu.db` | 事件、来源、主张、传播包、反馈 | 否 |
| `data/mingjian.db` | 案件、材料、快照索引、证据、批次 | 否 |
| `data/mingjian_snapshots/` | 原文快照（私有） | 否 |
| `data/mingjian_artifacts/` | 报告与 SVG | 否 |
| `outputs/` | CLI 导出的 JSON / Markdown | 否 |

备份：停止服务后复制 `data/` 即可。SQLite 使用 WAL，热备请用 `sqlite3 ... ".backup"`，
不要直接复制 `-wal` / `-shm` 文件。

## 6. 可观测性

- 应用日志输出到 stdout。
- `GET /api/health` 返回版本、provider、数据库是否存在，可直接用于探活。
- 每次运行的事件都落库，`GET /api/events` 可按时间回查；`logs` 字段保留节点级轨迹。
- 明鉴清源的协作日志（`/api/mj/cases/{id}/log`）记录智能体动作、工具调用与人工复核。

## 7. 故障排查

| 现象 | 处理 |
|---|---|
| 启动后一直 mock | 检查 `.env` 是否有 `LLM_API_KEY`、`LLM_PROVIDER` 是否被系统环境变量覆盖 |
| 401 / 403 | Key 与渠道不匹配；用 `python -m gongshitu.cli search "测试"` 验证检索渠道 |
| 资料为空直接追问 | 正常行为：没资料且检索关闭/失败时不会编造；检查 `SEARCH_ENABLED` 与网络 |
| 知识库为空 | 确认 `knowledge/` 存在且包含 `.docx`；日志会打印“知识库目录不存在” |
| 端口占用 | 启动时改用 `--port 8123` |
| SQLite `database is locked` | 不要同时用外部工具长事务写库；WAL 下读不受影响 |
| 测试临时目录权限错误 | 常见于受限令牌/沙箱环境；在普通终端运行，或把 `TMP` 指向可写目录 |

## 8. 离线评估

```bash
python -m gongshitu.eval                 # mock + 规则 rubric，打印指标表
python -m gongshitu.eval --json --out data/eval.json
python -m gongshitu.eval --provider deepseek --judge llm   # 真实模型 + LLM judge
```

默认强制 mock、临时数据库，不写生产数据；任一门槛不过返回非 0，CI 会拦住。

首次使用真实 embedding 时会下载 `BAAI/bge-small-zh-v1.5`（约 90MB）到 `data/models/`。
网络不可用时可设 `RAG_EMBED_BACKEND=hash`（仍保留 BM25 + hash 向量），或提前把模型缓存放到
`RAG_MODEL_CACHE_DIR`。国内网络可设置 `HF_ENDPOINT=https://hf-mirror.com` 走镜像。
测试与 CI 默认使用 hash，不会下载模型。

## 9. 安全边界

- 仓库不包含任何密钥；`.env` 被忽略，`/api/config` 只返回掩码。
- 快照目录视为敏感数据：默认私有、展示层脱敏、不提供全文下载。
- 服务默认只监听 `127.0.0.1`；对外暴露前请配置 `CORS_ORIGINS`、反向代理与访问控制。
- 高风险内容不自动发布，人工复核理由必填并留痕。
