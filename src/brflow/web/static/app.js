/* Better Rag flow 工作台前端逻辑（vanilla JS，无外部依赖）。
 *
 * 2026-11-10 轮（会话 B，第二次冻结增补后）：
 * - 三区域：上传与任务 / 整理结果（每 Object 默认图文编辑框）/ 整理文档下载；
 * - 移除旧的左右对照区域、人工确认、处置与独立编辑/拆分/合并/重排入口；
 * - 上传删虚构勾选框：点击「上传虚构/测试资料」即提交 fictional=true；
 *   真实本机资料走独立入口（服务端开启 + 单独授权声明）；
 * - 图文内嵌编辑框（冻结契约 §2a）：正文直接编辑；一行 trim 后恰为
 *   {{img:<asset_id>}} 即内嵌图插入位；本次新上传用 {{img:#n}} 占位
 *   （n=upload_index 从 0 起）。交互：拖图到段间=插入、拖到已有图上=换图
 *   （保位换图，旧疑点提示不跟随）、选中图片按 Delete=删除、拖动显示落点；
 *   逐图按钮（上移/下移/换图/删除）全部移除，排序即拖放结果；
 * - 保存（冻结契约 §3）：恒同时提交 body 与 image_refs；有标记时
 *   image_refs=标记出现顺序（集合不一致服务端 400）；含新上传文件走
 *   edit-with-images（images 数组按标记顺序，占位由服务端替换为真实 asset_id）；
 *   base_version CAS；失败保留输入并在框内明示；任务切换防错存；
 * - 疑点红标（objects[].hints，message 原文渲染）绑定内嵌图或框旁，
 *   不阻断保存/下载；换图后旧提示不跟随（按 asset_id 过滤）；
 * - 下载恒为服务端当前已保存版本；有未保存修改时于下载处明示；
 *   保存请求进行中下载按钮等待保存结束；
 * - body 无标记 = 旧格式：维持正文后附图展示与 image_refs 原样提交。
 *
 * 边界：操作者由服务端受控配置；本文件不携带任何身份；演示模式显著标记。
 */
"use strict";

const $ = (sel) => document.querySelector(sel);
const IMG_MARKER_RE = /^\{\{img:([^}]+)\}\}$/;   // 一行 trim 后恰为标记（C 同口径）
const IMG_MAX_SINGLE = 10 * 1024 * 1024;         // 单张 ≤10MB（R3 冻结）
const IMG_MAX_TOTAL = 20 * 1024 * 1024;          // 单次保存请求合计 ≤20MB（R3 冻结）

const state = {
  caps: null,
  tasks: [],
  currentTask: "",          // 整理结果页当前任务
  result: null,             // GET /result 响应（当前任务）
  cards: new Map(),         // objId -> 卡片编辑态（仅当前任务）
  resultSeq: 0,             // 结果区请求代次：迟到旧响应一律丢弃
  savingCount: 0,           // 进行中的保存请求数（跨任务）
};
const dirtyTasks = new Set(); // 存在未保存修改的任务（供下载提示）
let _blockSeq = 0;            // 内嵌图块实例编号（选中/拖拽定位用）

/* ---------- 基础工具 ---------- */

async function api(method, url, body, isForm) {
  const opts = { method, headers: {} };
  if (body !== undefined) {
    if (isForm) { opts.body = body; }
    else { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
  }
  const resp = await fetch(url, opts);
  let data = {};
  try { data = await resp.json(); } catch (e) { /* 非 JSON（文件下载等） */ }
  if (!resp.ok) {
    const detail = data.detail;
    const msg = typeof detail === "string" ? detail
      : (detail !== undefined && detail !== null) ? JSON.stringify(detail)
      : ("请求失败：" + resp.status);
    throw new Error(msg);
  }
  return data;
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"]/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
}

function setMsg(id, text, ok) {
  const el = $(id);
  el.textContent = text;
  el.className = "msg " + (ok ? "ok" : "err");
}

const TYPE_CN = { process: "流程", step: "步骤", section: "章节" };
const STATUS_CN = { new: "新建", processing: "处理中", pending_review: "首轮完成",
  failed: "失败", approved: "已审核", exported: "已导出" };
const RESULT_STATUS = ["pending_review", "approved", "exported"];

/* ---------- 能力标注（如实呈现：真实 / 模拟 / 规则） ---------- */

async function loadCaps() {
  state.caps = await api("GET", "/api/capabilities");
  const p = state.caps.processing;
  $("#cap-banner").innerHTML =
    `处理模式如实标注：解析 <b class="real">${esc(p.parse)}</b> · 视觉 <b class="${state.caps.model_mode === "qwen" ? "real" : "sim"}">${esc(p.vision)}</b> · ` +
    `文本划分 <b>${esc(p.text)}</b> · 操作者 ${esc(state.caps.operator)} · ` +
    `上传上限 ${state.caps.max_upload_mb}MB · ${state.caps.unsupported_note}`;
  // 上传按钮旁的处理模式静态注明：Qwen 模式注明将调用外部模型
  $("#upload-mode-note").textContent = state.caps.model_mode === "qwen"
    ? "当前处理模式：Qwen —— 处理时将调用外部模型（阿里云百炼）。"
    : "当前处理模式：本地规则链路（不调用外部模型）。";
  if (state.caps.real_local_test_enabled) {
    $("#real-card").hidden = false;
    $("#real-upload-btn").disabled = false;
    $("#cap-banner").append(" · 已开放真实资料本机测试，视觉仍为模拟");
  }
  const storage = state.caps.storage;
  $("#storage-note").textContent = storage
    ? "保存说明：" + storage.retention + "；" + storage.upload_copy + "。相同图片复用；原件和图片会占用硬盘空间。"
    : "当前连接的是旧版服务；请使用已配置的测试实例。";
  $("#upload-btn").disabled = false;
}

/* ---------- 标签页 ---------- */

document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".panel").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    $("#" + btn.dataset.tab).classList.add("active");
    if (btn.dataset.tab === "tab-results") refreshResultsSelect();
    if (btn.dataset.tab === "tab-export") {
      refreshExportSelect().then(updateExportNote);
    }
  });
});

/* ---------- 区域一：上传与任务 ---------- */

