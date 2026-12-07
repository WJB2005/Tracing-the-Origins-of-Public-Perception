# 共识图 GongShiTu

**把复杂公共事件，变成有证据、可理解、能审校的传播包。**

面向媒体与公共机构的 AI Agent 工作台：一条业务线做**事件叙事可视化**，另一条做**说法级证据溯源与事实澄清**。两条业务线共享 LLM、联网检索、RAG、配置与服务层，但各自有独立的数据模型、接口与页面。

[![Python](https://img.shields.io/badge/python-3.11+-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.143-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![LangGraph](https://img.shields.io/badge/LangGraph-1.x-1C3C3C)](https://langchain-ai.github.io/langgraph/)
[![Tests](https://img.shields.io/badge/tests-116%20passed-2ea44f)](#质量与测试)
[![CI](https://github.com/WJB2005/gongshitu/actions/workflows/ci.yml/badge.svg)](https://github.com/WJB2005/gongshitu/actions/workflows/ci.yml)

---

## 为什么做这个项目

公共事件里最缺的不是信息，而是**可信的叙事**：

* 官方通报、媒体报道、现场线索、网传截图混在一起，来源可信度没有被显式建模；
* “已确认 / 待核实 / 存在争议”经常被写成同一个语气，标题里塞进未经证实的数字；
* 同一事实底座要面向学生、家长、记者输出不同版本，人工改写成本极高。

共识图把这件事拆成 7 个可检查的工作流，并在最后加一道**不依赖大模型的发布闸门**：未核实内容一旦被写成断言，自动改写、复核、留痕。

## 两条产品线

||共识图（`/`）|明鉴清源（`/mingjian`）|
|-|-|-|
|处理对象|一件公共事件的完整叙事|一条可核查的具体说法|
|核心能力|来源分级 → 事实核查 → 叙事建模 → 多受众版本 → 可视化包 → 风险审校|原子主张拆解 → 原文快照 → 出处追踪 → 证据核对 → 转述失真检测 → 批次版本|
|编排|LangGraph 总控图 + 7 个工作流 + 闸门修订回路|LangGraph 五智能体协作图（协调/搜集/追踪/核查/复核）|
|产物|时间线、事实卡、受众版本、60 秒短视频脚本、社交文案|关系图、双时间线、主张-证据矩阵、Markdown/HTML 报告|
|不做什么|不自动发布；高风险内容只给初稿 + 人工审核项|不把“没找到证据”当成“证明为假”；疑似同源只提示、不建确定边|

## 架构一览

```mermaid
flowchart LR
    U[用户请求] --> S[总控图 LangGraph]
    S --> W1[wf01 需求理解与规划]
    W1 -->|资料不足| C[最小必要追问]
    W1 -->|资料充足| W2[wf02 采集与来源分级]
    W2 --> W3[wf03 事实核查与证据链]
    W3 --> W4[wf04 事件图谱建模]
    W4 --> W5[wf05 多受众叙事]
    W5 --> W6[wf06 可视化传播包]
    W6 --> W7[wf07 风险审校]
    W7 --> G{发布闸门 纯规则}
    G -->|发现未核实断言| R[自动修订] --> G
    G -->|通过| F[汇总指标与留档]
```

关键设计：

1. **事实与叙事分离**：事实主张有独立状态机（已确认/基本确认/待核实/存在争议/不应传播），传播包只允许引用安全状态的主张。
2. **规则闸门独立于模型**：`guardrails.py` 用关键词与邻域护栏词扫描标题/钩子/旁白/字幕，模型无法“说服”闸门放行。
3. **真 RAG**：5 份规范 docx 走“分块 → BGE-small-zh embedding → FAISS/NumPy 向量索引 → BM25 + 向量 RRF 融合 → 规则 rerank”，无模型时自动回退 hash，离线也能跑。
4. **检索 Agent 循环**：`wf02a_search` 不是一次性调用，而是“检索 → 评估来源覆盖 → 改写查询再检索/停止”的小循环（最多 3 轮，记录每轮决策）。
5. **可观测性**：每个节点的耗时、LLM token/成本写入事件视图；可选 LangSmith（`LANGCHAIN_TRACING_V2=true`）。

## 30 秒启动（离线，无需 Key）

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
python run_api.py
```

打开 [http://127.0.0.1:8000](http://127.0.0.1:8000)（共识图仪表盘）与 [http://127.0.0.1:8000/mingjian](http://127.0.0.1:8000/mingjian)（明鉴清源）。
默认 `LLM_PROVIDER=mock`，全链路离线可跑，输出确定、可复现。

### 演示任务

|任务 id|看点|
|-|-|
|`campus_full`|校园食品安全完整链路：学生/家长/记者三版 + 时间线 + 信息图 + 两版短视频脚本|
|`campus_stress`|压力测试：网传“100 名学生中毒、学校已承认”能否进标题？|
|`campus_search`|资料为空 → 自动联网检索补齐来源；检索不到则转追问|
|`rain_full`|第二案例泛化：暴雨内涝，居民/老年人/记者|

```bash
python -m gongshitu.cli run --task campus_stress --stream --markdown
python -m gongshitu.cli demo
```

## 接入真实模型

```ini
LLM_PROVIDER=deepseek          # 或 openai（任意 OpenAI 兼容端点）
# 本处填写 DeepSeek 的 API Key（不要提交到仓库）
LLM_API_KEY=
LLM_BASE_URL=https://api.deepseek.com
LLM_MODEL=deepseek-chat
```

任何 OpenAI 兼容网关（含火山方舟等）都可以通过 `LLM_BASE_URL` + `LLM_MODEL` 接入。
密钥只从环境变量或 `.env` 读取，不会写入数据库、日志或接口响应；`GET /api/config` 只返回掩码。

## 项目结构

```text
.
├── gongshitu/              # 共识图：总控图、7 工作流、闸门、API、静态仪表盘
│   ├── rag/                # 分块、BGE embedding、FAISS/NumPy、BM25、hybrid + rerank
│   ├── agent/              # 自主检索小循环（检索→评估→改写/停止）
│   ├── eval/               # 黄金集、指标、rubric、python -m gongshitu.eval
│   └── telemetry.py        # 节点耗时 + LLM token/成本
├── mingjian/               # 明鉴清源：五智能体、证据模型、报告与图表
├── knowledge/              # 5 份规范文档（.docx），运行时解析注入提示词
├── tests/                  # unit / integration / contract 三层
├── docs/                   # 架构、API、子系统、运维、开发、ADR、面试讲解
├── scripts/                # 端到端自检脚本
├── deploy/                 # Dockerfile / compose
├── data/ · outputs/        # 运行时自动创建的数据与产物目录（不入库）
├── pyproject.toml          # 元数据、依赖、pytest / ruff / coverage 配置
└── run_api.py              # 服务入口
```

## 质量与测试

```bash
pip install -r requirements-dev.txt
python -m pytest          # 116 passed（unit / integration / contract）
python -m ruff check .    # 静态检查
python -m gongshitu.eval  # 4 个黄金任务 + 覆盖率/拦截率/事实错误率/rubric 门槛
```

测试不触网、不需要密钥：`tests/conftest.py` 强制 mock provider + mock 检索 + hash embedding + 临时数据库。
契约测试锁定前端布局契约与关键接口约定，防止后续改动把输出区或 API 行为悄悄改坏。

## 文档

* [架构设计](docs/architecture.md)：总控图、工作流、RAG、闸门算法、评估与可观测性
* [API 参考](docs/api.md)：REST + SSE 端点、`search_trace`、`run_metrics`
* [明鉴清源](docs/mingjian.md)：证据链模型、五智能体、批次与纠错
* [运维手册](docs/operations.md)：环境变量、Docker、评估、故障排查
* [开发指南](docs/development.md)：本地开发、测试分层、扩展工作流
* [设计决策](docs/decisions/)：mock-first、规则闸门、快照留存
* [面试讲解稿](docs/interview-guide.md)：3 分钟介绍、演示脚本、追问 Q&A

## 边界与合规

* 演示案例均为模拟数据，不对应任何真实事件、机构或个人。
* 高风险内容（伤亡、未成年人、隐私、责任归因）只生成“初稿 + 人工审核项”，不自动发布。
* 明鉴清源原文快照默认私有保存，展示层对手机号/身份证/邮箱/银行卡脱敏。
* “没有找到支持证据” ≠ “证明该说法错误”；最早记录只表述为“本次收集范围内最早可见记录”。
* 获取失败的来源保留状态并列入“追溯缺口”，不把故障当作事实不存在。

## 

