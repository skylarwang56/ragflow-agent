"""浏览器工作台 Web API 测试（W4）：三区域后端、Host/Origin 防护、TaskManager、
演示模式、导出下载与路径穿越拒绝。

边界依据：用户启动 Prompt §二/§三/§四（本机回环监听、受控操作者无身份下拉框、
上传强制虚构声明、页面如实标注真实/模拟、免批准下载整理文档、不覆盖历史导出）。
TestClient 走 ASGI 传输不触网（conftest 离线守卫依然有效）。
"""
import io
import json
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import docxkit  # noqa: E402

from brflow.export.docx import export_organized_docx  # noqa: E402
from brflow.web.app import create_app  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
_BASE = "http://127.0.0.1:8765"  # Host 守卫只放行回环名


@pytest.fixture()
def web(settings):
    from brflow.auth.service import load_identities
    from brflow.storage.db import make_engine
    from brflow.storage.repo import Store
    from brflow.storage.schema import upgrade_to_head

    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.db_url)
    upgrade_to_head(engine)
    store = Store(engine, settings)
    settings.identities_file.parent.mkdir(parents=True, exist_ok=True)
    seed = json.loads((ROOT / "config" / "identities.example.json").read_text(encoding="utf-8"))
    settings.identities_file.write_text(json.dumps(seed, ensure_ascii=False), encoding="utf-8")
    registry = load_identities(settings.identities_file)
    app = create_app(store, registry, settings)
    from fastapi.testclient import TestClient

    with TestClient(app, base_url=_BASE) as client:
        yield client, store, settings, registry


def _build_manual_to_bytes() -> bytes:
    """docxkit.build_manual 落盘后读回字节（构造器以路径为接口）。"""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "虚构手册.docx"
        docxkit.build_manual(p)
        return p.read_bytes()