/* 虚构/测试资料：无勾选框——点击按钮即提交 fictional=true（上传动作携带声明）。 */
$("#upload-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const file = $("#file-input").files[0];
  if (!file) return setMsg("#upload-msg", "请先选择文件", false);
  const form = new FormData();
  form.append("file", file);
  form.append("fictional", "true");
  try {
    const doc = await api("POST", "/api/uploads", form, true);
    const t = await api("POST", "/api/tasks", { doc_ids: [doc.doc_id] });
    setMsg("#upload-msg", `已上传：${doc.filename}（${doc.simulated ? "模拟载荷" : "真实解析"}），` +
      `任务 ${t.task_id} 已创建，请在任务列表点"运行"`, true);
    $("#file-input").value = "";
    await loadTasks();
  } catch (e) { setMsg("#upload-msg", e.message, false); }
});

/* 已获准真实资料：独立入口 + 单独授权声明（服务端开启后才显示）。 */
$("#real-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const file = $("#real-file-input").files[0];
  if (!file) return setMsg("#real-upload-msg", "请先选择文件", false);
  if (!$("#real-declaration-check").checked) {
    return setMsg("#real-upload-msg", "请先勾选真实资料本机测试授权声明", false);
  }
  const form = new FormData();
  form.append("file", file);
  form.append("authorized_real", "true");
  try {
    const doc = await api("POST", "/api/uploads", form, true);
    const t = await api("POST", "/api/tasks", { doc_ids: [doc.doc_id] });
    setMsg("#real-upload-msg", `已上传：${doc.filename}（仅本机测试），` +
      `任务 ${t.task_id} 已创建，请在任务列表点"运行"`, true);
    $("#real-file-input").value = "";
    await loadTasks();
  } catch (e) { setMsg("#real-upload-msg", e.message, false); }
});

$("#demo-btn").addEventListener("click", async () => {
  try {
    const body = await api("POST", "/api/demo/task");
    setMsg("#demo-msg", `演示任务已创建：${body.task_id}（SIMULATED）`, true);
    await loadTasks();
  } catch (e) { setMsg("#demo-msg", e.message, false); }
});

function taskActions(t) {
  const ops = [];
  if (["new", "failed"].includes(t.status) && !t.running)
    ops.push(`<button class="small" onclick="runTask('${t.task_id}')">运行</button>`);
  if (t.interrupted)
    ops.push(`<button class="small" onclick="runTask('${t.task_id}')">继续</button>`);
  if (RESULT_STATUS.includes(t.status)) {
    ops.push(`<button class="small" onclick="openResults('${t.task_id}')">打开整理结果</button>`);
    ops.push(`<button class="small" onclick="openExport('${t.task_id}')">去下载</button>`);
  }
  return ops.join(" ");
}

function renderTasks() {
  const tbody = $("#task-table tbody");
  tbody.innerHTML = "";
  for (const t of state.tasks) {
    const notes = [];
    if (t.failure_reason) notes.push("失败原因：" + t.failure_reason);
    if (t.status_note) notes.push(t.status_note);
    if (t.simulated) notes.push("演示/模拟数据（SIMULATED）");
    if (dirtyTasks.has(t.task_id)) notes.push("有未保存修改（整理结果页）");
    const tr = document.createElement("tr");
    tr.innerHTML = `<td><b>${(t.source_filenames || []).map(esc).join("、")}</b><div class="hint">${t.task_id}</div></td>
      <td><span class="badge ${t.status}">${STATUS_CN[t.status] || t.status}</span>
          ${t.simulated ? '<span class="badge simulated">模拟</span>' : ""}</td>
      <td>${t.stage || "—"}</td>
      <td>${notes.map((n) => `<div class="hint">${esc(n)}</div>`).join("")}</td>
      <td>${taskActions(t)}</td>`;
    tbody.appendChild(tr);
  }
}

async function loadTasks() {
  state.tasks = (await api("GET", "/api/tasks")).tasks;
  renderTasks();
  refreshResultsSelect();
  refreshExportSelect();
  const unfinished = state.tasks.some((t) => t.status === "processing" && t.running);
  if (!unfinished) clearTimeout(state._poll);
  else state._poll = setTimeout(loadTasks, 2000);
}

window.runTask = async function (taskId) {
  try {
    await api("POST", `/api/tasks/${taskId}/run`);
    await loadTasks();
    state._poll = setTimeout(loadTasks, 2000);
  } catch (e) { alert(e.message); }
};

window.openResults = function (taskId) {
  document.querySelector('[data-tab="tab-results"]').click();
  $("#results-task-select").value = taskId;
  loadResult(taskId);
};

window.openExport = function (taskId) {
  document.querySelector('[data-tab="tab-export"]').click();
  $("#export-task-select").value = taskId;
  loadExports(taskId);
  updateExportNote();
};

function fillTaskSelect(sel, options) {
  const prev = sel.value;
  sel.innerHTML = '<option value="">选择任务…</option>';
  for (const t of options) {
    const opt = document.createElement("option");
    opt.value = t.task_id;
    opt.textContent = `${t.task_id}（${STATUS_CN[t.status] || t.status}${t.simulated ? "·模拟" : ""}）`;
    sel.appendChild(opt);
  }
  if (prev && options.some((t) => t.task_id === prev)) sel.value = prev;
}

function refreshResultsSelect() {
  fillTaskSelect($("#results-task-select"),
    state.tasks.filter((t) => RESULT_STATUS.includes(t.status)));
}

async function refreshExportSelect() {
  fillTaskSelect($("#export-task-select"),
    state.tasks.filter((t) => RESULT_STATUS.includes(t.status)));
}

$("#results-task-select").addEventListener("change", (ev) => {
  const taskId = ev.target.value;
  if (!taskId) return;
  /* 修复（M 集成验收 2026-11-11）：首次选择时 currentTask 为空，原条件
   * `state.currentTask && ...` 导致 loadResult 不执行（首选无反应）。
   * 选中任务与当前不同即加载；未保存确认由 loadResult 内部处理。 */
  if (state.currentTask !== taskId) loadResult(taskId);
});

/* ---------- 区域二：整理结果（图文内嵌编辑框） ---------- */

function objOf(objId) {
  return (state.result?.objects || []).find((o) => o.object_id === objId) || null;
}

/* 疑点提示（冻结契约 §1）：无信号 / 旧后端 → [] */
function hintsFor(objId) {
  return objOf(objId)?.hints || [];
}

/* 任务级图片候选：available_images 存在即信任服务端（含 []）；
 * 旧后端缺省时按 documents[].images + objects[].image_refs 兜底
 * （两者均为服务端权限过滤后的结果，不越权）。 */
