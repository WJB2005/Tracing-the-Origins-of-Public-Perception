/* =========================================================================
 * 共识图 · 公共事件叙事可视化 Agent —— 会话式（ChatGPT 风格）前端
 *
 * 设计要点
 *  1) 会话模型：左侧会话列表 + 右侧消息流，历史存于 localStorage；
 *     每条消息可持久化完整的后端 event 负载，刷新后仍可完整回放结果。
 *  2) 后端契约零改动：仍调用 /api/config、/api/demo-tasks、
 *     /api/events/run/stream（SSE）、/api/events/{id}/feedback。
 *  3) 渲染器作用域化：原先写入固定 id 的渲染函数改为接收 root 元素，
 *     通过 [data-f="..."] 在「当前这条助手消息」内部定位容器，
 *     因此同屏多条结果互不干扰。
 *  4) 仅使用 textContent 渲染模型输出，不把模型文本拼进 innerHTML。
 *
 * 模块职责
 *  - 这里是「浏览器演示台」的全部前端逻辑：会话管理、消息渲染、SSE 流式接收、
 *    结果分区渲染（时间线 / 事实卡 / 来源分级 / 多受众版本 / 短视频脚本 / 覆盖率指标）、
 *    反馈提交、导出与复制。
 *  - 纯原生 JS，无框架、无构建，全部通过 DOM 操作直接驱动界面。
 *
 * 后端接口契约（FastAPI）
 *  - POST /api/events/run/stream     ：SSE 流式执行一次 Agent 工作流，
 *    逐帧推送 JSON，type ∈ { start, node, log, result, error }。
 *  - GET  /api/events                ：历史事件列表（本文件未直接调用）。
 *  - GET  /api/config                ：LLM / 搜索引擎接入配置，用于左下角徽标。
 *  - GET  /api/demo-tasks            ：欢迎页演示任务卡片数据。
 *  - POST /api/events/{id}/feedback  ：提交公众反馈线索；
 *    GET 同路径用于读取已有反馈。
 *
 * 主要状态变量（详见下方「常量 / 状态」分区）
 *  - cfg        后端配置快照（/api/config 返回）
 *  - demoTasks  演示任务列表
 *  - sessions   全部会话（含消息与完整 event 负载），持久化到 localStorage
 *  - activeId   当前会话 id
 *  - streaming  是否有任务正在流式执行（用于禁用按钮、防重复提交）
 *  - ctl        当前运行的 AbortController，「停止」按钮靠它中断 fetch
 *
 * 一次运行的事件流处理顺序
 *  1) send() → runTask()：压入 user 消息与 running 状态的 assistant 消息；
 *  2) fetch SSE，按 "\n\n" 切帧，取 data: 行后 JSON.parse；
 *  3) handleEvent() 按 type 分发：
 *       start  显示 event_id / provider
 *       node   追加 7 个工作流节点及发布闸门 / 自动修订 / 复核回路的进度
 *       log    追加一行日志
 *       result 保存完整 event 并渲染结果区
 *       error  记录失败原因
 *  4) 流结束后 finalizeAssistant() 收尾：折叠过程、渲染结果、绑定反馈与导出。
 * ========================================================================= */
"use strict";

/* ------------------------------------------------------------------ DOM 原语
 * $   : 按 id 取全局元素（页面骨架元素）
 * q   : 在某个 root 内部按 data-f 查找（保证同屏多条结果互不干扰）
 * el  : 创建元素并设置 class / 纯文本 */
const $ = (id) => document.getElementById(id);
const q = (root, key) => (root ? root.querySelector('[data-f="' + key + '"]') : null);
const el = (tag, cls, text) => {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
};
/* 仅做 null 安全转字符串；调用点全部使用 textContent，切勿拼进 innerHTML。
 * 也就是说：这里并没有做 HTML 字符转义（不需要），安全性来自“只用 textContent 写入”。 */
const esc = (s) => String(s == null ? "" : s);

/* ------------------------------------------------------------------ 输出字段防守
 * 后端已做归一化兜底；前端再兜一层，保证「高频问答」与「视频分镜」不出现空白。 */
const FAQ_Q_KEYS = ["q", "Q", "question", "问", "问题"];
const FAQ_A_KEYS = ["answer", "a", "A", "答", "回答", "答案", "reply"];

/* 在一组候选键里取第一个非空文本；数组值会拼成“；”分隔的字符串。
 * 用于容忍模型输出字段名不一致（如 content / 画面 / description）。 */
function pickText(obj, keys) {
  if (!obj || typeof obj !== "object") return "";
  for (const key of keys) {
    const value = obj[key];
    if (value === undefined || value === null) continue;
    const text = Array.isArray(value)
      ? value.map((v) => String(v == null ? "" : v).trim()).filter(Boolean).join("；")
      : String(value).trim();
    if (text) return text;
  }
  return "";
}

/* 把各种“问答”形状统一成 [{ q, answer }]：
 * 支持对象数组 / 单个对象 / 纯字符串；纯字符串会用正则从 “Q：… A：…” 中拆分。 */
function normalizeFaq(raw) {
  const out = [];
  if (!raw) return out;
  let entries = raw;
  if (typeof entries === "string") entries = [entries];
  if (!Array.isArray(entries)) entries = typeof entries === "object" ? [entries] : [];
  entries.forEach((entry) => {
    let question = "";
    let answer = "";
    if (entry && typeof entry === "object") {
      question = pickText(entry, FAQ_Q_KEYS);
      answer = pickText(entry, FAQ_A_KEYS);
      if (!question && !answer) {
        const keys = Object.keys(entry);
        if (keys.length) {
          question = String(keys[0]).trim();
          answer = pickText(entry, [keys[0]]);
        }
      }
    } else {
      const text = String(entry == null ? "" : entry).trim();
      const qm = text.match(/Q[：:]\s*([\s\S]*?)(?:A[：:]|$)/i) || text.match(/问[：:]\s*([\s\S]*?)(?:答[：:]|$)/);
      const am = text.match(/A[：:]\s*([\s\S]*)$/i) || text.match(/答[：:]\s*([\s\S]*)$/);
      if (qm && am) {
        question = qm[1].trim();
        answer = am[1].trim();
      } else {
        question = text;
      }
    }
    if (question && answer) out.push({ q: question, answer });
  });
  return out;
}

/* 把短视频脚本的分镜统一成 { shot, content, subtitle, needs_label }：
 * 兼容 shot_list / shots / storyboard 三种字段名，以及纯字符串分镜。 */
function normalizeShots(vs) {
  const raw = (vs && (vs.shot_list || vs.shots || vs.storyboard)) || [];
  const out = [];
  (Array.isArray(raw) ? raw : []).forEach((entry, index) => {
    if (entry && typeof entry === "object") {
      const content = pickText(entry, ["content", "画面", "镜头内容", "description", "desc", "text", "scene"]);
      const subtitle = pickText(entry, ["subtitle", "字幕", "caption"]);
      if (!content && !subtitle) return;
      out.push({
        shot: entry.shot != null ? entry.shot : index + 1,
        content: content || subtitle,
        subtitle: subtitle || content,
        needs_label: pickText(entry, ["needs_label", "label", "标签"]),
      });
    } else {
      const text = String(entry == null ? "" : entry).trim();
      if (text) out.push({ shot: index + 1, content: text, subtitle: text.slice(0, 40), needs_label: "" });
    }
  });
  return out;
}

/* ------------------------------------------------------------------ 常量 / 状态
 * localStorage 的三个键：会话内容、运行选项、侧边栏折叠状态。 */
const STORE_KEY = "gongshitu.chat.v1";
const OPTS_KEY = "gongshitu.chat.opts.v1";
const SIDE_KEY = "gongshitu.chat.side.v1";

let cfg = null;        // /api/config 返回的后端配置（LLM / 搜索接入信息）
let demoTasks = [];    // 欢迎页演示任务列表
let sessions = [];     // 全部会话，每条形如 { id, title, messages[], updatedAt }
let activeId = null;   // 当前选中会话 id
let streaming = false; // 是否有 SSE 任务正在执行
let ctl = null;        // 当前运行的 AbortController（“停止”按钮用）

/* 工作流节点 id → 中文短标签；后端 node 事件未带 label 时用它兜底。 */
const NODE_SHORT = {
  wf01_plan: "01 需求理解与规划", wf02a_search: "02a 联网检索", wf02_collect: "02 资料采集与来源分层",
  wf03_factcheck: "03 事实核查与证据链", wf04_model: "04 事件建模",
  wf05_narrate: "05 多受众叙事", wf06_visual: "06 可视化传播包",
  wf07_review: "07 风险审校", plan_check: "计划检查", source_check: "来源池校验",
  clarify: "澄清追问", review_gate: "发布闸门", revision: "自动修订", finalize: "汇总",
};

/* ------------------------------------------------------------------ 通用工具 */
/* 生成带前缀的短 id（时间戳 36 进制 + 随机后缀），用于会话与消息。 */
function uid(prefix) {
  return (prefix || "m") + Date.now().toString(36) + Math.random().toString(36).slice(2, 7);
}
/* 时间戳 → “HH:MM”；不是今天则加“M月D日”前缀；无值返回空串。 */
function fmtTime(ts) {
  if (!ts) return "";
  const d = new Date(ts);
  const now = new Date();
  const hhmm = String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0");
  if (d.toDateString() === now.toDateString()) return hhmm;
  return (d.getMonth() + 1) + "月" + d.getDate() + "日 " + hhmm;
}
/* 在底部运行状态条（#runState）显示一句提示，不弹窗、不打断操作。 */
function toast(text) {
  const box = $("runState");
  if (box) box.textContent = text;
}
/* 更新聊天区副标题（#chatSub），说明当前处于哪个阶段。 */
function setSub(text) {
  const box = $("chatSub");
  if (box) box.textContent = text;
}

