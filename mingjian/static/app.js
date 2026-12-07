/* =========================================================================
 * 明鉴清源 · 前端：会话导航 + 可折叠进度 + 按主张查看结论与依据 + 图表与导出
 *
 * 一次调查的数据流（也是阅读顺序）：
 *   1) 用户填“待核实说法 + 材料” → submitCase() 组装 payload，
 *      POST /api/mj/cases 创建案件，拿到 case_id 与 warnings；
 *   2) runInvestigation() 用 fetch + ReadableStream 读取
 *      /api/mj/cases/{id}/run/stream 的 SSE：
 *        - type=node   → 往进度区追加一个步骤（Agent 的协作节点）；
 *        - type=result → 拿到完整档案 archive，交给 renderArchive() 渲染；
 *   3) 渲染分四类：结论概览、按主张的证据、可视化图表、来源/失真/批次；
 *   4) 人工复核（/review）、补充材料（/materials）、版本对比（/diff）、
 *      日志（/log）都是对同一案件的追加操作。
 *
 * 状态管理：只有一个模块级 state（materials/caseId/archive/chart/samples），
 * 没有框架，所有渲染函数都直接读 state 或传入的 archive，再改 DOM。
 * ========================================================================= */
"use strict";

/* 两个小工具：按 id 取元素；把 null/undefined 安全转成字符串（渲染用 textContent） */
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s == null ? "" : s);

/* 创建元素：统一设置 class 与文本。text 只在传入时设置，避免把空串写成占位内容。
   全文件都用 textContent 而非 innerHTML，模型输出不会被当作 HTML 执行。 */
function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}

/* 全局可变状态：
   materials = 尚未提交的材料草稿（底部编辑区）；
   caseId    = 当前查看/执行的案件 id，所有接口都以它拼路径；
   archive   = 最近一次拿到的完整档案（结果区的数据源）；
   chart     = 当前选中的图表名；
   samples   = 首页示例卡片数据。 */
const state = {
  materials: [],
  caseId: null,
  archive: null,
  chart: "relation_graph",
  samples: [],
};

/* 结论状态 → 徽标配色类名；未列出的状态使用默认灰色徽标 */
const STATUS_CLASS = {
  "得到多源支持": "ok", "有单一依据支持": "info", "证据不足": "warn",
  "转述失真": "warn", "存在冲突": "danger", "存在反驳": "danger",
};

/* 证据判定枚举 → 中文标签：支持/反驳/失真/冲突/缺证 */
const JUDGEMENT_LABEL = {
  support: "支持", refute: "反驳", distort: "失真", conflict: "冲突", absent: "缺证",
};

/* ---------------------------------------------------------------- 初始化
 * 页面启动顺序：先绑定事件，再拉示例卡片，最后加载历史会话。
 * 示例接口失败不阻塞主流程，只在控制台给出警告。
 * ---------------------------------------------------------------------- */

/* 入口函数：DOMContentLoaded 时调用一次 */
async function init() {
  bindEvents();
  try {
    const samples = await fetch("/api/mj/samples").then((r) => r.json());
    state.samples = samples.cards || [];
    renderSamples();
  } catch (e) {
    console.warn("示例加载失败", e);
  }
  await loadSessions();
}

/* 集中注册所有静态控件的事件：
   新建/提交/添加材料/运行/补充/导出、高级选项显隐、弹窗关闭、
   搜索防抖、图表标签切换。动态生成的按钮不在这里绑定。 */
function bindEvents() {
  $("newCaseBtn").addEventListener("click", () => showHome());
  $("submitBtn").addEventListener("click", submitCase);
  $("addMaterialBtn").addEventListener("click", addMaterial);
  $("runBtn").addEventListener("click", () => state.caseId && runInvestigation(state.caseId));
  $("supplementBtn").addEventListener("click", supplementMaterials);
  $("exportBtn").addEventListener("click", showExports);
  $("advancedToggle").addEventListener("change", (e) => {
    $("advancedBox").classList.toggle("hidden", !e.target.checked);
  });
  $("modalClose").addEventListener("click", () => $("modal").classList.add("hidden"));
  $("modal").addEventListener("click", (e) => {
    if (e.target.id === "modal") $("modal").classList.add("hidden");
  });
  let timer = null;
  $("sessionSearch").addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(() => loadSessions($("sessionSearch").value.trim()), 250);
  });
  document.querySelectorAll(".chart-tabs .tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      document.querySelectorAll(".chart-tabs .tab").forEach((t) => t.classList.remove("on"));
      tab.classList.add("on");
      state.chart = tab.dataset.chart;
      renderChart();
    });
  });
}

