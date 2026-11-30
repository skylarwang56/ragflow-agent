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


def test_real_local_gate_declaration_and_persistent_source(web):
    client, store, settings, _ = web
    data = _build_manual_to_bytes()  # 验证代码仅用虚构资料，不读取业务资料
    files = {"file": ("authorized.docx", data, "application/octet-stream")}
    resp = client.post("/api/uploads", files=files, data={"authorized_real": "true"})
    assert resp.status_code == 400
    assert store.list_documents() == []
    settings.allow_real_local_test = True
    caps = client.get("/api/capabilities").json()
    assert caps["real_local_test_enabled"] is True
    resp = client.post("/api/uploads", files=files)
    assert resp.status_code == 400  # 开启服务端模式不等于省略每批授权声明
    resp = client.post("/api/uploads", files=files, data={"authorized_real": "true"})
    assert resp.status_code == 200, resp.text
    doc = store.get_document(resp.json()["doc_id"])
    assert doc.parse_payload["provenance"]["data_mode"] == "authorized_real_local"
    assert Path(doc.source_label).read_bytes() == data
    assert not list((settings.data_root / "uploads").rglob("*.docx"))
    info = _create_and_poll(client, doc.doc_id)
    assert info["status"] == "pending_review"
    result = client.get(f"/api/tasks/{info['task_id']}/result").json()
    assert result["documents"][0]["data_mode"] == "authorized_real_local"
    assert len(result["documents"][0]["images"]) == 2
    exported = client.post(f"/api/tasks/{info['task_id']}/export-docx")
    assert exported.status_code == 200, exported.text


def test_upload_temp_file_removed_after_success_and_rejection(web):
    client, _, settings, _ = web
    _upload_manual(client)
    assert not list((settings.data_root / "uploads").rglob("*.docx"))
    resp = client.post("/api/uploads", files={"file": ("bad.docx", b"not-word")},
                       data={"fictional": "true"})
    assert resp.status_code == 400
    assert not list((settings.data_root / "uploads").rglob("*.docx"))


@pytest.mark.parametrize("actor", ["carol", "unknown"])
def test_real_upload_rejects_viewer_and_unknown_operator(web, actor):
    client, store, settings, _ = web
    settings.allow_real_local_test = True
    settings.web_actor = actor
    resp = client.post("/api/uploads", files={"file": ("manual.docx", _build_manual_to_bytes())},
                       data={"authorized_real": "true"})
    assert resp.status_code == 403
    assert store.list_documents() == []
    assert store.list_assets() == []

# ------------------------------------------ OBS-M-012 结果接口按权限过滤（先红）