/* ------------------------------------------------------------------ 本地存储 */
/* 从 localStorage 恢复全部会话；顺带把上次刷新时残留的 running 状态改成 stopped，
 * 避免界面上永远显示“执行中”。 */
function loadSessions() {
  try {
    const raw = localStorage.getItem(STORE_KEY);
    sessions = raw ? JSON.parse(raw) : [];
  } catch (e) {
    console.warn("读取会话失败", e);
    sessions = [];
  }
  if (!Array.isArray(sessions)) sessions = [];
  sessions.forEach((s) => {
    if (!Array.isArray(s.messages)) s.messages = [];
    s.messages.forEach((m) => {
      if (m.status === "running") {          // 刷新导致的流中断
        m.status = "stopped";
        m.error = m.error || "页面刷新导致执行中断，可点击“重新运行”。";
      }
    });
  });
}
/* 持久化全部会话；localStorage 容量有限（约 5MB），超限时提示用户。 */
function saveSessions() {
  try {
    localStorage.setItem(STORE_KEY, JSON.stringify(sessions));
  } catch (e) {
    console.warn("保存会话失败（可能超出 localStorage 配额）", e);
    toast("本地会话保存失败：存储空间可能已满");
  }
}
/* 读取上次填写的运行选项（受众 / 平台 / 资料 / 开关）；解析失败返回空对象。 */
function loadOpts() {
  try { return JSON.parse(localStorage.getItem(OPTS_KEY) || "null") || {}; }
  catch (e) { return {}; }
}
/* 保存运行选项；写入失败直接忽略（属于可丢失的偏好设置）。 */
function saveOpts(opts) {
  try { localStorage.setItem(OPTS_KEY, JSON.stringify(opts)); } catch (e) { /* 忽略 */ }
}

/* ------------------------------------------------------------------ 会话管理 */
/* 取出当前选中会话；找不到返回 null。 */
function activeSession() {
  return sessions.find((s) => s.id === activeId) || null;
}
/* 新建会话并置顶激活：同步保存、重绘左栏与消息区、聚焦输入框。 */
function newSession() {
  const s = { id: uid("s"), title: "新对话", createdAt: Date.now(), updatedAt: Date.now(), messages: [] };
  sessions.unshift(s);
  activeId = s.id;
  saveSessions();
  renderSessions();
  renderMessages();
  const input = $("taskInput");
  if (input) input.focus();
  return s;
}
/* 删除会话；若删的是当前会话，则切到第一个，全部删完会自动新建一个空会话。 */
function deleteSession(id) {
  const s = sessions.find((x) => x.id === id);
  if (!s) return;
  if (s.messages.length && !confirm("删除会话「" + s.title + "」？该操作不可撤销。")) return;
  sessions = sessions.filter((x) => x.id !== id);
  if (activeId === id) activeId = sessions.length ? sessions[0].id : null;
  saveSessions();
  if (!sessions.length) newSession(); else { renderSessions(); renderMessages(); }
}
/* 用 prompt 重命名会话；空输入则保留原名。 */
function renameSession(id) {
  const s = sessions.find((x) => x.id === id);
  if (!s) return;
  const name = prompt("重命名会话：", s.title);
  if (name == null) return;
  s.title = name.trim() || s.title;
  saveSessions();
  renderSessions();
  if (s.id === activeId) renderMessages();
}
/* 切换会话。注意：切换不会中断正在执行的 SSE，任务仍会在后台写入原会话；
 * 窄屏下顺带收起侧边栏抽屉。 */
function switchSession(id) {
  if (streaming && !confirm("当前任务仍在执行中，切换会话不会中断后台执行。继续切换？")) return;
  activeId = id;
  renderSessions();
  renderMessages();
  if (window.matchMedia("(max-width: 900px)").matches) $("app").classList.remove("side-open");
}

/* 重绘左侧会话列表：#sessionList 先清空，再按搜索关键词过滤后逐条创建 DOM。
 * 每一项包含标题、时间/条数、重命名与删除按钮（点击需 stopPropagation 避免误触发切换）。 */
function renderSessions() {
  const box = $("sessionList");
  box.innerHTML = "";
  const kw = ($("sessionFilter").value || "").trim().toLowerCase();
  const list = sessions.filter((s) => !kw || (s.title || "").toLowerCase().includes(kw));
  if (!list.length) {
    box.appendChild(el("div", "muted-note", kw ? "没有匹配的会话" : "暂无会话"));
    return;
  }
  list.forEach((s) => {
    const item = el("div", "session-item" + (s.id === activeId ? " on" : ""));
    item.addEventListener("click", () => switchSession(s.id));

    const main = el("div", "session-main");
    main.appendChild(el("div", "session-title", s.title || "新对话"));
    main.appendChild(el("div", "session-time", fmtTime(s.updatedAt) + " · " + s.messages.length + " 条"));
    item.appendChild(main);

    const ops = el("div", "session-ops");
    const rb = el("button", "icon-btn", "✎");
    rb.title = "重命名";
    rb.addEventListener("click", (e) => { e.stopPropagation(); renameSession(s.id); });
    const db = el("button", "icon-btn", "🗑");
    db.title = "删除";
    db.addEventListener("click", (e) => { e.stopPropagation(); deleteSession(s.id); });
    ops.appendChild(rb); ops.appendChild(db);
    item.appendChild(ops);
    box.appendChild(item);
  });
}

/* ------------------------------------------------------- 消息列表 / 欢迎页 */
/* 重绘右侧消息流：清空 #messages，写入会话标题；没有消息时显示欢迎页，
 * 否则逐条调用 renderMessage 追加。最后滚到底部。 */
function renderMessages() {
  const box = $("messages");
  box.innerHTML = "";
  const s = activeSession();
  if (!s) return;
  $("chatTitle").textContent = s.title || "新对话";
  if (!s.messages.length) { box.appendChild(buildWelcome()); return; }
  s.messages.forEach((m) => box.appendChild(renderMessage(m, s)));
  scrollToBottom(false);
}

/* 构造欢迎页：标题、说明、以及 /api/demo-tasks 返回的演示任务卡片。
 * 点击卡片会把请求、受众、平台、资料一次性填入输入区。 */
function buildWelcome() {
  const wrap = el("div", "welcome");
  wrap.appendChild(el("h1", "", "今天想讲清楚哪一起公共事件？"));
  wrap.appendChild(el("p", "",
    "输入事件与传播目标（受众、平台、交付物），Agent 会按总控图依次执行：意图理解 → 资料采集 → 事实核查 → 事件建模 → 多受众叙事 → 可视化传播包 → 风险审校。未证实的说法会被显式标记，不编造内容。"));

  const grid = el("div", "demo-grid");
  demoTasks.forEach((t) => {
    const card = el("div", "demo-card");
    card.appendChild(el("h3", "", "🧭 " + (t.label || "演示任务")));
    card.appendChild(el("p", "", (t.request || "").slice(0, 120) + ((t.request || "").length > 120 ? "…" : "")));
    const tags = [];
    if ((t.audiences || []).length) tags.push("受众 " + t.audiences.length + " 类");
    if ((t.platforms || []).length) tags.push(t.platforms.join(" / "));
    if (t.no_materials) tags.push("空资料→自动检索");
    if (tags.length) card.appendChild(el("span", "tag", tags.join(" · ")));
    card.addEventListener("click", () => applyDemoTask(t));
    grid.appendChild(card);
  });
  if (!demoTasks.length) {
    grid.appendChild(el("div", "muted-note", "（演示任务加载中或不可用，可直接在下方输入）"));
  }
  wrap.appendChild(grid);
  return wrap;
}

/* 把演示任务写入各输入框（受众/平台用逗号，资料一行一条），
 * 并在会话上记录 pendingDemo 以便回溯来源。 */
function applyDemoTask(t) {
  $("taskInput").value = t.request || "";
  $("audienceInput").value = (t.audiences || []).join(", ");
  $("platformInput").value = (t.platforms || []).join(", ");
  $("materialInput").value = (t.materials || []).join("\n");
  $("useCaseToggle").checked = !t.no_materials;
  autoGrow($("taskInput"));
  const s = activeSession();
  if (s) { s.pendingDemo = t.id; }          // 记录来源（仅供展示/回溯）
  toast("已填入演示任务「" + (t.label || "") + "」，按 Enter 或点击发送即可运行");
  $("taskInput").focus();
}

/* 把消息容器滚到底部；smooth=false 用于首次渲染，避免加载时出现滚动动画。 */
function scrollToBottom(smooth = true) {
  const box = $("messages");
  if (!box) return;
  box.scrollTo({ top: box.scrollHeight, behavior: smooth ? "smooth" : "auto" });
}

/* --------------------------------------------------- 单条消息（含作用域渲染） */
/* 渲染一条消息（刷新回放也走这里）：
 *  - user 消息：头像 + 气泡 + 时间 + 复制按钮；
 *  - assistant 消息：先搭骨架（进度/错误/结果/操作），再按状态回填：
 *      running → 回放 progress 列表；已完成 → 折叠为“查看执行过程”；
 *      有 error → 显示错误条；有 event → 渲染结果并绑定反馈/导出。 */