function availableImages() {
  const r = state.result;
  if (!r) return [];
  if (Object.prototype.hasOwnProperty.call(r, "available_images")) {
    return r.available_images || [];
  }
  const map = new Map();
  for (const d of r.documents || []) {
    for (const im of d.images || []) {
      if (im.asset_id && !map.has(im.asset_id))
        map.set(im.asset_id, { asset_id: im.asset_id, url: im.url,
                               description: im.description || "" });
    }
  }
  for (const o of r.objects || []) {
    for (const ref of o.image_refs || []) {
      if (ref.asset_id && !map.has(ref.asset_id))
        map.set(ref.asset_id, { asset_id: ref.asset_id, url: ref.url, description: "" });
    }
  }
  return [...map.values()];
}

function urlOfAsset(assetId) {
  const av = availableImages().find((a) => a.asset_id === assetId);
  if (av) return av.url;
  const o = (state.result?.objects || []).find(
    (o) => (o.image_refs || []).some((r) => r.asset_id === assetId));
  return o ? o.image_refs.find((r) => r.asset_id === assetId).url
           : `/api/assets/${encodeURIComponent(assetId)}`;
}

function locatorText(loc) {
  if (loc == null) return "（无定位信息）";
  if (typeof loc === "string") return loc;
  const parts = [];
  if (Array.isArray(loc.heading_path) && loc.heading_path.length)
    parts.push("位置：" + loc.heading_path.join(" / "));
  const sec = loc.section_id || loc.section;
  if (sec) parts.push("章节 " + sec);
  if (typeof loc.paragraph_index === "number") parts.push("段 " + loc.paragraph_index);
  else if (typeof loc.paragraph === "number") parts.push("段 " + loc.paragraph);
  if (!parts.length) {
    try { return JSON.stringify(loc); } catch (e) { return String(loc); }
  }
  return parts.join(" · ");
}

function stepTitle(objId) {
  const o = objOf(objId);
  if (o) return o.title;
  if ((state.result?.hidden_object_ids || []).includes(objId)) return "（无权限内容已隐藏）";
  return objId + "（缺失）";
}

/* 红标提示条（message 原文；不阻断保存/下载）。
 * 对象版本已越过生成版本 → 标明「首轮提示」（后续版本仍展示时标明是首轮记录）。 */
function flagHtml(hint, firstRoundPast) {
  const sv = typeof hint.source_version === "number" ? hint.source_version : null;
  const label = (firstRoundPast && sv !== null)
    ? `首轮提示（生成于 v${sv}）` : "疑点提示";
  return `<div class="hint-flag"><span class="tag">⚠ ${esc(label)}</span> ${esc(hint.message || "")}</div>`;
}

function boxFlagsHtml(card) {
  const hints = hintsFor(card.objId).filter((h) => !h.asset_id);
  if (!hints.length) return "";
  const past = card.baseVersion > (hints[0].source_version ?? card.baseVersion);
  return `<div class="flags">${hints.map((h) => flagHtml(h, past)).join("")}</div>`;
}

function flowReadoutHtml(card) {
  if (card.otype !== "process") return "";
  const flow = (state.result?.flows || {})[card.objId];
  if (!flow) return "";
  if (flow.hidden) {
    return `<div class="flow-readout hint">（流程关系对当前操作者隐藏）</div>`;
  }
  const steps = flow.steps || [];
  if (!steps.length) return "";
  const items = steps.map((s) => {
    const cond = Object.keys(s.conditions || {}).length
      ? ` <span class="cond">条件：${esc(JSON.stringify(s.conditions))}</span>` : "";
    return `<li>${esc(stepTitle(s.step_object_id))}${cond}</li>`;
  }).join("");
  return `<div class="flow-readout"><div class="hint">流程步骤顺序（保存步骤后自动更新）：</div>
    <ol class="flow-steps">${items}</ol></div>`;
}

function sourceDetailsHtml(card) {
  const refs = objOf(card.objId)?.source_refs || [];
  if (!refs.length) return "";
  const items = refs.map((ref) => {
    const doc = (state.result?.documents || []).find((d) => d.doc_id === ref.document_id);
    const name = doc ? doc.filename : (ref.document_id || "（未知文档）");
    return `<li>${esc(name)} — ${esc(locatorText(ref.locator))}</li>`;
  }).join("");
  return `<details class="source-details"><summary>来源位置（按需展开）</summary><ul>${items}</ul></details>`;
}

/* ---- 图文内嵌编辑框（正文 = 段落块 + 内嵌图块） ---- */

function cardRootSel(objId) {
  return `#objects-list [data-card-id="${CSS.escape(objId)}"]`;
}

function editorEl(objId) {
  return document.querySelector(`${cardRootSel(objId)} [data-role="editor"]`);
}

/* 文本块 → 一行文本：<br> 视为换行；孤 <br>（空块）视为空行 */
function blockText(el) {
  const html = (el.innerHTML || "").trim();
  if (/^<br\s*\/?>$/i.test(html)) return "";
  const tmp = document.createElement("div");
  tmp.innerHTML = el.innerHTML.replace(/<br\s*\/?>/gi, "\n");
  return tmp.textContent;
}

/* 编辑器 DOM → body 字符串（保存与脏检查共用单一序列化口径） */
function serializeEditor(card) {
  const ed = editorEl(card.objId);
  if (!ed) return card.savedBody;
  const lines = [];
  for (const block of ed.children) {
    if (!(block instanceof HTMLElement)) continue;
    if (block.classList.contains("img-embed")) {
      const ref = block.dataset.ref || "";
      if (block.dataset.kind === "file") {
        const idx = card.files.findIndex((f) => f.id === ref);
        lines.push(idx >= 0 ? `{{img:#${idx}}}` : "");
      } else {
        lines.push(`{{img:${ref}}}`);
      }
    } else {
      lines.push(blockText(block));
    }
  }
  return lines.join("\n");
}

/* body 字符串 → 按出现顺序的标记引用列表（含 #n 占位） */
function parseMarkers(body) {
  const out = [];
  for (const line of String(body || "").split("\n")) {
    const m = line.trim().match(IMG_MARKER_RE);
    if (m) out.push(m[1]);
  }
  return out;
}

function embedHtml(card, kind, ref) {
  let src = "", meta = "", flags = "";
  if (kind === "file") {
    const f = card.files.find((x) => x.id === ref);
    if (!f) return "";
    src = f.url;
    meta = `本次新上传：${f.name}（待保存）`;
  } else {
    src = urlOfAsset(ref);
    meta = ref;
    const hints = hintsFor(card.objId).filter((h) => h.asset_id === ref);
    if (hints.length) {
      const past = card.baseVersion > (hints[0].source_version ?? card.baseVersion);
      flags = `<div class="flags on-img">${hints.map((h) => flagHtml(h, past)).join("")}</div>`;
    }
  }
  return `<div class="img-embed" draggable="true" contenteditable="false"
    data-kind="${kind}" data-ref="${esc(ref)}" data-block-id="b${++_blockSeq}">
    <img src="${esc(src)}" alt="内嵌配图">${flags}
    <div class="embed-meta hint">${esc(meta)}</div></div>`;
}