def test_result_api_filters_flows_and_findings_by_actor_labels(web, settings,
                                                               tmp_path):
    """OBS-M-012 关闭条件：经实际结果 API 验证——部分权限操作者响应不含受限
    证据、条件与关联标识；全部权限者仍正常查看。复用 participant_labels
    逐参与资源校验与报告路径占位口径（P1 PR-2），不另建权限体系。"""
    from brflow.models.enums import TaskStatus
    from brflow.models.review import FindingResolution
    from brflow.models.tasks import BuildTask
    from brflow.pipeline.ingest import register_document
    from brflow.pipeline.runner import run_task
    from tests.unit.test_p2_m_runner_batch import (_crossref_payload, _draft,
                                                   FakeBatchText, _own_keys)

    client, store, settings, registry = web
    payload_path = tmp_path / "crossref-fiction-web.json"
    payload_path.write_text(json.dumps(_crossref_payload(), ensure_ascii=False),
                            encoding="utf-8")
    doc_id = register_document(store, settings, payload_path)
    task_id = "task_web_m012"
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="bob", document_ids=[doc_id]))
    settings.qwen_max_input_chars = 5000
    settings.longtext_target_chars = 2500

    def script(batch_id, content):
        keys = _own_keys(content)
        if batch_id == "batch_0001":
            return [
                _draft("f1", "（虚构）公开流程（批1，定义共享步骤）。", otype="process",
                       relations=[{"step_key": "sh", "position": 1,
                                   "conditions": {"note": "（虚构）公开条件甲"}}],
                       source_keys=keys),
                _draft("sh", "（虚构）共享步骤（批1，全公开）。", source_keys=keys)]
        if batch_id == "batch_0002":
            # 受限流程对象（blinded_sim）：仅跨批引用批1 的 sh 并给出不同条件
            return [
                _draft("f2", "（虚构）受限流程（批2，仅引用共享步骤）。", otype="process",
                       labels=("blinded_sim",),
                       relations=[{"step_key": "sh", "position": 1,
                                   "conditions": {"note": "（虚构）受限条件乙"}}],
                       source_keys=keys)]
        return [_draft(f"s_{batch_id[-4:]}", "（虚构）批次草稿。", source_keys=keys)]

    task = run_task(store, store.engine, task_id, registry.actor("bob"),
                    adapters={"text": FakeBatchText(script)})
    assert task.status == TaskStatus.PENDING_REVIEW

    # ---- 部分权限操作者（carol：仅 general） ----
    settings.web_actor = "carol"
    resp = client.get(f"/api/tasks/{task_id}/result")
    assert resp.status_code == 200
    data = resp.json()
    text = json.dumps(data, ensure_ascii=False)
    assert "（虚构）受限条件乙" not in text, \
        "受限条件不得出现在部分权限操作者的响应（流程关系或 Finding 证据）"
    assert "（虚构）公开条件甲" in text, "可见流程的条件正常呈现"

    # 流程：受限流程占位（无 steps 内容），可见流程步骤完整且不含受限步骤标识
    hidden_flows = [fid for fid, fl in data["flows"].items() if fl.get("hidden")]
    visible_flows = [fid for fid, fl in data["flows"].items() if not fl.get("hidden")]
    assert len(hidden_flows) == 1 and len(visible_flows) == 1, \
        f"受限流程必须占位、可见流程保持：{sorted(data['flows'])}"
    steps = data["flows"][visible_flows[0]]["steps"]
    assert steps and "（虚构）公开条件甲" in json.dumps(steps, ensure_ascii=False)

    # Findings：涉及受限来源的异常 → 占位（无证据、无主体标识、可数透明）
    placeholders = [f for f in data["findings"]
                    if f.get("evidence") == {"note": "证据已按权限过滤"}]
    assert placeholders, "涉及受限来源的 Finding 必须占位"
    for f in placeholders:
        assert f["subject_id"] is None and f["subject_version"] is None, \
            "占位不得携带受限关联标识"
        assert f["resolution"] == FindingResolution.OPEN.value
    assert any(f["kind"] == "batch_anomaly" for f in placeholders)

    # 对象层既有过滤仍然成立：受限流程对象正文不出现（占位 ID 在 hidden_object_ids）
    assert "（虚构）受限流程" not in text
    assert len(data["hidden_object_ids"]) >= 1

    # ---- 全部权限操作者（bob）：正常完整查看 ----
    settings.web_actor = "bob"
    data_bob = client.get(f"/api/tasks/{task_id}/result").json()
    text_bob = json.dumps(data_bob, ensure_ascii=False)
    assert "（虚构）受限条件乙" in text_bob and "（虚构）公开条件甲" in text_bob
    assert all(len(fl["steps"]) >= 1 for fl in data_bob["flows"].values())
    assert not [f for f in data_bob["findings"]
                if f.get("evidence") == {"note": "证据已按权限过滤"}], \
        "全权限者不得看到占位（应看到完整证据）"
    # 只读 API：两次 GET 不产生任何状态变化
    assert all(f["resolution"] == FindingResolution.OPEN.value
               for f in data_bob["findings"])

# --------------------- OBS-M-012 补充 / 016 / 021（2026-11-04，M 独占，先红）

def test_result_api_sections_filtered_by_source_labels(web, settings, tmp_path):
    """OBS-M-012 补充关闭条件：受限文本同时放入真实来源 sections 与对应受限
    来源对象——部分权限操作者整个响应不含受限文本（标题/正文均不得从原文
    区返回），全权限者内容完整，GET 零状态变化。无法可靠分离的来源区域
    保守隐藏（默认拒绝），不从模型输出猜原文授权。"""
    from brflow.models.enums import TaskStatus
    from brflow.models.tasks import BuildTask
    from brflow.pipeline.ingest import register_document
    from brflow.pipeline.runner import run_task

    client, store, settings, registry = web
    payload = {
        "simulated": True,
        "document": {"filename": "fiction-web-sections.json", "format": "json"},
        "sections": [
            {"id": "sec_001", "heading": "（虚构）公开章节标题", "level": 1,
             "text": "（虚构）公开章节正文。", "context": None},
            {"id": "sec_002", "heading": "（虚构）受限章节标题保密",
             "level": 1, "text": "（虚构）受限章节正文保密内容。", "context": None}],
        "images": [],
        "proposed_objects": [
            {"otype": "process", "key": "pf", "title": "（虚构）公开流程",
             "body": "（虚构）公开流程正文。", "access_labels": ["general"],
             "applicability": {}, "source": {"section_id": "sec_001"}},
            {"otype": "step", "key": "ps", "title": "（虚构）公开步骤",
             "body": "（虚构）公开步骤正文。", "access_labels": ["general"],
             "applicability": {}, "source": {"section_id": "sec_001"}},
            {"otype": "step", "key": "rs", "title": "（虚构）受限步骤",
             "body": "（虚构）受限章节正文保密内容。", "access_labels": ["blinded_sim"],
             "applicability": {}, "source": {"section_id": "sec_002"}}]}
    payload_path = tmp_path / "fiction-web-sections.json"
    payload_path.write_text(json.dumps(payload, ensure_ascii=False),
                            encoding="utf-8")
    doc_id = register_document(store, settings, payload_path)
    task_id = "task_web_m012_sec"
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="bob", document_ids=[doc_id]))
    task = run_task(store, store.engine, task_id, registry.actor("bob"))
    assert task.status == TaskStatus.PENDING_REVIEW

    # 部分权限操作者（carol：仅 general）：整个响应不含受限文本
    settings.web_actor = "carol"
    resp = client.get(f"/api/tasks/{task_id}/result")
    assert resp.status_code == 200
    carol_text = json.dumps(resp.json(), ensure_ascii=False)
    assert "（虚构）受限章节正文保密内容" not in carol_text, \
        "受限来源正文不得从原文区或对象返回"
    assert "（虚构）受限章节标题保密" not in carol_text, \
        "受限来源标题不得从原文区返回"
    assert "（虚构）公开章节正文。" in carol_text, "可见来源章节正常呈现"
    doc_sections = {s["id"] for d in resp.json()["documents"]
                    for s in d.get("sections", [])}
    assert "sec_001" in doc_sections and "sec_002" not in doc_sections

    # 全部权限操作者（bob）：内容完整
    settings.web_actor = "bob"
    resp_bob = client.get(f"/api/tasks/{task_id}/result")
    assert resp_bob.status_code == 200
    bob_text = json.dumps(resp_bob.json(), ensure_ascii=False)
    assert "（虚构）受限章节正文保密内容。" in bob_text
    assert "（虚构）受限章节标题保密" in bob_text
    assert "（虚构）公开章节正文。" in bob_text

    # GET 零状态变化：carol 两次读取逐字节一致，任务状态不变
    settings.web_actor = "carol"
    again = client.get(f"/api/tasks/{task_id}/result")
    assert again.status_code == 200
    assert again.json() == resp.json()
    assert store.get_task(task_id).status == TaskStatus.PENDING_REVIEW