function renderMessage(msg, session) {
  if (msg.role === "user") {
    const row = el("div", "msg user");
    row.dataset.mid = msg.id;
    row.appendChild(el("div", "avatar", "我"));
    const bubble = el("div", "bubble");
    bubble.appendChild(el("div", "", msg.text || ""));
    const meta = el("div", "msg-time", fmtTime(msg.ts));
    bubble.appendChild(meta);
    bubble.appendChild(buildUserActions(msg));
    row.appendChild(bubble);
    return row;
  }

  const node = buildAssistantShell(msg);
  const st = msg.status || "done";

  if (st === "running") {
    node.title.textContent = "Agent 正在执行…";
    (msg.progress || []).forEach((p) => node.list.appendChild(el("li", p.cls || "", p.label)));
  } else {
    renderProgressHistory(node, msg);
  }

  if (msg.error) { node.err.textContent = msg.error; node.err.classList.remove("hidden"); }
  if (msg.event) {
    node.rendered = true;
    node.result.classList.remove("hidden");
    renderResultInto(node.result, msg.event);
    bindFeedback(node.result, msg);
    bindOutputExport(node.result, msg);
  }
  renderAssistantActions(node, msg, session);
  return node.row;
}

/* 用户气泡下方的操作条：目前只有“复制原文”。 */
function buildUserActions(msg) {
  const bar = el("div", "msg-actions");
  const copy = el("button", "ghost small", "复制");
  copy.addEventListener("click", () => copyText(msg.text || ""));
  bar.appendChild(copy);
  return bar;
}

/* 搭建助手消息的空骨架，返回各子节点引用，供 SSE 过程中增量更新：
 *  - progress：进度条 + 节点列表 + 日志区
 *  - err     ：错误提示（默认 hidden）
 *  - result  ：结果区（默认 hidden）；内部用 data-f 标出各渲染容器，
 *              并一次性插入 SECTIONS_HTML 作为分区外壳
 * “输出优先、过程折叠”的结构就是在这里固定的。 */
function buildAssistantShell(msg) {
  const row = el("div", "msg assistant");
  row.dataset.mid = msg.id;
  row.appendChild(el("div", "avatar", "智"));
  const bubble = el("div", "bubble");

  const progress = el("div", "progress");
  const head = el("div", "progress-head");
  head.appendChild(el("span", "spinner"));
  const title = el("span", "", "Agent 正在执行…");
  head.appendChild(title);
  const list = el("ol", "progress-list");
  const log = el("div", "progress-log");
  progress.appendChild(head); progress.appendChild(list); progress.appendChild(log);

  const err = el("div", "status-note error hidden");

  const result = el("div", "result hidden");
  const meta = el("div", "meta-line");
  meta.dataset.f = "resultMeta";
  const clarify = el("div", "clarify hidden");
  clarify.dataset.f = "clarify";
  clarify.appendChild(el("h3", "", "⚠ 需要补充资料"));
  const clarifyList = el("ul");
  clarifyList.dataset.f = "clarifyList";
  clarify.appendChild(clarifyList);
  clarify.appendChild(el("p", "hint", "为不编造内容，Agent 在完成意图理解后暂停，等待补充关键资料。"));
  result.appendChild(meta);
  result.appendChild(clarify);
  result.insertAdjacentHTML("beforeend", SECTIONS_HTML);

  const actions = el("div", "msg-actions");

  bubble.appendChild(progress);
  bubble.appendChild(err);
  bubble.appendChild(result);
  bubble.appendChild(actions);
  row.appendChild(bubble);

  return { row, bubble, progress, list, log, title, err, result, actions, clarify, clarifyList };
}

/* 输出内容：仅「传播文案生成」与「可视化传播包」单独作为交付输出。
 * 每一项为 [标题, 容器 HTML]，容器用 data-f 标记，供 renderResultInto 定位填充。 */
const OUTPUT_SECTIONS = [
  ["传播文案生成", '<div class="tabs" data-f="audienceTabs"></div><div data-f="audienceContent"></div>'],
  ["可视化传播包", '<div data-f="packagesBlock"></div>'],
];

/* 过程与依据：默认折叠隐藏，核对事实与来源时再展开。
   注意：输出内容已单独呈现，因此这里从「一」开始重新连续编号，不再保留原文档的跳号。
   第七项包含日志 <details> 与反馈表单，表单控件同样用 data-f 标记。 */
const PROCESS_SECTIONS = [
  ["一、任务理解与执行计划", '<div data-f="taskUnderstanding"></div>'],
  ["二、联网检索（工具调用）", '<div data-f="searchBlock"></div>'],
  ["三、事实与证据表（事实底座）", '<div class="coverage-strip" data-f="coverageStrip"></div><div data-f="factTable"></div>'],
  ["四、事件时间线", '<div data-f="timelineBlock"></div>'],
  ["五、风险审校与质量指标", '<div data-f="riskBlock"></div>'],
  ["六、信源分级", '<div data-f="sourceTable"></div>'],
  ["七、执行日志与人工审核事项",
    '<div data-f="reviewItems"></div>' +
    '<details><summary>查看节点日志</summary><pre data-f="logsBlock"></pre></details>' +
    '<div class="fb">' +
      '<div class="fb-row">' +
        '<input type="text" data-f="fbComment" placeholder="提交公众反馈线索，例如：评论区有人问“检验结果什么时候公布？”" />' +
        '<button class="small" type="button" data-f="fbBtn">提交反馈</button>' +
        '<button class="small ghost" type="button" data-f="fbLoad">查看已有</button>' +
      '</div>' +
      '<div class="fb-list" data-f="fbList"></div>' +
    '</div>'],
];

/* 结果区外壳（静态字符串，运行时一次性插入）：
 *  1) .output-wrap 置顶，展开显示两张“交付输出”卡片 + 导出按钮；
 *  2) .proc-wrap 是 <details>，默认折叠，内部每个分区又是独立的 <details>。
 * 这样“输出优先”体现在视觉顺序与默认展开上，“过程折叠”体现在两层 details 上。 */
const SECTIONS_HTML =
  '<section class="output-wrap">' +
    '<div class="output-head">' +
      '<span class="output-title">输出内容</span>' +
      '<button class="small ghost" type="button" data-f="exportOutput">导出输出（.md）</button>' +
    '</div>' +
    OUTPUT_SECTIONS.map(([t, body]) =>
      '<section class="sect out-sect"><div class="out-title">' + t + '</div>' +
      '<div class="sect-body">' + body + '</div></section>').join("") +
  '</section>' +
  '<details class="proc-wrap">' +
    '<summary>过程与依据（点击展开：任务理解 / 联网检索 / 事实底座 / 时间线 / 风险审校 / 信源分级 / 日志与人工审核）</summary>' +
    PROCESS_SECTIONS.map(([t, body]) =>
      '<section class="sect"><details><summary>' + t + '</summary>' +
      '<div class="sect-body">' + body + '</div></details></section>').join("") +
  '</details>';

/* 刷新回放时使用：把 msg.progress 还原成可折叠的“查看执行过程”，
 * 并把进度条标记为完成/中断。node.list 会被替换为 details 内的列表。 */
function renderProgressHistory(node, msg) {
  const items = msg.progress || [];
  const ok = msg.status === "done";
  node.progress.classList.add(ok ? "done" : "error");
  node.title.textContent = ok
    ? "执行完成" + (items.length ? " · " + items.length + " 个步骤" : "")
    : (msg.status === "stopped" ? "执行已停止" : "执行中断");
  if (items.length) {
    const d = document.createElement("details");
    d.appendChild(el("summary", "", "查看执行过程"));
    const ol = el("ol", "progress-list");
    items.forEach((p) => {
      const li = el("li", p.cls || "", p.label);
      if (p.title) li.title = p.title;
      ol.appendChild(li);
    });
    d.appendChild(ol);
    node.list.replaceWith(d);
    node.list = ol;
  }
}

/* 渲染助手消息底部操作条：重新运行、复制摘要、复制 JSON。
 * “重新运行”会向上找到最近一条 user 消息的原文再跑一次。 */
function renderAssistantActions(node, msg, session) {
  node.actions.innerHTML = "";
  if (msg.status === "running") return;

  const rerun = el("button", "ghost small", "重新运行");
  rerun.addEventListener("click", () => {
    const s = session || activeSession();
    if (!s) return;
    const idx = s.messages.findIndex((m) => m.id === msg.id);
    let text = "";
    for (let i = idx - 1; i >= 0; i -= 1) {
      if (s.messages[i].role === "user") { text = s.messages[i].text; break; }
    }
    if (!text) return;
    runTask(text, s);
  });
  node.actions.appendChild(rerun);

  if (msg.event) {
    const c1 = el("button", "ghost small", "复制摘要");
    c1.addEventListener("click", () => copyText(digest(msg.event)));
    const c2 = el("button", "ghost small", "复制 JSON");
    c2.addEventListener("click", () => copyText(JSON.stringify(msg.event, null, 2)));
    node.actions.appendChild(c1);
    node.actions.appendChild(c2);
  }
}

/* ------------------------------------------------------------------ 渲染器 */
/* 渲染器总入口：把一次运行的完整 event 负载填进结果区。
 * 先用 meta 一行展示 标题/状态/事件 ID/耗时/provider/修订轮数，
 * 再按需显示“需补充资料”，最后依次调用各分区渲染函数
 * （每个渲染函数通过 q(root, "data-f 名") 拿到自己的容器，互不干扰）。 */
