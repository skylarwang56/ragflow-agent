"""审核报告导出（计划 Task 14）：HTML/MD/JSON 同数据源，离线单文件 + 转义。

边界（计划 Interfaces + AGENTS.md §6）：
- 角色：viewer/reviewer/admin 皆可（报告用于查看问题）；先查角色再查数据（默认拒绝）；
- 对象清单按 can_see 过滤：不可见 → 占位 {"object_id": None, "note": "无权限（已过滤）"}，
  不泄漏 ID/标题/版本；对象不存在的范围项同样按占位处理；
- Findings：计数与类型全量透明；主体标识与 evidence 按被引用资源 ACL 过滤为
  占位（P1 PR-2 口径，2026-10-28 用户确认），主体不可解析同占位处理；
- HTML：单文件零外部引用（无 CDN/外链 CSS/JS/script），全部资料内容经 html.escape；
- 写出走 Task 13 文件协议（kind="report"，文件名 report.html|md|json）；
  不改变任务状态；快照 manifest 记报告数据 + manifest_hash；
  on_ready 仅追加 export_report 事件（T13 评审注意：recover 补 ready 不重放
  on_ready，事件允许丢失——attempt 在 write_artifact 返回后独立落库，不受影响）。
"""
import html
import json
from pathlib import Path

from ..audit.service import append_event
from ..auth.service import can_see, require_role
from ..errors import BrflowError
from ..hashing import canonical_hash
from ..models.enums import Role
from ..review.findings_acl import participant_labels
from ..storage import ids
from ..util import utc_now_iso
from .files import write_artifact


def _collect(store, task_id: str, actor) -> dict:
    """汇总报告数据（HTML/MD/JSON 共用唯一数据源）。"""
    require_role(actor, Role.VIEWER, Role.REVIEWER, Role.ADMIN)
    task = store.get_task(task_id)
    if task is None:
        raise BrflowError(f"任务不存在：{task_id}")
    objects: list[dict] = []
    visible_ids: list[str] = []
    for oid, ver in sorted(task.scope["object_versions"].items()):
        obj = store.get_object(oid, ver)
        if obj is None or not can_see(actor, obj.access_labels):
            # 不可见/缺失：只留占位，不泄漏 ID/标题/版本（默认拒绝纪律）
            objects.append({"object_id": None, "note": "无权限（已过滤）"})
            continue
        visible_ids.append(oid)
        objects.append({"object_id": oid, "version": ver, "otype": obj.otype.value,
                        "title": obj.title, "review_state": obj.review_state.value})
    findings = []
    for f in store.findings_for_task(task_id):
        # P1 PR-2 口径：计数与类型对 viewer+ 透明；主体标识与证据按被引用
        # 资源的 ACL 过滤为占位（不泄漏 ID/标题/内容）。主体不可解析按不可见
        # 处理（展示路径占位、消解路径默认拒绝，语义一致）。
        base = {"id": f.finding_id, "kind": f.kind.value, "severity": f.severity.value,
                "subject_type": f.subject_type, "resolution": f.resolution.value}
        labels = participant_labels(store, f)
        if labels is not None and all(can_see(actor, list(ls)) for ls in labels):
            findings.append({**base, "subject": f.subject_id, "evidence": f.evidence})
        else:
            findings.append({**base, "subject": None,
                             "subject_note": "涉及不可见资源，已过滤",
                             "evidence": {"note": "证据已按权限过滤"}})
    reviews = [{"object_id": r.object_id, "version": r.version,
                "decision": r.decision.value, "reviewer": r.reviewer,
                "decided_at": r.decided_at}
               for r in store.approvals_for(visible_ids)]
    calls = [{"stage": c.stage, "adapter": c.adapter, "adapter_version": c.adapter_version,
              "model_identifier": c.model_identifier, "model_id_status": c.model_id_status,
              "duration_ms": c.duration_ms, "usage": c.usage, "status": c.status}
             for c in store.list_adapter_calls(task_id)]
    return {"simulated": True, "task_id": task_id, "status": task.status.value,
            "operator_view": actor.user_id, "objects": objects, "findings": findings,
            "reviews": reviews, "adapter_calls": calls,
            "note": "SIMULATED（虚构演示数据）——P0 离线报告"}


