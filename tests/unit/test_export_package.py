"""知识对象包导出测试（计划 Task 15）：清单一致性、缺资产硬报错、幂等复用与
篡改复核、审核边界（范围变化回待审核 / 同范围新批次）、未批准禁导出。

环境复用 T12/T14 的 env/_import 模式真实跑通 demo 任务；与前序差异：
- 资产复制进 settings.assets_dir 后登记（不指向 examples 原件，
  供缺资产用例安全删除，不破坏仓库内示例文件）；
- 身份配置写在 settings.identities_file（business 清单的权限配置哈希从该文件读取）。

超出计划 5 例的补充用例（评审硬约束钉子，在此注明）：
- test_export_rejected_after_approve_then_reject：硬约束 1——状态+记录双查，
  approve→reject 后同 hash 的 approved 记录仍在、对象状态为 rejected，导出必须拒绝；
- test_new_batch_same_scope_links_prev_and_stays_exported：硬约束 4 后半——
  同一有效批准范围的新批次（范围不变、业务清单其余部分变化，如权限配置）→
  新快照 prev_snapshot_id 关联、任务状态保持 exported。
"""
import json
from pathlib import Path

import pytest
from sqlalchemy import text

from brflow.auth.service import load_identities
from brflow.errors import (BlockedByFindingsError, ExportInconsistentError,
                           PermissionDeniedError)
from brflow.hashing import sha256_hex
from brflow.models.enums import TaskStatus
from brflow.models.tasks import BuildTask
from brflow.pipeline.runner import run_task
from brflow.review.service import approve, reject
from brflow.storage import ids
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import upgrade_to_head

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def env(settings):
    settings.data_root.mkdir(parents=True, exist_ok=True)  # 前序约定：测试建库先 mkdir data_root
    engine = make_engine(f"sqlite:///{settings.data_root / 'package.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    # 身份配置落在 settings.identities_file（export_package 的权限配置哈希来源）
    settings.identities_file.parent.mkdir(parents=True, exist_ok=True)
    settings.identities_file.write_text(
        (ROOT / "config" / "identities.example.json").read_text(encoding="utf-8"),
        encoding="utf-8")
    registry = load_identities(settings.identities_file)
    return store, engine, settings, registry


def _import_demo(store, settings) -> str:
    """导入 demo payload + 资产（复制进 assets_dir），返回 doc_id。"""
    import hashlib
    import shutil

    from brflow.models.assets import Asset
    from brflow.models.documents import ImportedDocument
    from brflow.models.enums import AssetOrigin

    payload_path = EXAMPLES / "demo" / "parse_result_manual.json"
    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    settings.assets_dir.mkdir(parents=True, exist_ok=True)
    doc_id = ids.new_doc_id()
    raw = payload_path.read_bytes()
    doc = ImportedDocument(doc_id=doc_id, filename=payload["document"]["filename"],
                           format=payload["document"]["format"], parse_payload=payload,
                           payload_sha256=hashlib.sha256(raw).hexdigest(), simulated=True)
    store.insert_document(doc)
    for img in payload["images"]:
        dst = settings.assets_dir / img["asset_ref"]
        shutil.copyfile(EXAMPLES / "demo" / "assets" / img["asset_ref"], dst)
        data = dst.read_bytes()
        store.insert_asset(Asset(
            asset_id="ast_" + img["asset_ref"].replace(".svg", "").replace("-", "_"),
            rel_path=str(dst), sha256=hashlib.sha256(data).hexdigest(),
            byte_size=len(data), origin=AssetOrigin.SIMULATED,
            access_labels=img.get("access_labels", ["general"])))
    return doc_id


def _run_demo_to_pending(store, engine, registry) -> str:
    task_id = ids.new_task_id()
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="alice",
                                document_ids=[_import_demo(store, store.settings)]))
    run_task(store, engine, task_id, registry.actor("alice"))
    return task_id