function renderResultInto(root, ev) {
  const plan = ev.plan || {};
  const final = ev.final || {};
  const title = plan.event_name || final.title || "共识图传播包";

  const meta = q(root, "resultMeta");
  meta.innerHTML = "";
  const addBadge = (t) => meta.appendChild(el("span", "badge-dark", t));
  addBadge(esc(title));
  addBadge("状态：" + esc(ev.status));
  addBadge("事件 ID：" + esc(ev.event_id));
  addBadge("生成：" + esc(ev.updated_time));
  if (ev.runtime_ms != null) addBadge("耗时：" + Math.round(ev.runtime_ms) + " ms");
  addBadge("provider：" + esc(ev.llm_provider));
  if (ev.revision_count) addBadge("自动修订轮数：" + esc(ev.revision_count));

  const clarify = q(root, "clarify");
  if (clarify) {
    if (ev.need_clarification) {
      clarify.classList.remove("hidden");
      const ul = q(root, "clarifyList");
      ul.innerHTML = "";
      (ev.clarification_questions || []).forEach((x) => ul.appendChild(el("li", "", x)));
    } else {
      clarify.classList.add("hidden");
    }
  }

  renderTaskUnderstanding(q(root, "taskUnderstanding"), plan);
  renderSearch(q(root, "searchBlock"), ev);
  renderCoverage(q(root, "coverageStrip"), ev.coverage || {});
  renderFacts(q(root, "factTable"), ev.claims || []);
  renderTimeline(q(root, "timelineBlock"), ev.packages && ev.packages.timeline, (ev.event_model || {}).timeline);
  renderAudiences(q(root, "audienceTabs"), q(root, "audienceContent"), (ev.packages || {}).audience_cards || []);
  renderPackages(q(root, "packagesBlock"), ev.packages || {});
  renderRisk(q(root, "riskBlock"), ev);
  renderSources(q(root, "sourceTable"), ev.sources || []);
  renderReviewItems(q(root, "reviewItems"), ev);
  const logs = q(root, "logsBlock");
  if (logs) logs.textContent = (ev.logs || []).join("\n");
}

/* 渲染“任务理解与执行计划”：6 格信息卡 + 执行步骤 + 风险点。 */
function renderTaskUnderstanding(box, plan) {
  if (!box) return;
  box.innerHTML = "";
  const grid = el("div", "plan-grid");
  const cells = [
    ["事件", plan.event_name || "-"],
    ["类型", plan.event_type || "-"],
    ["传播目标", plan.user_goal || "-"],
    ["受众", (plan.target_audiences || []).join("、") || "-"],
    ["平台", (plan.platforms || []).join("、") || "多平台"],
    ["交付物", (plan.deliverables || []).join("、") || "-"],
  ];
  cells.forEach(([k, v]) => {
    const c = el("div", "cell");
    c.appendChild(el("b", "", k));
    c.appendChild(el("span", "", v));
    grid.appendChild(c);
  });
  box.appendChild(grid);
  const steps = plan.execution_steps || [];
  if (steps.length) {
    const ol = el("ol", "ol");
    steps.forEach((s) => ol.appendChild(el("li", "", s)));
    box.appendChild(ol);
  }
  const risks = plan.risk_points || [];
  if (risks.length) box.appendChild(el("p", "hint", "风险点：" + risks.join("；")));
}

/* 渲染联网检索过程：是否调用、渠道、查询词、命中候选及来源先验等级。
 * 检索无结果时明确提示“已转入补充资料追问，不编造内容”。 */
function renderSearch(box, ev) {
  if (!box) return;
  box.innerHTML = "";
  const provider = ev.search_provider || (cfg && cfg.search_provider) || "";
  const state = ev.search_used
    ? "已调用联网检索工具"
    : (ev.search_enabled ? "本次未触发（已有用户资料）" : "未启用联网检索");
  box.appendChild(el("p", "hint", state + (provider ? " ｜ 渠道：" + provider : "")
    + (ev.search_note ? " ｜ " + ev.search_note : "")));

  const queries = ev.search_queries || [];
  if (queries.length) {
    const qbox = el("div");
    queries.forEach((x) => qbox.appendChild(el("span", "search-query", x)));
    box.appendChild(qbox);
  }

  const hits = ev.search_results || [];
  if (!hits.length) {
    if (ev.search_used) {
      box.appendChild(el("p", "hint", "检索未获得可用资料 → Agent 已转入“补充资料”追问，不编造内容。"));
    }
    return;
  }
  const badge = el("div", "coverage-strip");
  badge.appendChild(el("span", "coverage", "命中候选来源 " + hits.length + " 条"));
  const netCount = finalSearchNetworkCount(ev);
  if (netCount) badge.appendChild(el("span", "coverage", "进入来源池 " + netCount + " 条"));
  box.appendChild(badge);

  hits.slice(0, 12).forEach((h, i) => {
    const d = el("div", "search-hit");
    d.appendChild(el("div", "t", (i + 1) + ". " + (h.title || "(无标题)")));
    d.appendChild(el("div", "u", h.url || ""));
    const meta = el("div", "s");
    meta.textContent = "等级先验：" + (h.level_hint || "-") + " ｜ 来源：" + (h.source_name || "-")
      + (h.published_time ? " ｜ " + h.published_time : "")
      + (h.query ? " ｜ 查询：" + h.query : "")
      + (h.simulated ? " ｜（离线模拟结果）" : "");
    d.appendChild(meta);
    if (h.snippet) d.appendChild(el("div", "s", h.snippet.slice(0, 200)));
    if (h.content) d.appendChild(el("div", "s", "正文已抓取：" + h.content.slice(0, 160) + "……"));
    box.appendChild(d);
  });
}

/* 从 final.search.network_source_count 取最终进入来源池的条数（没有则 0）。 */
function finalSearchNetworkCount(ev) {
  const f = ev.final || {};
  return (f.search && f.search.network_source_count) || 0;
}

/* 渲染覆盖率指标条：来源覆盖率、未核实、泄漏、拦截率。百分比由 0~1 小数换算。 */
function renderCoverage(box, cov) {
  if (!box) return;
  box.innerHTML = "";
  const pct = (v) => Math.round((v || 0) * 100) + "%";
  const items = [
    ["来源覆盖率", pct(cov.coverage_rate), (cov.sourced_claims) + "/" + (cov.total_claims)],
    ["未核实信息", cov.unverified_claims != null ? cov.unverified_claims : 0, ""],
    ["泄漏", cov.leaked_claims != null ? cov.leaked_claims : 0, ""],
    ["拦截率", pct(cov.interception_rate), ""],
  ];
  items.forEach(([k, v, extra]) => {
    const c = el("span", "coverage");
    c.appendChild(el("b", "", k + " " + v));
    if (extra) c.appendChild(document.createTextNode("（" + extra + "）"));
    box.appendChild(c);
  });
}

/* 事实状态 → 规范化徽标。
   注意：绝不能把模型的自由文本直接拼进 class（如 "st-" + "A基本确认；B待核实"），
   否则 class 与 CSS 不匹配 → 徽标退化为纯文字，出现“白字白底”不可见。 */
const CANON_STATUSES = ["不应传播", "存在争议", "待核实", "基本确认", "已确认"]; // 保守优先
const LEVEL_TO_STATUS = { A: "已确认", B: "基本确认", C: "待核实", D: "不应传播" };

/* 把任意自由文本归一成 5 个规范状态之一，供 CSS class 使用；
 * 找不到时按等级字母 A/B/C/D 兜底映射，仍无匹配则返回空串。 */
function canonicalStatus(raw) {
  const text = String(raw == null ? "" : raw);
  const hit = CANON_STATUSES.find((s) => text.includes(s));
  if (hit) return hit;
  return LEVEL_TO_STATUS[text.trim().toUpperCase()] || "";
}

/* 生成状态小徽标：显示文字可与规范状态不同（例如信源表显示 A/B/C/D），
 * class 始终用规范状态，保证配色稳定；原始状态放入 title 悬浮提示。 */
function statusBadge(raw, displayText) {
  const rawText = String(raw == null ? "" : raw).trim();
  const canon = canonicalStatus(rawText);
  const text = String(displayText == null ? (canon || rawText || "-") : (displayText || "-")).trim();
  const span = el("span", "st-badge " + (canon ? "st-" + canon : "st-unknown"), text);
  if (rawText && rawText !== text) span.title = "原始状态：" + rawText;
  return span;
}

/* 渲染事实与证据表：编号 / 主张 / 状态徽标 / 置信度 / 证据来源 / 是否需人工审核 / 推荐表述。 */
function renderFacts(box, claims) {
  if (!box) return;
  box.innerHTML = "";
  if (!claims.length) { box.appendChild(el("p", "hint", "（无事实主张）")); return; }
  const t = el("table");
  const tr = el("tr");
  ["编号", "事实主张", "状态", "置信度", "来源", "人工审核", "推荐表述"].forEach((h) => tr.appendChild(el("th", "", h)));
  t.appendChild(el("thead")).appendChild(tr);
  const tb = el("tbody");
  claims.forEach((c) => {
    const r = el("tr");
    r.appendChild(el("td", "", c.claim_id || ""));
    r.appendChild(el("td", "", c.claim || ""));
    const st = el("td");
    st.appendChild(statusBadge(c.status));
    r.appendChild(st);
    r.appendChild(el("td", "", c.confidence != null ? Math.round(c.confidence * 100) + "%" : "-"));
    r.appendChild(el("td", "", (c.evidence || []).map((e) => e.source_id).join("、") || "-"));
    r.appendChild(el("td", "", c.need_human_review ? "⚠ 是" : "否"));
    r.appendChild(el("td", "", c.safe_expression || "-"));
    tb.appendChild(r);
  });
  t.appendChild(tb);
  box.appendChild(t);
}

