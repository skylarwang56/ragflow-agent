/* Better Rag flow 工作台前端逻辑（vanilla JS，无外部依赖）。
   边界：操作者由服务端受控配置；本文件不携带任何身份；演示模式显著标记。 */
"use strict";

const $ = (sel) => document.querySelector(sel);
const state = { caps: null, tasks: [], result: null, currentTask: "" };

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

function setMsg(id, text, ok) {
  const el = $(id);
  el.textContent = text;
  el.className = "msg " + (ok ? "ok" : "err");
}

/* ---------- 能力标注（如实呈现：真实 / 模拟 / 规则） ---------- */
async function loadCaps() {
  state.caps = await api("GET", "/api/capabilities");
  const p = state.caps.processing;
  $("#cap-banner").innerHTML =
    `处理模式如实标注：解析 <b class="real">${p.parse}</b> · 视觉 <b class="sim">${p.vision}</b> · ` +
    `文本划分 <b>${p.text}</b> · 操作者 ${state.caps.operator} · ` +
    `上传上限 ${state.caps.max_upload_mb}MB · ${state.caps.unsupported_note}`;
}

/* ---------- 标签页 ---------- */
document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".panel").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    $("#" + btn.dataset.tab).classList.add("active");
    if (btn.dataset.tab === "tab-review") refreshReviewSelect();
    if (btn.dataset.tab === "tab-export") refreshExportSelect();
  });
});

/* ---------- 区域一：上传与任务 ---------- */
$("#upload-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const file = $("#file-input").files[0];
  if (!file) return setMsg("#upload-msg", "请先选择文件", false);
  if (!$("#fictional-check").checked) return setMsg("#upload-msg", "请先勾选虚构声明", false);
  const form = new FormData();
  form.append("file", file);
  form.append("fictional", "true");
  try {
    const doc = await api("POST", "/api/uploads", form, true);
    const t = await api("POST", "/api/tasks", { doc_ids: [doc.doc_id] });
    setMsg("#upload-msg", `已上传：${doc.filename}（${doc.simulated ? "模拟载荷" : "真实解析"}），任务 ${t.task_id} 已创建，请点"运行"`, true);
    $("#file-input").value = "";
    await loadTasks();
  } catch (e) { setMsg("#upload-msg", e.message, false); }
});

$("#demo-btn").addEventListener("click", async () => {
  try {
    const body = await api("POST", "/api/demo/task");
    setMsg("#demo-msg", `演示任务已创建：${body.task_id}（SIMULATED）`, true);
    await loadTasks();
  } catch (e) { setMsg("#demo-msg", e.message, false); }
});

const STATUS_CN = { new: "新建", processing: "处理中", pending_review: "待审核",
  failed: "失败", approved: "已审核", exported: "已导出" };

function taskActions(t) {
  const ops = [];
  if (["new", "failed"].includes(t.status) && !t.running)
    ops.push(`<button class="small" onclick="runTask('${t.task_id}')">运行</button>`);
  if (t.interrupted)
    ops.push(`<button class="small" onclick="runTask('${t.task_id}')">继续</button>`);
  if (["pending_review", "approved"].includes(t.status)) {
    ops.push(`<button class="small" onclick="openReview('${t.task_id}')">对照检查</button>`);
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
    const tr = document.createElement("tr");
    tr.innerHTML = `<td>${t.task_id}</td>
      <td><span class="badge ${t.status}">${STATUS_CN[t.status] || t.status}</span>
          ${t.simulated ? '<span class="badge simulated">模拟</span>' : ""}</td>
      <td>${t.stage || "—"}</td>
      <td>${notes.map((n) => `<div class="hint">${n}</div>`).join("")}</td>
      <td>${taskActions(t)}</td>`;
    tbody.appendChild(tr);
  }
}

