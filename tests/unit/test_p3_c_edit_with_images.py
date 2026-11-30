"""P3 会话 C：PATCH 配图校验 + edit-with-images 原子保存测试。

契约依据：.superpowers/sdd/2026-11-10-*/frozen-contract.md §2/§3。
- PATCH image_refs：有序 asset_id、[] 清空；仅接受任务内已登记且操作者可见资产；
- edit-with-images：multipart edit=JSON + files；PNG/JPEG 魔数、单张 ≤10MB、
  单请求合计 ≤20MB；文字+新图+顺序一次原子保存，任一校验失败整体不生效
  （不落盘、不登记、不改 scope、不出新版本），失败后合法重试收敛；
- 响应与 PATCH 一致（review_state 恒 pending_review）；
- 失败语义：版本冲突 409 / 权限 403 / 其余 400。
"""
import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import docxkit  # noqa: E402
from brflow.pipeline.ingest import document_asset_bindings  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
_BASE = "http://127.0.0.1:8765"

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


@pytest.fixture()
def cweb(settings):
    from brflow.auth.service import load_identities
    from brflow.storage.db import make_engine
    from brflow.storage.repo import Store
    from brflow.storage.schema import upgrade_to_head
    from brflow.web.app import create_app

    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.db_url)
    upgrade_to_head(engine)
    store = Store(engine, settings)
    settings.identities_file.parent.mkdir(parents=True, exist_ok=True)
    seed = json.loads((ROOT / "config" / "identities.example.json").read_text(encoding="utf-8"))
    seed["users"] += [
        {"user_id": "limited", "roles": ["reviewer"], "allowed_labels": ["general"]}]
    settings.identities_file.write_text(json.dumps(seed, ensure_ascii=False), encoding="utf-8")
    registry = load_identities(settings.identities_file)
    app = create_app(store, registry, settings)
    from fastapi.testclient import TestClient

    with TestClient(app, base_url=_BASE) as client:
        yield client, store, settings, registry


@pytest.fixture()
def task_manual(cweb):
    client, store, settings, registry = cweb
    from brflow.models.enums import TaskStatus
    from brflow.models.tasks import BuildTask
    from brflow.pipeline.ingest import register_document
    from brflow.pipeline.runner import run_task

    src = docxkit.build_manual(settings.data_root.parent / "src_manual_edit.docx")
    doc_id = register_document(store, settings, src, fictional=True)
    store.create_task(BuildTask(task_id="t_c_edit", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    run_task(store, store.engine, "t_c_edit", registry.actor("alice"))
    return store.get_task("t_c_edit")


# ---------------------------------------------------------------- 工具

def _png_bytes(color=(200, 220, 240)) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buf, "PNG")
    return buf.getvalue()


def _jpeg_bytes() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (240, 220, 200)).save(buf, "JPEG")
    return buf.getvalue()


def _doc_image_ids(store, task) -> list[str]:
    ids = []
    for doc_id in task.document_ids:
        d = store.get_document(doc_id)
        ids.extend(document_asset_bindings(store, d).values())
    return ids


def _pick(cweb, task, with_image: bool) -> dict:
    client, store, _, _ = cweb
    body = client.get(f"/api/tasks/{task.task_id}/result").json()
    if with_image:
        return next(o for o in body["objects"] if o["image_refs"])
    return next(o for o in body["objects"] if not o["image_refs"])


def _scope_fingerprint(store, task_id) -> str:
    return json.dumps(store.get_task(task_id).scope, ensure_ascii=False, sort_keys=True)


def _asset_file_names(settings) -> set[str]:
    return {p.name for p in Path(settings.assets_dir).glob("img_*")}


def _multipart(edit, files=()):
    """TestClient 实测（本仓库 httpx 版本）：data 须用 dict 形态才能作为表单
    字段被 FastAPI Form 正确解析；list-of-tuples 会被忽略。files 非空时走
    multipart，edit 字段作为普通 part 携带。"""
    payload = edit if isinstance(edit, str) else json.dumps(edit, ensure_ascii=False)
    if files:
        uploads = [("files", (name, payload_bytes, "application/octet-stream"))
                   for name, payload_bytes in files]
        return {"data": {"edit": payload}, "files": uploads}
    return {"data": {"edit": payload}}