/* 渲染事件时间线：优先用 packages.timeline，缺失则退回 event_model.timeline；
 * 争议/不应传播的条目加 .rumor 样式以示警示。 */
function renderTimeline(box, tl, fallbackItems) {
  if (!box) return;
  box.innerHTML = "";
  const items = (tl && tl.items) || fallbackItems || [];
  if (!items.length) { box.appendChild(el("p", "hint", "（暂无时间线）")); return; }
  if (tl && tl.title) box.appendChild(el("h3", "", tl.title));
  const ul = el("ul", "tl");
  items.forEach((it) => {
    const canon = canonicalStatus(it.fact_status);
    const li = el("li", canon === "存在争议" || canon === "不应传播" ? "rumor" : "");
    li.appendChild(el("span", "t", it.time || ""));
    li.appendChild(document.createTextNode("　" + (it.event || "") + "　"));
    li.appendChild(statusBadge(it.fact_status));
    const sids = (it.source_ids || []).join("、");
    if (sids) li.appendChild(el("div", "tl-src", "来源：" + sids));
    ul.appendChild(li);
  });
  box.appendChild(ul);
}

/* 渲染多受众版本：上方生成 tab 按钮，下方展示当前选中的标题与正文；
 * 点击 tab 只切换内容，不重绘整块结果。 */
function renderAudiences(tabs, content, cards) {
  if (!tabs || !content) return;
  tabs.innerHTML = "";
  content.innerHTML = "";
  if (!cards || !cards.length) { content.appendChild(el("p", "hint", "（无受众版本）")); return; }
  cards.forEach((card, i) => {
    const b = el("button", "tab" + (i === 0 ? " on" : ""), card.audience || ("受众" + (i + 1)));
    b.addEventListener("click", () => {
      tabs.querySelectorAll(".tab").forEach((x) => x.classList.remove("on"));
      b.classList.add("on");
      showAudience(card);
    });
    tabs.appendChild(b);
  });
  showAudience(cards[0]);

  function showAudience(card) {
    content.innerHTML = "";
    content.appendChild(el("h4", "", card.headline || ""));
    content.appendChild(el("div", "aud-body", card.body || ""));
  }
}

/* 渲染可视化传播包网格：事件卡 / 短视频脚本（含分镜）/ 社交文案（含 FAQ）/ 设计指引。
 * 每个子块都做了空值守卫，缺字段时整块不出现。 */
function renderPackages(box, pkgs) {
  if (!box) return;
  box.innerHTML = "";
  const grid = el("div", "pkg-grid");
  const ec = pkgs.event_card || {};
  if (ec.title) {
    const p = el("div", "pkg");
    p.appendChild(el("h4", "", "📇 " + ec.title));
    addField(p, "核心信息", ec.core_message);
    addListField(p, "已确认", ec.confirmed);
    addListField(p, "未确认 / 待核实", ec.unconfirmed, "⚠ ");
    addListField(p, "受影响主体", ec.affected);
    addListField(p, "行动建议", ec.actions);
    addField(p, "来源与更新时间", ec.sources_note || ec.updated_time);
    grid.appendChild(p);
  }
  (pkgs.video_scripts || []).forEach((vs, i) => {
    const p = el("div", "pkg");
    const shots = normalizeShots(vs);
    p.appendChild(el("h4", "", "🎬 短视频脚本 " + (i + 1) + "：" + (vs.title || "")
      + (shots.length ? "（" + shots.length + " 个分镜）" : "")));
    addField(p, "开场钩子", vs.hook);
    addField(p, "旁白", vs.voiceover);
    if (shots.length) {
      shots.forEach((s, j) => {
        const d = el("div", "shot", "");
        d.textContent = "镜头" + (s.shot != null ? s.shot : j + 1) + "：" + (s.content || "")
          + (s.subtitle ? "（字幕：" + s.subtitle + "）" : "")
          + (s.needs_label ? " ｜ 标签：" + s.needs_label : "");
        p.appendChild(d);
      });
    } else {
      p.appendChild(el("div", "shot empty", "（本脚本暂无分镜内容，可重新生成或手动补充）"));
    }
    const onScreen = (vs.on_screen_text || []).map((t) => (typeof t === "string" ? t : (t.text || t.content || ""))).filter(Boolean);
    addField(p, "屏幕字幕", onScreen.join("；"));
    addField(p, "来源呈现", (vs.source_display_plan || []).join("；"));
    grid.appendChild(p);
  });
  const sp = pkgs.social_post || {};
  const faq = normalizeFaq(sp.faq || sp.faqs || sp.qa || sp["问答"]);
  if (sp.title || sp.body || faq.length) {
    const p = el("div", "pkg");
    p.appendChild(el("h4", "", "📱 社交文案"));
    addField(p, "标题", sp.title);
    addField(p, "正文", sp.body);
    if (faq.length) {
      const f = el("div", "field");
      f.appendChild(el("b", "", "高频问答："));
      faq.forEach((item) => {
        const qa = el("div", "qa");
        qa.appendChild(el("div", "q", "Q：" + item.q));
        qa.appendChild(el("div", "a", "A：" + item.answer));
        f.appendChild(qa);
      });
      p.appendChild(f);
    } else {
      p.appendChild(el("div", "field empty", "（暂无高频问答）"));
    }
    grid.appendChild(p);
  }
  const dg = pkgs.design_guidance || {};
  if (dg.color_meaning || dg.layout) {
    const p = el("div", "pkg");
    p.appendChild(el("h4", "", "🎨 设计指引"));
    addField(p, "颜色语义", dg.color_meaning);
    addField(p, "版式", dg.layout);
    addField(p, "强调", dg.highlight);
    addField(p, "无障碍", dg.accessibility);
    grid.appendChild(p);
  }
  box.appendChild(grid);

  function addField(p, k, v) {
    if (!v) return;
    const f = el("div", "field");
    f.appendChild(el("b", "", k + "："));
    f.appendChild(document.createTextNode(v));
    p.appendChild(f);
  }
  function addListField(p, k, arr, prefix) {
    if (!arr || !arr.length) return;
    const f = el("div", "field");
    f.appendChild(el("b", "", k + "："));
    f.appendChild(document.createTextNode((prefix || "") + arr.join("；")));
    p.appendChild(f);
  }
}

/* 渲染风险审校：结论 / 等级 / 覆盖率等指标条 + 结论文字 + 逐条问题。 */
function renderRisk(box, ev) {
  if (!box) return;
  box.innerHTML = "";
  const risk = ev.risk_report || {};
  const cov = ev.coverage || {};
  const items = [
    ["审校结论", risk.verdict || "-"],
    ["风险等级", risk.risk_level || "-"],
    ["来源覆盖率", Math.round((cov.coverage_rate || 0) * 100) + "%"],
    ["未核实信息", String(cov.unverified_claims != null ? cov.unverified_claims : 0) + " 条"],
    ["泄漏", String(cov.leaked_claims != null ? cov.leaked_claims : 0) + " 条"],
    ["拦截率", Math.round((cov.interception_rate || 0) * 100) + "%"],
  ];
  const strip = el("div", "coverage-strip");
  items.forEach(([k, v]) => {
    const c = el("span", "coverage");
    c.appendChild(el("b", "", k + " " + v));
    strip.appendChild(c);
  });
  box.appendChild(strip);
  if (risk.conclusion) box.appendChild(el("p", "", risk.conclusion));
  (risk.issues || []).forEach((iss) => {
    const p = el("p", "hint", "");
    p.textContent = "⚠ [" + (iss.category || "") + "] " + (iss.detail || "") + (iss.location ? "（" + iss.location + "）" : "");
    box.appendChild(p);
  });
}

/* 渲染信源分级表：编号 / 标题 / 类型 / 等级徽标 / 发布者 / 时间 / 摘要与可能偏差。 */
function renderSources(box, sources) {
  if (!box) return;
  box.innerHTML = "";
  if (!sources.length) { box.appendChild(el("p", "hint", "（无来源记录）")); return; }
  const t = el("table");
  const head = el("tr");
  ["编号", "标题", "类型", "等级", "发布者", "时间", "摘要 / 偏差"].forEach((h) => head.appendChild(el("th", "", h)));
  t.appendChild(el("thead")).appendChild(head);
  const tb = el("tbody");
  sources.forEach((s) => {
    const r = el("tr");
    r.appendChild(el("td", "", s.source_id || ""));
    r.appendChild(el("td", "", s.source_title || ""));
    r.appendChild(el("td", "", s.source_type || ""));
    const lv = el("td");
    // 徽标文字显示等级字母（A/B/C/D），颜色/类名按等级对应的规范状态映射
    lv.appendChild(statusBadge(
      LEVEL_TO_STATUS[String(s.credibility_level || "").toUpperCase()] || "待核实",
      s.credibility_level || "-"
    ));
    r.appendChild(lv);
    r.appendChild(el("td", "", s.publisher || ""));
    r.appendChild(el("td", "", s.publish_time || ""));
    r.appendChild(el("td", "", (s.content_summary || "") + (s.possible_bias ? " ｜偏差：" + s.possible_bias : "")));
    tb.appendChild(r);
  });
  t.appendChild(tb);
  box.appendChild(t);
}

