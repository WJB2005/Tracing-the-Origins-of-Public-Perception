# 架构设计

本文说明系统如何从一条用户请求走到最终传播包，以及每个模块为什么这样划分。实现细节以代码为准，这里给出**可讲清楚的骨架**。

## 1. 系统上下文

```mermaid
flowchart TB
    subgraph Client[调用方]
        Browser[浏览器仪表盘]
        CLI[命令行 / 自动化脚本]
        Third[第三方系统]
    end

    subgraph Service[FastAPI 服务]
        API[REST + SSE]
        Static[静态演示台]
        MJAPI[/api/mj 明鉴清源/]
    end

    subgraph Core[Agent 核心]
        Pipe[Pipeline 依赖装配]
        Sup[总控图]
        WF[7 个工作流]
        Gate[规则发布闸门]
        MJ[五智能体协作图]
    end

    subgraph Infra[基础设施]
        LLM[LLM Provider<br/>DeepSeek / OpenAI 兼容 / Mock]
        Search[联网检索<br/>Tavily / Serper / Brave / SearXNG / DDG / Mock]
        DB[(SQLite)]
        KB[规范知识库<br/>5 份 docx]
    end

    Browser --> API
    CLI --> Pipe
    Third --> API
    API --> Pipe
    API --> MJAPI
    Static --> API
    Pipe --> Sup --> WF --> Gate
    MJAPI --> MJ
    WF --> LLM
    WF --> KB
    Pipe --> Search
    Gate --> DB
    MJ --> DB
    MJ --> LLM
    MJ --> Search
```

**分层原则**：`api/` 只做协议转换与参数校验；`pipeline.py` 负责依赖装配与生命周期；`supervisor.py` 只做编排与路由；`workflows.py` 承载具体生成逻辑；`guardrails.py` 是纯函数规则层，不依赖任何模型。

## 2. 总控图

节点注册与边定义在 `gongshitu/supervisor.py`，与下图一一对应：

```mermaid
stateDiagram-v2
    [*] --> wf01_plan
    wf01_plan --> plan_check
    plan_check --> wf02a_search: 无资料且允许检索
    plan_check --> wf02_collect: 有资料
    plan_check --> clarify: 无资料且不可检索
    wf02a_search --> wf02_collect: 命中来源
    wf02a_search --> clarify: 未命中
    wf02_collect --> source_check
    source_check --> wf03_factcheck: 来源池非空
    source_check --> clarify: 来源池为空
    wf03_factcheck --> wf04_model
    wf04_model --> wf05_narrate
    wf05_narrate --> wf06_visual
    wf06_visual --> wf07_review
    wf07_review --> review_gate
    review_gate --> revision: 发现泄漏且轮数不足 2 轮
    revision --> review_gate
    review_gate --> finalize: 通过 / 达到上限
    clarify --> [*]
    finalize --> [*]
```

设计取舍：

- **用函数节点串联，而不是把 7 个子图嵌进总控图**：子图嵌套会让 LangGraph 的流式事件变成粗粒度的子图边界，前端只能看到“某个子图开始/结束”。当前写法让每个 `wf0x` 都是独立可编译子图（`build_workflow_graphs`），总控图用函数节点调用它，SSE 能逐节点推送。
- **资料是否充足由代码判定，不由模型自评**：`plan_check` 只看 `source_materials` 是否为空，避免模型“觉得够了”直接开始编。
- **闸门在 LLM 审校之后**：`wf07_review` 是模型审校，可能漏；`review_gate` 是规则兜底，两者职责不重叠。

## 3. 七个工作流

| 节点 | 目标 | 关键输出 | 调 LLM |
|---|---|---|---|
| `wf01_plan` | 理解需求、拆解交付物、判断资料是否足够 | `plan`（受众/平台/交付物/最小追问） | 是 |
| `wf02a_search` | 资料为空时自动检索候选来源 | `source_materials`、`search_note` | 否（工具） |
| `wf02_collect` | 多源资料采集与 A/B/C/D 可信度分层 | `sources[]`（等级/发布者/偏差说明） | 是 |
| `wf03_factcheck` | 事实核查与证据链 | `claims[]`（状态/置信度/证据/安全表述） | 是 |
| `wf04_model` | 事件图谱与叙事结构建模 | `timeline`、`entities`、`causal_boundaries` | 是 |
| `wf05_narrate` | 同一事实底座 → 多受众叙事规划 | `audiences[]`（关注点/语气/禁忌） | 是 |
| `wf06_visual` | 可视化传播包 | `packages`（时间线/事件卡/受众卡/脚本/社交文案） | 是 + 兜底 |
| `wf07_review` | 事实、伦理、传播风险审校 | `review`（风险项/人工审核项/修订建议） | 是 |