def _upload_manual(client, name="虚构手册.docx"):
    data = _build_manual_to_bytes()
    resp = client.post("/api/uploads", files={"file": (name, data,
                                                      "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
                       data={"fictional": "true"})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _create_and_poll(client, doc_id, timeout=60.0):
    resp = client.post("/api/tasks", json={"doc_ids": [doc_id]})
    assert resp.status_code == 200, resp.text
    task_id = resp.json()["task_id"]
    resp = client.post(f"/api/tasks/{task_id}/run")
    assert resp.status_code == 202, resp.text
    return _poll(client, task_id, timeout)


def _poll(client, task_id, timeout=60.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        info = client.get(f"/api/tasks/{task_id}").json()
        if info["status"] in ("pending_review", "failed", "approved", "exported"):
            return info
        time.sleep(0.1)
    raise AssertionError(f"任务未在 {timeout}s 内到达终态：{info}")


# ---------------------------------------------------------------- W4.1 骨架


def test_health_ok(web):
    client, _, _, _ = web
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_capabilities_honest_modes(web):
    client, _, settings, _ = web
    body = client.get("/api/capabilities").json()
    suffixes = {f["suffix"] for f in body["formats"]}
    assert suffixes == {".docx", ".json"}
    assert body["max_upload_mb"] == settings.upload_max_mb
    modes = body["processing"]
    assert "真实" in modes["parse"] and "模拟" in modes["vision"]
    assert "规则" in modes["text"]
    assert body["operator"] == settings.web_actor
    assert body["fictional_declaration_required"] is True
    assert "PDF" in body["unsupported_note"]


def test_foreign_host_rejected(web):
    client, _, _, _ = web
    resp = client.get("/api/health", headers={"Host": "evil.example.com"})
    assert resp.status_code == 403
    assert "回环" in resp.json()["detail"]


def test_cross_origin_rejected_same_origin_allowed(web):
    client, _, _, _ = web
    resp = client.post("/api/tasks", json={"doc_ids": []},
                       headers={"Origin": "http://evil.example.com"})
    assert resp.status_code == 403
    # 同源 Origin 放行（错误由业务层给出，而不是 403）
    resp = client.post("/api/tasks", json={"doc_ids": ["none"]},
                       headers={"Origin": _BASE})
    assert resp.status_code != 403


# ---------------------------------------------------------------- W4.2 上传/任务


def test_upload_requires_fictional_declaration(web):
    client, _, _, _ = web
    data = _build_manual_to_bytes()
    resp = client.post("/api/uploads", files={"file": ("虚构手册.docx", data, "application/octet-stream")},
                       data={"fictional": "false"})
    assert resp.status_code == 400
    assert "虚构" in resp.json()["detail"]


def test_upload_docx_registers_document(web):
    client, store, _, _ = web
    body = _upload_manual(client)
    assert body["simulated"] is False
    assert body["filename"] == "虚构手册.docx"
    docs = client.get("/api/documents").json()["documents"]
    assert any(d["doc_id"] == body["doc_id"] for d in docs)
    assert store.get_document(body["doc_id"]) is not None


def test_upload_rejects_pdf_and_oversize(web, monkeypatch):
    client, _, settings, _ = web
    resp = client.post("/api/uploads", files={"file": ("扫描件.pdf", b"%PDF-1.4 fake", "application/pdf")},
                       data={"fictional": "true"})
    assert resp.status_code == 400
    assert "PDF" in resp.json()["detail"]
    settings.upload_max_mb = 0  # 压缩上限以测拒绝路径
    resp = client.post("/api/uploads", files={"file": ("a.docx", b"PK\x03\x04tiny", "application/octet-stream")},
                       data={"fictional": "true"})
    assert resp.status_code == 413
    assert "大小" in resp.json()["detail"]


def test_create_run_poll_task(web):
    client, _, _, _ = web
    doc = _upload_manual(client)
    info = _create_and_poll(client, doc["doc_id"])
    assert info["status"] == "pending_review"
    assert info["failure_reason"] in (None, "")
    assert info["stage"] == "checks"
    assert any(i["key"] == "checks:finalize" and i["status"] == "done"
               for i in info["checkpoint_items"])


def test_run_while_running_conflict_409(web, monkeypatch):
    client, _, _, _ = web
    doc = _upload_manual(client)
    task_id = client.post("/api/tasks", json={"doc_ids": [doc["doc_id"]]}).json()["task_id"]
    import brflow.web.tasks as web_tasks

    real_run = web_tasks.run_task
    started, release = threading.Event(), threading.Event()

    def slow_run(*a, **kw):
        started.set()
        assert release.wait(timeout=30)
        return real_run(*a, **kw)

    monkeypatch.setattr(web_tasks, "run_task", slow_run)
    try:
        assert client.post(f"/api/tasks/{task_id}/run").status_code == 202
        assert started.wait(timeout=10)
        resp = client.post(f"/api/tasks/{task_id}/run")
        assert resp.status_code == 409
    finally:
        release.set()
    monkeypatch.undo()
    info = _poll(client, task_id)
    assert info["status"] == "pending_review"


def test_interrupted_task_listed_and_continue(web):
    client, store, _, _ = web
    doc = _upload_manual(client)
    task_id = client.post("/api/tasks", json={"doc_ids": [doc["doc_id"]]}).json()["task_id"]
    # 直接改库模拟"服务上次运行中断"遗留 processing
    from sqlalchemy import text

    with store.engine.begin() as conn:
        conn.execute(text("UPDATE build_tasks SET status='processing' WHERE id=:i"),
                     {"i": task_id})
    listing = client.get("/api/tasks").json()["tasks"]
    entry = next(t for t in listing if t["task_id"] == task_id)
    assert entry["interrupted"] is True
    assert "中断" in entry["status_note"]
    resp = client.post(f"/api/tasks/{task_id}/continue")
    assert resp.status_code == 202
    info = _poll(client, task_id)
    assert info["status"] == "pending_review"


def test_failure_reason_surfaced(web):
    client, store, _, _ = web
    doc = _upload_manual(client)
    task_id = client.post("/api/tasks", json={"doc_ids": [doc["doc_id"]]}).json()["task_id"]
    # 删除资产使执行在领取后失败（引用校验在 stages 内）→ 任务转 failed 并留中文 note
    from sqlalchemy import text

    with store.engine.begin() as conn:
        conn.execute(text("DELETE FROM assets"))
    client.post(f"/api/tasks/{task_id}/run")
    info = _poll(client, task_id)
    assert info["status"] == "failed"
    assert info["failure_reason"]  # 中文失败原因来自 task_transition 审计 note


# ---------------------------------------------------------------- W4.3 结果/编辑


def _runned_task(client):
    doc = _upload_manual(client)
    info = _create_and_poll(client, doc["doc_id"])
    assert info["status"] == "pending_review", info
    return doc, info


def test_result_view_structure(web):
    client, _, _, _ = web
    doc, info = _runned_task(client)
    result = client.get(f"/api/tasks/{info['task_id']}/result").json()
    assert result["documents"][0]["doc_id"] == doc["doc_id"]
    sections = result["documents"][0]["sections"]
    assert any("受试者数据查询流程" in s["heading"] for s in sections)
    objs = result["objects"]
    assert {o["otype"] for o in objs} >= {"process", "step"}
    flows = result["flows"]
    assert len(flows) == 2
    for fid, flow in flows.items():
        positions = [s["position"] for s in flow["steps"]]
        assert positions == sorted(positions)
    step_ids = {s["step_object_id"] for s in next(iter(flows.values()))["steps"]}
    assert step_ids <= {o["object_id"] for o in objs}
    img_urls = [u["url"] for o in objs for u in o["image_refs"]]
    assert img_urls and all(u.startswith("/api/assets/") for u in img_urls)


def test_edit_then_result_reflects_and_stale_conflict(web):
    client, _, _, _ = web
    _, info = _runned_task(client)
    result = client.get(f"/api/tasks/{info['task_id']}/result").json()
    step = next(o for o in result["objects"] if o["otype"] == "step")
    resp = client.patch(
        f"/api/tasks/{info['task_id']}/objects/{step['object_id']}",
        json={"base_version": step["version"], "title": "修订后的步骤标题", "reason": "测试修订"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["version"] == step["version"] + 1
    result2 = client.get(f"/api/tasks/{info['task_id']}/result").json()
    assert any(o["title"] == "修订后的步骤标题" for o in result2["objects"])
    # 陈旧 base_version → 409（版本冲突，中文提示）
    resp = client.patch(
        f"/api/tasks/{info['task_id']}/objects/{step['object_id']}",
        json={"base_version": step["version"], "title": "再次修订"})
    assert resp.status_code == 409
    assert "版本冲突" in resp.json()["detail"]


def test_split_via_api(web):
    client, _, _, _ = web
    _, info = _runned_task(client)
    result = client.get(f"/api/tasks/{info['task_id']}/result").json()
    step = next(o for o in result["objects"] if o["otype"] == "step")
    resp = client.post(
        f"/api/tasks/{info['task_id']}/objects/{step['object_id']}/split",
        json={"base_version": step["version"], "head_title": "上半（修订）",
              "tail_title": "下半（修订）", "body_head": "上半正文",
              "body_tail": "下半正文", "head_image_refs": []})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["head"]["object_id"] != body["tail"]["object_id"]
    result2 = client.get(f"/api/tasks/{info['task_id']}/result").json()
    titles = {o["title"] for o in result2["objects"]}
    assert {"上半（修订）", "下半（修订）"} <= titles


def test_merge_via_api(web):
    client, _, _, _ = web
    _, info = _runned_task(client)
    result = client.get(f"/api/tasks/{info['task_id']}/result").json()
    steps = [o for o in result["objects"] if o["otype"] == "step"][:2]
    resp = client.post(
        f"/api/tasks/{info['task_id']}/objects/merge",
        json={"first": {"object_id": steps[0]["object_id"], "version": steps[0]["version"]},
              "second": {"object_id": steps[1]["object_id"], "version": steps[1]["version"]},
              "title": "合并后的步骤"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["title"] == "合并后的步骤"


def test_reorder_via_api(web):
    client, _, _, _ = web
    _, info = _runned_task(client)
    result = client.get(f"/api/tasks/{info['task_id']}/result").json()
    fid, flow = next(iter(result["flows"].items()))
    order = [s["step_object_id"] for s in flow["steps"]]
    resp = client.post(
        f"/api/tasks/{info['task_id']}/flows/{fid}/reorder",
        json={"base_version": flow["version"], "step_object_ids": list(reversed(order))})
    assert resp.status_code == 200, resp.text
    result2 = client.get(f"/api/tasks/{info['task_id']}/result").json()
    flow2 = result2["flows"][fid]
    assert [s["step_object_id"] for s in flow2["steps"]] == list(reversed(order))


def test_client_identity_header_ignored_configured_actor_used(web):
    client, store, settings, _ = web
    _, info = _runned_task(client)
    result = client.get(f"/api/tasks/{info['task_id']}/result").json()
    step = next(o for o in result["objects"] if o["otype"] == "step")
    resp = client.patch(
        f"/api/tasks/{info['task_id']}/objects/{step['object_id']}",
        json={"base_version": step["version"], "title": "忽略伪造身份"},
        headers={"X-User-Id": "mallory"})
    assert resp.status_code == 200  # 客户端身份头不生效：仍以受控操作者执行
    events = store.events_for_task(info["task_id"], action="workbench_edit_applied")
    assert events and events[0]["actor"] == settings.web_actor


def test_unconfigured_web_actor_rejected(web, monkeypatch):
    client, _, settings, _ = web
    _, info = _runned_task(client)
    result = client.get(f"/api/tasks/{info['task_id']}/result").json()
    step = next(o for o in result["objects"] if o["otype"] == "step")
    settings.web_actor = "ghost"  # 配置了未注册身份：写操作明确拒绝
    resp = client.patch(
        f"/api/tasks/{info['task_id']}/objects/{step['object_id']}",
        json={"base_version": step["version"], "title": "不应生效"})
    assert resp.status_code == 403


def test_invisible_asset_denied(web):
    client, store, _, _ = web
    _, info = _runned_task(client)
    result = client.get(f"/api/tasks/{info['task_id']}/result").json()
    asset_id = next(u["asset_id"] for o in result["objects"] for u in o["image_refs"])
    assert client.get(f"/api/assets/{asset_id}").status_code == 200
    from sqlalchemy import text

    with store.engine.begin() as conn:
        conn.execute(text("UPDATE assets SET access_labels=:l WHERE id=:i"),
                     {"l": '["blinded_real"]', "i": asset_id})  # alice 无此标签
    resp = client.get(f"/api/assets/{asset_id}")
    assert resp.status_code == 403


# ---------------------------------------------------------------- W4.4 导出/下载


def test_export_and_download_roundtrip(web):
    client, _, _, _ = web
    _, info = _runned_task(client)
    resp = client.post(f"/api/tasks/{info['task_id']}/export-docx")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["filename"] == "整理文档.docx"
    assert body["status"] == "ready"
    dl = client.get(f"/api/exports/{body['snapshot_id']}/download")
    assert dl.status_code == 200
    assert dl.content[:2] == b"PK"
    from urllib.parse import unquote

    disposition = dl.headers.get("content-disposition") or ""
    assert "整理文档" in unquote(disposition)  # RFC 5987 编码的中文文件名
    listing = client.get(f"/api/tasks/{info['task_id']}/exports").json()["exports"]
    assert any(e["snapshot_id"] == body["snapshot_id"] and e["status"] == "ready"
               for e in listing)


def test_download_requires_ready(web):
    client, store, _, _ = web
    _, info = _runned_task(client)
    store.insert_snapshot({"id": "snap_notready", "kind": "docx",
                           "ts": "2026-10-28T00:00:00Z", "operator": "alice",
                           "task_id": info["task_id"], "manifest": {"kind": "docx"},
                           "manifest_hash": "h", "business_hash": "b",
                           "prev_snapshot_id": None})
    resp = client.get("/api/exports/snap_notready/download")
    assert resp.status_code == 409
    assert "就绪" in resp.json()["detail"] or "未完成" in resp.json()["detail"]


def test_download_blocks_path_traversal_and_unknown(web):
    client, store, _, _ = web
    _, info = _runned_task(client)
    for sid, root in (("snap_trav", "../evil"), ("snap_abs", "C:/Windows")):
        store.insert_snapshot({"id": sid, "kind": "docx",
                               "ts": "2026-10-28T00:00:00Z", "operator": "alice",
                               "task_id": info["task_id"], "manifest": {},
                               "manifest_hash": "h", "business_hash": "b",
                               "prev_snapshot_id": None, "artifact_status": "ready",
                               "artifact_root": root})
    assert client.get("/api/exports/snap_trav/download").status_code == 400
    assert client.get("/api/exports/snap_abs/download").status_code == 400
    assert client.get("/api/exports/snap_unknown/download").status_code == 404


# ---------------------------------------------------------------- W4.5 演示模式


def test_demo_task_simulated_marked(web):
    client, _, _, _ = web
    resp = client.post("/api/demo/task")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["simulated"] is True
    assert "演示" in body["notice"]
    result = client.get(f"/api/tasks/{body['task_id']}/result").json()
    assert result["simulated"] is True
    assert result["documents"][0]["simulated"] is True


# ---------------------------------------------------------------- W4.6 全链


def test_full_chain_upload_run_edit_export_download(web):
    client, _, _, _ = web
    doc, info = _runned_task(client)
    result = client.get(f"/api/tasks/{info['task_id']}/result").json()
    step = next(o for o in result["objects"] if o["otype"] == "step")
    resp = client.patch(
        f"/api/tasks/{info['task_id']}/objects/{step['object_id']}",
        json={"base_version": step["version"], "title": "全链修订标题"})
    assert resp.status_code == 200
    resp = client.post(f"/api/tasks/{info['task_id']}/export-docx")
    assert resp.status_code == 200
    snap = resp.json()
    dl = client.get(f"/api/exports/{snap['snapshot_id']}/download")
    assert dl.status_code == 200 and dl.content[:2] == b"PK"