def test_result_api_boundary_warnings_filtered_by_source_labels(web, settings,
                                                                tmp_path):
    """OBS-M-012 补充②关闭条件：boundary_warnings 与 sections 按同一来源权限
    判据过滤——警告携带步骤标题、标题路径与嵌入章节标题的说明，受限文字不得
    从警告通道返回；来源无法解析（无引用对象）或条目畸形 → 保守隐藏；公开
    警告保留。"""
    from brflow.models.enums import TaskStatus
    from brflow.models.tasks import BuildTask
    from brflow.pipeline.ingest import register_document
    from brflow.pipeline.runner import run_task

    client, store, settings, registry = web
    payload = {
        "simulated": True,
        "document": {"filename": "fiction-web-warn.json", "format": "json"},
        "sections": [
            {"id": "sec_001", "heading": "（虚构）公开章节标题", "level": 1,
             "text": "（虚构）公开章节正文。", "context": None},
            {"id": "sec_002", "heading": "（虚构）受限章节标题保密", "level": 1,
             "text": "（虚构）受限章节正文保密内容。", "context": None}],
        "images": [],
        "boundary_warnings": [
            {"section_id": "sec_002", "step_key": "rs", "paragraph_index": 3,
             "heading_path": ["（虚构）受限标题路径保密"],
             "title": "（虚构）受限步骤标题保密",
             "rule": "possible_unstyled_theme",
             "message": "编号层级不深于所属章节“（虚构）受限章节标题保密”，"
                        "疑似未使用标题样式的独立业务主题被并入本章节",
             "needs_manual_split": True},
            {"section_id": "sec_001", "step_key": "ps", "paragraph_index": 2,
             "heading_path": ["（虚构）公开标题路径"],
             "title": "（虚构）公开步骤标题", "rule": "numbering_mismatch",
             "message": "编号前缀与所属章节“（虚构）公开章节标题”不一致",
             "needs_manual_split": True},
            {"section_id": "sec_nobody", "step_key": "gh", "paragraph_index": 4,
             "heading_path": ["（虚构）无主警告路径"],
             "title": "（虚构）无主警告标题", "rule": "possible_unstyled_theme",
             "message": "（虚构）无主警告说明", "needs_manual_split": True},
            "（虚构）畸形警告条目受限文字"],
        "proposed_objects": [
            {"otype": "process", "key": "pf", "title": "（虚构）公开流程",
             "body": "（虚构）公开流程正文。", "access_labels": ["general"],
             "applicability": {}, "source": {"section_id": "sec_001"}},
            {"otype": "step", "key": "ps", "title": "（虚构）公开步骤",
             "body": "（虚构）公开步骤正文。", "access_labels": ["general"],
             "applicability": {}, "source": {"section_id": "sec_001"}},
            {"otype": "step", "key": "rs", "title": "（虚构）受限步骤",
             "body": "（虚构）受限章节正文保密内容。",
             "access_labels": ["blinded_sim"],
             "applicability": {}, "source": {"section_id": "sec_002"}}]}
    payload_path = tmp_path / "fiction-web-warn.json"
    payload_path.write_text(json.dumps(payload, ensure_ascii=False),
                            encoding="utf-8")
    doc_id = register_document(store, settings, payload_path)
    task_id = "task_web_m012_warn"
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="bob", document_ids=[doc_id]))
    task = run_task(store, store.engine, task_id, registry.actor("bob"))
    assert task.status == TaskStatus.PENDING_REVIEW

    def _warnings(resp_json):
        return [w for d in resp_json["documents"]
                for w in d.get("boundary_warnings", [])]

    # 部分权限操作者（carol：仅 general）：警告通道不含受限文字、无主警告
    # 与畸形条目整体隐藏，公开警告保留
    settings.web_actor = "carol"
    resp = client.get(f"/api/tasks/{task_id}/result")
    assert resp.status_code == 200
    carol_text = json.dumps(resp.json(), ensure_ascii=False)
    for marker in ("（虚构）受限标题路径保密", "（虚构）受限步骤标题保密",
                   "（虚构）受限章节标题保密", "（虚构）无主警告",
                   "（虚构）畸形警告条目受限文字"):
        assert marker not in carol_text, f"受限/无主/畸形警告不得返回：{marker}"
    carol_rules = {w.get("rule") for w in _warnings(resp.json())}
    assert carol_rules == {"numbering_mismatch"}, "公开警告必须保留"
    assert "（虚构）公开步骤标题" in carol_text

    # 全部权限操作者（bob）：受限警告可见；无主与畸形仍保守隐藏
    settings.web_actor = "bob"
    resp_bob = client.get(f"/api/tasks/{task_id}/result")
    assert resp_bob.status_code == 200
    bob_text = json.dumps(resp_bob.json(), ensure_ascii=False)
    assert "（虚构）受限步骤标题保密" in bob_text
    assert "（虚构）受限标题路径保密" in bob_text
    bob_rules = {w.get("rule") for w in _warnings(resp_bob.json())}
    assert bob_rules == {"possible_unstyled_theme", "numbering_mismatch"}, \
        "无主（无引用对象）与畸形条目对全权限者也保守隐藏"