/* ---------------------------------------------------------------- 视图切换
 * 只有两个视图：首页（homeView）和调查页（caseView），靠 .hidden 切换。
 * 切换本身不发请求，“新建调查”只是把当前案件状态清空。
 * ---------------------------------------------------------------------- */

/* 回到首页：清掉当前案件与档案，避免下次误渲染旧结果 */
function showHome() {
  state.caseId = null;
  state.archive = null;
  $("homeView").classList.remove("hidden");
  $("caseView").classList.add("hidden");
}

/* 进入调查页：只切显隐，案件内容由调用方随后渲染 */
function showCase() {
  $("homeView").classList.add("hidden");
  $("caseView").classList.remove("hidden");
}

/* 渲染首页示例卡片：数据来自 /api/mj/samples。
   每张卡点击时才请求详情（/api/mj/samples/{id}），再把问题与材料填进表单。 */
function renderSamples() {
  const box = $("sampleCards");
  box.innerHTML = "";
  state.samples.forEach((card) => {
    const node = el("div", "sample");
    node.appendChild(el("div", "label", card.label));
    node.appendChild(el("div", "q", card.question));
    node.appendChild(el("div", "hint", `示例材料 ${card.materials} 份`));
    node.addEventListener("click", async () => {
      const detail = await fetch(`/api/mj/samples/${card.id}`).then((r) => r.json());
      fillComposer(detail);
    });
    box.appendChild(node);
  });
}

/* 用示例详情填满底部表单：问题、时间/范围、材料草稿。
   材料会复制一份进 state.materials，避免直接引用接口返回对象。 */
function fillComposer(sample) {
  $("questionInput").value = sample.question || "";
  $("scopeTime").value = sample.scope_time || "";
  $("scopeArea").value = sample.scope_area || "";
  state.materials = (sample.materials || []).map((m) => ({ ...m }));
  renderMaterials();
  $("composerHint").textContent = "示例材料为模拟数据，可直接提交体验完整流程。";
  window.scrollTo({ top: document.body.scrollHeight, behavior: "smooth" });
}

/* ---------------------------------------------------------------- 材料（完整对象）
 * 材料在前端只做“草稿收集”：每份材料是一个完整对象
 * { kind, title, url, text, is_abstract }，不按换行拆成多条来源。
 * 点击“添加为一份材料”时压入 state.materials，提交时整体发给后端。
 * ---------------------------------------------------------------------- */

/* 从三个输入框读取一份材料：有链接且无正文时按 url 类型，否则按 text 类型 */
function addMaterial() {
  const title = $("materialTitle").value.trim();
  const url = $("materialUrl").value.trim();
  const text = $("materialText").value;
  if (!url && !text.trim()) {
    alert("请填写材料正文，或提供一个公开链接。");
    return;
  }
  state.materials.push({
    kind: url && !text.trim() ? "url" : "text",
    title, url, text, is_abstract: false,
  });
  $("materialTitle").value = "";
  $("materialUrl").value = "";
  $("materialText").value = "";
  renderMaterials();
}

/* 重绘材料胶囊列表：编号取数组下标 + 1，删除时按当前下标 splice 后整体重绘。
   同时更新“已添加 N 份”的计数。 */
function renderMaterials() {
  const box = $("materialList");
  box.innerHTML = "";
  state.materials.forEach((m, i) => {
    const chip = el("span", "material-chip");
    chip.appendChild(el("span", "", `${i + 1}. ${m.title || m.url || "未命名材料"}`));
    const del = el("button", "", "×");
    del.title = "移除";
    del.addEventListener("click", () => {
      state.materials.splice(i, 1);
      renderMaterials();
    });
    chip.appendChild(del);
    box.appendChild(chip);
  });
  $("materialCount").textContent = `已添加 ${state.materials.length} 份`;
}