@pytest.fixture()
def env_with_pending_task(env):
    """demo 正常路径任务：6 个对象全部 pending_review，无 finding。"""
    store, engine, settings, registry = env
    task_id = _run_demo_to_pending(store, engine, registry)
    return store, engine, settings, registry, task_id


@pytest.fixture()
def env_approved_task(env_with_pending_task):
    """demo 全链到 approved：全部对象批准，任务经 maybe_approve_task 自动推进。"""
    store, engine, settings, registry, task_id = env_with_pending_task
    bob = registry.actor("bob")
    for oid, ver in sorted(store.get_task(task_id).scope["object_versions"].items()):
        approve(store, engine, bob, oid, ver)
    assert store.get_task(task_id).status == TaskStatus.APPROVED
    return store, engine, settings, registry, task_id


def _attempts(engine, task_id):
    with engine.connect() as conn:
        return conn.execute(text(
            "SELECT outcome, snapshot_id FROM export_attempts WHERE task_id=:t ORDER BY id"),
            {"t": task_id}).all()


# ---- 计划用例 1：导出成功 + manifest 与包内容一致 ----

def test_package_export_success_and_manifest_consistency(env_approved_task):
    store, engine, settings, registry, task_id = env_approved_task
    from brflow.export.package import export_package

    result = export_package(store, engine, settings, registry.actor("alice"), task_id)
    assert result["reused"] is False and result["snapshot_id"]
    pkg_dir = Path(result["dir"])
    manifest_bytes = (pkg_dir / "manifest.json").read_bytes()
    manifest = json.loads(manifest_bytes.decode("utf-8"))
    assert manifest["kind"] == "package" and manifest["task_id"] == task_id
    # 快照留痕：kind=package ready 快照，manifest_hash 与盘上 manifest 字节一致
    snap = store.get_snapshot(result["snapshot_id"])
    assert snap["artifact_status"] == "ready" and snap["kind"] == "package"
    assert snap["manifest_hash"] == sha256_hex(manifest_bytes)
    assert snap["business_hash"]  # 幂等比较键已记录
    for a in manifest["assets"]:
        assert (pkg_dir / "assets" / Path(a["rel_path"]).name).exists()
    # files 清单逐文件存在且哈希一致（manifest.json 本身以 DB manifest_hash 校验）
    for rel, h in manifest["files"].items():
        f = pkg_dir / rel
        assert f.exists(), rel
        assert sha256_hex(f.read_bytes()) == h, rel
    # 对象文件与库中 content_hash 一致（哈希取自库列，不重算）
    scope = store.get_task(task_id).scope["object_versions"]
    assert len(list((pkg_dir / "objects").glob("*.json"))) == len(scope)
    for oid, ver in scope.items():
        obj_data = json.loads((pkg_dir / "objects" / f"{oid}.json").read_text(encoding="utf-8"))
        assert obj_data["content_hash"] == store.get_object_hash(oid, ver)
    # 报告随包：单文件离线 HTML
    report_html = (pkg_dir / "report.html").read_text(encoding="utf-8")
    assert "SIMULATED" in report_html and "<script" not in report_html.lower()
    # 任务推进 approved→exported + created attempt + 审计事件
    assert store.get_task(task_id).status == TaskStatus.EXPORTED
    assert _attempts(engine, task_id) == [("created", result["snapshot_id"])]
    with engine.connect() as conn:
        n = conn.execute(text(
            "SELECT COUNT(*) FROM audit_events WHERE action='export_package' "
            "AND task_id=:t"), {"t": task_id}).scalar()
    assert n == 1


# ---- 计划用例 2：缺资产硬报错（指名道姓，状态不变，无快照落库） ----

def test_missing_asset_hard_error(env_approved_task):
    store, engine, settings, registry, task_id = env_approved_task
    from brflow.export.package import export_package

    victim = Path(store.list_assets()[0].rel_path)
    victim.unlink()
    with pytest.raises(ExportInconsistentError, match="资产"):
        export_package(store, engine, settings, registry.actor("alice"), task_id)
    assert store.get_task(task_id).status == TaskStatus.APPROVED  # 状态不变
    assert store.snapshots_for_task(task_id, "package") == []  # 校验先于任何落库
    assert _attempts(engine, task_id) == [("failed", None)]