/* 渲染“人工审核事项”与“补充问题”；若后端给出发布决策也一并显示。 */
function renderReviewItems(box, ev) {
  if (!box) return;
  box.innerHTML = "";
  const final = ev.final || {};
  const items = final.human_review_items || (ev.risk_report || {}).human_review_items || [];
  if (ev.review_decision) box.appendChild(el("p", "", "发布决策：" + esc(ev.review_decision)));
  if (items.length) {
    const ul = el("ul");
    items.forEach((h) => ul.appendChild(el("li", "", h)));
    box.appendChild(el("b", "", "人工审核事项"));
    box.appendChild(ul);
  }
  if (ev.need_clarification && ev.clarification_questions && ev.clarification_questions.length) {
    const ul = el("ul");
    ev.clarification_questions.forEach((x) => ul.appendChild(el("li", "", x)));
    box.appendChild(el("b", "", "补充问题"));
    box.appendChild(ul);
  }
}

/* ------------------------------------------------------------------ 输出内容（传播文案生成 + 可视化传播包） */
/* 把「传播文案生成 + 可视化传播包」拼成 Markdown 片段；
 * 导出文件与“复制摘要”共用这段逻辑，保证两条路径内容一致。 */
function outputSectionsMd(ev) {
  const pkgs = ev.packages || {};
  const lines = [];
  lines.push("## 传播文案生成（" + ((pkgs.audience_cards || []).length) + " 版）");
  (pkgs.audience_cards || []).forEach((card) => {
    lines.push("");
    lines.push("### " + (card.audience || "受众"));
    if (card.headline) lines.push("**推荐标题**：" + card.headline);
    if (card.body) lines.push("", card.body);
  });
  lines.push("");
  lines.push("## 可视化传播包");
  const ec = pkgs.event_card || {};
  if (ec.title) {
    lines.push("", "### " + ec.title);
    if (ec.core_message) lines.push("- 核心信息：" + ec.core_message);
    (ec.confirmed || []).forEach((x) => lines.push("- 已确认：" + x));
    (ec.unconfirmed || []).forEach((x) => lines.push("- 待核实：" + x));
    (ec.actions || []).forEach((x) => lines.push("- 行动建议：" + x));
  }
  (pkgs.video_scripts || []).forEach((vs, i) => {
    const shots = normalizeShots(vs);
    lines.push("", "### 短视频脚本 " + (i + 1) + "：" + (vs.title || "") + (shots.length ? "（" + shots.length + " 个分镜）" : ""));
    if (vs.hook) lines.push("- 开场钩子：" + vs.hook);
    if (vs.voiceover) lines.push("- 旁白：" + vs.voiceover);
    shots.forEach((s) => {
      lines.push("  - 镜头" + s.shot + "：" + s.content + (s.subtitle ? "（字幕：" + s.subtitle + "）" : ""));
    });
    (vs.on_screen_text || []).forEach((t) => {
      const text = typeof t === "string" ? t : (t.text || t.content || "");
      const time = typeof t === "string" ? "" : (t.time || "");
      if (text) lines.push("  - 字幕" + (time ? "（" + time + "）" : "") + "：" + text);
    });
  });
  const sp = pkgs.social_post || {};
  const faq = normalizeFaq(sp.faq || sp.faqs || sp.qa || sp["问答"]);
  if (sp.title || sp.body || faq.length) {
    lines.push("", "### 社交文案");
    if (sp.title) lines.push("- 标题：" + sp.title);
    if (sp.body) lines.push("- 正文：" + sp.body);
    faq.forEach((f) => lines.push("- Q：" + f.q + "　A：" + f.answer));
  }
  return lines.join("\n");
}

/* 生成「仅输出内容」的 Markdown 全文：
 * 标题 + 基础信息 + outputSectionsMd，末尾附一句说明，
 * 告诉读者过程材料（事实/时间线/风险/信源）在界面「过程与依据」里。 */
function outputDigest(ev) {
  const plan = ev.plan || {};
  const lines = [];
  lines.push("# " + (plan.event_name || (ev.final || {}).title || "共识图输出内容") + " · 输出内容");
  lines.push("");
  lines.push("- 事件 ID：" + esc(ev.event_id) + "　状态：" + esc(ev.status));
  if (plan.user_goal) lines.push("- 传播目标：" + plan.user_goal);
  if ((plan.target_audiences || []).length) lines.push("- 目标受众：" + plan.target_audiences.join("、"));
  lines.push("");
  lines.push(outputSectionsMd(ev));
  lines.push("");
  lines.push("---");
  lines.push("> 本文件仅包含输出内容（传播文案生成 / 可视化传播包）。"
    + "事实与证据、时间线、风险审校、信源分级等过程材料请在界面「过程与依据」中展开查看。");
  return lines.join("\n");
}

/* 绑定「导出输出（.md）」按钮：把 Markdown 包成 Blob → 生成临时 <a download>
 * 并程序化点击 → 移除节点 → 延时 revokeObjectURL 释放内存。 */
function bindOutputExport(root, msg) {
  const btn = q(root, "exportOutput");
  if (!btn) return;
  btn.addEventListener("click", () => {
    const ev = msg.event || {};
    const md = outputDigest(ev);
    try {
      const blob = new Blob([md], { type: "text/markdown;charset=utf-8" });
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = (ev.event_id || "output") + "_output.md";
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(a.href), 4000);
      toast("已导出输出内容（.md）");
    } catch (e) {
      toast("导出失败：" + e.message);
    }
  });
}

/* ------------------------------------------------------------------ 反馈回路 */
/* 绑定结果区里的反馈表单（位于“七、执行日志与人工审核事项”内）：
 *  - 提交：POST /api/events/{id}/feedback，前端用正则粗判是否疑似误导信息；
 *  - 查看：GET 同路径，逐条渲染评论与更新建议。
 * 若消息没有 event_id，则禁用提交按钮。 */
function bindFeedback(root, msg) {
  const btn = q(root, "fbBtn");
  const load = q(root, "fbLoad");
  const input = q(root, "fbComment");
  const list = q(root, "fbList");
  if (!btn || !list) return;
  const eventId = msg.event && msg.event.event_id;
  if (!eventId) { btn.disabled = true; return; }

  async function refresh() {
    try {
      const rows = await fetch("/api/events/" + encodeURIComponent(eventId) + "/feedback").then((r) => r.json());
      list.innerHTML = "";
      if (!rows.length) { list.appendChild(el("div", "muted-note", "暂无反馈")); return; }
      rows.forEach((f) => {
        const d = el("div", "fb-item");
        d.appendChild(el("span", "", f.comment || ""));
        if (f.misinformation) d.appendChild(el("span", "m", "　疑似误导信息"));
        if (f.suggested_update) d.appendChild(el("div", "", "更新建议：" + f.suggested_update));
        list.appendChild(d);
      });
    } catch (e) {
      list.appendChild(el("div", "muted-note", "反馈读取失败：" + e.message));
    }
  }

  btn.addEventListener("click", async () => {
    const comment = (input.value || "").trim();
    if (!comment) { input.focus(); return; }
    btn.disabled = true;
    try {
      const resp = await fetch("/api/events/" + encodeURIComponent(eventId) + "/feedback", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ comment, misinformation: /(谣言|假的|不实|造假)/.test(comment) }),
      });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      input.value = "";
      await refresh();
      toast("反馈已提交");
    } catch (e) {
      toast("反馈提交失败：" + e.message);
    } finally {
      btn.disabled = false;
    }
  });
  if (load) load.addEventListener("click", refresh);
}

/* ------------------------------------------------------------------ 运行入口 */
/* 从输入区收集运行选项并立即持久化：
 * 受众/平台按中英文逗号、分号拆分；资料按行拆分；两个开关取 checked。 */
function collectOptions() {
  const split = (v) => (v || "").split(/[,，、;；]/).map((s) => s.trim()).filter(Boolean);
  const opts = {
    audiences: split($("audienceInput").value),
    platforms: split($("platformInput").value),
    materials: ($("materialInput").value || "").split(/\r?\n/).map((s) => s.trim()).filter(Boolean),
    enable_search: $("searchToggle").checked,
    use_case_materials: $("useCaseToggle").checked,
  };
  saveOpts(opts);
  return opts;
}
/* 初始化时把上次保存的选项回填到输入区与开关（只在字段存在时覆盖）。 */
function applyOptions() {
  const o = loadOpts();
  if (o.audiences) $("audienceInput").value = (o.audiences || []).join(", ");
  if (o.platforms) $("platformInput").value = (o.platforms || []).join(", ");
  if (o.materials) $("materialInput").value = (o.materials || []).join("\n");
  if (typeof o.enable_search === "boolean") $("searchToggle").checked = o.enable_search;
  if (typeof o.use_case_materials === "boolean") $("useCaseToggle").checked = o.use_case_materials;
}

/* 切换“忙碌”态：禁用发送与高级选项，并显示/隐藏“停止”按钮。 */
function setBusy(busy) {
  $("runBtn").disabled = busy;
  $("stopBtn").classList.toggle("hidden", !busy);
  $("advToggle").disabled = busy;
}

/* 发送入口（按钮 / Enter 都走这里）：校验非空、防重复提交、
 * 清空输入框并自适应高度，然后确保有会话再调用 runTask。 */
