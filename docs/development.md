# 开发指南

## 1. 本地环境

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
source .venv/bin/activate
pip install -r requirements-dev.txt
```

`requirements-dev.txt` 在运行时依赖之外增加 `pytest`、`httpx`（TestClient）、`ruff`。

## 2. 代码结构

| 目录 | 职责 | 不应包含 |
|---|---|---|
| `gongshitu/api/` | HTTP 协议、参数校验、静态文件挂载 | 业务规则、SQL |
| `gongshitu/pipeline.py` | 依赖装配、执行、持久化、SSE 事件 | 提示词与生成逻辑 |
| `gongshitu/supervisor.py` | 图编排、路由、闸门回路 | LLM 调用 |
| `gongshitu/workflows.py` | 7 个工作流的具体生成与归一化 | HTTP 相关代码 |
| `gongshitu/guardrails.py` | 纯函数：泄漏检测、改写、指标 | IO、网络、模型 |
| `gongshitu/rag/` | 分块、embedding、向量库、BM25、hybrid/rerank | HTTP、UI |
| `gongshitu/agent/` | 自主检索循环与停止条件 | 具体检索渠道实现 |
| `gongshitu/eval/` | 黄金集、指标、rubric、评估 CLI | 生产运行逻辑 |
| `mingjian/` | 独立的证据溯源业务线 | 引用共识图的 UI/路由 |
| `tests/` | 测试 | 生产代码 |

## 3. 测试分层

```text
tests/
├── conftest.py            # 强制 mock provider + mock 检索 + 临时数据库
├── unit/                  # 纯函数/单模块：claims、evidence、store、config
├── integration/           # 跨模块：agents、service API、离线全链路、检索
└── contract/              # 工程契约：启动脚本、前端布局、导出物
```

```bash
python -m pytest                 # 全部
python -m pytest tests/unit -q   # 只跑单元测试
python -m pytest -k guardrail    # 按关键字
python -m gongshitu.eval         # 黄金集门槛
```

**测试必须离线、确定性**：不允许真实网络与真实模型；需要外部输入时用 `monkeypatch` 或临时数据库。

## 4. 静态检查

```bash
python -m ruff check .
python -m ruff check . --fix
```

规则集：`E4/E7/E9/F/I`（语法错误、未使用导入、导入排序），行宽 120，目标 Python 3.11。
提交前建议安装 pre-commit：

```bash
pip install pre-commit
pre-commit install
```

## 5. 扩展一个工作流

以新增 `wf08` 为例：

1. `gongshitu/state.py`：在 `EventState` 中加字段（如 `wf08_result`）。
2. `gongshitu/prompts.py`：新增 `build_wf08_prompt(...) -> (system, user)`，首行加 `【工作流标记: wf08】`。
3. `gongshitu/workflows.py`：在 `WorkflowRunner` 加 `wf08_xxx` 方法；用 `_d/_l/_text` 归一化模型输出；
   在 `build_workflow_graphs` 注册子图。
4. `gongshitu/supervisor.py`：`add_node` + 连线；必要时加条件边。
5. `gongshitu/demo_cases.py`：为 mock 模式补固定片段，否则离线演示会走到兜底分支。
6. `tests/`：单元测试覆盖归一化函数；集成测试覆盖离线全链路。
7. 文档：更新 `docs/architecture.md` 的工作流表与 README 的能力说明。

## 6. 调试流式执行

```bash
# CLI 看节点级进度
python -m gongshitu.cli run --task campus_full --stream

# HTTP 看原始 SSE
curl -N -X POST http://127.0.0.1:8000/api/events/run/stream \
  -H "Content-Type: application/json" \
  -d '{"event_request":"请把校园食品安全事件讲清楚","demo_case":"campus_food"}'
```

浏览器仪表盘会实时渲染 `node/log/result` 事件；如果前端不动，先用 curl 确认服务端是否在持续输出。

## 7. 提交约定

```text
feat: 新增能力
fix: 修复缺陷
docs: 文档
test: 测试
refactor: 不改变行为的重构
chore: 构建/依赖/脚本
```

一次提交只做一件事；涉及目录迁移时，先跑全量测试再提交。

## 8. 常见开发问题

| 问题 | 原因/处理 |
|---|---|
| `ModuleNotFoundError: gongshitu` | 在项目根目录运行，或 `pip install -e .` |
| 测试写到了真实数据库 | 用了 `tmp_path` 之外的路径；检查 `isolated_env` 夹具 |
| mock 输出和预期不一致 | 修改了演示案例但没同步 mock 片段与断言 |
| 前端契约测试失败 | 改了 `app.js` 的 section 常量/布局，需同步 `test_presentation.py` |