function editorInnerHtml(card) {
  const lines = String(card.savedBody ?? "").split("\n");
  return lines.map((line) => {
    const m = line.trim().match(IMG_MARKER_RE);
    if (m) return embedHtml(card, m[1].startsWith("#") ? "file" : "asset", m[1]);
    return `<div class="body-block">${esc(line) || "<br>"}</div>`;
  }).join("");
}

/* 附图池：已保存 refs 中尚未内嵌进正文的图片（旧格式=全部；可拖入正文） */
function poolHtml(card) {
  const marked = new Set(parseMarkers(serializeEditor(card)));
  const items = card.savedImageIds.filter((id) => !marked.has(id));
  const hasMarker = marked.size > 0;
  const label = !items.length
    ? "附图：正文已内嵌全部配图。"
    : hasMarker
      ? "未内嵌图片（保存后将解除引用，除非也拖入正文）："
      : "附图（保存后仍是对象配图；可拖入正文内嵌，或用下方按钮插入）：";
  const thumbs = items.map((id) => {
    const av = availableImages().find((a) => a.asset_id === id);
    return `<img class="pool-item" src="${esc(urlOfAsset(id))}" alt="附图"
      draggable="true" data-pool-asset="${esc(id)}"
      title="${esc(av?.description || id)}">`;
  }).join("");
  return `<div class="img-pool" data-role="pool"><span class="hint">${esc(label)}</span>${thumbs}</div>`;
}

function statusBadge(card) {
  let text, cls;
  if (card.saving) { text = "保存中…"; cls = "st-saving"; }
  else if (card.error && card.error.includes("版本冲突")) { text = "版本冲突"; cls = "st-error"; }
  else if (card.error) { text = "保存失败"; cls = "st-error"; }
  else if (card.dirty) { text = "未保存修改"; cls = "st-dirty"; }
  else { text = `已保存 v${card.baseVersion}`; cls = "st-saved"; }
  return `<span class="save-badge ${cls}" data-role="status-badge">${esc(text)}</span>`;
}

function cardHtml(card) {
  const avail = availableImages();
  const options = avail.map((a) =>
    `<option value="${esc(a.asset_id)}">${esc(a.description || a.asset_id)}（${esc(a.asset_id)}）</option>`
  ).join("");
  return `<div class="obj-editor ${esc(card.otype)}" data-card-id="${esc(card.objId)}">
    <div class="head">
      <span class="badge">${TYPE_CN[card.otype] || esc(card.otype)}</span>
      <span class="obj-id hint">${esc(card.objId)}</span>
      ${statusBadge(card)}
    </div>
    ${flowReadoutHtml(card)}
    <label class="fld">标题
      <input class="obj-title-input" data-input="title" data-obj="${esc(card.objId)}"
             value="${esc(card.title)}">
    </label>
    ${boxFlagsHtml(card)}
    <div class="fld">正文（图片可拖入段落之间；点选图片后按 Delete 删除）
      <div class="obj-body-editor" data-role="editor" contenteditable="true"
           spellcheck="false" data-obj="${esc(card.objId)}">${editorInnerHtml(card)}</div>
    </div>
    ${poolHtml(card)}
    <details class="add-images">
      <summary>插入图片（不用拖拽时）</summary>
      <div class="row">
        <select data-input="avail-select" data-obj="${esc(card.objId)}">
          <option value="">— 选择任务内已有图片 —</option>${options}
        </select>
        <button class="small" data-action="insert-asset" data-obj="${esc(card.objId)}">插入到正文末尾</button>
      </div>
      <div class="row">
        <input type="file" data-input="pool-file" data-obj="${esc(card.objId)}"
               accept=".png,.jpg,.jpeg,image/png,image/jpeg" multiple>
        <button class="small" data-action="insert-files" data-obj="${esc(card.objId)}">上传并插入末尾</button>
        <span class="hint">新图仅支持 PNG/JPEG，单张 ≤10MB。</span>
      </div>
    </details>
    ${sourceDetailsHtml(card)}
    <div class="ops">
      <button class="small primary" data-action="save" data-obj="${esc(card.objId)}"
        ${card.dirty && !card.saving ? "" : "disabled"}>保存</button>
      <button class="small" data-action="discard" data-obj="${esc(card.objId)}"
        ${card.dirty ? "" : "hidden"}>放弃修改并刷新</button>
      <span class="err-line" data-role="err">${card.error ? esc(card.error) : ""}</span>
    </div>
  </div>`;
}

function makeCard(o) {
  return {
    objId: o.object_id, otype: o.otype, baseVersion: o.version,
    savedTitle: o.title, savedBody: o.body,
    savedImageIds: (o.image_refs || []).map((r) => r.asset_id),
    title: o.title,
    files: [],               // 本次新上传 [{id, file, url, name, size}]
    dirty: false, saving: false, error: "",
  };
}

function revokeCardTmp(card) {
  for (const f of card.files) {
    if (f.url) { try { URL.revokeObjectURL(f.url); } catch (e) {} }
  }
}

function syncCardsFromResult() {
  const objects = state.result?.objects || [];
  const seen = new Set();
  for (const o of objects) {
    seen.add(o.object_id);
    const card = state.cards.get(o.object_id);
    if (card && card.dirty) {
      card.otype = o.otype; // 保留未保存输入
    } else {
      const old = state.cards.get(o.object_id);
      if (old) revokeCardTmp(old);
      state.cards.set(o.object_id, makeCard(o));
    }
  }
  for (const id of [...state.cards.keys()]) {
    if (!seen.has(id)) {
      const card = state.cards.get(id);
      if (!card.dirty) { revokeCardTmp(card); state.cards.delete(id); }
    }
  }
}