# ---- 计划用例 3：幂等复用 + 篡改后复核失败（Review Focus #5） ----

def test_idempotent_reuse_and_hash_recheck(env_approved_task):
    store, engine, settings, registry, task_id = env_approved_task
    from brflow.export.package import export_package

    alice = registry.actor("alice")
    r1 = export_package(store, engine, settings, alice, task_id)
    r2 = export_package(store, engine, settings, alice, task_id)  # 同范围同内容 → 复用
    assert r2["snapshot_id"] == r1["snapshot_id"] and r2["reused"] is True
    assert r2["dir"] == r1["dir"]
    assert _attempts(engine, task_id) == [("created", r1["snapshot_id"]),
                                          ("reused", r1["snapshot_id"])]

    # 篡改已导出文件 → 再次导出必须复用失败并明确报错；不返回损坏内容、
    # 不覆盖/重写历史导出物、不产生新快照
    pkg = next(Path(r1["dir"]).glob("objects/*.json"))
    pkg.write_text('{"tampered":true}', encoding="utf-8")
    with pytest.raises(ExportInconsistentError, match="哈希"):
        export_package(store, engine, settings, alice, task_id)
    assert json.loads(pkg.read_text(encoding="utf-8")) == {"tampered": True}  # 未被重写
    assert len(store.snapshots_for_task(task_id, "package")) == 1
    assert _attempts(engine, task_id)[-1] == ("failed", None)


# ---- 计划用例 4：范围变化 → 自动回待审核（硬约束 4 前半） ----

def test_scope_change_requires_review(env_approved_task):
    store, engine, settings, registry, task_id = env_approved_task
    from brflow.export.package import export_package

    alice = registry.actor("alice")
    r1 = export_package(store, engine, settings, alice, task_id)
    assert store.get_task(task_id).status == TaskStatus.EXPORTED
    new_scope = dict(store.get_task(task_id).scope["object_versions"])
    oid = sorted(new_scope)[0]
    # 场景：批准后修订产生 v2 并将任务置回 pending_review→重审→再导出（正常路径
    # 由修订流程驱动）；此处直接以 scope_override 变化触发 exported→pending_review。
    # 范围边界判定先于对象级校验：override 可指向尚不存在的修订版本。
    with pytest.raises(ExportInconsistentError, match="待审核"):
        export_package(store, engine, settings, alice, task_id,
                       scope_override={**new_scope, oid: 2})
    assert store.get_task(task_id).status == TaskStatus.PENDING_REVIEW
    # 首次导出快照保留（不覆盖历史），本次尝试记 failed
    assert [s["id"] for s in store.snapshots_for_task(task_id, "package")] == [r1["snapshot_id"]]
    assert _attempts(engine, task_id)[-1] == ("failed", None)


# ---- 补充（硬约束 4 后半）：同范围新批次 → prev 关联，状态保持 exported ----

def test_new_batch_same_scope_links_prev_and_stays_exported(env_approved_task):
    store, engine, settings, registry, task_id = env_approved_task
    from brflow.export.package import export_package

    alice = registry.actor("alice")
    r1 = export_package(store, engine, settings, alice, task_id)
    # 权限配置变化（范围与内容均不变）→ business_hash 变化 → 同范围显式新批次
    ident = json.loads(settings.identities_file.read_text(encoding="utf-8"))
    ident["users"].append({"user_id": "dave", "roles": ["viewer"], "allowed_labels": ["general"]})
    settings.identities_file.write_text(json.dumps(ident, ensure_ascii=False), encoding="utf-8")
    r2 = export_package(store, engine, settings, alice, task_id)
    assert r2["reused"] is False and r2["snapshot_id"] != r1["snapshot_id"]
    snap2 = store.get_snapshot(r2["snapshot_id"])
    assert snap2["prev_snapshot_id"] == r1["snapshot_id"]  # 批次链关联
    assert snap2["business_hash"] != store.get_snapshot(r1["snapshot_id"])["business_hash"]
    assert store.get_task(task_id).status == TaskStatus.EXPORTED  # 状态保持 exported
    assert _attempts(engine, task_id) == [("created", r1["snapshot_id"]),
                                          ("created", r2["snapshot_id"])]