def test_export_download_checks_snapshot_scope_visibility(web, settings,
                                                          tmp_path):
    """OBS-M-016 关闭条件：历史 DOCX 下载按 manifest.scope 绑定的历史对象
    版本及图片核验当前操作者可见性——全权限生成→部分权限操作者拒绝；
    全权限正常下载；任务后续编辑不使历史下载改取新内容；scope 缺失/畸形
    默认拒绝。"""
    from brflow.models.enums import TaskStatus
    from brflow.models.tasks import BuildTask
    from brflow.pipeline.ingest import register_document
    from brflow.pipeline.runner import run_task
    from tests.unit.test_p2_m_runner_batch import (_crossref_payload, _draft,
                                                   FakeBatchText, _own_keys)

    client, store, settings, registry = web
    payload_path = tmp_path / "crossref-fiction-web-dl.json"
    payload_path.write_text(json.dumps(_crossref_payload(), ensure_ascii=False),
                            encoding="utf-8")
    doc_id = register_document(store, settings, payload_path)
    task_id = "task_web_m016"
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="bob", document_ids=[doc_id]))
    settings.qwen_max_input_chars = 5000
    settings.longtext_target_chars = 2500

    def script(batch_id, content):
        keys = _own_keys(content)
        if batch_id == "batch_0001":
            return [
                _draft("f1", "（虚构）公开流程（批1）。", otype="process",
                       relations=[{"step_key": "sh", "position": 1,
                                   "conditions": {}}], source_keys=keys),
                _draft("sh", "（虚构）共享步骤（批1）。", source_keys=keys)]
        if batch_id == "batch_0002":
            return [_draft("f2", "（虚构）受限流程（批2）。", otype="process",
                           labels=("blinded_sim",), source_keys=keys)]
        return [_draft(f"s_{batch_id[-4:]}", "（虚构）批次草稿。",
                       source_keys=keys)]

    task = run_task(store, store.engine, task_id, registry.actor("bob"),
                    adapters={"text": FakeBatchText(script)})
    assert task.status == TaskStatus.PENDING_REVIEW

    # 全权限生成导出并下载（免批准通道，基线字节留存）
    settings.web_actor = "bob"
    body = client.post(f"/api/tasks/{task_id}/export-docx").json()
    assert body["status"] == "ready", body
    dl1 = client.get(f"/api/exports/{body['snapshot_id']}/download")
    assert dl1.status_code == 200
    historical = dl1.content

    # 任务后续编辑（f1 标题修订 → 新版本）；历史下载不改取新内容
    f1_id, f1_ver = next((oid, ver) for oid, ver in
                         store.get_task(task_id).scope["object_versions"].items()
                         if store.get_object(oid, ver).title == "（虚构）f1")
    patch = client.patch(f"/api/tasks/{task_id}/objects/{f1_id}",
                         json={"base_version": f1_ver,
                               "reason": "（虚构）标题修订",
                               "title": "（虚构）f1（修订）"})
    assert patch.status_code == 200, patch.text
    dl2 = client.get(f"/api/exports/{body['snapshot_id']}/download")
    assert dl2.status_code == 200 and dl2.content == historical, \
        "历史下载必须服务导出时点文件，不因任务编辑改取新内容"

    # 服务端切换为部分权限操作者：历史下载按快照 scope 拒绝
    settings.web_actor = "carol"
    dl3 = client.get(f"/api/exports/{body['snapshot_id']}/download")
    assert dl3.status_code == 403, \
        f"快照含受限对象，部分权限操作者历史下载必须拒绝：{dl3.status_code}"

    # scope 缺失/畸形 → 默认拒绝（解析失败即拒绝，文件存在与否无关）
    from brflow.hashing import canonical_hash
    store.insert_snapshot({
        "id": "snap_m016_badscope", "kind": "docx",
        "ts": "2026-11-04T00:00:00+00:00",
        "operator": "bob", "task_id": task_id,
        "manifest": {"kind": "docx", "task_id": task_id},
        "manifest_hash": canonical_hash({"kind": "docx"}),
        "business_hash": canonical_hash({}), "prev_snapshot_id": None,
        "artifact_status": "ready", "artifact_root": "snap_m016_badscope"})
    resp_bad = client.get("/api/exports/snap_m016_badscope/download")
    assert resp_bad.status_code in (400, 403), \
        f"scope 缺失必须默认拒绝：{resp_bad.status_code}"


