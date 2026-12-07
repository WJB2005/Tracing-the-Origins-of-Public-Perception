# 明鉴清源：需求追溯矩阵

> 依据：原始设计文档（10 项功能要求）。该文档含真实团队/学校信息，**未随仓库发布**，本地副本保存在项目外。
> 验证方式：`python -m pytest tests -q`（116 项通过）+ `python scripts/mingjian_e2e_check.py`（离线端到端，逐项打印证据）。

## 1. 十项功能落地情况

| # | 设计要求 | 实现位置 | 验证 |
|---|---|---|---|
| 1 | 待核实说法输入（说法/文字/链接 + 时间与适用范围 + 高级选项） | `mingjian/intake.py`、`api.py::CaseIn` | `test_mingjian_service_api.py`、`test_mingjian_store.py` |
| 2 | 原子主张拆解（主体/行为/时间/地点/数量/范围 + 复合说法父子关系） | `mingjian/claims.py` | `test_mingjian_claims.py` |
| 3 | 材料留存（快照、段落偏移、发布/抓取时间、获取状态、摘要仅作线索） | `mingjian/store.py`、`ingest.py` | `test_mingjian_store.py` |
| 4 | 出处与引用追踪（确定转载/引述/链接、疑似同源候选、追溯限制） | `mingjian/provenance.py` | `test_mingjian_agents.py`、`test_mingjian_store.py` |
| 5 | 证据核对（五元组程序校验 + 支持/反驳/失真/缺证/冲突） | `mingjian/evidence.py` | `test_mingjian_evidence.py` |
| 6 | 原文转述对照（范围扩大、条件遗漏、累计与新增混淆、旧闻重发、调查中写成已确定） | `mingjian/distortion.py` | `test_mingjian_evidence.py` |
| 7 | 多智能体补查复核（协调/搜集/追踪/核查/复核 + 工具白名单 + 预算 + 返工） | `mingjian/agents.py`、`tools.py`、`graph.py` | `test_mingjian_agents.py` |
| 8 | 事件事实档案（主张/经过/来源/未知项/结论限制） | `mingjian/report.py` | `test_mingjian_service_api.py` |
| 9 | 新证据与纠错（新批次、保留历史结论、版本对比） | `mingjian/service.py`、`report.py::diff_batches` | `test_mingjian_service_api.py` |
| 10 | 辅助可视化与导出（关系图/双时间线/证据矩阵 + SVG 与 Markdown/HTML） | `mingjian/artifacts.py` | `test_packages_output.py`、`test_mingjian_service_api.py` |

## 2. 边界要求落地情况

| 要求 | 落地方式 |
|---|---|
| 对话式界面（会话导航/搜索/进度卡片/高级选项/示例卡片） | `mingjian/static/` 单页应用，四类示例卡片 |
| 结论按主张展示状态、依据、适用范围；点击证据回到原文片段 | `api.py::/cases/{id}` 返回 `evidence` 明细（快照/段落/偏移/引文） |
| 移动端单列、桌面端并列 | `static/style.css` 响应式布局 |
| 快照默认私有、个人信息展示脱敏 | 私有目录 + `ingest.mask_pii` |
| 没有支持证据 ≠ 证明错误；最早记录限定为“本次收集范围内” | `evidence.py` 结论文案、`report.py` 结论限制 |
| 不自动发布、不虚构公众反馈、不拿模拟数据冒充真实调查 | 无发布接口；示例全部标注模拟 |
| 纠错材料进入待复核，不直接覆盖结论 | `service.py` 批次机制 + `review` 接口 |
| SQLite + 私有快照目录保存证据与版本 | `data/mingjian.db` + `data/mingjian_snapshots/` |
| 模型可替换（DeepSeek / OpenAI 兼容 / mock） | `gongshitu/config.py`、`llm.py` |

## 3. 端到端自检

```bash
python scripts/mingjian_e2e_check.py
```

脚本会创建案件、跑五智能体协作、生成事实档案、补充材料新批次、对比版本、复核留痕，
并打印图表与报告导出路径；不需要网络与密钥。

## 4. 与其他子系统的关系

- 复用 `gongshitu.config`、`llm`、`search`、`json_utils` 与同一个 FastAPI 服务；
- 独立数据库、独立快照/产物目录、独立路由前缀 `/api/mj`；
- 不依赖共识图的工作流与状态机，可单独测试、单独部署。
