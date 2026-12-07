# API 参考

服务启动后，交互式文档在 `http://127.0.0.1:8000/docs`，OpenAPI JSON 在 `/openapi.json`。

- 共识图接口前缀：`/api`
- 明鉴清源接口前缀：`/api/mj`
- 所有响应均为 `application/json`（SSE 与文件下载除外）
- 错误格式：`{"detail": "..."}`；`400` 参数/业务校验失败，`404` 资源不存在，`500` 执行失败

## 1. 共识图

### 1.1 健康检查

```http
GET /api/health
```

```json
{
  "status": "ok",
  "app": "共识图 GongShiTu",
  "version": "1.1.0",
  "llm_provider": "mock",
  "database": "C:/.../data/gongshitu.db",
  "database_exists": true
}
```

### 1.2 运行配置（不含密钥）

```http
GET /api/config
```

返回 provider、模型名、知识库目录与文档清单、RAG 状态（embedder/维度/向量后端/chunk 数）、检索渠道、Key 掩码等。
**任何情况下都不返回明文 Key。**

### 1.3 演示任务

```http
GET /api/demo-tasks
```

返回 `[{id, label, request, audiences, platforms}]`，供前端生成“一键载入”按钮。

### 1.4 执行任务（同步）

```http
POST /api/events/run
Content-Type: application/json
```

```json
{
  "event_request": "请把这起校园食品安全事件讲清楚，面向学生、家长和媒体记者分别生成内容。",
  "audiences": ["学生", "家长", "媒体记者"],
  "platforms": ["微信公众号", "短视频平台"],
  "source_materials": [],
  "demo_case": "campus_food",
  "enable_search": true,
  "use_case_materials": true
}
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `event_request` | string | 必填，用户原始需求 |
| `audiences` | string[] | 目标受众；留空由 Agent 推断 |
| `platforms` | string[] | 发布平台 |
| `deadline` | string? | 截止时间（可选） |
| `source_materials` | array | 用户资料：字符串或 `{title, content, url}` |
| `demo_case` | string | 演示案例 key（`campus_food` / `rainstorm_flood`） |
| `enable_search` | bool? | 是否允许联网检索；`null` 跟随配置 |
| `use_case_materials` | bool? | 是否使用演示案例内置资料 |

成功返回完整事件视图（`event_id`、`final`、`logs`、`claims`、`packages`、`coverage`、`run_metrics` 等）；
资料不足时 `status` 为 `完成（需补充资料）`，`final.clarification_questions` 给出最小必要追问。

`run_metrics` 结构：

```json
{
  "total_ms": 1234,
  "nodes": [{"node": "wf03_factcheck", "duration_ms": 210}],
  "llm": {
    "calls": 7,
    "prompt_tokens": 12000,
    "completion_tokens": 3000,
    "cost_usd": 0.0,
    "by_hint": {"wf01_plan": 1, "wf03_claims": 1}
  }
}
```

检索任务还会返回 `search_trace`：每轮的查询、命中的独立域名数、是否足够、停止原因与耗时。

### 1.5 执行任务（SSE 流式）

```http
POST /api/events/run/stream
Content-Type: application/json
Accept: text/event-stream
```

响应为 `text/event-stream`，每条事件格式：

```text
data: {"type":"start","event_id":"EV-...","provider":"mock"}

data: {"type":"node","node":"wf03_factcheck","label":"事实核查与证据链","status":"运行中"}

data: {"type":"log","message":"..."}