async function send() {
  const input = $("taskInput");
  const text = (input.value || "").trim();
  if (!text) { input.focus(); return; }
  if (streaming) { toast("当前任务仍在执行，请先点击“停止”或等待完成"); return; }
  input.value = "";
  autoGrow(input);
  const s = activeSession() || newSession();
  await runTask(text, s);
}

/* 执行一次完整任务：写入消息 → 发起 SSE → 逐帧处理 → 收尾渲染。
 * assistant 消息先以 status="running" 持久化；若页面刷新，loadSessions 会把它标成 stopped。 */
async function runTask(text, session) {
  const s = session || activeSession();
  if (!s) return;
  // 1) 记录用户消息（附带本次选项快照）与助手占位消息
  s.messages.push({ id: uid("u"), role: "user", text, opts: collectOptions(), ts: Date.now() });
  if (!s.title || s.title === "新对话") s.title = text.slice(0, 24);
  const am = { id: uid("a"), role: "assistant", ts: Date.now(), status: "running", progress: [], event: null, error: "" };
  s.messages.push(am);
  s.updatedAt = Date.now();
  saveSessions();
  renderSessions();
  renderMessages();

  // 2) 定位刚渲染出的助手消息 DOM，后续 SSE 事件只增量更新它，避免整页重绘
  const node = (function () {
    const row = document.querySelector('.msg[data-mid="' + am.id + '"]');
    if (!row) return null;
    return {
      row,
      bubble: row.querySelector(".bubble"),
      progress: row.querySelector(".progress"),
      list: row.querySelector(".progress-list"),
      log: row.querySelector(".progress-log"),
      title: row.querySelector(".progress-head span:last-child"),
      err: row.querySelector(".status-note.error"),
      result: row.querySelector(".result"),
      actions: row.querySelector(".msg-actions"),
      rendered: false,
      collapsed: false,
    };
  })();

  // 3) 进入“运行中”状态：禁用按钮、准备可中断的 AbortController
  streaming = true;
  setBusy(true);
  ctl = new AbortController();
  toast("运行中……");
  setSub("总控图执行中：理解意图 → 规划 → 采集 → 核查 → 建模 → 叙事 → 可视化 → 审校");
  if (node) addProgress(node, am, "总控图启动：理解意图 → 规划 → 采集 → 核查 → 建模 → 叙事 → 可视化 → 审校", "active");

  // 4) 组装请求体（取倒数第二条，即刚写入的 user 消息所带的选项快照）
  const opts = s.messages[s.messages.length - 2].opts || {};
  const payload = {
    event_request: text,
    audiences: opts.audiences || [],
    platforms: opts.platforms || [],
    source_materials: opts.materials || [],
    demo_case: "",
    enable_search: opts.enable_search !== false,
    use_case_materials: opts.use_case_materials !== false,
  };

  try {
    // 5) 发起 SSE 请求：POST + JSON 体，signal 让“停止”按钮能中断读取
    const resp = await fetch("/api/events/run/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal: ctl.signal,
    });
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    // 6) 手动按 SSE 协议解析：以空行 "\n\n" 分帧，取 data: 行后 JSON.parse。
    //    TextDecoder 用 stream 模式，避免多字节中文被网络分片截断。
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf("\n\n")) >= 0) {
        // 取出一帧，剩余部分留到下次读取；一帧只处理第一条 data: 行
        const frame = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        const line = frame.split("\n").find((l) => l.startsWith("data:"));
        // line.slice(5) 去掉 "data:" 前缀
        if (line) handleEvent(JSON.parse(line.slice(5).trim()), s, am, node);
      }
    }
    // 流正常结束却没收到 result/error：按完成处理
    if (am.status === "running") am.status = "done";
  } catch (e) {
    // 7) 区分“用户点击停止”（AbortError）与真实失败
    if (e && e.name === "AbortError") {
      am.status = "stopped";
      am.error = "已手动停止（后台任务可能仍在执行）。";
    } else {
      am.status = "error";
      am.error = "执行失败：" + (e && e.message ? e.message : String(e));
    }
    console.error(e);
  } finally {
    // 8) 无论成功/失败/中断都要复位状态、落盘并收尾渲染
    streaming = false;
    ctl = null;
    setBusy(false);
    s.updatedAt = Date.now();
    saveSessions();
    renderSessions();
    if (node && node.row.isConnected) finalizeAssistant(node, am);
    if (am.event) toast("已完成 · event_id=" + am.event.event_id);
    else if (am.status !== "done") toast(am.error || "已结束");
    setSub("描述公共事件与传播目标，Agent 会按总控图逐步执行");
  }
}

/* 向进度列表追加一条，同时写入 msg.progress（用于刷新后回放）。
 * scrollIntoView 保证长列表时始终能看到最新一步。 */
function addProgress(node, msg, label, cls) {
  if (!node || !node.list) return null;
  const li = el("li", cls || "", label);
  node.list.appendChild(li);
  li.scrollIntoView({ block: "nearest" });
  if (msg) msg.progress.push({ label, cls: cls || "", title: "" });
  return li;
}

/* SSE 事件分发器：ev 是后端推送的单帧 JSON，type 决定更新哪块 UI。
 *  - start  显示 event_id / provider / 检索渠道
 *  - node   追加工作流节点；revision 标 loop（自动修订回路），finalize 标 done
 *  - log    追加一行日志并清除 active 高亮
 *  - result 保存完整 event，标记完成并立即渲染
 *  - error  记录失败；若仍带 event 也尽量渲染
 * node 可能已从 DOM 移除（用户切走会话），此时只写 msg.progress 等待回放。 */
function handleEvent(ev, session, msg, node) {
  // connected：本次消息的 DOM 是否仍在页面上，决定要不要直接操作界面
  const connected = node && node.row && node.row.isConnected;
  if (ev.type === "start") {
    if (connected && node.title) node.title.textContent = "Agent 正在执行…";
    toast("event_id=" + ev.event_id + " · provider=" + ev.provider
      + (ev.search_provider ? " · 检索=" + ev.search_provider : ""));
  } else if (ev.type === "node") {
    // node：进入某个工作流节点；同一时刻只保留一个 active 高亮
    const label = ev.label || NODE_SHORT[ev.node] || ev.node;
    if (connected) {
      node.list.querySelectorAll("li.active").forEach((x) => x.classList.remove("active"));
      // revision → loop（自动修订回路），finalize → done（汇总收尾），其余 active
      const cls = ev.node === "revision" ? "loop" : ev.node === "finalize" ? "done" : "active";
      const li = addProgress(node, msg, label, cls);
      const s = ev.update && ev.update.status;
      if (s) {
        li.title = s;
        if (msg.progress.length) msg.progress[msg.progress.length - 1].title = s;
      }
    } else {
      msg.progress.push({ label, cls: ev.node === "revision" ? "loop" : ev.node === "finalize" ? "done" : "active", title: "" });
    }
  } else if (ev.type === "log") {
    // log：零散日志行；出现日志说明当前节点已跑完，顺手清掉 active 高亮
    if (connected) {
      const li = el("li", "done", ev.message);
      node.list.appendChild(li);
      node.list.querySelectorAll("li.active").forEach((x) => x.classList.remove("active"));
    }
    msg.progress.push({ label: ev.message, cls: "done", title: "" });
  } else if (ev.type === "result") {
    // result：最终产物；先把完整 event 存进消息（持久化），再收尾渲染
    msg.event = ev.event;
    msg.status = "done";
    if (connected) finalizeAssistant(node, msg);
  } else if (ev.type === "error") {
    // error：失败帧；若后端仍附带 event，则尽量把已有结果渲染出来
    msg.error = "执行失败：" + esc(ev.message || "未知错误");
    msg.status = "error";
    if (ev.event) msg.event = ev.event;
    if (connected) finalizeAssistant(node, msg);
  }
}

/* 收尾渲染：更新进度条状态文字 → 把执行过程折叠进 details →
 * 显示错误 → 只渲染一次结果区（node.rendered 去重）→ 刷新操作按钮。 */
function finalizeAssistant(node, msg) {
  if (!node || !node.row || !node.row.isConnected) return;
  const ok = msg.status === "done";
  node.progress.classList.toggle("done", ok);
  node.progress.classList.toggle("error", !ok);
  node.title.textContent = ok
    ? "执行完成" + (msg.event && msg.event.runtime_ms != null ? " · " + Math.round(msg.event.runtime_ms) + " ms" : "")
    : (msg.status === "stopped" ? "执行已停止" : "执行中断");

  if (!node.collapsed && node.list.children.length) {
    node.collapsed = true;
    const d = document.createElement("details");
    d.appendChild(el("summary", "", "查看执行过程（" + node.list.children.length + " 步）"));
    node.list.replaceWith(d);
    d.appendChild(node.list);
  }

  if (msg.error) { node.err.textContent = msg.error; node.err.classList.remove("hidden"); }

  if (msg.event && !node.rendered) {
    node.rendered = true;
    node.result.classList.remove("hidden");
    renderResultInto(node.result, msg.event);
    bindFeedback(node.result, msg);
  }
  renderAssistantActions(node, msg, activeSession());
  scrollToBottom();
}

/* ---------------------------------------------------------------- 剪贴板 */
/* 复制文本到剪贴板：优先用异步 Clipboard API（需安全上下文）；
 * 失败时退回隐藏 textarea + document.execCommand("copy") 的旧方案。 */
async function copyText(text) {
  const t = String(text == null ? "" : text);
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(t);
      toast("已复制到剪贴板");
      return;
    }
    throw new Error("no clipboard api");
  } catch (e) {
    try {
      const ta = document.createElement("textarea");
      ta.value = t;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
      toast("已复制到剪贴板");
    } catch (e2) {
      toast("复制失败，请手动选择文本");
    }
  }
}