function renderObjects() {
  const list = $("#objects-list");
  if (!state.result) { list.innerHTML = ""; return; }
  const frag = document.createDocumentFragment();
  for (const o of state.result.objects || []) {
    const card = state.cards.get(o.object_id);
    if (!card) continue;
    const existing = list.querySelector(cardRootSel(o.object_id));
    if (existing && card.dirty) {
      frag.appendChild(existing); // 脏卡保留现场编辑器 DOM
    } else {
      const tpl = document.createElement("template");
      tpl.innerHTML = cardHtml(card).trim();
      frag.appendChild(tpl.content.firstElementChild);
    }
  }
  list.replaceChildren(frag);
  const notes = [];
  const hiddenN = (state.result.hidden_object_ids || []).length;
  if (hiddenN) notes.push(`${hiddenN} 个受限对象对当前操作者隐藏（默认拒绝，不呈现内容）`);
  const missing = state.result.missing_object_refs || [];
  if (missing.length) notes.push("缺失引用：" + missing.map(esc).join("、"));
  if (!(state.result.objects || []).length) notes.push("该任务没有可见对象");
  if (notes.length) {
    list.insertAdjacentHTML("beforeend", `<p class="hint">${notes.map(esc).join("；")}</p>`);
  }
  updateSaveStateBar();
}

function updateSaveStateBar() {
  const n = [...state.cards.values()].filter((c) => c.dirty).length;
  const bar = $("#save-state-bar");
  if (n > 0) {
    bar.textContent = `● 有未保存修改（${n} 个对象）`;
    bar.className = "save-state-bar dirty";
  } else {
    bar.textContent = "所有修改已保存";
    bar.className = "save-state-bar clean";
  }
  const note = $("#results-download-note");
  note.textContent = n > 0
    ? "注意：此时下载得到的是上一次成功保存的版本（不含以上未保存修改）。"
    : "当前已保存结果与页面一致：下载即为最新内容。";
  updateExportNote();
  renderTasks();
}

/* 只刷新卡片外围（徽标/按钮/错误行/附图池），不触碰编辑器正文 DOM */
function refreshCardChrome(card) {
  const root = document.querySelector(cardRootSel(card.objId));
  if (!root) return;
  const tpl = document.createElement("template");
  tpl.innerHTML = statusBadge(card);
  const oldBadge = root.querySelector('[data-role="status-badge"]');
  oldBadge.replaceWith(tpl.content.firstElementChild);
  const saveBtn = root.querySelector('[data-action="save"]');
  saveBtn.disabled = !card.dirty || card.saving;
  const discardBtn = root.querySelector('[data-action="discard"]');
  discardBtn.hidden = !card.dirty;
  root.querySelector('[data-role="err"]').textContent = card.error || "";
  const pool = root.querySelector('[data-role="pool"]');
  if (pool) {
    const tpl2 = document.createElement("template");
    tpl2.innerHTML = poolHtml(card).trim();
    pool.replaceWith(tpl2.content.firstElementChild);
  }
}

function computeDirty(card) {
  if (card.title !== card.savedTitle) return true;
  if (serializeEditor(card) !== card.savedBody) return true;
  if (card.files.length) return true;
  return false;
}

function markCardChanged(card) {
  card.dirty = computeDirty(card);
  if (card.dirty) dirtyTasks.add(state.currentTask);
  else if (![...state.cards.values()].some((c) => c.dirty)) dirtyTasks.delete(state.currentTask);
  refreshCardChrome(card);
  updateSaveStateBar();
}

/* ---- 图片文件校验（客户端预检；服务端仍按魔数/上限硬校验） ---- */

async function fileMagicOk(file) {
  const head = new Uint8Array(await file.slice(0, 4).arrayBuffer());
  const png = head[0] === 0x89 && head[1] === 0x50 && head[2] === 0x4e && head[3] === 0x47;
  const jpg = head[0] === 0xff && head[1] === 0xd8 && head[2] === 0xff;
  return png || jpg;
}

async function validateImageFiles(files, alreadyNewBytes) {
  const errors = [];
  for (const f of files) {
    if (!(await fileMagicOk(f))) errors.push(`${f.name}：不是 PNG/JPEG（按文件内容判定）`);
    if (f.size > IMG_MAX_SINGLE) errors.push(`${f.name}：超过单张 10MB 上限`);
  }
  const total = (alreadyNewBytes || 0) + [...files].reduce((s, f) => s + f.size, 0);
  if (total > IMG_MAX_TOTAL) errors.push("本次保存的新图合计超过 20MB 上限，请分批保存");
  return errors;
}

function addFilesToCard(card, files) {
  const added = [];
  for (const f of files) {
    const entry = { id: "f" + (++_blockSeq) + "_" + f.name, file: f,
                    url: URL.createObjectURL(f), name: f.name, size: f.size };
    card.files.push(entry);
    added.push(entry);
  }
  return added;
}

/* ---- 编辑器落点（拖动指示） ---- */

function caretEl() {
  let el = $("#objects-list .drop-caret");
  if (!el) {
    el = document.createElement("div");
    el.className = "drop-caret";
    el.textContent = "落点";
  }
  return el;
}

function hideCaret() {
  const el = $("#objects-list .drop-caret");
  if (el) el.remove();
}

/* 计算落点：返回 {before: 块元素|null}（null=末尾） */
function dropBoundary(ed, clientY) {
  const blocks = [...ed.children].filter((b) => !b.classList.contains("drop-caret"));
  for (const b of blocks) {
    const r = b.getBoundingClientRect();
    if (clientY < r.top) return { before: b };
    if (clientY <= r.bottom) {
      return clientY < r.top + r.height / 2 ? { before: b } : { before: b.nextSibling };
    }
  }
  return { before: null };
}

function showCaret(ed, boundary) {
  const caret = caretEl();
  if (boundary.before instanceof Node) ed.insertBefore(caret, boundary.before);
  else ed.appendChild(caret);
}

/* ---- 内嵌图块操作 ---- */

function findBlock(objId, blockId) {
  return document.querySelector(
    `${cardRootSel(objId)} .img-embed[data-block-id="${CSS.escape(blockId)}"]`);
}

function insertEmbedAt(card, specs, boundary) {
  const ed = editorEl(card.objId);
  if (!ed) return;
  for (const spec of specs) {
    const tpl = document.createElement("template");
    tpl.innerHTML = embedHtml(card, spec.kind, spec.ref).trim();
    const el = tpl.content.firstElementChild;
    if (!el) continue;
    if (boundary && boundary.before instanceof Node) ed.insertBefore(el, boundary.before);
    else ed.appendChild(el);
  }
}

function swapEmbed(card, targetEl, kind, ref) {
  const tpl = document.createElement("template");
  tpl.innerHTML = embedHtml(card, kind, ref).trim();
  const fresh = tpl.content.firstElementChild;
  if (fresh) targetEl.replaceWith(fresh); // 换图：保位换图；旧图疑点提示不跟随（按 asset_id 重算）
}