def _uploaded_refs(client, task_id, object_id) -> list[str]:
    """对象配图中不属于文档图片的（即本次上传的）asset_id，按 refs 顺序。"""
    result = client.get(f"/api/tasks/{task_id}/result").json()
    saved = next(o for o in result["objects"] if o["object_id"] == object_id)
    doc_ids = {i["asset_id"] for d in result["documents"] for i in d["images"]}
    return [r["asset_id"] for r in saved["image_refs"] if r["asset_id"] not in doc_ids]


def _assert_state_untouched(store, settings, task_id, scope_before, files_before,
                            assets_before):
    assert _scope_fingerprint(store, task_id) == scope_before, "失败不得改动 scope"
    assert _asset_file_names(settings) == files_before, "失败不得遗留新图文件"
    assert len(store.list_assets()) == assets_before, "失败不得新增资产行"


# ---------------------------------------------------------------- PATCH 配图


def test_patch_image_refs_order_preserved_and_clear(cweb, task_manual):
    """image_refs 有序保存；[] 清空；成功响应统一形状且 review_state 恒
    pending_review。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    a1, a2 = _doc_image_ids(store, task_manual)
    obj = _pick(cweb, task_manual, with_image=False)
    resp = client.patch(
        f"/api/tasks/t_c_edit/objects/{obj['object_id']}",
        json={"base_version": obj["version"], "image_refs": [a2, a1],
              "reason": "（虚构）换图顺序"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"object_id", "version", "title", "review_state"}
    assert body["review_state"] == "pending_review"
    assert body["version"] == obj["version"] + 1
    saved = next(o for o in client.get("/api/tasks/t_c_edit/result").json()["objects"]
                 if o["object_id"] == obj["object_id"])
    assert [r["asset_id"] for r in saved["image_refs"]] == [a2, a1], "顺序必须保留"
    resp2 = client.patch(
        f"/api/tasks/t_c_edit/objects/{obj['object_id']}",
        json={"base_version": body["version"], "image_refs": []})
    assert resp2.status_code == 200
    saved2 = next(o for o in client.get("/api/tasks/t_c_edit/result").json()["objects"]
                  if o["object_id"] == obj["object_id"])
    assert saved2["image_refs"] == []


def test_patch_rejects_asset_outside_task(cweb, task_manual):
    """非本任务资产（另一份**内容不同**文档的图）→ 引用范围拒绝 400，对象与
    scope 不变。注意：同内容 DOCX 会因内容寻址复用同一 asset_id，不能作反例。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    from docx import Document as new_document

    from brflow.models.enums import TaskStatus
    from brflow.models.tasks import BuildTask
    from brflow.pipeline.ingest import register_document

    def _build_other_docx(path):
        import io

        from PIL import Image
        from docx.shared import Inches

        buf = io.BytesIO()
        Image.new("RGB", (64, 48), (12, 34, 56)).save(buf, "PNG")  # 独特内容
        doc = new_document()
        doc.add_heading("另一份虚构手册（内容独特）", level=1)
        p = doc.add_paragraph("（虚构）独特配图所在段落。")
        p.add_run().add_picture(io.BytesIO(buf.getvalue()), width=Inches(2))
        path.parent.mkdir(parents=True, exist_ok=True)
        doc.save(str(path))
        return path

    src2 = _build_other_docx(settings.data_root.parent / "src_manual_other.docx")
    doc2 = register_document(store, settings, src2, fictional=True)
    foreign = list(document_asset_bindings(store, store.get_document(doc2)).values())
    assert foreign
    own = set(_doc_image_ids(store, task_manual))
    assert not (set(foreign) & own), "反例资产必须与任务内资产不同（内容寻址）"
    obj = _pick(cweb, task_manual, with_image=False)
    scope_before = _scope_fingerprint(store, "t_c_edit")
    resp = client.patch(
        f"/api/tasks/t_c_edit/objects/{obj['object_id']}",
        json={"base_version": obj["version"], "image_refs": [foreign[0]]})
    assert resp.status_code == 400, resp.text
    assert "任务" in resp.json()["detail"]
    assert _scope_fingerprint(store, "t_c_edit") == scope_before
    assert store.get_object(obj["object_id"], obj["version"] + 1) is None