/* ---------------------------------------------------------------- 提交与执行
 * 这里是“人 → Agent”的入口：
 *   submitCase()      创建案件（保存原文快照、拆解原子主张）
 *   runInvestigation() 读取 SSE，推进进度并接收最终档案
 * ---------------------------------------------------------------------- */

/* 提交调查：
 *   1. 校验：问题与材料至少有一个；
 *   2. 组装 payload（问题/范围/材料/联网开关/高级参数）；
 *   3. POST /api/mj/cases，成功后写入 state.caseId；
 *   4. 切到调查页、渲染案件头与警告、清空结果区；
 *   5. 立即调用 runInvestigation 开始流式执行。
 * 提交期间禁用按钮，finally 中恢复。 */
async function submitCase() {
  const question = $("questionInput").value.trim();
  if (!question && state.materials.length === 0) {
    alert("请先输入待核实说法，或添加至少一份材料。");
    return;
  }
  $("submitBtn").disabled = true;
  $("composerHint").textContent = "正在保存原文快照并拆解原子主张…";
  const payload = {
    question: question || "请核查所提交材料中的说法",
    scope_time: $("scopeTime").value.trim(),
    scope_area: $("scopeArea").value.trim(),
    materials: state.materials,
    enable_search: $("enableSearch").checked,
    options: {
      enable_search: $("enableSearch").checked,
      max_rounds: Number($("maxRounds").value || 3),
      budget_units: Number($("budgetUnits").value || 24),
      max_sources: Number($("maxSources").value || 12),
      max_claims: Number($("maxClaims").value || 8),
    },
  };
  try {
    const res = await fetch("/api/mj/cases", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "创建失败");
    state.caseId = data.case.case_id;
    state.archive = null;
    showCase();
    renderCaseHeader(data.case, data.claims || []);
    renderWarnings(data.warnings || []);
    renderProgress([], "已创建调查任务");
    $("resultArea").classList.add("hidden");
    await loadSessions();
    await runInvestigation(state.caseId);
  } catch (e) {
    $("composerHint").textContent = "失败：" + esc(e.message);
  } finally {
    $("submitBtn").disabled = false;
  }
}

/* 渲染案件头：标题、原始问题，以及一排元信息标签
   （案件号/状态/时间范围/适用范围/主张数/材料数）。 */
function renderCaseHeader(caseObj, claims) {
  $("caseTitle").textContent = caseObj.title || "未命名调查";
  $("caseQuestion").textContent = caseObj.question || "";
  const meta = $("caseMeta");
  meta.innerHTML = "";
  [
    `案件 ${caseObj.case_id}`,
    `状态 ${caseObj.status}`,
    `时间范围 ${caseObj.scope_time || "未指定"}`,
    `适用范围 ${caseObj.scope_area || "未指定"}`,
    `原子主张 ${claims.length} 条`,
    `材料 ${(caseObj.stats || {}).materials ?? 0} 份`,
  ].forEach((t) => meta.appendChild(el("span", "", t)));
}

/* 渲染创建阶段的提醒（如材料不足）。没有提醒时整块隐藏。 */
function renderWarnings(warnings) {
  const box = $("warnings");
  box.innerHTML = "";
  if (!warnings.length) {
    box.classList.add("hidden");
    return;
  }
  box.classList.remove("hidden");
  box.appendChild(el("strong", "", "需要补充的信息"));
  const ul = el("ul");
  warnings.forEach((w) => ul.appendChild(el("li", "", w)));
  box.appendChild(ul);
}

/* 重绘进度列表：
   steps 是已完成节点标签数组，统一渲染为 .step.done；
   note 是当前正在进行的提示（.step.active），为空则不显示。
   每次 SSE node 事件都会重建整个列表，实现简单、状态不残留。 */
function renderProgress(steps, note) {
  const box = $("progressList");
  box.innerHTML = "";
  if (note) box.appendChild(el("div", "step active", note));
  steps.forEach((s) => box.appendChild(el("div", "step done", s)));
}

/* 执行调查并消费 SSE：
 *   POST /api/mj/cases/{id}/run/stream 返回 text/event-stream。
 *   浏览器端用 fetch 的 body reader 手动解码，按空行(\n\n)切分事件帧，
 *   取以 "data:" 开头的那一行做 JSON.parse：
 *     - type=node   → 把 label 压入 steps，重绘进度；
 *     - type=result → 把 archive 交给 renderArchive 渲染整页结果。
 *   steps 是本次执行的局部数组（不是全局 state），用于逐步累积进度。
 *   异常时把错误追加为一步，方便用户看到中断原因。 */