/* 生成“完整摘要”Markdown（供「复制摘要」）：
 * 基础信息 + 输出内容（outputSectionsMd）+ 过程与依据（事实/时间线/信源/人工审核）。
 * 与 outputDigest 的区别：导出文件只含输出，摘要额外带上过程材料。 */
function digest(ev) {
  const plan = ev.plan || {};
  const cov = ev.coverage || {};
  const risk = ev.risk_report || {};
  const lines = [];
  lines.push("# " + (plan.event_name || (ev.final || {}).title || "共识图传播包"));
  lines.push("");
  lines.push("- 事件 ID：" + esc(ev.event_id) + "　状态：" + esc(ev.status) + "　provider：" + esc(ev.llm_provider));
  if (ev.runtime_ms != null) lines.push("- 耗时：" + Math.round(ev.runtime_ms) + " ms　自动修订：" + (ev.revision_count || 0) + " 轮");
  lines.push("- 来源覆盖率：" + Math.round((cov.coverage_rate || 0) * 100) + "%（"
    + (cov.sourced_claims != null ? cov.sourced_claims : "-") + "/" + (cov.total_claims != null ? cov.total_claims : "-") + "）"
    + "　未核实：" + esc(cov.unverified_claims != null ? cov.unverified_claims : 0)
    + "　泄漏：" + esc(cov.leaked_claims != null ? cov.leaked_claims : 0));
  if (plan.user_goal) lines.push("- 传播目标：" + plan.user_goal);
  if ((plan.target_audiences || []).length) lines.push("- 受众：" + plan.target_audiences.join("、"));
  if (risk.verdict || risk.risk_level) lines.push("- 审校结论：" + (risk.verdict || "-") + "　风险等级：" + (risk.risk_level || "-"));
  lines.push("");
  lines.push(outputSectionsMd(ev));
  lines.push("");
  lines.push("## 过程与依据（供核对，非交付输出）");
  lines.push("");
  lines.push("### 事实与证据（" + (ev.claims || []).length + " 条）");
  (ev.claims || []).forEach((c) => {
    lines.push("- [" + (c.claim_id || "-") + "] " + (c.status || "-") + " ｜ " + (c.claim || "")
      + (c.safe_expression ? "　→ 推荐表述：" + c.safe_expression : ""));
  });
  const tl = (ev.packages || {}).timeline || (ev.event_model || {}).timeline;
  const items = (tl && tl.items) || [];
  if (items.length) {
    lines.push("");
    lines.push("### 时间线（" + items.length + " 条）");
    items.forEach((it) => lines.push("- " + (it.time || "") + " " + (it.event || "") + " ｜ " + (it.fact_status || "")));
  }
  lines.push("");
  lines.push("### 信源（" + (ev.sources || []).length + " 条）");
  (ev.sources || []).forEach((s) => {
    lines.push("- [" + (s.source_id || "-") + "|" + (s.credibility_level || "-") + "] " + (s.source_title || "") + "（" + (s.publisher || "-") + "）");
  });
  const hr = (ev.final || {}).human_review_items || (ev.risk_report || {}).human_review_items || [];
  if (hr.length) {
    lines.push("");
    lines.push("### 人工审核事项");
    hr.forEach((h) => lines.push("- " + h));
  }
  return lines.join("\n");
}

/* ---------------------------------------------------------------- 初始化 */
/* 文本域自适应高度：先置 auto 再按 scrollHeight 设置，最高 190px 后出滚动条。 */
function autoGrow(ta) {
  if (!ta) return;
  ta.style.height = "auto";
  ta.style.height = Math.min(ta.scrollHeight, 190) + "px";
}

/* 页面加载时恢复侧边栏折叠状态（按 SIDE_KEY 存的值切换 class 与按钮文案）。 */
function restoreSidebar() {
  const collapsed = localStorage.getItem(SIDE_KEY) === "1";
  $("app").classList.toggle("side-collapsed", collapsed);
  $("openSidebar").classList.toggle("hidden", !collapsed);
  $("collapseSidebar").textContent = collapsed ? "» 展开" : "‹ 收起";
}

/* 左下角仅展示「系统自动检测到的当前接入 LLM 模型」与「当前接入搜索引擎」；
   密钥来源、知识库清单等细节不再占位显示，只保留为悬浮提示（title）。 */
function updateBadges() {
  const c = cfg || {};
  const llmBadge = $("llmBadge");
  if (llmBadge) {
    const model = c.llm_provider === "mock" ? "mock" : (c.llm_model || c.llm_provider || "未接入");
    llmBadge.textContent = "LLM：" + model;
    llmBadge.title = "provider=" + (c.llm_provider || "-") + (c.llm_model ? " · model=" + c.llm_model : "");
  }
  const searchBadge = $("searchBadge");
  if (searchBadge) {
    const engine = c.search_enabled === false ? "已关闭" : (c.search_provider || "未接入");
    searchBadge.textContent = "搜索：" + engine;
    searchBadge.title = "search_enabled=" + (c.search_enabled !== false)
      + (c.search_provider ? " · provider=" + c.search_provider : "");
  }
}

/* 统一绑定所有静态交互：
 *  左栏（新建/搜索/清空/侧边栏）、运行区（发送/停止/高级选项）、
 *  结果区（一键展开折叠）、输入框（自增高、Enter 发送）、移动端点空白收起抽屉。 */
function bindEvents() {
  // 左栏：新建会话、按关键词过滤
  $("newChatBtn").addEventListener("click", () => newSession());
  $("sessionFilter").addEventListener("input", renderSessions);
  $("runBtn").addEventListener("click", send);
  // 停止：中断当前 fetch，catch 中会识别为 AbortError
  $("stopBtn").addEventListener("click", () => { if (ctl) ctl.abort(); });
  $("advToggle").addEventListener("click", () => {
    $("advPanel").classList.toggle("hidden");
    autoGrow($("taskInput"));
  });
  $("clearChatBtn").addEventListener("click", () => {
    const s = activeSession();
    if (!s || !s.messages.length) return;
    if (!confirm("清空当前会话的全部消息？")) return;
    s.messages = [];
    s.updatedAt = Date.now();
    saveSessions();
    renderSessions();
    renderMessages();
  });
  $("toggleAllBtn").addEventListener("click", () => {
    // 收集“过程与依据”外层及其内部分区，若当前有任意展开则全部收起，否则全部展开
    const all = Array.from(document.querySelectorAll(".messages .proc-wrap, .messages .proc-wrap .sect > details"));
    if (!all.length) return;
    const anyOpen = all.some((d) => d.open);
    all.forEach((d) => { d.open = !anyOpen; });
    $("toggleAllBtn").textContent = anyOpen ? "全部展开" : "全部折叠";
  });
  $("collapseSidebar").addEventListener("click", () => {
    const app = $("app");
    const collapsed = !app.classList.contains("side-collapsed");
    app.classList.toggle("side-collapsed", collapsed);
    localStorage.setItem(SIDE_KEY, collapsed ? "1" : "0");
    $("openSidebar").classList.toggle("hidden", !collapsed);
    $("collapseSidebar").textContent = collapsed ? "» 展开" : "‹ 收起";
  });
  $("openSidebar").addEventListener("click", () => {
    const app = $("app");
    if (window.matchMedia("(max-width: 900px)").matches) {
      app.classList.add("side-open");
    } else {
      app.classList.remove("side-collapsed");
      localStorage.setItem(SIDE_KEY, "0");
      $("openSidebar").classList.add("hidden");
      $("collapseSidebar").textContent = "‹ 收起";
    }
  });

  const ta = $("taskInput");
  ta.addEventListener("input", () => autoGrow(ta));
  ta.addEventListener("keydown", (e) => {
    // 中文输入法组合期间不发送（避免选词回车误触）
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      send();
    }
  });

  document.addEventListener("click", (e) => {
    const app = $("app");
    if (window.matchMedia("(max-width: 900px)").matches
      && app.classList.contains("side-open")
      && !e.target.closest("#sidebar") && !e.target.closest("#openSidebar")) {
      app.classList.remove("side-open");
    }
  });
}

/* 启动流程：
 *  1) 绑定事件、恢复侧边栏与上次选项；
 *  2) 读取本地会话（无则新建），渲染左栏与消息区；
 *  3) 并行拉取 /api/config 与 /api/demo-tasks，填充左下角徽标与欢迎页卡片。 */
async function init() {
  bindEvents();
  restoreSidebar();
  applyOptions();
  loadSessions();
  if (!sessions.length) {
    newSession();
  } else {
    activeId = activeId && sessions.some((s) => s.id === activeId) ? activeId : sessions[0].id;
    renderSessions();
    renderMessages();
  }
  try {
    // 两个 GET 互不依赖，用 Promise.all 并行；任一失败进入 catch
    const [c, tasks] = await Promise.all([
      fetch("/api/config").then((r) => r.json()),
      fetch("/api/demo-tasks").then((r) => r.json()),
    ]);
    cfg = c;
    demoTasks = Array.isArray(tasks) ? tasks : [];
    updateBadges();
    const s = activeSession();
    if (s && !s.messages.length) renderMessages();   // 刷新欢迎页里的演示任务
  } catch (e) {
    console.warn("init failed", e);
    toast("配置读取失败，请确认本地服务可访问后重试");
  }
}

document.addEventListener("DOMContentLoaded", init);