@pytest.mark.parametrize("origin,allowed", [
    ("http://127.0.0.1:9999", False),      # 同主机不同端口
    ("https://127.0.0.1:8765", False),     # 同主机同端口不同协议
    ("https://127.0.0.1", False),          # 不同协议缺省端口
    ("http://evil.example.com", False),    # 不同主机
    ("null", False),                       # 不可解析 Origin 默认拒绝
    ("http://localhost:8765", False),      # 主机名不同（localhost ≠ 127.0.0.1）
    ("http://127.0.0.1:abc", False),       # 非数字端口（解析 ValueError）
    ("http://127.0.0.1:70000", False),     # 越界端口（解析 ValueError）
    ("http://[::1", False),                # 损坏 IPv6（解析 ValueError）
    ("http://127.0.0.1:8765", True),       # 正常同源
])
def test_origin_guard_compares_scheme_host_port(web, origin, allowed):
    """OBS-M-021 关闭条件（含补充）：同源判定按规范化协议+主机+有效端口比较；
    不可解析 Origin（null/坏端口/越界端口/损坏 IPv6）一律默认拒绝，不以
    500 冒充访问控制；无 Origin 头（非浏览器调用）与回环 Host 边界保持。"""
    client, _, settings, _ = web
    resp = client.get("/api/health", headers={"Origin": origin})
    assert resp.status_code == (200 if allowed else 403), \
        f"Origin {origin!r} → {resp.status_code}"
    # 无 Origin 头（非浏览器调用）保持放行
    assert client.get("/api/health").status_code == 200


@pytest.mark.parametrize("origin", ["http://127.0.0.1:abc",
                                    "http://127.0.0.1:70000",
                                    "http://[::1"])
def test_malformed_origin_denied_before_business(web, origin):
    """OBS-M-021 补充关闭条件：不可解析 Origin 由守卫 403 拒绝且业务处理未
    执行——不存在的任务经业务层本应返回 404/400，403 即证明守卫先行。"""
    client, _, _, _ = web
    resp = client.get("/api/tasks/task_missing_m021/result",
                      headers={"Origin": origin})
    assert resp.status_code == 403, \
        f"畸形 Origin {origin!r} → {resp.status_code}（不得 500，不得进业务层）"


def test_p2_checks_routes_mounted_on_main_app(web, settings, tmp_path):
    """OBS-M-022 挂载闸门解除回归（M 2026-11-05）：对照检查路由经主应用
    可达——已有任务返回结构化视图（summary 五态/items/logic_findings 齐备），
    不存在任务返回结构化错误而非路由 404。受限项摘录隐藏语义（定位补强/
    同字节复用/跨文档归并）由 B 侧路由测试钉住；正文定位事件接收端与
    review 默认关为前端接线（app.js/index.html，无 JS 测试设施，冒烟见
    B.md §5c）。"""
    from brflow.models.enums import TaskStatus
    from brflow.models.tasks import BuildTask
    from brflow.pipeline.ingest import register_document
    from brflow.pipeline.runner import run_task

    client, store, settings, registry = web
    payload = {
        "simulated": True,
        "document": {"filename": "fiction-web-p2mount.json", "format": "json"},
        "sections": [{"id": "sec_p1", "heading": "（虚构）挂载章节", "level": 1,
                      "text": "（虚构）挂载章节正文。", "context": None}],
        "images": [],
        "proposed_objects": [
            {"otype": "process", "key": "pf", "title": "（虚构）挂载流程",
             "body": "（虚构）挂载流程正文。", "access_labels": ["general"],
             "applicability": {}, "source": {"section_id": "sec_p1"}}]}
    payload_path = tmp_path / "fiction-web-p2mount.json"
    payload_path.write_text(json.dumps(payload, ensure_ascii=False),
                            encoding="utf-8")
    doc_id = register_document(store, settings, payload_path)
    task_id = "task_web_p2mount"
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="bob", document_ids=[doc_id]))
    assert run_task(store, store.engine, task_id,
                    registry.actor("bob")).status == TaskStatus.PENDING_REVIEW

    resp = client.get(f"/api/tasks/{task_id}/checks")
    assert resp.status_code == 200
    data = resp.json()
    assert data["task_id"] == task_id
    assert set(data["summary"].keys()) == {
        "unchecked", "confirmed_consistent", "source_conflict",
        "pending_confirm", "check_failed"}
    assert isinstance(data["items"], list)
    assert isinstance(data["logic_findings"], list)
    assert "不等于人工确认" in data["note"]

    resp_missing = client.get("/api/tasks/task_missing_p2mount/checks")
    assert resp_missing.status_code == 400, \
        f"不存在任务应结构化报错：{resp_missing.status_code}"