每个工作流都有**结构化兜底**：模型返回缺字段时不抛异常，而是用 `_d/_l/_text` 等归一化函数补齐；短视频脚本还会校验镜头数、重编号，保证前端永远有东西可渲染。

## 4. 发布闸门

`guardrails.py` 的全部逻辑是纯函数，可单测、可离线复现。

```mermaid
flowchart LR
    A[传播包] --> B[提取对外文案叶子<br/>标题/钩子/旁白/字幕]
    B --> C[从待核实主张抽取危险词<br/>数字+主干 / forbidden_expression]
    C --> D{句子命中危险词?}
    D -->|否| E[通过]
    D -->|是| F{邻近前后 30 字内有护栏词?<br/>网传/未证实/辟谣/疑似…}
    F -->|有| E
    F -->|无| G[判定泄漏]
    G --> H[改写为“网络流传……尚未经官方证实”]
    H --> I[重新过闸门]
    I --> J{仍有泄漏且轮数不足 2 轮?}
    J -->|是| H
    J -->|否| K[放行 + 保留人工审核项]
```

指标口径（`compute_coverage`）：

```text
来源覆盖率     = 有证据且状态为“已确认/基本确认”的主张数 ÷ 全部主张数
未核实拦截率   = 1 − 最终传播包中写成断言的未核实主张数 ÷ 未核实主张总数
                 （无未核实主张时定义为 1.0）
```

## 5. 数据模型（共识图）

```mermaid
erDiagram
    event_project ||--o{ source_material : "event_id"
    event_project ||--o{ fact_claim : "event_id"
    event_project ||--o{ narrative_package : "event_id"
    event_project ||--o{ feedback_log : "event_id"

    event_project {
        text event_id PK
        text event_name
        text event_type
        text user_goal
        text target_audiences
        text status
        text created_time
        text updated_time
        text review_status
        text payload
    }
    source_material {
        text source_id PK
        text event_id
        text title
        text url
        text source_level
        text publisher
        text publish_time
        text content
        text credibility_note
    }
    fact_claim {
        text claim_id PK
        text event_id
        text claim
        text status
        real confidence
        text source_ids
        text safe_expression
        text risk_level
        integer human_review
    }
    narrative_package {
        text package_id PK
        text event_id
        text audience
        text platform
        text narrative_goal
        text script
        text visual_plan
        text version
        text review_status
    }
    feedback_log {
        text feedback_id PK
        text event_id
        text platform
        text comment
        text question_type
        integer misinformation
        text suggested_update
        integer handled
        text created_time
    }
```

SQLite 采用**单连接 + 可重入锁 + WAL**：写入串行化，读取不被写阻塞。`event_project.payload` 保存完整视图，结构化表用于查询与统计；字段演进时旧数据仍可回读。

## 6. 状态、流式与落库

```text
请求 dict
  → normalize_request（校验/补默认值）
  → build_initial_state（event_id、时间戳、空集合）
  → Context（settings / KB / LLM / 检索工具，一次构建，节点共享）
  → graph.stream（同步与 SSE 都走 stream，便于采集节点耗时）
  → build_view（拼装对前端友好的视图 + run_metrics）
  → _persist（五张表 + payload）
  → 返回 JSON / 逐条 SSE 事件
```

SSE 事件由 `pipeline.iter_run` 统一产出，CLI 与 HTTP 共用：`start`（event_id/provider）→ 多个 `node`（节点进度）→ `log`（增量日志）→ `result` 或 `error`。前端断开连接时生成器停止，不会继续跑完整张图。

## 7. 降级与失败处理