async function runInvestigation(caseId) {
  $("runBtn").disabled = true;
  renderProgress([], "调查开始：协调员制定计划…");
  const steps = [];
  try {
    const res = await fetch(`/api/mj/cases/${caseId}/run/stream`, { method: "POST" });
    if (!res.ok) throw new Error("HTTP " + res.status);
    /* 流式读取：buf 缓存半截帧，保证跨 chunk 的事件也能拼完整 */
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf("\n\n")) >= 0) {
        const frame = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        const line = frame.split("\n").find((l) => l.startsWith("data:"));
        if (!line) continue;
        const ev = JSON.parse(line.slice(5).trim());
        /* node = 一个协作节点完成；result = 最终档案到达 */
        if (ev.type === "node") {
          steps.push(ev.label);
          renderProgress(steps, "");
        } else if (ev.type === "result") {
          renderArchive(ev.archive);
        }
      }
    }
  } catch (e) {
    steps.push("执行失败：" + e.message);
    renderProgress(steps, "");
  } finally {
    $("runBtn").disabled = false;
  }
}

/* ---------------------------------------------------------------- 档案渲染
 * archive 是后端返回的完整“事实档案”，也是本页所有结果卡片的唯一数据源。
 * 渲染顺序对应阅读顺序：
 *   概览 → 主张与证据 → 图表 → 失真对照 → 来源/缺口/限制 → 批次 → 日志。
 * ---------------------------------------------------------------------- */

/* 总入口：先保存 archive 到 state，再依次调用各分区渲染函数。
   图表用 state.caseId 拼图片地址，日志则额外请求 /log 接口。 */
function renderArchive(archive) {
  state.archive = archive;
  $("resultArea").classList.remove("hidden");
  renderCaseHeader(archive.case, archive.claims || []);
  renderSummary(archive);
  renderClaims(archive);
  renderChart();
  renderDistortions(archive);
  renderSources(archive);
  renderBatches(archive);
  loadLogs(archive.case.case_id);
}

/* 结论概览：
 *   summary 计数渲染成统计胶囊；
 *   run.stop_reason 说明为什么结束；
 *   review.decision 是复核编辑的结论（通过/退回补查/待人工复核），
 *   后面附轮数与工具预算消耗，帮助判断 Agent 花了多少代价。 */
function renderSummary(archive) {
  const strip = $("summaryStrip");
  strip.innerHTML = "";
  const s = archive.summary || {};
  const items = [
    ["原子主张", s.claims], ["有依据支持", s.supported], ["未解决/需人工", s.unresolved],
    ["材料", s.materials], ["原始来源", s.original_sources], ["摘要线索", s.abstract_clues],
    ["独立来源簇", s.independent_groups], ["确定关系", s.confirmed_relations],
    ["疑似同源候选", s.candidate_relations], ["失真提示", s.distortions],
  ];
  items.forEach(([k, v]) => {
    const node = el("span", "coverage");
    node.appendChild(el("b", "", `${k} ${v ?? 0}`));
    strip.appendChild(node);
  });
  const run = archive.run || {};
  const review = run.review || {};
  const box = $("reviewDecision");
  box.innerHTML = "";
  if (run.stop_reason) box.appendChild(el("p", "hint", "结束原因：" + run.stop_reason));
  if (review.decision) {
    const map = { approve: "通过", rework: "退回补查", human_review: "待人工复核" };
    box.appendChild(el("p", "hint",
      `复核编辑结论：${map[review.decision] || review.decision}｜通过 ${(review.approved || []).length}、`
      + `返工 ${(review.rework || []).length}、待人工 ${(review.human_review || []).length}｜`
      + `轮数 ${run.rounds ?? 0}｜预算 ${run.budget_used ?? 0}/${run.budget_units ?? 0}`));
  }
}

/* 按主张渲染：
 *   每条主张 = 主张文本 + 六要素（主体/行为/时间/地点/数量/范围/条件）
 *   + 结论徽标 + 独立来源簇说明 + 逐条证据 + 失真提示 + 限制 + 复核操作。
 *   复合说法的子主张会标出父主张 id。 */