def test_patch_rejects_invisible_asset_403(cweb, task_manual):
    """任务内但操作者不可见的资产 → 403（默认拒绝）；有权限者正常保存。"""
    client, store, settings, registry = cweb
    settings.web_actor = "limited"  # reviewer，仅 general
    aid = _doc_image_ids(store, task_manual)[0]
    from sqlalchemy import text

    with store.engine.begin() as conn:
        conn.execute(text("UPDATE assets SET access_labels=:l WHERE id=:i"),
                     {"l": '["blinded_sim"]', "i": aid})
    obj = _pick(cweb, task_manual, with_image=False)
    resp = client.patch(
        f"/api/tasks/t_c_edit/objects/{obj['object_id']}",
        json={"base_version": obj["version"], "image_refs": [aid]})
    assert resp.status_code == 403, resp.text
    settings.web_actor = "bob"
    resp2 = client.patch(
        f"/api/tasks/t_c_edit/objects/{obj['object_id']}",
        json={"base_version": obj["version"], "image_refs": [aid]})
    assert resp2.status_code == 200, resp2.text


def test_patch_version_conflict_409(cweb, task_manual):
    """陈旧 base_version → 409 StateTransitionError，消息含当前有效版本。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    obj = _pick(cweb, task_manual, with_image=False)
    r1 = client.patch(f"/api/tasks/t_c_edit/objects/{obj['object_id']}",
                      json={"base_version": obj["version"], "title": "（虚构）第一次修订"})
    assert r1.status_code == 200
    r2 = client.patch(f"/api/tasks/t_c_edit/objects/{obj['object_id']}",
                      json={"base_version": obj["version"], "title": "（虚构）陈旧提交"})
    assert r2.status_code == 409, r2.text
    detail = r2.json()["detail"]
    assert f"v{obj['version'] + 1}" in detail and f"v{obj['version']}" in detail


# ---------------------------------------------------------------- edit-with-images


def test_edit_with_images_atomic_save_order(cweb, task_manual):
    """文字+已有图+新图+顺序一次保存：响应=PATCH 形状；image_refs 按提交顺序；
    新资产登记（kind=image、img_ 路径卫生）且进入任务台账与 available_images；
    审计记录 uploaded_assets。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    a1, a2 = _doc_image_ids(store, task_manual)
    obj = _pick(cweb, task_manual, with_image=False)
    png1, png2 = _png_bytes(), _png_bytes((250, 200, 200))
    edit = {"base_version": obj["version"], "title": "（虚构）图文一步保存",
            "body": "（虚构）正文与配图一次性提交。",
            "images": [{"asset_id": a1}, {"upload_index": 0},
                       {"asset_id": a2}, {"upload_index": 1}],
            "reason": "（虚构）一次性图文编辑"}
    resp = client.post(f"/api/tasks/t_c_edit/objects/{obj['object_id']}/edit-with-images",
                       **_multipart(edit, [("新图一.png", png1), ("新图二.png", png2)]))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"object_id", "version", "title", "review_state"}
    assert body["review_state"] == "pending_review"
    assert body["title"] == "（虚构）图文一步保存"

    result = client.get("/api/tasks/t_c_edit/result").json()
    saved = next(o for o in result["objects"] if o["object_id"] == obj["object_id"])
    refs = [r["asset_id"] for r in saved["image_refs"]]
    assert len(refs) == 4
    assert refs[0] == a1 and refs[2] == a2, "已有图必须停留在各自提交槽位"
    uploaded = [refs[1], refs[3]]
    assert all(r not in (a1, a2) for r in uploaded), "上传槽位必须按 upload_index 落位"
    for aid in uploaded:
        asset = store.get_asset(aid)
        assert asset is not None and asset.kind == "image"
        assert Path(asset.rel_path).name.startswith("img_")
    ledger = set(store.get_task("t_c_edit").scope.get("task_assets") or [])
    assert set(uploaded) <= ledger, "上传资产必须进入任务台账"
    avail = [i["asset_id"] for i in result["available_images"]]
    for aid in uploaded:
        assert aid in avail, "上传保存后立即出现在图片候选"
    events = [e for e in store.events_for_task("t_c_edit", action="workbench_edit_applied")
              if e.get("entity_id") == obj["object_id"]]
    assert events, "必须留有 workbench_edit_applied 审计"
    assert set(events[-1]["details"].get("uploaded_assets") or []) == set(uploaded)