async function loadTasks() {
  state.tasks = (await api("GET", "/api/tasks")).tasks;
  renderTasks();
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

window.openReview = function (taskId) {
  document.querySelector('[data-tab="tab-review"]').click();
  $("#review-task-select").value = taskId;
  loadResult(taskId);
};

window.openExport = function (taskId) {
  document.querySelector('[data-tab="tab-export"]').click();
  $("#export-task-select").value = taskId;
  loadExports(taskId);
};

/* ---------- 区域二：对照检查 ---------- */
async function refreshReviewSelect() {
  const sel = $("#review-task-select");
  sel.innerHTML = '<option value="">选择已完成的任务…</option>';
  // 先取最新任务列表再渲染，避免与页面初始加载竞态导致选项为空
  try { await loadTasks(); } catch (e) { /* 拉取失败时保留现有选项 */ }
  for (const t of state.tasks.filter((t) => t.scope_done !== false)) {
    if (!["pending_review", "approved", "processing"].includes(t.status)) continue;
    const opt = document.createElement("option");
    opt.value = t.task_id;
    opt.textContent = `${t.task_id}（${STATUS_CN[t.status] || t.status}${t.simulated ? "·模拟" : ""}）`;
    sel.appendChild(opt);
  }
}

$("#review-task-select").addEventListener("change", (ev) => {
  if (ev.target.value) loadResult(ev.target.value);
});

const TYPE_CN = { process: "流程", step: "步骤", section: "章节" };

function esc(s) {
  return String(s ?? "").replace(/[&<>"]/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
}

function sourceSectionsHtml(result) {
  return result.documents.map((doc) =>
    `<div class="source-section" data-doc="${doc.doc_id}">
       <h4>${esc(doc.filename)} ${doc.simulated ? '<span class="badge simulated">模拟载荷</span>' : ""}</h4>
       ${doc.sections.map((s) =>
         `<div class="source-section" data-section="${s.id}">
            <h4>${"｜".repeat(0)}${esc(s.heading)} <span class="hint">(L${s.level})</span></h4>
            <div class="text">${esc(s.text)}</div>
            ${doc.images.filter((i) => i.section_id === s.id).map((i) =>
              `<img src="${i.url}" data-sec="${s.id}" alt="配图" loading="lazy">`).join("")}
          </div>`).join("")}
     </div>`).join("");
}

function stepTitle(result, id) {
  const o = result.objects.find((o) => o.object_id === id);
  if (o) return o.title;
  if ((result.hidden_object_ids || []).includes(id)) return "（无权限内容已隐藏）";
  return id + "（缺失）";
}

function objectCardHtml(result, o) {
  const images = o.image_refs.map((r) =>
    `<img src="${r.url}" alt="对象配图" loading="lazy">`).join("");
  let flowBlock = "";
  if (o.otype === "process") {
    const flow = result.flows[o.object_id];
    if (flow) {
      flowBlock = `<ol class="flow-steps">${flow.steps.map((s, idx) =>
        `<li data-step="${s.step_object_id}">${esc(stepTitle(result, s.step_object_id))}
           ${Object.keys(s.conditions || {}).length
             ? `<span class="cond">条件：${esc(JSON.stringify(s.conditions))}</span>` : ""}
           <button class="small" onclick="moveStep('${o.object_id}',${flow.version},${idx},-1)">上移</button>
           <button class="small" onclick="moveStep('${o.object_id}',${flow.version},${idx},1)">下移</button>
         </li>`).join("")}</ol>`;
    }
  }
  const cond = Object.keys(o.applicability || {}).length
    ? `适用条件：${esc(JSON.stringify(o.applicability))}` : "";
  const loc = (o.source_refs || [])[0];
  const locText = loc && loc.locator && loc.locator.heading_path
    ? `来源位置：${esc(loc.locator.heading_path.join(" / "))}` : "";
  return `<div class="obj-card ${o.otype}" data-obj="${o.object_id}">
    <div class="head"><span class="title">${esc(o.title)}</span>
      <span class="badge">${TYPE_CN[o.otype] || o.otype}</span>
      <span class="badge ${o.review_state}">v${o.version} · 待审核</span></div>
    ${flowBlock}
    <div class="body">${esc(o.body)}</div>
    ${images}
    <div class="meta">${cond} ${cond && locText ? " · " : ""}${locText}</div>
    <div class="ops">
      <button class="small" onclick="locateSource('${o.object_id}')">定位来源</button>
      <button class="small" onclick="editCard('${o.object_id}')">编辑</button>
      ${o.otype !== "process" ? `<button class="small" onclick="splitCard('${o.object_id}')">拆分</button>` : ""}
      ${o.otype !== "process" ? `<button class="small" onclick="mergeCard('${o.object_id}')">合并…</button>` : ""}
    </div></div>`;
}

async function loadResult(taskId) {
  try {
    state.currentTask = taskId;
    state.result = await api("GET", `/api/tasks/${taskId}/result`);
  } catch (e) { alert(e.message); return; }
  const r = state.result;
  $("#review-task-label").textContent = `任务 ${taskId}` +
    (r.simulated ? "（模拟数据 SIMULATED）" : "");
  $("#source-list").innerHTML = sourceSectionsHtml(r);
  $("#object-list").innerHTML = r.objects.map((o) => objectCardHtml(r, o)).join("");
  const open = (r.findings || []).filter((f) => f.resolution === "open");
  $("#findings-bar").innerHTML = open.length
    ? `提示（不阻断下载）：${open.map((f) =>
        `<span class="item">${esc(f.kind)}：${esc(f.subject_id)}</span>`).join("")}`
    : "";
  document.querySelectorAll("#object-list img, #source-list img").forEach((img) => {
    img.addEventListener("click", () => {
      $("#lightbox-img").src = img.src;
      $("#lightbox").classList.remove("hidden");
    });
  });
}

$("#lightbox").addEventListener("click", () => $("#lightbox").classList.add("hidden"));

window.locateSource = function (objId) {
  const r = state.result;
  const obj = r.objects.find((o) => o.object_id === objId);
  if (!obj) return;
  const ref = (obj.source_refs || [])[0];
  const docId = ref && ref.document_id;
  const loc = (ref && ref.locator) || {};
  // 定位纪律：DOM 查询用 [data-doc][data-section] 复合选择器限定到该文档容器，
  // **只在该文档内**解析章节；章节标题在跨文档/同文档都可能重名，不作为身份
  // 依据——仅当按标题在该文档内唯一命中时才采用；无唯一位置时不高亮，如实提示。
  let sectionId = loc.section_id || "";
  if (!sectionId && Array.isArray(loc.heading_path) && loc.heading_path.length) {
    const doc = (r.documents || []).find((d) => d.doc_id === docId);
    const wanted = loc.heading_path[loc.heading_path.length - 1];
    const hits = doc ? (doc.sections || []).filter((s) => s.heading === wanted) : [];
    if (hits.length === 1) sectionId = hits[0].id;
  }
  const target = (docId && sectionId && document.querySelector(
    `#source-list [data-doc="${docId}"] [data-section="${sectionId}"]`)) || null;
  if (!target) return alert("来源定位不足：无法唯一确定来源章节（已避免高亮其他文档/章节）");
  target.scrollIntoView({ behavior: "smooth", block: "center" });
  target.classList.add("flash");
  setTimeout(() => target.classList.remove("flash"), 1600);
};

window.editCard = function (objId) {
  const r = state.result;
  const obj = r.objects.find((o) => o.object_id === objId);
  if (!obj) return;
  const title = prompt("修改标题（取消则不动）：", obj.title);
  if (title === null) return;
  const body = prompt("修改正文：", obj.body);
  if (body === null) return;
  applyEdit(objId, obj.version, { title, body, reason: "工作台编辑" });
};

async function applyEdit(objId, baseVersion, payload) {
  try {
    // base_version 为服务端 CAS 乐观锁必需字段（缺省会被 422 拒绝）
    await api("PATCH", `/api/tasks/${state.currentTask}/objects/${objId}`,
              Object.assign({ base_version: baseVersion }, payload));
    await loadResult(state.currentTask);
    await loadTasks();
  } catch (e) { alert(e.message); }
}

window.splitCard = function (objId) {
  const obj = state.result.objects.find((o) => o.object_id === objId);
  if (!obj) return;
  const paras = obj.body.split(/\n+/).filter((s) => s.trim());
  if (paras.length < 2) return alert("正文少于两段，无法按段拆分；请直接编辑内容。");
  const mid = Math.ceil(paras.length / 2);
  const head = prompt("上半部分标题：", obj.title + "（上）");
  if (head === null) return;
  const tail = prompt("下半部分标题：", obj.title + "（下）");
  if (tail === null) return;
  api("POST", `/api/tasks/${state.currentTask}/objects/${objId}/split`, {
    base_version: obj.version, head_title: head, tail_title: tail,
    body_head: paras.slice(0, mid).join("\n"),
    body_tail: paras.slice(mid).join("\n"),
    head_image_refs: obj.image_refs.map((r) => r.asset_id),
  }).then(() => loadResult(state.currentTask)).catch((e) => alert(e.message));
};

window.mergeCard = function (objId) {
  const other = prompt("输入要合并的另一张卡片的对象 ID（对照检查右侧卡片可复制）：");
  if (!other) return;
  const target = state.result.objects.find((o) => o.object_id === other.trim());
  if (!target) return alert("找不到该对象 ID");
  const title = prompt("合并后的标题：", objId + " + " + other);
  if (title === null) return;
  api("POST", `/api/tasks/${state.currentTask}/objects/merge`, {
    first: { object_id: objId, version: state.result.objects.find((o) => o.object_id === objId).version },
    second: { object_id: target.object_id, version: target.version },
    title,
  }).then(() => loadResult(state.currentTask)).catch((e) => alert(e.message));
};

window.moveStep = function (flowId, flowVersion, idx, dir) {
  const flow = state.result.flows[flowId];
  const order = flow.steps.map((s) => s.step_object_id);
  const j = idx + dir;
  if (j < 0 || j >= order.length) return;
  [order[idx], order[j]] = [order[j], order[idx]];
  api("POST", `/api/tasks/${state.currentTask}/flows/${flowId}/reorder`, {
    base_version: flowVersion, step_object_ids: order,
  }).then(() => loadResult(state.currentTask)).catch((e) => alert(e.message));
};

/* ---------- 区域三：整理文档下载 ---------- */
async function refreshExportSelect() {
  const sel = $("#export-task-select");
  sel.innerHTML = '<option value="">选择任务…</option>';
  // 同 refreshReviewSelect：先取最新任务列表再渲染，避免竞态
  try { await loadTasks(); } catch (e) { /* 拉取失败时保留现有选项 */ }
  for (const t of state.tasks) {
    if (!["pending_review", "approved", "exported"].includes(t.status)) continue;
    const opt = document.createElement("option");
    opt.value = t.task_id;
    opt.textContent = `${t.task_id}（${STATUS_CN[t.status]}${t.simulated ? "·模拟" : ""}）`;
    sel.appendChild(opt);
  }
}

$("#export-task-select").addEventListener("change", (ev) => {
  if (ev.target.value) loadExports(ev.target.value);
});

$("#export-btn").addEventListener("click", async () => {
  const taskId = $("#export-task-select").value;
  if (!taskId) return setMsg("#export-msg", "请先选择任务", false);
  $("#export-btn").disabled = true;
  try {
    const snap = await api("POST", `/api/tasks/${taskId}/export-docx`);
    setMsg("#export-msg", `已生成：${snap.filename}（${snap.status === "ready" ? "完成" : snap.status}）`, true);
    window.location.href = snap.download_url;
    loadExports(taskId);
  } catch (e) { setMsg("#export-msg", e.message, false); }
  $("#export-btn").disabled = false;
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
