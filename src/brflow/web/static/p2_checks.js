/* P2 对照检查面板（会话 B 前端；vanilla JS，无外部依赖）。
 *
 * 归属：本文件由会话 B 唯一写入；index.html / style.css / app.js 归 M，
 * 接线方式（M 需做两件事，详见 .review-work/p2-delivery/B.md）：
 *   1. index.html 在对照检查区域加 <div id="p2-checks"></div> 并加载本文件；
 *   2. 任务选中后调用 window.P2Checks.render(taskId)。
 *
 * 边界（验收清单 §2）：
 * - 五态全部中文显示：未检查 / 机器提示一致（待人工确认） / 来源冲突 /
 *   不确定（待人工确认） / 检查失败；冲突与失败绝不用绿色；
 * - 机器提示一致明确标注"待人工确认"，不冒充人工确认，人工确认走正式审核；
 * - 证据可定位：图片链接、来源文档/小节（data-section 锚点）、原文/图注摘录、
 *   OCR/视觉描述（模拟链路可能如实为空，不编造）；来源章节受限时摘录保守
 *   隐藏并如实标注"摘录未显示"（excerpt_hidden，OBS-M-022，不泄露受限内容），
 *   且不生成定位按钮（响应定位已清空，跳转同步禁用）；
 * - 程序疑点（悬空/顺序/条件差异/缺步骤）只显示中文说明与建议，不自动处理；
 * - 处置按钮按状态生成（映射见 ALLOWED 派生），无批量清零入口；
 * - 处置失效（依据哈希变化）显著警示；处置不推进正式批准；
 * - 核心检查与 review 独立渲染：review 读取失败只影响其区域，不拖垮图文
 *   证据与处置（OBS-B-006）；
 * - 正文定位：小节标签为可点击按钮，派发 `p2:locate-section` 事件（detail
 *   含 document_id + section_id，M 的主页面监听后按文档+小节联合定位，
 *   避免跨文档同名小节误跳；OBS-B-007，滚动/跳转行为归主页面实现）；
 * - 过期响应不覆盖页面（OBS-B-008）：渲染带请求序号与当前任务校验，切换
 *   任务后迟到的旧任务响应（含失败与 review 异步回填）一律丢弃；处置成功
 *   后的刷新同样受守卫约束，不会把面板切回旧任务。
 */
"use strict";