def test_edit_with_images_jpeg_magic_and_same_content_reuse(cweb, task_manual):
    """JPEG 魔数放行；同内容跨保存/跨文件名复用同一 asset_id（内容寻址）；
    台账去重。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    obj = _pick(cweb, task_manual, with_image=False)
    jpg = _jpeg_bytes()
    r1 = client.post(f"/api/tasks/t_c_edit/objects/{obj['object_id']}/edit-with-images",
                     **_multipart({"base_version": obj["version"],
                                   "images": [{"upload_index": 0}]},
                                  [("虚构图.jpg", jpg)]))
    assert r1.status_code == 200, r1.text
    aid1 = _uploaded_refs(client, "t_c_edit", obj["object_id"])[0]
    obj2 = _pick(cweb, task_manual, with_image=False)
    r2 = client.post(f"/api/tasks/t_c_edit/objects/{obj2['object_id']}/edit-with-images",
                     **_multipart({"base_version": obj2["version"],
                                   "images": [{"upload_index": 0}]},
                                  [("换个名字.jpg", jpg)]))
    assert r2.status_code == 200, r2.text
    aid2 = _uploaded_refs(client, "t_c_edit", obj2["object_id"])[0]
    assert aid1 == aid2, "同内容必须复用同一 asset_id"
    ledger = store.get_task("t_c_edit").scope.get("task_assets") or []
    assert ledger.count(aid1) == 1, "台账按 asset_id 去重"


def test_edit_with_images_rejects_bad_magic_no_partial(cweb, task_manual):
    """非 PNG/JPEG（GIF 魔数）→ 400 整体不生效（不落盘、不登记、无新版本）；
    随后合法重试成功（收敛）。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    obj = _pick(cweb, task_manual, with_image=False)
    scope_before = _scope_fingerprint(store, "t_c_edit")
    files_before = _asset_file_names(settings)
    assets_before = len(store.list_assets())
    gif = b"GIF89a" + b"\x00" * 64
    edit = {"base_version": obj["version"],
            "images": [{"upload_index": 0}, {"upload_index": 1}]}
    resp = client.post(f"/api/tasks/t_c_edit/objects/{obj['object_id']}/edit-with-images",
                       **_multipart(edit, [("合法.png", _png_bytes()), ("伪装.gif", gif)]))
    assert resp.status_code == 400, resp.text
    saved = next(o for o in client.get("/api/tasks/t_c_edit/result").json()["objects"]
                 if o["object_id"] == obj["object_id"])
    assert saved["version"] == obj["version"], "失败不得产生新版本"
    _assert_state_untouched(store, settings, "t_c_edit", scope_before, files_before,
                            assets_before)
    edit2 = {"base_version": obj["version"], "images": [{"upload_index": 0}]}
    resp2 = client.post(f"/api/tasks/t_c_edit/objects/{obj['object_id']}/edit-with-images",
                        **_multipart(edit2, [("合法.png", _png_bytes())]))
    assert resp2.status_code == 200, resp2.text