async function handleInsertAsset(card) {
  const root = document.querySelector(cardRootSel(card.objId));
  const sel = root.querySelector('select[data-input="avail-select"]');
  if (!sel || !sel.value) return;
  insertEmbedAt(card, [{ kind: "asset", ref: sel.value }], { before: null });
  sel.value = "";
  markCardChanged(card);
}

async function handleInsertFiles(card, files) {
  if (!files.length) return;
  const existingBytes = card.files.reduce((s, f) => s + f.size, 0);
  const errors = await validateImageFiles(files, existingBytes);
  if (errors.length) {
    card.error = errors.join("；");
    refreshCardChrome(card);
    return;
  }
  const added = addFilesToCard(card, files);
  insertEmbedAt(card, added.map((f) => ({ kind: "file", ref: f.id })), { before: null });
  const input = document.querySelector(
    `${cardRootSel(card.objId)} input[data-input="pool-file"]`);
  if (input) input.value = "";
  card.error = "";
  markCardChanged(card);
}

/* ---- 编辑事件（委托） ---- */

const listRoot = $("#objects-list");

listRoot.addEventListener("input", (ev) => {
  const t = ev.target;
  const objId = t.dataset && t.dataset.obj;
  if (!objId) return;
  const card = state.cards.get(objId);
  if (!card) return;
  if (t.dataset.input === "title") { card.title = t.value; markCardChanged(card); }
  else if (t.dataset.role === "editor") { markCardChanged(card); }
});

listRoot.addEventListener("click", async (ev) => {
  const img = ev.target.closest(".img-embed");
  const editor = ev.target.closest('[data-role="editor"]');
  if (img && editor) {
    // 点选内嵌图（供 Delete 删除）；再点取消
    const wasSelected = img.classList.contains("selected");
    document.querySelectorAll("#objects-list .img-embed.selected")
      .forEach((x) => x.classList.remove("selected"));
    if (!wasSelected) img.classList.add("selected");
    return;
  }
  if (editor) {
    document.querySelectorAll("#objects-list .img-embed.selected")
      .forEach((x) => x.classList.remove("selected"));
    return;
  }
  const btn = ev.target.closest("[data-action]");
  if (!btn) return;
  const objId = btn.dataset.obj;
  const card = objId ? state.cards.get(objId) : null;
  if (!card) return;
  const action = btn.dataset.action;
  if (action === "save") {
    await saveCard(card.objId);
  } else if (action === "discard") {
    discardCard(card);
  } else if (action === "insert-asset") {
    await handleInsertAsset(card);
  } else if (action === "insert-files") {
    const input = document.querySelector(
      `${cardRootSel(card.objId)} input[data-input="pool-file"]`);
    await handleInsertFiles(card, input ? [...input.files] : []);
  }
});

listRoot.addEventListener("keydown", (ev) => {
  const editor = ev.target.closest && ev.target.closest('[data-role="editor"]');
  if (!editor) return;
  const objId = editor.dataset.obj;
  const card = state.cards.get(objId);
  if (!card) return;
  if (ev.key === "Escape") {
    document.querySelectorAll("#objects-list .img-embed.selected")
      .forEach((x) => x.classList.remove("selected"));
    return;
  }
  if (ev.key === "Delete" || ev.key === "Backspace") {
    const selected = editor.querySelector(".img-embed.selected");
    if (selected) {
      ev.preventDefault();
      selected.remove();
      card.error = "";
      markCardChanged(card);
    }
  }
});

/* 粘贴净化：只插入纯文本，避免富文本进正文 */
listRoot.addEventListener("paste", (ev) => {
  const editor = ev.target.closest && ev.target.closest('[data-role="editor"]');
  if (!editor) return;
  const text = ev.clipboardData ? ev.clipboardData.getData("text/plain") : "";
  if (text == null) return;
  ev.preventDefault();
  document.execCommand("insertText", false, text);
});

/* ---- 拖放（插入 / 移动 / 换图 / 覆盖） ---- */

listRoot.addEventListener("dragstart", (ev) => {
  const img = ev.target.closest && ev.target.closest(".img-embed");
  const pool = ev.target.closest && ev.target.closest(".pool-item");
  if (img) {
    const editor = img.closest('[data-role="editor"]');
    const payload = { objId: editor.dataset.obj, blockId: img.dataset.blockId,
                      kind: img.dataset.kind, ref: img.dataset.ref };
    ev.dataTransfer.setData("application/x-brflow-img", JSON.stringify(payload));
    ev.dataTransfer.setData("text/plain", payload.kind === "file"
      ? "" : `{{img:${payload.ref}}}`);
    ev.dataTransfer.effectAllowed = "move";
    img.classList.add("dragging");
  } else if (pool) {
    const editorCard = pool.closest(".obj-editor");
    const objId = editorCard ? editorCard.dataset.cardId : "";
    ev.dataTransfer.setData("application/x-brflow-img",
      JSON.stringify({ objId, source: "pool", assetId: pool.dataset.poolAsset }));
    ev.dataTransfer.effectAllowed = "copy";
  }
});

listRoot.addEventListener("dragend", () => {
  hideCaret();
  document.querySelectorAll("#objects-list .img-embed.dragging")
    .forEach((x) => x.classList.remove("dragging"));
});

listRoot.addEventListener("dragover", (ev) => {
  const editor = ev.target.closest && ev.target.closest('[data-role="editor"]');
  if (!editor) return;
  ev.preventDefault();
  ev.dataTransfer.dropEffect = ev.dataTransfer.types.includes("Files") ? "copy" : "move";
  showCaret(editor, dropBoundary(editor, ev.clientY));
});

listRoot.addEventListener("dragleave", (ev) => {
  const editor = ev.target.closest && ev.target.closest('[data-role="editor"]');
  if (editor && !editor.contains(ev.relatedTarget)) hideCaret();
});