(() => {
  const STATUS_CN = {
    unchecked: { label: "未检查", cls: "p2-st-unchecked" },
    confirmed_consistent: { label: "机器提示一致（待人工确认）", cls: "p2-st-consistent" },
    source_conflict: { label: "来源冲突", cls: "p2-st-conflict" },
    pending_confirm: { label: "不确定（待人工确认）", cls: "p2-st-pending" },
    check_failed: { label: "检查失败", cls: "p2-st-failed" },
  };

  /* 各状态可用的处置动作（与后端 ALLOWED_DISPOSITIONS 同源；仅控制按钮显隐，
     最终仍以后端校验为准——前端不承担权限/契约裁决）。 */
  const ACTIONS = {
    source_conflict: [
      ["keep_with_note", "保留原文并附警示"],
      ["revise_and_recheck", "修订后重检"],
      ["pending_manual", "留待人工确认"],
    ],
    pending_confirm: [
      ["keep_with_note", "保留原文并附警示"],
      ["revise_and_recheck", "修订后重检"],
      ["pending_manual", "留待人工确认"],
    ],
    check_failed: [
      ["recheck", "重查"],
      ["revise_and_recheck", "修订后重检"],
      ["pending_manual", "留待人工确认"],
    ],
    /* confirmed_consistent / unchecked：无处置入口（机器一致走正式审核批准；
       未检查无从处置）——不渲染按钮，仅说明。 */
  };

  const ACTION_LABEL = {
    keep_with_note: "保留原文并附警示",
    revise_and_recheck: "修订后重检",
    pending_manual: "留待人工确认",
    recheck: "重查",
  };

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  async function api(method, url, body) {
    const opts = { method, headers: {} };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const resp = await fetch(url, opts);
    let data = {};
    try { data = await resp.json(); } catch (e) { /* 非 JSON */ }
    if (!resp.ok) {
      const d = data.detail;
      throw new Error(typeof d === "string" ? d
        : d !== undefined && d !== null ? JSON.stringify(d)
        : "请求失败：" + resp.status);
    }
    return data;
  }

  function ensureStyle() {
    if (document.getElementById("p2-checks-style")) return;
    const st = document.createElement("style");
    st.id = "p2-checks-style";
    st.textContent = `
#p2-checks { font-size: 13px; }
#p2-checks .p2-summary { display: flex; gap: 10px; flex-wrap: wrap; margin: 6px 0; }
#p2-checks .p2-badge { padding: 2px 8px; border-radius: 10px; border: 1px solid #999; }
#p2-checks .p2-st-unchecked { background: #eee; color: #444; }
#p2-checks .p2-st-consistent { background: #e8f0fe; color: #1a56a0; border-color: #1a56a0; }
#p2-checks .p2-st-pending { background: #fff4e0; color: #9a6b00; border-color: #9a6b00; }
#p2-checks .p2-st-conflict { background: #fde8e8; color: #b02a2a; border-color: #b02a2a; }
#p2-checks .p2-st-failed { background: #222; color: #ffd7d7; border-color: #b02a2a; }
#p2-checks .p2-note { color: #666; margin: 4px 0; }
#p2-checks .p2-item { border: 1px solid #ccc; border-radius: 6px; padding: 8px; margin: 8px 0; }
#p2-checks .p2-item-head { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
#p2-checks .p2-img { max-height: 90px; border: 1px solid #aaa; vertical-align: middle; }
#p2-checks .p2-evidence { margin: 6px 0 2px 0; color: #333; white-space: pre-wrap; }
#p2-checks .p2-meta { color: #777; font-size: 12px; }
#p2-checks .p2-disp { margin-top: 6px; padding-top: 6px; border-top: 1px dashed #bbb; }
#p2-checks .p2-disp-valid { color: #1a56a0; }
#p2-checks .p2-disp-invalid { color: #b02a2a; font-weight: 600; }
#p2-checks .p2-btn { margin-right: 6px; }
#p2-checks .p2-warn { background: #fff4e0; border: 1px solid #9a6b00; color: #7a5500;
  padding: 6px 8px; border-radius: 4px; margin: 6px 0; }
#p2-checks .p2-err { background: #fde8e8; border: 1px solid #b02a2a; color: #b02a2a;
  padding: 6px 8px; border-radius: 4px; margin: 6px 0; }
#p2-checks .p2-review { border: 1px solid #ccc; border-radius: 6px; padding: 8px; margin: 10px 0; }
#p2-checks textarea.p2-note-input { width: 100%; min-height: 34px; margin-top: 4px; }
#p2-checks .p2-loc { border: none; background: none; color: #1a56a0; cursor: pointer;
  padding: 0; font: inherit; text-decoration: underline; }
`;
    document.head.appendChild(st);
  }

  /* 正文定位事件委托（单次安装）：点击小节标签 → 派发联合定位事件。
     滚动/跳转由主页面监听 p2:locate-section 实现（B 只负责发射端）。 */
  let delegateInstalled = false;
  function installLocateDelegate() {
    if (delegateInstalled) return;
    delegateInstalled = true;
    document.addEventListener("click", (ev) => {
      const btn = ev.target && ev.target.closest
        ? ev.target.closest(".p2-loc") : null;
      if (!btn) return;
      document.dispatchEvent(new CustomEvent("p2:locate-section", {
        detail: { document_id: btn.dataset.documentId || "",
                  section_id: btn.dataset.sectionId || "" },
        bubbles: true }));
    });
  }

  function dispositionHtml(item, taskId, stale) {
    const box = document.createElement("div");
    box.className = "p2-disp";
    const d = item.disposition;
    if (d) {
      const state = d.valid
        ? `<span class="p2-disp-valid">处置有效（${esc(ACTION_LABEL[d.action] || d.action)}，` +
          `由 ${esc(d.decided_by)} 于 ${esc(d.decided_at)} 记录）</span>`
        : `<span class="p2-disp-invalid">处置已失效：${esc(d.invalid_reason || "依据已变化")} ` +
          `——需重新处置。</span>`;
      box.innerHTML = state +
        (d.note ? `<div class="p2-evidence">处置备注：${esc(d.note)}</div>` : "");
    }
    const allowed = ACTIONS[item.status];
    if (!allowed) {
      const hint = item.status === "confirmed_consistent"
        ? "机器提示一致不是人工确认；确认走正式审核批准，此处不提供处置。"
        : "未检查的项没有处置入口（先运行检查）。";
      box.innerHTML += `<div class="p2-note">${esc(hint)}</div>`;
      return box;
    }
    const input = document.createElement("textarea");
    input.className = "p2-note-input";
    input.placeholder = "处置备注（保留原文时请写明保留理由与警示语）";
    box.appendChild(input);
    const btnRow = document.createElement("div");
    btnRow.style.marginTop = "4px";
    for (const [action, label] of allowed) {
      const btn = document.createElement("button");
      btn.className = "p2-btn";
      btn.textContent = label;
      btn.addEventListener("click", async () => {
        try {
          await api("POST",
            `/api/tasks/${encodeURIComponent(taskId)}/checks/asset/` +
            `${encodeURIComponent(item.asset_id)}/disposition`,
            { action, note: input.value });
          if (stale()) return;  // OBS-B-008：期间已切换任务，不得把面板切回旧任务
          await render(taskId);  // 重新拉取（含处置有效性与最新状态）
        } catch (e) {
          if (!stale()) showAlert(box, e.message);  // 过期面板不再报错
        }
      });
      btnRow.appendChild(btn);
    }
    box.appendChild(btnRow);
    return box;
  }

  function showAlert(box, message) {
    let el = box.querySelector(".p2-err");
    if (!el) { el = document.createElement("div"); el.className = "p2-err"; box.prepend(el); }
    el.textContent = message;  // textContent：后端消息原样呈现，不解析
  }

  function itemHtml(item, taskId, stale) {
    const st = STATUS_CN[item.status] || { label: item.status, cls: "p2-st-unchecked" };
    const div = document.createElement("div");
    div.className = "p2-item";
    div.dataset.assetId = item.asset_id;
    if (item.source && item.source.section_id) {
      div.dataset.section = item.source.section_id;  // 正文定位锚点
    }
    const head = document.createElement("div");
    head.className = "p2-item-head";
    head.innerHTML =
      `<span class="p2-badge ${st.cls}">${esc(st.label)}</span>` +
      (item.image_url
        ? `<a href="${esc(item.image_url)}" target="_blank" rel="noopener">` +
          `<img class="p2-img" src="${esc(item.image_url)}" alt="配图（点击查看原图）"></a>`
        : `<span class="p2-meta">（无图可显示：${esc(item.check_error || "证据缺失")}）</span>`) +
      `<span class="p2-meta">来源：${esc(item.source.document_id || "？")} / </span>`;
    // 正文定位按钮（OBS-B-007）：携带 document_id + section_id 联合定位事件
    if (!item.excerpt_hidden) {
      // OBS-M-022 补强：受限项不出定位按钮（响应已清空定位；禁用正文跳转）
      const loc = document.createElement("button");
      loc.className = "p2-loc";
      loc.type = "button";
      loc.title = "定位到该文档的此小节（按文档+小节联合定位）";
      loc.dataset.documentId = item.source.document_id || "";
      loc.dataset.sectionId = item.source.section_id || "";
      loc.textContent = `小节 ${item.source.section_id || "？"}`;
      head.appendChild(loc);
    }
    div.appendChild(head);

    const ev = [];
    if (item.caption_or_body_excerpt) ev.push("原文/图注：" + item.caption_or_body_excerpt);
    else if (item.excerpt_hidden) ev.push("原文/图注：（来源章节受限，摘录未显示）");
    if (item.ocr_text) ev.push("OCR：" + item.ocr_text);
    if (item.vision_description) ev.push("视觉描述：" + item.vision_description);
    if (!item.ocr_text && !item.vision_description) {
      ev.push("视觉观察/OCR：当前模拟链路未产生（如实留空，不编造）");
    }
    if (item.difference_summary) ev.push("差异：" + item.difference_summary);
    if (item.uncertainties && item.uncertainties.length) {
      ev.push("不确定点：" + item.uncertainties.join("；"));
    }
    if (item.check_error) ev.push("检查错误：" + item.check_error);
    const evDiv = document.createElement("div");
    evDiv.className = "p2-evidence";
    evDiv.textContent = ev.join("\n");  // textContent 防注入
    div.appendChild(evDiv);

    const meta = [];
    if (item.finding_ids && item.finding_ids.length) meta.push("疑点 " + item.finding_ids.length + " 条");
    if (item.model_identifier) meta.push("检查模型 " + item.model_identifier);
    if (item.prompt_version) meta.push("提示词 " + item.prompt_version);
    meta.push("适配器 " + (item.adapter || "—") + " " + (item.adapter_version || ""));
    if (item.object_refs && item.object_refs.length) {
      meta.push("引用对象 " + item.object_refs.map(
        (r) => `${r.object_id} v${r.version}`).join("、"));
    }
    const metaDiv = document.createElement("div");
    metaDiv.className = "p2-meta";
    metaDiv.textContent = meta.join(" · ");
    div.appendChild(metaDiv);

    div.appendChild(dispositionHtml(item, taskId, stale));
    return div;
  }

  function summaryHtml(data) {
    const s = data.summary;
    const order = ["unchecked", "confirmed_consistent", "source_conflict",
                   "pending_confirm", "check_failed"];
    const badges = order.map((k) => {
      const st = STATUS_CN[k];
      return `<span class="p2-badge ${st.cls}">${esc(st.label)}：${s[k] || 0}</span>`;
    });
    let html = `<div class="p2-summary">${badges.join("")}` +
      (data.hidden_assets ? `<span class="p2-badge p2-st-unchecked">无权限隐藏资产：${data.hidden_assets}</span>` : "") +
      (data.hidden_logic_findings ? `<span class="p2-badge p2-st-unchecked">无权限隐藏疑点：${data.hidden_logic_findings}</span>` : "") +
      `</div>`;
    if (data.note) html += `<div class="p2-note">${esc(data.note)}</div>`;
    return html;
  }

  function logicHtml(data) {
    if (!data.logic_findings || !data.logic_findings.length) {
      return `<div class="p2-note">程序疑点：无（确定性规则未发现悬空/顺序/条件差异/缺步骤）。</div>`;
    }
    const rows = data.logic_findings.map((f) =>
      `<div class="p2-warn"><b>${esc(f.kind_cn || f.kind)}</b>：${esc(f.detail)}</div>`);
    return `<div><b>程序疑点（只报告，不自动处理）</b></div>` + rows.join("");
  }

  function reviewHtml(rv) {
    const div = document.createElement("div");
    div.className = "p2-review";
    if (!rv.enabled) {
      div.innerHTML = `<b>轻量模型复核</b>：<span class="p2-note">未启用（默认关闭；` +
        `由服务端显式配置复核模型后可用，本页不发任何外部请求）。</span>`;
      return div;
    }
    const r = rv.report;
    if (!r) {
      div.innerHTML = `<b>轻量模型复核</b>：<span class="p2-note">已启用，尚未运行。</span>`;
      return div;
    }
    let html = `<b>轻量模型复核</b>　状态：${esc(r.status)}`;
    if (r.status === "completed") {
      html += `（仅建议，不改变对象、审批或发布状态；${esc(r.note)}）`;
      if (r.usage_unknown) html += `　<span class="p2-meta">用量：未知（服务未返回）</span>`;
    }
    if (r.status === "failed") html += `　<span class="p2-err">复核失败：${esc(r.error)}（失败≠通过）</span>`;
    div.innerHTML = html;
    if (rv.stale) {
      const w = document.createElement("div");
      w.className = "p2-warn";
      w.textContent = "复核依据已失效：" + (rv.stale_reason || "内容已修订") + "，需重新复核。";
      div.appendChild(w);
    }
    if (r.suggestions && r.suggestions.length) {
      const rows = r.suggestions.map((s) =>
        `<div class="p2-note">· ${esc(s.suggestion || "")}（对象 ` +
        `${esc(s.subject_object_id || "？")}）</div>`);
      div.insertAdjacentHTML("beforeend", "<div><b>建议（仅供参考）</b></div>" + rows.join(""));
    }
    return div;
  }

  let renderSeq = 0;      // OBS-B-008：渲染请求序号（过期响应不得更新页面）
  let currentTaskId = "";

  async function render(taskId) {
    const root = document.getElementById("p2-checks");
    if (!root || !taskId) return;
    ensureStyle();
    installLocateDelegate();
    currentTaskId = taskId;
    const seq = ++renderSeq;
    const stale = () => seq !== renderSeq || currentTaskId !== taskId;
    root.innerHTML = "<div class='p2-note'>对照检查加载中…</div>";
    // 核心检查独立拉取：失败时整体明确报错（核心不可用必须可见）
    let data;
    try {
      data = await api("GET", `/api/tasks/${encodeURIComponent(taskId)}/checks`);
    } catch (e) {
      if (stale()) return;  // OBS-B-008：过期请求的失败也不覆盖当前面板
      root.innerHTML = "";
      const err = document.createElement("div");
      err.className = "p2-err";
      err.textContent = "对照检查加载失败：" + e.message;
      root.appendChild(err);
      return;
    }
    if (stale()) return;  // OBS-B-008：迟到的旧任务响应丢弃（A 慢 B 快 → 显示 B）
    root.textContent = "";
    const h = document.createElement("div");
    h.innerHTML = "<h3>对照检查（图文证据 · 程序疑点 · 处置）</h3>";
    h.insertAdjacentHTML("beforeend", summaryHtml(data));
    root.appendChild(h);
    // review 区域独立（OBS-B-006）：其读取失败只影响该区域，
    // 图文证据与处置仍完全可用
    const reviewBox = document.createElement("div");
    reviewBox.className = "p2-review";
    reviewBox.innerHTML = "<span class='p2-note'>轻量复核状态读取中…</span>";
    root.appendChild(reviewBox);
    api("GET", `/api/tasks/${encodeURIComponent(taskId)}/review`)
      .then((rv) => {
        if (stale() || !reviewBox.isConnected) return;  // OBS-B-008：过期回填丢弃
        reviewBox.replaceWith(reviewHtml(rv));
      })
      .catch((e) => {
        if (stale() || !reviewBox.isConnected) return;
        reviewBox.className = "p2-warn";
        reviewBox.textContent = "轻量复核状态读取失败（不影响图文证据与处置）："
          + e.message;
      });
    root.insertAdjacentHTML("beforeend", logicHtml(data));
    for (const item of data.items) root.appendChild(itemHtml(item, taskId, stale));
  }

  window.P2Checks = { render };
})();