def test_edit_with_images_size_limits(cweb, task_manual):
    """单张 >10MB → 400；三张各 7MB（合计 21MB）→ 400；均无部分生效。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    obj = _pick(cweb, task_manual, with_image=False)
    scope_before = _scope_fingerprint(store, "t_c_edit")
    files_before = _asset_file_names(settings)
    assets_before = len(store.list_assets())
    oversized = _PNG_MAGIC + b"\x00" * (10 * 1024 * 1024)
    resp = client.post(
        f"/api/tasks/t_c_edit/objects/{obj['object_id']}/edit-with-images",
        **_multipart({"base_version": obj["version"], "images": [{"upload_index": 0}]},
                     [("超大.png", oversized)]))
    assert resp.status_code == 400, resp.text
    assert "10 MB" in resp.json()["detail"]
    _assert_state_untouched(store, settings, "t_c_edit", scope_before, files_before,
                            assets_before)

    p1 = _PNG_MAGIC + b"\x00" * (7 * 1024 * 1024)
    files = [(f"m{i}.png", p1) for i in range(3)]
    resp2 = client.post(
        f"/api/tasks/t_c_edit/objects/{obj['object_id']}/edit-with-images",
        **_multipart({"base_version": obj["version"], "images": [{"upload_index": 0}]},
                     files))
    assert resp2.status_code == 400, resp2.text
    assert "20 MB" in resp2.json()["detail"]
    _assert_state_untouched(store, settings, "t_c_edit", scope_before, files_before,
                            assets_before)


def test_edit_with_images_empty_file_rejected(cweb, task_manual):
    """空文件 → 400（无部分生效）。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    obj = _pick(cweb, task_manual, with_image=False)
    scope_before = _scope_fingerprint(store, "t_c_edit")
    files_before = _asset_file_names(settings)
    assets_before = len(store.list_assets())
    resp = client.post(
        f"/api/tasks/t_c_edit/objects/{obj['object_id']}/edit-with-images",
        **_multipart({"base_version": obj["version"], "images": [{"upload_index": 0}]},
                     [("空.png", b"")]))
    assert resp.status_code == 400, resp.text
    _assert_state_untouched(store, settings, "t_c_edit", scope_before, files_before,
                            assets_before)


def test_edit_with_images_slot_and_index_errors(cweb, task_manual):
    """upload_index 越界 / 槽位字段缺失或双填 / 未知 asset_id → 400 无部分生效。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    obj = _pick(cweb, task_manual, with_image=False)
    scope_before = _scope_fingerprint(store, "t_c_edit")
    files_before = _asset_file_names(settings)
    assets_before = len(store.list_assets())
    one = [("a.png", _png_bytes())]
    cases = [
        ({"base_version": obj["version"], "images": [{"upload_index": 5}]}, one),
        ({"base_version": obj["version"], "images": [{}]}, one),
        ({"base_version": obj["version"],
          "images": [{"asset_id": "ast_x", "upload_index": 0}]}, one),
        ({"base_version": obj["version"], "images": [{"asset_id": "ast_never"}]}, []),
    ]
    for edit, files in cases:
        resp = client.post(
            f"/api/tasks/t_c_edit/objects/{obj['object_id']}/edit-with-images",
            **_multipart(edit, files))
        assert resp.status_code == 400, (edit, resp.text)
    _assert_state_untouched(store, settings, "t_c_edit", scope_before, files_before,
                            assets_before)


def test_edit_with_images_conflict_and_permission_atomic(cweb, task_manual):
    """版本冲突 409 / 引用不可见 403 / 角色不足 403：整体不生效，不产生资产行
    与文件。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    obj = _pick(cweb, task_manual, with_image=False)
    a1, _ = _doc_image_ids(store, task_manual)
    from sqlalchemy import text

    with store.engine.begin() as conn:
        conn.execute(text("UPDATE assets SET access_labels=:l WHERE id=:i"),
                     {"l": '["blinded_sim"]', "i": a1})
    # 先成功保存一次（版本 v2），制造陈旧基准冲突场景
    bump = client.patch(f"/api/tasks/t_c_edit/objects/{obj['object_id']}",
                        json={"base_version": obj["version"], "title": "（虚构）占位修订"})
    assert bump.status_code == 200, bump.text
    scope_before = _scope_fingerprint(store, "t_c_edit")
    files_before = _asset_file_names(settings)
    assets_before = len(store.list_assets())

    r1 = client.post(
        f"/api/tasks/t_c_edit/objects/{obj['object_id']}/edit-with-images",
        **_multipart({"base_version": obj["version"],  # 陈旧（当前 v2）
                      "images": [{"upload_index": 0}]},
                     [("a.png", _png_bytes())]))
    assert r1.status_code == 409, r1.text

    settings.web_actor = "limited"  # reviewer，仅 general：a1 已受限
    r2 = client.post(
        f"/api/tasks/t_c_edit/objects/{obj['object_id']}/edit-with-images",
        **_multipart({"base_version": obj["version"] + 1,
                      "images": [{"asset_id": a1}, {"upload_index": 0}]},
                     [("a.png", _png_bytes())]))
    assert r2.status_code == 403, r2.text

    settings.web_actor = "carol"  # viewer：角色不足
    r3 = client.post(
        f"/api/tasks/t_c_edit/objects/{obj['object_id']}/edit-with-images",
        **_multipart({"base_version": obj["version"] + 1, "images": []},
                     [("a.png", _png_bytes())]))
    assert r3.status_code == 403, r3.text

    settings.web_actor = "bob"
    saved = next(o for o in client.get("/api/tasks/t_c_edit/result").json()["objects"]
                 if o["object_id"] == obj["object_id"])
    assert saved["version"] == obj["version"] + 1, "失败请求不得产生新版本"
    _assert_state_untouched(store, settings, "t_c_edit", scope_before, files_before,
                            assets_before)