# ---- 统一知识 MD 下载（免批准交付通道；M 2026-11-06 批次） -----------------


def _md_task(store, engine, settings, registry, tmp_path, task_id):
    """统一 MD 下载测试夹具：虚构手册（真实本地解析，含图）→ 长文批次路径
    → pending_review，并注入冲突检查态（手法同 B 路由测试/纵向闭环，使
    asset_ids[0] 为 source_conflict、可处置）。返回 (bob, asset_ids)。"""
    from brflow.models.assets import VisionUnderstanding
    from brflow.models.enums import FindingKind, FindingSeverity, TaskStatus
    from brflow.models.review import Finding
    from brflow.models.tasks import BuildTask
    from brflow.pipeline.ingest import document_asset_bindings, register_document
    from brflow.pipeline.runner import run_task
    from tests.unit.test_delivery_a_parser import build_delivery_a_manual
    from tests.unit.test_p2_m_runner_batch import FakeBatchText, _draft, _own_keys

    settings.qwen_max_input_chars = 5000
    settings.longtext_target_chars = 2500
    docx = build_delivery_a_manual(tmp_path / "manual-md" / "m.docx")
    doc_id = register_document(store, settings, docx, fictional=True)
    bindings = document_asset_bindings(store, store.get_document(doc_id))
    asset_ids = list(bindings.values())
    assert asset_ids, "手册必须携带配图（统一 MD 交付前提）"
    ref0 = next(ref for ref, aid in bindings.items() if aid == asset_ids[0])
    bob = registry.actor("bob")
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="bob", document_ids=[doc_id]))

    def script(batch_id, content):
        keys = _own_keys(content)
        if batch_id.endswith("0001"):
            return [
                _draft("f1", "（虚构）MD 下载流程总述。", otype="process",
                       relations=[{"step_key": "s1", "position": 1,
                                   "conditions": {}},
                                  {"step_key": "s2", "position": 2,
                                   "conditions": {}}],
                       source_keys=keys),
                _draft("s1", "（虚构）MD 下载步骤一。", source_keys=keys,
                       image_refs=[ref0])]
        if batch_id.endswith("0002"):
            return [_draft("s2", "（虚构）MD 下载步骤二。", source_keys=keys)]
        return []

    task = run_task(store, engine, task_id, bob,
                    adapters={"text": FakeBatchText(script)})
    assert task.status == TaskStatus.PENDING_REVIEW
    store.insert_understanding(VisionUnderstanding(
        und_id=f"und_{task_id}_conflict", asset_id=asset_ids[0], task_id=task_id,
        source_locator={"document_id": doc_id, "section_id": "sec_md"},
        context_ref={"section_id": "sec_md", "uncertainties": []},
        description="（虚构）截图显示用户列表页面",
        ocr_text="用户列表（虚构演示）",
        conflict_detected=True, adapter="simulated", adapter_version="p1-sim-1"))
    store.insert_finding(Finding(
        finding_id=f"fnd_{task_id}_conflict", task_id=task_id,
        kind=FindingKind.OCR_VISION_CONFLICT, severity=FindingSeverity.BLOCKING,
        subject_type="asset", subject_id=asset_ids[0],
        evidence={"ocr_text": "用户列表（虚构演示）",
                  "vision_description": "（虚构）截图显示用户列表页面"}))
    return bob, asset_ids


