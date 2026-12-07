# 贡献指南

## 开始之前

- 先读 [架构设计](docs/architecture.md) 与 [开发指南](docs/development.md)。
- 行为变更附带测试；纯文档/脚本改动至少跑契约测试。
- 不要提交 `.env`、`data/`、`outputs/` 或任何真实密钥。

## 本地流程

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
source .venv/bin/activate
pip install -r requirements-dev.txt

python -m pytest
python -m ruff check .
python -m gongshitu.eval
```

## 分支与提交

```text
feat/<short-name>     新能力
fix/<short-name>      缺陷修复
docs/<short-name>     文档
refactor/<short-name> 不改变行为的重构
```

提交信息使用 `type: subject`，一次提交只做一件事。

## 改动检查清单

- [ ] 新增/修改的行为有测试覆盖，`python -m pytest` 全绿
- [ ] `python -m ruff check .` 无错误
- [ ] `python -m gongshitu.eval` 门槛通过
- [ ] 离线 mock 模式仍可跑通（不依赖网络/密钥）
- [ ] 没有提交密钥、数据库、模型缓存、快照或生成产物
- [ ] 相关文档（README / docs / CHANGELOG）已更新

## 目录约定

| 想改什么 | 去哪里 |
|---|---|
| 提示词 | `gongshitu/prompts.py` |
| 工作流逻辑 | `gongshitu/workflows.py` |
| 图编排/路由 | `gongshitu/supervisor.py` |
| 闸门与指标 | `gongshitu/guardrails.py` |
| RAG/分块/检索 | `gongshitu/rag/` |
| 自主检索循环 | `gongshitu/agent/` |
| 评估与黄金集 | `gongshitu/eval/` |
| 接口 | `gongshitu/api/app.py`、`mingjian/api.py` |
| 证据模型 | `mingjian/evidence.py`、`mingjian/store.py` |
| 演示数据 | `gongshitu/demo_cases.py`、`mingjian/samples.py` |

## 报告问题

请附：复现步骤、期望/实际结果、`python -V`、是否使用真实模型、相关日志（注意脱敏）。
安全问题请走 [SECURITY.md](SECURITY.md)，不要公开提 issue。