listRoot.addEventListener("drop", async (ev) => {
  const editor = ev.target.closest && ev.target.closest('[data-role="editor"]');
  if (!editor) return;
  ev.preventDefault();
  hideCaret();
  const objId = editor.dataset.obj;
  const card = state.cards.get(objId);
  if (!card) return;
  const dt = ev.dataTransfer;
  const targetImg = document.elementFromPoint(ev.clientX, ev.clientY)?.closest(".img-embed");
  const raw = dt.getData("application/x-brflow-img");
  const boundary = dropBoundary(editor, ev.clientY);
  if (raw) {
    let d;
    try { d = JSON.parse(raw); } catch (e) { return; }
    if (d.objId !== objId) return; // 不跨对象拖动
    if (d.source === "pool") {
      if (targetImg) swapEmbed(card, targetImg, "asset", d.assetId);
      else insertEmbedAt(card, [{ kind: "asset", ref: d.assetId }], boundary);
    } else {
      const src = findBlock(objId, d.blockId);
      if (!src) return;
      if (targetImg && targetImg.dataset.blockId !== d.blockId) {
        // 拖到已有图上 = 换图（保位换图；被换下的旧图解除内嵌，保存时按契约校验）
        swapEmbed(card, targetImg, d.kind, d.ref);
        src.remove();
      } else {
        boundary2src(src, boundary, editor); // 移动排序（拖放结果即顺序）
      }
    }
    card.error = "";
    markCardChanged(card);
    return;
  }
  if (dt.files && dt.files.length) {
    if (targetImg) {
      // 新图拖到已有图上 = 覆盖（保位换图）
      const errors = await validateImageFiles([...dt.files],
        card.files.reduce((s, f) => s + f.size, 0));
      if (errors.length) { card.error = errors.join("；"); refreshCardChrome(card); return; }
      const added = addFilesToCard(card, [...dt.files]);
      swapEmbed(card, targetImg, "file", added[0].id);
    } else {
      await handleInsertFilesAt(card, [...dt.files], boundary);
      return;
    }
    card.error = "";
    markCardChanged(card);
  }
});

function boundary2src(src, boundary, editor) {
  if (boundary.before === src || boundary.before === src.nextSibling) return; // 位置未变
  if (boundary.before instanceof Node) editor.insertBefore(src, boundary.before);
  else editor.appendChild(src);
}

async function handleInsertFilesAt(card, files, boundary) {
  const existingBytes = card.files.reduce((s, f) => s + f.size, 0);
  const errors = await validateImageFiles(files, existingBytes);
  if (errors.length) { card.error = errors.join("；"); refreshCardChrome(card); return; }
  const added = addFilesToCard(card, files);
  insertEmbedAt(card, added.map((f) => ({ kind: "file", ref: f.id })), boundary);
  card.error = "";
  markCardChanged(card);
}

listRoot.addEventListener("dblclick", (ev) => {
  const img = ev.target.closest && ev.target.closest(".img-embed img, .pool-item");
  if (!img) return;
  $("#lightbox-img").src = img.getAttribute("src");
  $("#lightbox").classList.remove("hidden");
});

$("#lightbox").addEventListener("click", () => $("#lightbox").classList.add("hidden"));

function discardCard(card) {
  revokeCardTmp(card);
  card.title = card.savedTitle;
  card.files = [];
  card.error = "";
  card.dirty = false;
  const tpl = document.createElement("template");
  tpl.innerHTML = cardHtml(card).trim();
  const old = document.querySelector(cardRootSel(card.objId));
  if (old) old.replaceWith(tpl.content.firstElementChild);
  markCardChanged(card);
  refreshAfterChange(); // 放弃修改后按服务端当前保存状态校正该卡
}

/* 保存后 / 放弃后的结果刷新（R5）：刷新该对象与级联流程；
 * 合并时保留其他框的未保存输入。 */
async function refreshAfterChange() {
  const taskId = state.currentTask;
  if (!taskId) return;
  const seq = ++state.resultSeq;
  let r;
  try { r = await api("GET", `/api/tasks/${taskId}/result`); }
  catch (e) { return; }
  if (seq !== state.resultSeq || state.currentTask !== taskId) return; // 已切走
  state.result = r;
  syncCardsFromResult();
  renderObjects();
}

/* ---- 保存（base_version CAS；失败保留输入） ---- */

async function saveCard(objId) {
  const card = state.cards.get(objId);
  if (!card || card.saving || !card.dirty) return;
  const taskId = state.currentTask; // 固定发起时任务：切换不串存
  const body = serializeEditor(card);
  const markers = parseMarkers(body);
  const assetMarkers = markers.filter((id) => !id.startsWith("#"));

  // 客户端预检（服务端仍按冻结契约硬校验）
  const dupes = assetMarkers.filter((id, i) => assetMarkers.indexOf(id) !== i);
  if (dupes.length) {
    card.error = "同一图片在正文中出现多处标记（同一图片至多一处）："
      + [...new Set(dupes)].join("、");
    refreshCardChrome(card);
    return;
  }
  if (markers.some((id) => id.startsWith("#")) && !card.files.length) {
    card.error = "正文存在失效的新图占位，请重新拖入或上传新图后再保存";
    refreshCardChrome(card);
    return;
  }
  const totalBytes = card.files.reduce((s, f) => s + f.size, 0);
  if (totalBytes > IMG_MAX_TOTAL) {
    card.error = "本次保存的新图合计超过 20MB 上限，请先删除部分新图或分批保存";
    refreshCardChrome(card);
    return;
  }
  const dropped = card.savedImageIds.filter((id) => !assetMarkers.includes(id));
  if (markers.length && dropped.length) {
    const ok = window.confirm(
      "保存后以下图片将不再被该对象引用（正文未内嵌）：\n"
      + dropped.join("、") + "\n继续保存？");
    if (!ok) return;
  }

  card.saving = true;
  card.error = "";
  refreshCardChrome(card);
  state.savingCount += 1;
  updateDownloadLock();
  try {
    let resp;
    if (card.files.length) {
      // 文字 + 新图 + 位置一次原子保存（冻结契约 §3；#n 占位由服务端替换）
      const fd = new FormData();
      fd.append("edit", JSON.stringify({
        base_version: card.baseVersion, title: card.title, body,
        images: markers.map((id) => id.startsWith("#")
          ? { upload_index: Number(id.slice(1)) }
          : { asset_id: id }),
        reason: "工作台编辑",
      }));
      for (const f of card.files) fd.append("files", f.file, f.name);
      resp = await api("POST",
        `/api/tasks/${taskId}/objects/${objId}/edit-with-images`, fd, true);
    } else {
      // 恒同时提交 body 与 image_refs；有标记时 refs=标记出现顺序
      resp = await api("PATCH",
        `/api/tasks/${taskId}/objects/${objId}`,
        { base_version: card.baseVersion, title: card.title, body,
          image_refs: markers.length ? assetMarkers : card.savedImageIds,
          reason: "工作台编辑" });
    }
    // 成功：本地先落账（随后 GET 刷新校正；占位获得服务端真实 asset_id）
    card.baseVersion = resp.version;
    card.savedTitle = resp.title ?? card.title;
    card.savedBody = body;
    if (markers.length) card.savedImageIds = [...assetMarkers];
    card.dirty = false;
    card.error = "";
    dirtyTasks.delete(taskId);
    revokeCardTmp(card);
    card.files = [];
    await refreshAfterChange();
    await loadTasks();
  } catch (e) {
    card.error = e.message; // 失败保留全部输入（正文/标题/内嵌图不动）
  } finally {
    card.saving = false;
    state.savingCount -= 1;
    updateDownloadLock();
    refreshCardChrome(card);
    updateSaveStateBar();
  }
}