# ---- 计划用例 5：未批准任务与角色不足均不可导出 ----

def test_blocked_or_unapproved_cannot_export(env_with_pending_task):
    store, engine, settings, registry, task_id = env_with_pending_task
    from brflow.export.package import export_package

    with pytest.raises(BlockedByFindingsError):
        export_package(store, engine, settings, registry.actor("alice"), task_id)
    assert store.get_task(task_id).status == TaskStatus.PENDING_REVIEW
    assert store.snapshots_for_task(task_id, "package") == []
    # viewer 角色不可导出（先查角色后查数据）
    with pytest.raises(PermissionDeniedError):
        export_package(store, engine, settings, registry.actor("carol"), task_id)


# ---- 补充（硬约束 1）：approve→reject 后导出拒绝（状态+记录双查） ----

def test_export_rejected_after_approve_then_reject(env_approved_task):
    store, engine, settings, registry, task_id = env_approved_task
    from brflow.export.package import export_package

    bob = registry.actor("bob")
    oid, ver = sorted(store.get_task(task_id).scope["object_versions"].items())[0]
    reject(store, engine, bob, oid, ver, reason="导出前复核驳回（虚构）")
    # T12 修复后的现状：同 hash 的 approved 记录仍在，但对象状态是 rejected
    assert store.get_review(oid, ver, store.get_object_hash(oid, ver), "approved") is not None
    assert store.get_object(oid, ver).review_state.value == "rejected"
    with pytest.raises(ExportInconsistentError, match=oid):  # 指名道姓
        export_package(store, engine, settings, registry.actor("alice"), task_id)
    assert store.get_task(task_id).status == TaskStatus.APPROVED
    assert store.snapshots_for_task(task_id, "package") == []


# ---- 补充：多文件产物崩溃恢复——缺文件不补 ready、坏文件判 failed ----

def test_package_crash_recovery_never_false_ready(env_approved_task):
    """多文件写出的恢复面：事务A 已落、附属文件半写/写坏时，recover_pending
    不得把缺文件/坏文件的产物补成 ready（write_artifact extra_files 的配套语义）。"""
    from brflow.export.files import recover_pending
    from brflow.export.package import export_package

    store, engine, settings, registry, task_id = env_approved_task
    r1 = export_package(store, engine, settings, registry.actor("alice"), task_id)
    pkg_dir = Path(r1["dir"])
    manifest_bytes = (pkg_dir / "manifest.json").read_bytes()
    manifest = json.loads(manifest_bytes.decode("utf-8"))

    # 模拟一次"事务A 已落、文件半写"的 preparing 快照（同 business_hash）
    sid = "snap_crash_demo"
    store.insert_snapshot({"id": sid, "kind": "package", "ts": "t", "operator": "alice",
                           "task_id": task_id, "manifest": manifest,
                           "manifest_hash": sha256_hex(manifest_bytes),
                           "business_hash": store.get_snapshot(r1["snapshot_id"])["business_hash"]})
    store.update_snapshot_expected(sid, expected_sha256=sha256_hex(manifest_bytes),
                                   artifact_root=sid)
    root = settings.exports_dir / sid
    root.mkdir(parents=True)
    (root / "manifest.json").write_bytes(manifest_bytes)
    first_rel = sorted(manifest["files"])[0]
    (root / first_rel).parent.mkdir(parents=True, exist_ok=True)
    (root / first_rel).write_bytes((pkg_dir / first_rel).read_bytes())
    recover_pending(store, settings.exports_dir)
    assert store.get_snapshot(sid)["artifact_status"] == "preparing"  # 缺文件：不产生假 ready

    # 再写坏一个文件 → failed
    other = next(rel for rel in sorted(manifest["files"]) if rel != first_rel)
    (root / other).parent.mkdir(parents=True, exist_ok=True)
    (root / other).write_bytes(b"broken")
    recover_pending(store, settings.exports_dir)
    assert store.get_snapshot(sid)["artifact_status"] == "failed"