function renderClaims(archive) {
  const box = $("claimList");
  box.innerHTML = "";
  (archive.claims || []).forEach((claim) => {
    const card = el("div", "claim");
    const head = el("div", "head");
    const left = el("div");
    left.appendChild(el("div", "text", `${claim.claim_id}｜${claim.text}`));
    const dims = ["subject", "action", "time_ref", "place", "quantity", "scope", "conditions"]
      .filter((k) => claim[k]).map((k) => `${k}=${claim[k]}`).join("　");
    left.appendChild(el("div", "dims", dims || "（要素不完整，需人工确认）"));
    if (claim.parent_id) left.appendChild(el("div", "dims", `复合说法子项，父主张：${claim.parent_id}`));
    head.appendChild(left);
    const conclusion = claim.conclusion || {};
    const badge = el("span", "badge " + (STATUS_CLASS[conclusion.status] || ""), conclusion.status || "");
    head.appendChild(badge);
    card.appendChild(head);

    card.appendChild(el("div", "dims", conclusion.detail || ""));
    card.appendChild(el("div", "hint",
      `独立依据：${(claim.independence || {}).independent_clusters || 0} 个来源簇`
      + `（材料 ${(claim.independence || {}).evidence_count || 0} 条）`));

    (claim.evidence || []).forEach((ev) => card.appendChild(evidenceRow(archive, ev)));

    (claim.distortions || []).forEach((d) => {
      card.appendChild(el("div", "distort",
        `⚠ ${d.category_label || d.category}：${d.detail}`));
    });

    card.appendChild(el("div", "hint", "限制：" + (conclusion.limitation || "")));
    card.appendChild(reviewRow(archive, claim));
    box.appendChild(card);
  });
}

/* 单条证据行：判定、快照/段落定位、引文偏移、位置校验、权重与时间。
   “查看原文片段”不跳转，而是打开弹窗展示摘录与快照信息。 */
function evidenceRow(archive, ev) {
  const row = el("div", "evidence");
  const judge = JUDGEMENT_LABEL[ev.judgement] || ev.judgement || "—";
  row.appendChild(el("div", "meta",
    `${judge}｜${ev.snapshot_id} ${ev.paragraph_id}[${ev.start}:${ev.end}]｜位置校验 `
    + `${ev.quote_ok ? "通过" : "未通过"}｜权重 ${ev.weight}｜发布 ${ev.publish_time || "未知"}｜抓取 ${(ev.fetch_time || "").slice(0, 19)}`));
  const link = el("a", "", "查看原文片段");
  link.href = "#";
  link.addEventListener("click", (e) => {
    e.preventDefault();
    showEvidenceModal(archive, ev);
  });
  row.appendChild(link);
  return row;
}

/* 证据详情弹窗：快照标题、定位元信息、原文引文、判定理由与位置校验说明。
   有快照链接时额外给一个外部打开入口。archive 参数保留给后续扩展。 */
function showEvidenceModal(archive, ev) {
  const content = $("modalContent");
  content.innerHTML = "";
  content.appendChild(el("h2", "", "证据详情"));
  content.appendChild(el("p", "", `${ev.snapshot_title || ev.snapshot_url || ev.snapshot_id}`));
  content.appendChild(el("p", "hint",
    `快照 ${ev.snapshot_id}｜段落 ${ev.paragraph_id}｜偏移 [${ev.start}:${ev.end}]｜状态 ${ev.snapshot_status}`
    + `｜发布 ${ev.publish_time || "未知"}｜抓取 ${(ev.fetch_time || "").slice(0, 19)}`));
  const quote = el("div", "evidence");
  quote.appendChild(el("div", "quote", ev.quote || ""));
  content.appendChild(quote);
  content.appendChild(el("p", "", `判定：${JUDGEMENT_LABEL[ev.judgement] || ev.judgement}——${ev.reason}`));
  content.appendChild(el("p", "hint", `位置校验：${ev.verify_note}`));
  if (ev.snapshot_url) {
    const a = el("a", "", ev.snapshot_url);
    a.href = ev.snapshot_url;
    a.target = "_blank";
    a.rel = "noopener";
    content.appendChild(a);
  }
  $("modal").classList.remove("hidden");
}