def render_html(data: dict) -> bytes:
    """单文件离线 HTML：无外部引用，全部数据经 html.escape 后输出。"""
    def esc(v) -> str:
        return html.escape(str(v))

    def evidence_json(e: dict) -> str:
        return esc(json.dumps(e, ensure_ascii=False, sort_keys=True))

    rows = []
    for o in data["objects"]:
        t = esc(o.get("title") or o.get("note") or "")
        rows.append(f"<tr><td>{esc(o.get('object_id') or '—')}</td>"
                    f"<td>{t}</td><td>{esc(o.get('review_state') or '')}</td></tr>")
    frows = "".join(
        f"<li>{esc(f['kind'])} / {esc(f['severity'])} / "
        f"{esc(f['subject_type'])}:{esc(f['subject'])} / {esc(f['resolution'])} "
        f"证据：<code>{evidence_json(f['evidence'])}</code></li>"
        for f in data["findings"]) or "<li>无</li>"
    vrows = "".join(
        f"<tr><td>{esc(r['object_id'])}</td><td>{esc(r['version'])}</td>"
        f"<td>{esc(r['decision'])}</td><td>{esc(r['reviewer'])}</td>"
        f"<td>{esc(r['decided_at'])}</td></tr>"
        for r in data["reviews"]) or '<tr><td colspan="5">无</td></tr>'
    crows = "".join(
        f"<tr><td>{esc(c['stage'])}</td><td>{esc(c['adapter'])} {esc(c['adapter_version'])}</td>"
        f"<td>{esc(c['model_identifier'] or '未用模型')}（{esc(c['model_id_status'])}）</td>"
        f"<td>{esc(c['duration_ms'])}ms</td><td>{evidence_json(c['usage'])}</td>"
        f"<td>{esc(c['status'])}</td></tr>"
        for c in data["adapter_calls"]) or '<tr><td colspan="6">无</td></tr>'
    doc = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>BR flow 审核报告（SIMULATED）</title></head><body>
<h1>BR flow 审核报告 —— SIMULATED（虚构演示数据）</h1>
<p>任务：{esc(data['task_id'])}　状态：{esc(data['status'])}　查看者：{esc(data['operator_view'])}</p>
<p>{esc(data['note'])}</p>
<h2>对象清单</h2><table border="1"><tr><th>ID</th><th>标题</th><th>状态</th></tr>{''.join(rows)}</table>
<h2>检查发现</h2><ul>{frows}</ul>
<h2>审核记录</h2><table border="1"><tr><th>对象</th><th>版本</th><th>决定</th><th>审核人</th><th>时间</th></tr>{vrows}</table>
<h2>调用记录摘要</h2><table border="1"><tr><th>阶段</th><th>适配器</th><th>模型</th><th>耗时</th><th>用量</th><th>状态</th></tr>{crows}</table>
<p>本报告由 P0 离线骨架生成：单文件、零外部引用，全部内容为虚构演示。</p>
</body></html>"""
    return doc.encode("utf-8")


def render_md(data: dict) -> bytes:
    lines = ["# 审核报告 —— SIMULATED（虚构演示数据）",
             f"- 任务：{data['task_id']}",
             f"- 状态：{data['status']}",
             f"- 查看者：{data['operator_view']}",
             f"- {data['note']}",
             "",
             "## 对象清单"]
    for o in data["objects"]:
        if o.get("object_id"):
            lines.append(f"- {o['object_id']} v{o['version']} {o.get('title', '')} {o.get('review_state', '')}")
        else:
            lines.append("- 无权限（已过滤）")
    lines += ["", "## 检查发现"]
    if data["findings"]:
        lines += [f"- {f['kind']} / {f['severity']} / {f['subject']} / {f['resolution']}"
                  f" 证据：{json.dumps(f['evidence'], ensure_ascii=False, sort_keys=True)}"
                  for f in data["findings"]]
    else:
        lines.append("- 无")
    lines += ["", "## 审核记录"]
    if data["reviews"]:
        lines += [f"- {r['object_id']} v{r['version']} {r['decision']} {r['reviewer']} {r['decided_at']}"
                  for r in data["reviews"]]
    else:
        lines.append("- 无")
    lines += ["", "## 调用记录摘要"]
    if data["adapter_calls"]:
        lines += [f"- {c['stage']} {c['adapter']}@{c['adapter_version']}"
                  f" 模型={c['model_identifier'] or '未用模型'}（{c['model_id_status']}）"
                  f" 耗时={c['duration_ms']}ms 用量={json.dumps(c['usage'], ensure_ascii=False, sort_keys=True)}"
                  f" 状态={c['status']}" for c in data["adapter_calls"]]
    else:
        lines.append("- 无")
    return "\n".join(lines).encode("utf-8")


def export_report(store, engine, settings, actor, task_id: str, fmt: str = "html") -> Path:
    """导出审核报告，返回最终文件路径；不改变任务状态。"""
    data = _collect(store, task_id, actor)
    if fmt == "html":
        payload, name = render_html(data), "report.html"
    elif fmt == "md":
        payload, name = render_md(data), "report.md"
    elif fmt == "json":
        payload, name = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"), "report.json"
    else:
        raise BrflowError(f"未知报告格式：{fmt}")
    sid = ids.new_snapshot_id()
    store.insert_snapshot({"id": sid, "kind": "report", "ts": utc_now_iso(),
                           "operator": actor.user_id, "task_id": task_id,
                           "manifest": data, "manifest_hash": canonical_hash(data),
                           "business_hash": canonical_hash(data)})
    path = write_artifact(store, engine, sid, settings.exports_dir, payload, filename=name,
                          on_ready=lambda conn: append_event(
                              conn, actor=actor.user_id, action="export_report",
                              entity_type="snapshot", entity_id=sid, task_id=task_id,
                              details={"fmt": fmt, "path": f"{sid}/{name}"}))
    store.insert_attempt(task_id, utc_now_iso(), actor.user_id, "created", sid, None)
    return path