# ---- 评审修复：verify 窗口崩溃后，复用路径自愈（补状态推进与导出事件，恰一次） ----

def _event_counts(engine, task_id: str) -> tuple[int, int]:
    """(export_package 事件数, approved→exported 的 task_transition 事件数)。"""
    with engine.connect() as conn:
        n_pkg = conn.execute(text(
            "SELECT COUNT(*) FROM audit_events WHERE action='export_package' "
            "AND task_id=:t"), {"t": task_id}).scalar()
        n_trans = conn.execute(text(
            "SELECT COUNT(*) FROM audit_events WHERE action='task_transition' "
            "AND entity_id=:t AND details LIKE '%\"from\": \"approved\"%' "
            "AND details LIKE '%\"to\": \"exported\"%'"), {"t": task_id}).scalar()
    return n_pkg, n_trans


def test_crash_verify_window_self_heals_on_next_export(env_approved_task, monkeypatch):
    """crash_after="verify"（全部文件已写、回读已过、事务B 前）崩溃 → recover 依
    T13 契约只补 ready、不重放 on_ready → 任务停 approved、事件缺失；此后每次
    幂等复用不得让缺口固化：首次后续导出必须补齐 approved→exported 推进与
    export_package 事件（恰一次），再复用则无新增。"""
    import brflow.export.package as pkg_mod

    store, engine, settings, registry, task_id = env_approved_task
    alice = registry.actor("alice")

    # 1. 注入 verify 窗口崩溃（真实包内容 + 真实写路径，仅加 crash 注入点）
    real_write = pkg_mod.write_artifact

    def crashing_write(*args, **kwargs):
        kwargs["crash_after"] = "verify"
        return real_write(*args, **kwargs)

    monkeypatch.setattr(pkg_mod, "write_artifact", crashing_write)
    with pytest.raises(RuntimeError, match="注入"):
        pkg_mod.export_package(store, engine, settings, alice, task_id)
    monkeypatch.undo()

    # 2. recover 补 ready（T13 契约：不重放 on_ready）→ 缺口存在
    from brflow.export.files import recover_pending

    recover_pending(store, settings.exports_dir)
    snap = store.snapshots_for_task(task_id, "package")[0]
    assert snap["artifact_status"] == "ready"
    assert store.get_task(task_id).status == TaskStatus.APPROVED  # 任务未推进
    assert _event_counts(engine, task_id) == (0, 0)               # 事件缺失

    # 3. 复用路径自愈：reused=True + 任务 exported + 事件补齐（恰一次）
    r2 = pkg_mod.export_package(store, engine, settings, alice, task_id)
    assert r2["reused"] is True and r2["snapshot_id"] == snap["id"]
    assert store.get_task(task_id).status == TaskStatus.EXPORTED
    assert _event_counts(engine, task_id) == (1, 1)  # 与正常路径总数一致，不重复
    assert _attempts(engine, task_id) == [("reused", snap["id"])]

    # 4. 幂等稳定：再次导出无新增推进/事件
    r3 = pkg_mod.export_package(store, engine, settings, alice, task_id)
    assert r3["reused"] is True and r3["snapshot_id"] == snap["id"]
    assert store.get_task(task_id).status == TaskStatus.EXPORTED
    assert _event_counts(engine, task_id) == (1, 1)
    assert _attempts(engine, task_id) == [("reused", snap["id"]), ("reused", snap["id"])]