def test_knowledge_md_download_pending_review_roundtrip(web, settings, tmp_path):
    """统一知识 MD 下载（免批准交付通道）：pending_review 任务无需正式批准
    即可下载；恰一个 brflow-knowledge 规范围栏，parse_markdown 全链回读通过
    （正文与规范 JSON 同快照派生）；批准证据不被伪造（pending → 空）、不产生
    批准记录、不推进审核状态、不改写对象；导出快照按免批准交付通道登记。"""
    from brflow.knowledge.p2_serialization import parse_markdown

    client, store, settings, registry = web
    settings.web_actor = "bob"
    _bob, asset_ids = _md_task(store, store.engine, settings, registry,
                               tmp_path, "task_web_md1")
    task = store.get_task("task_web_md1")
    scope = dict(task.scope["object_versions"])
    approvals_before = {oid: len(store.approvals_for([oid])) for oid in scope}
    states_before = {oid: store.get_object(oid, ver).review_state.value
                     for oid, ver in scope.items()}

    resp = client.get("/api/tasks/task_web_md1/knowledge.md")
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("text/markdown"), \
        resp.headers.get("content-type")
    text = resp.content.decode("utf-8")
    assert text.count("```json brflow-knowledge") == 1, \
        "统一 MD 恰一个规范 JSON 围栏块"
    payload = parse_markdown(text)  # 结构/规范化/完整性/业务哈希/正文一致性全链校验
    assert payload["bundle"]["task_id"] == "task_web_md1"
    assert payload["bundle"]["approval_coverage"] == "partial", \
        "免批准交付快照必须如实标记批准覆盖不完整"
    assert payload["bundle"]["approvals"] == [], "pending 任务不得伪造批准证据"
    assert payload["dispositions"] == []
    assert "（虚构）MD 下载流程总述。" in text, "可读正文必须来自同一快照"
    units = payload["bundle"]["units"]
    f1 = next(u for u in units if u["title"] == "（虚构）f1")
    assert [p["title"] for p in f1["parts"]] == ["（虚构）s1", "（虚构）s2"], \
        "流程关系（position 顺序）必须如实进入快照"
    assert f1["asset_refs"] == [asset_ids[0]], "图片引用必须进入快照资产闭包"

    # 通道语义：无批准记录新增、无状态推进、对象不改写
    assert {oid: len(store.approvals_for([oid])) for oid in scope} \
        == approvals_before, "下载不得产生批准记录"
    states_after = {oid: store.get_object(oid, ver).review_state.value
                    for oid, ver in scope.items()}
    assert states_after == states_before, "下载不得推进审核状态"
    assert store.get_task("task_web_md1").status.value == "pending_review"
    snaps = store.snapshots_for_task("task_web_md1", "knowledge_markdown")
    assert len(snaps) == 1 and snaps[0]["artifact_status"] == "ready", \
        "免批准交付按导出通道登记快照（publish=False，非批准事件）"

    # 再次下载：业务内容稳定（同 scope 重编业务哈希一致），历史不覆盖
    resp2 = client.get("/api/tasks/task_web_md1/knowledge.md")
    assert resp2.status_code == 200
    payload2 = parse_markdown(resp2.content.decode("utf-8"))
    assert payload2["bundle"]["business_sha256"] \
        == payload["bundle"]["business_sha256"]
    assert len(store.snapshots_for_task("task_web_md1", "knowledge_markdown")) == 2


def test_knowledge_md_download_approved_task(web, settings, tmp_path):
    """已批准任务同样可经免批准通道下载；批准证据如实携带（真实记录快照，
    非伪造）；通道语义恒为交付（不要求批准，也不把交付物当发布输入）。"""
    from brflow.knowledge.p2_serialization import parse_markdown
    from brflow.review.service import approve

    client, store, settings, registry = web
    settings.web_actor = "bob"
    bob, _asset_ids = _md_task(store, store.engine, settings, registry,
                               tmp_path, "task_web_md2")
    for oid, ver in store.get_task("task_web_md2").scope["object_versions"].items():
        approve(store, store.engine, bob, oid, ver)

    resp = client.get("/api/tasks/task_web_md2/knowledge.md")
    assert resp.status_code == 200, resp.text
    payload = parse_markdown(resp.content.decode("utf-8"))
    approved_pairs = {(a["object_id"], a["version"])
                      for a in payload["bundle"]["approvals"]}
    assert approved_pairs \
        == set(store.get_task("task_web_md2").scope["object_versions"].items()), \
        "已批准任务的交付物必须如实携带批准证据快照（全 scope）"