| 场景 | 行为 |
|---|---|
| 未配置 LLM Key | provider 自动回退 `mock`，服务仍可启动 |
| LLM 调用失败/超时 | 节点抛错 → `iter_run` 产出 `error` 事件并落库失败状态；不伪造结果 |
| 检索渠道不可达 | 记录 `search_note`，来源为空则进入澄清分支 |
| 知识库目录缺失 | 打印告警，回退到提示词内置规则，不阻断主流程 |
| 模型 JSON 不完整 | 归一化函数补默认值；脚本字段缺失时走兜底模板 |
| 闸门达到修订上限 | 放行但保留 `manual_review` 项，状态标记为待人工确认 |
| 明鉴清源路由导入失败 | 主应用仍启动，`/api/mj` 不可用并记录告警 |

## 8. 扩展点

- **新增工作流**：在 `WorkflowRunner` 加方法 → `build_workflow_graphs` 注册 → `supervisor` 加节点与边 → `prompts.py` 加系统提示词 → `state.py` 加字段 → 演示案例补 mock 片段。
- **新增受众/平台**：只改 `wf05` 的规划约束与 `wf06` 的模板，不需要动图结构。
- **替换 LLM**：实现 `LLM` 协议（`complete(system, user) -> str`）即可；`build_llm` 负责选择。
- **新增检索渠道**：实现 `SearchProvider.search(query, max_results)`，在 `build_search_tool` 注册并在 `config` 增加判定分支。
- **新增导出物**：`mingjian/artifacts.py` 按名字注册生成函数，`/artifacts/{name}` 自动可下载。

## 9. 知识库 RAG

```text
knowledge/*.docx
  → docx 解析（标准库 zipfile + XML）
  → 按标题/段落切块（360 字，60 字重叠，保留 section 元数据）
  → BGE-small-zh embedding（fastembed/ONNX，512 维）→ 归一化
  → FAISS IndexFlatIP（不可用时 NumPy 暴力余弦）
  → 查询：向量 top-N + BM25 top-N → RRF 融合 → 规则 rerank
  → 拼成【知识库检索结果】注入提示词
```

- **hybrid**：BM25 用中文字符 bigram，不引入分词依赖；向量分权重 `RAG_HYBRID_ALPHA=0.6`。
- **rerank**：`0.65 × RRF + 0.25 × 查询词覆盖 + 0.10 × 标题/章节命中`，可解释、无需额外模型。
- **缓存**：按“文档内容 + 模型名 + 分块参数”指纹缓存到 `data/knowledge_index/`；换模型会重建。
- **降级**：模型/FAISS 不可用时回退 hash embedding 或纯关键词，接口不变、服务不挂。

## 10. 离线评估

`gongshitu/eval/` 用 4 个演示任务做黄金集：

| 指标 | 口径 |
|---|---|
| 覆盖率 | 有证据且状态安全的已溯源主张 / 全部主张 |
| 拦截率 | 1 − 最终泄漏数 / 未核实主张数 |
| 事实错误率 | （缺失的期望主张 + 状态不符）/ 期望主张总数 |
| rubric | 事实一致性、来源可追溯、不确定性标注、受众适配、安全边界，1–5 分 |
| 泄漏 | 规则闸门在最终传播包里仍发现的断言数 |

`python -m gongshitu.eval` 在临时数据库、mock provider、hash embedding 下执行；
任一门槛不过返回非 0，CI 会拦住。`--provider deepseek --judge llm` 可切换真实模型与 LLM judge。

## 11. 可观测性

- `MeteredLLM` 包装真实/Mock LLM，记录调用次数、prompt/completion tokens、字符数、估算成本（`LLM_*_PRICE_PER_1K`）。
- `pipeline` 用 `graph.stream` 采集每个节点耗时；同步与 SSE 两条路径指标一致。
- 事件视图新增 `run_metrics`：`{total_ms, nodes[], llm{...}}`；SSE 的 `node` 事件带 `duration_ms`。
- 日志只记 provider/model/hint/token/耗时，不记 prompt 与密钥。
- 可选 LangSmith：设置 `LANGCHAIN_TRACING_V2=true`、`LANGCHAIN_API_KEY`、`LANGCHAIN_PROJECT`，
  LangGraph 自动上报；不配置则零依赖。