/* 人工复核行：三个决策按钮（通过/退回补查/待人工复核）+ 必填意见输入框。
   按钮回调把 case_id、claim_id、decision 与当前输入值交给 submitReview。 */
function reviewRow(archive, claim) {
  const row = el("div", "review-actions");
  const input = el("input");
  input.type = "text";
  input.placeholder = "人工复核意见（必填）";
  const buttons = [
    ["approve", "通过"],
    ["rework", "退回补查"],
    ["human", "标记待人工复核"],
  ];
  buttons.forEach(([decision, label]) => {
    const b = el("button", "", label);
    b.addEventListener("click", () => submitReview(archive.case.case_id, claim.claim_id, decision, input.value.trim()));
    row.appendChild(b);
  });
  row.appendChild(input);
  return row;
}

/* 提交人工复核：意见为空时前端先拦截；成功后刷新协作日志，
   让刚写入的复核记录立刻出现在“复核意见”分组里。 */
async function submitReview(caseId, claimId, decision, reason) {
  if (!reason) {
    alert("请填写复核意见。");
    return;
  }
  const res = await fetch(`/api/mj/cases/${caseId}/review`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ claim_id: claimId, decision, reason }),
  });
  if (res.ok) {
    alert("复核意见已记录。");
    loadLogs(caseId);
  }
}

/* 渲染图表：后端把三种图渲染成 SVG，这里只换 <img> 地址。
   加时间戳参数强制刷新，避免浏览器缓存导致批次更新后仍显示旧图。 */
function renderChart() {
  if (!state.caseId) return;
  const box = $("chartBox");
  box.innerHTML = "";
  const img = el("img");
  img.src = `/api/mj/cases/${state.caseId}/artifacts/${state.chart}?t=${Date.now()}`;
  img.alt = state.chart;
  box.appendChild(img);
}

/* 原文/转述对照：逐条失真记录渲染“来源摘录 vs 待核实说法”两栏，
   并标注失真类别；need_human 的条目提示保留人工复核出口。 */
function renderDistortions(archive) {
  const box = $("distortionBox");
  box.innerHTML = "";
  const rows = archive.distortions || [];
  if (!rows.length) {
    box.appendChild(el("p", "hint", "未检测到明显的转述失真；如主张要素不完整，仍需人工确认适用范围。"));
    return;
  }
  rows.forEach((d) => {
    const card = el("div", "claim");
    card.appendChild(el("div", "text", `[${d.category_label || d.category}] ${d.detail}`));
    const compare = el("div", "compare");
    const left = el("div");
    left.appendChild(el("div", "col-title", "原文（来源摘录）"));
    left.appendChild(el("div", "", d.source_quote || "—"));
    const right = el("div");
    right.appendChild(el("div", "col-title", "转述（待核实说法）"));
    right.appendChild(el("div", "", d.claimed_text || "—"));
    compare.appendChild(left);
    compare.appendChild(right);
    card.appendChild(compare);
    if (d.need_human) card.appendChild(el("div", "hint", "该项保留人工复核出口。"));
    box.appendChild(card);
  });
}

/* 来源、未知项与结论限制：
 *   上部 = 材料快照胶囊 + 快照明细表（标题/状态/发布/抓取/说明/摘录）；
 *   中部 = 未知项、未能获取的原文、本次收集范围内最早可见记录；
 *   下部 = 结论适用限制列表。 */