def test_knowledge_md_download_no_disposition_attachment(web, settings, tmp_path):
    """新下载解除处置注记耦合（2026-11-10 冻结契约 §4）：存在**当前有效**处置
    时，新 knowledge.md 下载不再附带处置注记（载荷 dispositions==[]）；一致性
    状态仍由 bundle 警示如实携带（解耦 ≠ 隐藏现状）；对象修订后历史快照保留
    不改写。"""
    from brflow.knowledge.p2_serialization import parse_markdown

    client, store, settings, registry = web
    settings.web_actor = "bob"
    _bob, asset_ids = _md_task(store, store.engine, settings, registry,
                               tmp_path, "task_web_md3")

    posted = client.post(
        f"/api/tasks/task_web_md3/checks/asset/{asset_ids[0]}/disposition",
        json={"action": "keep_with_note", "note": "（虚构）保留原文并加警示语"})
    assert posted.status_code == 200, posted.text
    assert posted.json()["disposition"]["valid"] is True, \
        "测试前提：处置当前有效（耦合若保留就会进入载荷）"

    text = client.get("/api/tasks/task_web_md3/knowledge.md").content.decode("utf-8")
    payload = parse_markdown(text)
    assert payload["dispositions"] == [], \
        "新下载不得再附带旧人工处置注记（冻结契约 §4）"
    assert "（虚构）保留原文并加警示语" not in text, \
        "处置注记原文不得出现在新交付物"
    assert any(asset_ids[0] in w and "来源冲突" in w
               for u in payload["bundle"]["units"] for w in u["warnings"]), \
        "一致性状态必须如实进入警示（解耦不隐藏现状）"

    # 修订对象后再次下载：内容跟随最新保存版本，历史快照只追加不改写
    checks = client.get("/api/tasks/task_web_md3/checks").json()
    item = next(i for i in checks["items"] if i["asset_id"] == asset_ids[0])
    target = item["object_refs"][0]
    patch = client.patch(
        f"/api/tasks/task_web_md3/objects/{target['object_id']}",
        json={"base_version": target["version"], "reason": "（虚构）修订",
              "body": "（虚构）修订后的步骤正文。"})
    assert patch.status_code == 200, patch.text

    text2 = client.get("/api/tasks/task_web_md3/knowledge.md").content.decode("utf-8")
    payload2 = parse_markdown(text2)
    assert payload2["dispositions"] == []
    assert any("（虚构）修订后的步骤正文" in u["body_text"]
               for u in payload2["bundle"]["units"]), \
        "新下载必须反映最新保存版本（下载=当前已保存结果）"
    snaps = store.snapshots_for_task("task_web_md3", "knowledge_markdown")
    assert len(snaps) >= 2, "每次下载独立快照，历史保留不改写"


def test_knowledge_md_visibility_denied_and_unrefused_results(web, settings,
                                                              tmp_path):
    """受控拒绝（默认拒绝无放行分支）：任务含当前操作者不可见对象 → 403
    可读中文错误；scope 为空（尚无处理结果）与 scope 引用缺失对象 → 400
    指名拒绝；产物不产生（错误路径零交付物）。"""
    from brflow.models.enums import TaskStatus
    from brflow.models.tasks import BuildTask

    client, store, settings, registry = web
    settings.web_actor = "bob"
    _bob, _asset_ids = _md_task(store, store.engine, settings, registry,
                                tmp_path, "task_web_md4")

    # 部分权限操作者 → 默认拒绝：s1 配图就地改为受限资产（blinded_sim，手法
    # 同 test_invisible_asset_denied；carol 仅 general，对象与图片逐项核验中
    # 图片不可见 → 403；bob 双权限不受影响，故夹具不预置受限标签——unit 参与
    # 方标签交集为空会被编译层拒绝，属发布/编译语义，非本交付通道职责）。
    from sqlalchemy import text as _sql_text

    with store.engine.begin() as conn:
        conn.execute(_sql_text("UPDATE assets SET access_labels=:l WHERE id=:i"),
                     {"l": '["blinded_sim"]', "i": _asset_ids[0]})
    settings.web_actor = "carol"
    resp = client.get("/api/tasks/task_web_md4/knowledge.md")
    assert resp.status_code == 403, resp.text
    detail = resp.json()["detail"]
    assert ("不可见" in detail) or ("拒绝" in detail), detail

    # 尚无处理结果（scope 空）→ 受控 400
    store.create_task(BuildTask(task_id="task_web_md_empty",
                                status=TaskStatus.PENDING_REVIEW,
                                created_by="bob", document_ids=[]))
    resp2 = client.get("/api/tasks/task_web_md_empty/knowledge.md")
    assert resp2.status_code == 400, resp2.text
    assert "尚无处理结果" in resp2.json()["detail"]

    # scope 引用缺失对象 → 400 指名（不产出部分内容的交付物）
    store.create_task(BuildTask(task_id="task_web_md_bogus",
                                status=TaskStatus.PENDING_REVIEW,
                                created_by="bob", document_ids=[],
                                scope={"object_versions": {"obj_ghost": 1}}))
    resp3 = client.get("/api/tasks/task_web_md_bogus/knowledge.md")
    assert resp3.status_code == 400, resp3.text
    assert "obj_ghost" in resp3.json()["detail"]


def _app_js_source():
    src = Path(__file__).resolve().parents[2] / "src" / "brflow" / "web" / \
        "static" / "app.js"
    return src.read_text(encoding="utf-8")


def test_p3_results_select_first_load_guard():
    """P3 集成修复回归（M 2026-11-11，浏览器验收中发现）：整理结果任务下拉
    首次选择必须触发 loadResult——原条件 `state.currentTask && ...` 在首次
    选择（currentTask 为空）时短路，页面无任何反应。仓库无 JS 运行时测试
    设施（见 test_p2_checks_routes_mounted_on_main_app 注释），按既有做法
    以源级断言钉住：监听器必须包含修复后的差值判断，且不得回退为短路写法。
    真实验证见本轮 M-2 浏览器验收记录。"""
    src = _app_js_source()
    assert 'if (state.currentTask !== taskId) loadResult(taskId);' in src, \
        "结果任务下拉监听器必须包含修复后的差值判断（首选即加载）"
    assert 'if (state.currentTask && state.currentTask !== taskId)' not in src, \
        "不得回退为首次选择即短路的旧写法"