data: {"type":"result","event":{...}}
```

| `type` | 含义 |
|---|---|
| `start` | 已分配 `event_id`，开始执行 |
| `node` | 某个节点开始/结束（`node`、`label`、`status`、`duration_ms`） |
| `log` | 增量日志（用于前端滚动输出） |
| `result` | 最终完整事件视图 |
| `error` | 执行失败，含 `message` 与已生成的 `event` |

服务端已设置 `Cache-Control: no-cache`、`X-Accel-Buffering: no`；客户端断开时生成器停止。

### 1.6 事件查询与反馈

```http
GET  /api/events?limit=30
GET  /api/events/{event_id}
POST /api/events/{event_id}/feedback
GET  /api/events/{event_id}/feedback
```

反馈请求体：

```json
{
  "platform": "微信公众号",
  "comment": "标题里的数字和通报不一致",
  "question_type": "数据质疑",
  "misinformation": true,
  "suggested_update": "改为‘23 人就医’"
}
```

`misinformation=true` 的记录会进入待处理队列，供后续版本修订参考。

### 1.7 独立检索（排障用）

```http
POST /api/search
```

```json
{"query": "校园食品安全 通报", "max_results": 5, "fetch_top": 2}
```

用于验证检索渠道/密钥是否可用，不写入事件表。

## 2. 明鉴清源

### 2.1 示例与工具

```http
GET /api/mj/samples
GET /api/mj/samples/{sample_id}
GET /api/mj/tools
```

`/tools` 返回白名单工具、参数约束、预算与“是否新增来源”，便于前端展示“智能体能做什么”。

### 2.2 创建调查

```http
POST /api/mj/cases
```

```json
{
  "question": "网传‘某区通知全部中小学停课’是否属实？",
  "title": "停课通知范围核查",
  "scope_time": "2026-09",
  "scope_area": "某市某区",
  "materials": [
    {"kind": "text", "title": "家长群截图", "text": "……"},
    {"kind": "url", "url": "https://example.com/notice"}
  ],
  "options": {},
  "enable_search": false
}
```

材料按**完整对象**提交；带 `url` 时服务端会抓取正文并存快照（失败也保留状态）。
返回 `case_id`、首个 `batch_id` 与解析后的材料列表。

### 2.3 执行调查

```http
POST /api/mj/cases/{case_id}/run
POST /api/mj/cases/{case_id}/run/stream
```

同步接口返回事实档案；流式接口与共识图 SSE 同构，逐智能体推送进度。
执行过程会写入证据、来源关系、核查结论与协作日志。

### 2.4 补充材料 / 纠错 / 版本

```http
POST /api/mj/cases/{case_id}/materials
GET  /api/mj/cases/{case_id}/batches
GET  /api/mj/cases/{case_id}/diff?batch_a=batch_1&batch_b=batch_2
```

```json
{
  "materials": [{"kind": "text", "title": "官方补充通报", "text": "……"}],
  "reason": "supplement",
  "note": "补充 9 月 3 日通报"
}
```

`reason=correction` 进入**待复核**流程；新增材料总是创建新批次，历史批次与结论不可变。

### 2.5 档案、日志与人工复核

```http
GET  /api/mj/cases/{case_id}
GET  /api/mj/cases/{case_id}/archive
GET  /api/mj/cases/{case_id}/log
POST /api/mj/cases/{case_id}/review
```

复核请求体：

```json
{
  "claim_id": "C-...",
  "decision": "approve",
  "reason": "已对照官方通报原文，支持该结论",
  "reviewer": "人工审核员"
}
```

`decision` 取值：`approve`（通过）/ `rework`（返工）/ `human`（转人工）。
`reason` 必填，复核记录写入协作日志，供审计。

### 2.6 导出物

```http
GET /api/mj/cases/{case_id}/artifacts/{name}
```

| `name` | 内容 | 类型 |
|---|---|---|
| `report_html` | 事实档案报告 | `text/html` |
| `report_markdown` | Markdown 版报告 | `text/markdown` |
| `relation_graph` | 来源关系图 | `image/svg+xml` |
| `dual_timeline` | 发布/抓取双时间线 | `image/svg+xml` |
| `evidence_matrix` | 主张-证据矩阵 | `image/svg+xml` |

## 3. 静态页面

| 路径 | 内容 |
|---|---|
| `/` | 共识图仪表盘 |
| `/mingjian` | 明鉴清源对话式界面 |
| `/docs` | OpenAPI 交互文档 |

## 4. 调用示例

```bash
# 离线跑一条压力测试任务
curl -s -X POST http://127.0.0.1:8000/api/events/run \
  -H "Content-Type: application/json" \
  -d '{"event_request":"网传100名学生中毒，能进标题吗？","demo_case":"campus_food"}' \
  | python -m json.tool

# 流式观察节点进度
curl -N -X POST http://127.0.0.1:8000/api/events/run/stream \
  -H "Content-Type: application/json" \
  -d '{"event_request":"请把校园食品安全事件讲清楚","demo_case":"campus_food"}'
```
