# 更新日志

本项目遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [1.1.0] - 2026-12-07

Agent 能力升级：真 RAG、离线评估、自主检索循环与可观测性。

### 新增

- **真 RAG**：`gongshitu/rag/`，docx 分块 → BGE-small-zh（fastembed/ONNX）→ FAISS/NumPy 向量索引 → BM25 + 向量 RRF 融合 → 规则 rerank；模型不可用时自动回退 hash。
- **离线评估**：`python -m gongshitu.eval`，4 个黄金任务、覆盖率/拦截率/事实错误率/五维 rubric，失败返回非 0；CI 增加评估门槛。
- **自主检索循环**：`gongshitu/agent/`，检索 → 评估覆盖 → 改写查询再检索/停止，最多 3 轮，记录 `search_trace`。
- **可观测性**：`gongshitu/telemetry.py`，节点耗时、LLM token/成本写入 `run_metrics`；可选 LangSmith。
- 配置项：`RAG_*`、`SEARCH_MAX_ROUNDS`、`LLM_*_PRICE_PER_1K`。

### 变更

- 测试数 109 → 116；README、架构/API/运维/面试文档同步。
- 版本号 1.0.1 → 1.1.0。

## [1.0.1] - 2026-12-02

交付精简：移除仅用于比赛提交的安装/打包设施。

### 移除

- 一键启动安装器（`一键启动.cmd`、`停止服务.cmd`、`scripts/bootstrap_start.*`）及契约测试
- 交付打包脚本 `scripts/package.ps1` 与 `dist/` 产物
- 空的 `data/`、`outputs/` 目录（程序运行时自动创建）
- 项目外真实 API Key 备份

### 变更

- 测试数 121 → 109；Key 说明改为“本处填写……”占位句。

## [1.0.0] - 2026-11-28

面试交付版：工程化整理与缺陷修复。

### 新增

- `pyproject.toml`、`deploy/`、`.github/workflows/ci.yml`、Makefile、pre-commit
- 文档体系：架构、API、明鉴清源、运维、开发、ADR、面试讲解
- `.env` 内联注释与 CORS 配置测试

### 变更

- 目录重组：`知识库/` → `knowledge/`；`tools/` → `scripts/`；测试分 unit/integration/contract
- README 重写，原运维细节移入 `docs/operations.md`

### 修复

- `.env` 解析支持引号感知的内联注释
- 修复检索渠道兜底分支引用未定义变量 `exc`
- CORS 由 `*` 改为 `CORS_ORIGINS` 白名单
- `db.init_db` 切换数据库时关闭旧连接
- 清理未使用导入/变量，ruff 全量通过

## [0.5.0] - 2026-10-09

- 共识图：7 工作流 + 总控图 + 规则发布闸门 + FastAPI/SSE 仪表盘
- 明鉴清源：五智能体协作、证据五元组、失真检测、批次与导出物
- 离线 mock 演示、pytest 全链路测试