/* ---------- 任务切换防错存 ---------- */

function taskHasDirty(taskId) {
  return taskId && dirtyTasks.has(taskId) &&
    [...state.cards.values()].some((c) => c.dirty);
}

async function loadResult(taskId) {
  if (state.currentTask && state.currentTask !== taskId && taskHasDirty(state.currentTask)) {
    const ok = window.confirm(
      `任务 ${state.currentTask} 有未保存修改。\n切换任务将丢弃这些修改（已保存内容不受影响）。继续切换？`);
    if (!ok) {
      $("#results-task-select").value = state.currentTask; // 回退选择
      return;
    }
    for (const card of state.cards.values()) revokeCardTmp(card);
    dirtyTasks.delete(state.currentTask);
  }
  state.currentTask = taskId;
  const seq = ++state.resultSeq;
  state.result = null;
  state.cards = new Map();
  $("#objects-list").innerHTML = '<p class="hint">加载中…</p>';
  $("#results-task-label").textContent = "";
  let r;
  try {
    r = await api("GET", `/api/tasks/${taskId}/result`);
  } catch (e) {
    if (seq !== state.resultSeq || state.currentTask !== taskId) return; // 迟到旧响应
    $("#objects-list").innerHTML = `<p class="hint">${esc(e.message)}</p>`;
    return;
  }
  if (seq !== state.resultSeq || state.currentTask !== taskId) return;
  state.result = r;
  syncCardsFromResult();
  const models = Object.values(r.processing_snapshot || {})
    .filter((a) => a && a.model).map((a) => a.model);
  $("#results-task-label").textContent = `任务 ${taskId}` +
    (r.simulated ? "（模拟数据 SIMULATED）" : "") +
    (models.length ? " · 模型：" + [...new Set(models)].join("、") : " · 规则/模拟链路");
  renderObjects();
  updateExportNote();
}

/* ---------- 区域三：整理文档下载 ---------- */

function updateExportNote() {
  const taskId = $("#export-task-select").value;
  const note = $("#export-unsaved-note");
  if (taskId && dirtyTasks.has(taskId) && taskId === state.currentTask &&
      state.cards.size && [...state.cards.values()].some((c) => c.dirty)) {
    note.textContent = "该任务存在未保存修改：本次下载内容为上一次成功保存的版本（不含未保存改动）。";
    note.className = "download-note warn";
    note.hidden = false;
  } else if (taskId && dirtyTasks.has(taskId)) {
    note.textContent = "该任务存在未保存修改（见「整理结果」页）：本次下载内容为上一次成功保存的版本。";
    note.className = "download-note warn";
    note.hidden = false;
  } else {
    note.hidden = true;
  }
}

/* 保存请求进行中：下载按钮等待保存结束（计划 §1） */
function updateDownloadLock() {
  const busy = state.savingCount > 0;
  $("#export-btn").disabled = busy;
  $("#md-btn").disabled = busy;
  $("#export-lock-note").hidden = !busy;
}

$("#export-task-select").addEventListener("change", (ev) => {
  if (ev.target.value) loadExports(ev.target.value);
  updateExportNote();
});

$("#export-btn").addEventListener("click", async () => {
  const taskId = $("#export-task-select").value;
  if (!taskId) return setMsg("#export-msg", "请先选择任务", false);
  $("#export-btn").disabled = true;
  try {
    const snap = await api("POST", `/api/tasks/${taskId}/export-docx`);
    setMsg("#export-msg", `已生成：${snap.filename}（${snap.status === "ready" ? "完成" : snap.status}）` +
      (dirtyTasks.has(taskId) ? "——内容为上一次成功保存版本" : ""), true);
    window.location.href = snap.download_url;
    loadExports(taskId);
  } catch (e) { setMsg("#export-msg", e.message, false); }
  updateDownloadLock();
});

/* 统一知识 MD 下载（免批准交付通道）：文件为字节流，不走 api() JSON 封装；
 * 失败时后端返回 {detail} 结构化中文错误，原样展示。 */
$("#md-btn").addEventListener("click", async () => {
  const taskId = $("#export-task-select").value;
  if (!taskId) return setMsg("#export-msg", "请先选择任务", false);
  $("#md-btn").disabled = true;
  try {
    const resp = await fetch(`/api/tasks/${taskId}/knowledge.md`);
    if (!resp.ok) {
      let detail = `下载失败（HTTP ${resp.status}）`;
      try {
        const body = await resp.json();
        if (body && body.detail) detail = body.detail;
      } catch (e) { /* 非 JSON 错误体，保留默认提示 */ }
      throw new Error(detail);
    }
    const blob = await resp.blob();
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `knowledge-${taskId}.md`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(a.href);
    setMsg("#export-msg", "统一知识 MD 已下载（免批准交付；下载不推进审核状态）", true);
  } catch (e) { setMsg("#export-msg", e.message, false); }
  updateDownloadLock();
});

async function loadExports(taskId) {
  const tbody = $("#export-table tbody");
  tbody.innerHTML = "";
  try {
    const data = await api("GET", `/api/tasks/${taskId}/exports`);
    for (const e of data.exports) {
      const tr = document.createElement("tr");
      tr.innerHTML = `<td>${esc(e.ts)}</td><td>${esc(e.filename)}</td>
        <td>${esc(e.status)}</td>
        <td>${e.status === "ready"
          ? `<button class="small" onclick="window.location.href='/api/exports/${e.snapshot_id}/download'">下载</button>`
          : "—"}</td>`;
      tbody.appendChild(tr);
    }
  } catch (e) { tbody.innerHTML = `<tr><td colspan="4" class="hint">${esc(e.message)}</td></tr>`; }
}

/* ---------- 启动 ---------- */
(async function init() {
  try {
    await loadCaps();
    await loadTasks();
  } catch (e) {
    $("#cap-banner").textContent = "服务连接失败：" + e.message;
  }
})();