function renderSources(archive) {
  const box = $("sourceBox");
  box.innerHTML = "";
  const head = el("div", "meta-line");
  (archive.materials || []).forEach((m) => {
    const chip = el("span", "", `${m.snapshot_id}｜${m.status}｜${(m.title || m.url || "").slice(0, 24)}`);
    chip.title = m.note || m.error || "";
    head.appendChild(chip);
  });
  box.appendChild(head);

  const table = el("table");
  const thead = el("tr");
  ["快照", "标题", "状态", "发布", "抓取", "说明", "摘录"].forEach((h) => thead.appendChild(el("th", "", h)));
  table.appendChild(el("thead")).appendChild(thead);
  const tbody = el("tbody");
  (archive.materials || []).forEach((m) => {
    const tr = el("tr");
    [m.snapshot_id, m.title || m.url, m.status, m.publish_time || "—",
     (m.fetch_time || "").slice(0, 19), m.note || m.error || "—", m.excerpt || ""]
      .forEach((v) => tr.appendChild(el("td", "", v)));
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
  box.appendChild(table);

  const unknown = $("unknownBox");
  unknown.innerHTML = "";
  unknown.appendChild(el("h3", "", "未知项与追溯缺口"));
  (archive.unknowns || []).forEach((u) => unknown.appendChild(el("div", "hint", `${u.claim_id}｜${u.status}：${u.detail || ""}`)));
  (archive.retrieval_gaps || []).forEach((g) => unknown.appendChild(el("div", "hint", `未能获取原文：${g.url}（${g.error || g.status}）——${g.note}`)));
  if (archive.earliest_record) {
    const r = archive.earliest_record;
    unknown.appendChild(el("div", "hint", `${r.wording}：${r.publish_time}｜${r.title}｜${r.limitation}`));
  }

  const limits = $("limitBox");
  limits.innerHTML = "";
  limits.appendChild(el("h3", "", "结论限制"));
  const ul = el("ul");
  (archive.limits || []).forEach((l) => ul.appendChild(el("li", "", l)));
  limits.appendChild(ul);
}

/* 版本与批次：补充/纠错材料会开启新批次，这里列出批次摘要，
   并提供“与上一批次对比”按钮（调用 /diff）。 */
function renderBatches(archive) {
  const box = $("batchBox");
  box.innerHTML = "";
  const list = el("div", "meta-line");
  (archive.batches || []).forEach((b) => {
    list.appendChild(el("span", "", `批次 ${b.seq}｜${b.reason}｜${b.status}｜${b.note || ""}`));
  });
  box.appendChild(list);
  const btn = el("button", "", "与上一批次对比");
  btn.addEventListener("click", showDiff);
  box.appendChild(btn);
}

/* 拉取版本差异并在弹窗展示：新增主张、结论变化、新增快照。
   没有可对比版本时后端返回错误，这里用 alert 提示。 */
async function showDiff() {
  if (!state.caseId) return;
  const res = await fetch(`/api/mj/cases/${state.caseId}/diff`);
  if (!res.ok) {
    alert((await res.json()).detail || "暂无可对比版本");
    return;
  }
  const diff = await res.json();
  const content = $("modalContent");
  content.innerHTML = "";
  content.appendChild(el("h2", "", "版本对比（历史结论保留）"));
  content.appendChild(el("p", "hint", diff.note));
  content.appendChild(el("h3", "", `新增主张（${diff.new_claims.length}）`));
  diff.new_claims.forEach((t) => content.appendChild(el("div", "", "＋ " + t)));
  content.appendChild(el("h3", "", `结论变化（${diff.changed_conclusions.length}）`));
  diff.changed_conclusions.forEach((c) => content.appendChild(el("div", "", `${c.text}：${c.before} → ${c.after}`)));
  content.appendChild(el("h3", "", `新增快照（${diff.new_snapshots.length}）`));
  diff.new_snapshots.forEach((s) => content.appendChild(el("div", "", s)));
  $("modal").classList.remove("hidden");
}

/* 加载协作日志：分三组展示
 *   agent_log      = 各智能体的动作；
 *   tool_calls     = 白名单工具调用（成功/失败、预算消耗、结果摘要）；
 *   review_actions = 人工复核记录。
 * 渲染到进度卡片的可折叠详情里，失败时只打警告不影响主结果。 */
async function loadLogs(caseId) {
  try {
    const data = await fetch(`/api/mj/cases/${caseId}/log`).then((r) => r.json());
    const box = $("logBox");
    box.innerHTML = "";
    box.appendChild(el("h3", "", "智能体协作日志"));
    (data.agent_log || []).forEach((row) => box.appendChild(el("div", "hint", `${row.seq}. ${row.agent}｜${row.action}：${row.detail}`)));
    box.appendChild(el("h3", "", "工具调用记录（白名单执行器）"));
    (data.tool_calls || []).forEach((row) => box.appendChild(el("div", "hint",
      `${row.agent} → ${row.tool}｜${row.ok ? "成功" : "失败：" + row.error}｜预算 ${row.cost_units}｜${row.result_summary}`)));
    box.appendChild(el("h3", "", "复核意见"));
    (data.review_actions || []).forEach((row) => box.appendChild(el("div", "hint",
      `${row.reviewer}｜${row.decision}｜${row.claim_id}：${row.reason}`)));
  } catch (e) {
    console.warn("日志加载失败", e);
  }
}

/* ---------------------------------------------------------------- 历史会话
 * 左侧栏的数据源：GET /api/mj/cases?q=关键词。
 * 每项展示标题、状态、主张数与创建时间；点击即打开该案件的已有档案。
 * ---------------------------------------------------------------------- */

/* 加载并重绘会话列表；搜索框为空时等价于列出全部 */
async function loadSessions(q) {
  const rows = await fetch(`/api/mj/cases?q=${encodeURIComponent(q || "")}`).then((r) => r.json());
  const box = $("sessionList");
  box.innerHTML = "";
  rows.forEach((row) => {
    const node = el("div", "session");
    node.appendChild(el("span", "t", row.title || row.question.slice(0, 18)));
    node.appendChild(el("span", "s", `${row.status}｜主张 ${(row.stats || {}).claims ?? 0}｜${row.created_time.slice(5, 16)}`));
    node.addEventListener("click", () => openCase(row.case_id));
    box.appendChild(node);
  });
  if (!rows.length) box.appendChild(el("div", "hint", "暂无历史会话"));
}

/* 打开历史案件：拉取案件详情，写入 state.caseId，
   然后复用与实时执行相同的渲染函数展示其档案（相当于回放）。 */
async function openCase(caseId) {
  const data = await fetch(`/api/mj/cases/${caseId}`).then((r) => r.json());
  state.caseId = caseId;
  showCase();
  renderCaseHeader(data, (data.archive || {}).claims || []);
  renderWarnings([]);
  renderArchive(data.archive || {});
}

/* ---------------------------------------------------------------- 补充材料与导出
 * 案件跑完后仍可追加材料：普通补充 or 纠错（纠错进入待复核流程）。
 * 每次追加都会生成新批次，完成后重新打开案件以刷新档案。
 * ---------------------------------------------------------------------- */

/* 补充材料：用 prompt 收集正文，用 confirm 区分“纠错/普通补充”，
   提交到 /materials 后提示新批次号并重新加载案件。 */
async function supplementMaterials() {
  if (!state.caseId) return alert("请先选择一个调查");
  const text = prompt("粘贴补充材料或纠错内容的完整文本（整段为一份材料）：");
  if (!text || !text.trim()) return;
  const reason = confirm("这是纠错材料吗？\n确定＝纠错（进入待复核流程）\n取消＝普通补充材料") ? "correction" : "supplement";
  const res = await fetch(`/api/mj/cases/${state.caseId}/materials`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ materials: [{ kind: "text", text, title: reason === "correction" ? "纠错材料" : "补充材料" }], reason }),
  });
  const data = await res.json();
  if (!res.ok) return alert(data.detail || "提交失败");
  alert(`已新建批次 ${data.batch.seq}（${data.batch.reason}）：${data.note}`);
  await openCase(state.caseId);
}