def test_edit_with_images_malformed_edit_json(cweb, task_manual):
    """edit 非 JSON / 字段类型错误 → 400（FastAPI 验证错误统一业务化）。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    obj = _pick(cweb, task_manual, with_image=False)
    r1 = client.post(f"/api/tasks/t_c_edit/objects/{obj['object_id']}/edit-with-images",
                     data={"edit": "not-json"})
    assert r1.status_code == 400, r1.text
    r2 = client.post(f"/api/tasks/t_c_edit/objects/{obj['object_id']}/edit-with-images",
                     data={"edit": json.dumps({"images": [{"upload_index": "x"}]})})
    assert r2.status_code == 400, r2.text


def test_edit_with_images_images_omitted_inherits_refs(cweb, task_manual):
    """images 缺省 → 配图维度继承基准版本（仅改文字）。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    obj = _pick(cweb, task_manual, with_image=True)
    resp = client.post(f"/api/tasks/t_c_edit/objects/{obj['object_id']}/edit-with-images",
                       data={"edit": json.dumps({"base_version": obj["version"],
                                                 "body": "（虚构）只改正文。",
                                                 "reason": "（虚构）纯文字"})})
    assert resp.status_code == 200, resp.text
    saved = next(o for o in client.get("/api/tasks/t_c_edit/result").json()["objects"]
                 if o["object_id"] == obj["object_id"])
    assert [r["asset_id"] for r in saved["image_refs"]] \
        == [r["asset_id"] for r in obj["image_refs"]], "配图继承基准版本"


def test_edit_with_images_empty_images_clears_refs(cweb, task_manual):
    """images=[] 与 PATCH image_refs=[] 同义：清空配图。"""
    client, store, settings, registry = cweb
    settings.web_actor = "bob"
    obj = _pick(cweb, task_manual, with_image=True)
    resp = client.post(f"/api/tasks/t_c_edit/objects/{obj['object_id']}/edit-with-images",
                       data={"edit": json.dumps({"base_version": obj["version"],
                                                 "images": []})})
    assert resp.status_code == 200, resp.text
    saved = next(o for o in client.get("/api/tasks/t_c_edit/result").json()["objects"]
                 if o["object_id"] == obj["object_id"])
    assert saved["image_refs"] == []