/* 导出弹窗：列出 HTML/Markdown 报告与三张 SVG 图的下载链接，
   全部指向 /artifacts/{name}，由后端生成文件。 */
function showExports() {
  if (!state.caseId) return alert("请先运行一次调查");
  const content = $("modalContent");
  content.innerHTML = "";
  content.appendChild(el("h2", "", "导出报告与图片"));
  [
    ["report_html", "完整报告（HTML，含图表）"],
    ["report_markdown", "报告（Markdown）"],
    ["relation_graph", "来源关系图（SVG）"],
    ["dual_timeline", "双时间线（SVG）"],
    ["evidence_matrix", "主张-证据矩阵（SVG）"],
  ].forEach(([name, label]) => {
    const a = el("a", "", label);
    a.href = `/api/mj/cases/${state.caseId}/artifacts/${name}`;
    a.target = "_blank";
    a.rel = "noopener";
    content.appendChild(el("div", "", "")).appendChild(a);
  });
  const tip = el("p", "hint", "SVG 可直接打印或另存为 PNG；报告含结论、依据、出处关系与结论限制。");
  content.appendChild(tip);
  $("modal").classList.remove("hidden");
}

/* 页面脚本在 body 末尾加载，等 DOM 就绪后执行一次初始化 */
document.addEventListener("DOMContentLoaded", init);
