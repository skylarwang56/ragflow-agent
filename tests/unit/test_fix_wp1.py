"""WP1 修复永久测试（P0 评审 R1/R2/R3 探针的等价落库版本）：

- R1 多文档草稿 key 冲突：key 是文档局部命名空间，映射与流程 step_key 解析均按
  (doc_id, key) 进行——多文档同名 key 不再串文档丢关系；同文档重复 key 在 checks
  事务内明确拒绝（任务转 failed、零落库）；流程引用同文档不存在的 step_key 拒绝；
- R2 流程内容修订：edit_draft 修订 process 时从基准版本复制全部步骤关系到新
  flow_version 并纳入内容哈希——只改标题/正文不再产生 0 步新版本；0 步流程查询
  判不完整（complete=False + no_steps 缺项 + note）；
- R3 导出一致：关系范围从选定流程对象版本派生——scope_override 选流程 v2 时，
  包内关系 flow_version = 对象版本 = 2，且步骤顺序为新序。

探针来源：P0 独立评审补测（.review-work/ 评审证据目录）；本文件为随全量回归
执行的永久断言，验收口径与评审报告 R1/R2/R3 节一致。
"""
import json
import shutil
from pathlib import Path

import pytest
from sqlalchemy import text

from brflow.adapters.fake.adapters import FakeParser
from brflow.auth.service import load_identities
from brflow.errors import ExportInconsistentError, ReferenceValidationError
from brflow.export.package import export_package
from brflow.hashing import canonical_hash, object_content_payload, sha256_hex
from brflow.models.documents import ImportedDocument
from brflow.models.enums import ObjectType, ReviewState, TaskStatus
from brflow.models.objects import ObjectVersion
from brflow.models.tasks import BuildTask
from brflow.pipeline.ingest import register_document
from brflow.pipeline.runner import run_task
from brflow.query.service import query_flow
from brflow.review.revision import edit_draft, revise_flow
from brflow.review.service import approve
from brflow.storage import ids
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import upgrade_to_head

ROOT = Path(__file__).resolve().parents[2]
DEMO = ROOT / "examples/demo/parse_result_manual.json"


@pytest.fixture()
def env(settings):
    settings.data_root.mkdir(parents=True, exist_ok=True)  # 前序约定：测试建库先 mkdir data_root
    engine = make_engine(f"sqlite:///{settings.data_root / 'wp1.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    settings.identities_file.parent.mkdir(parents=True, exist_ok=True)
    settings.identities_file.write_text(
        (ROOT / "config" / "identities.example.json").read_text(encoding="utf-8"),
        encoding="utf-8")
    registry = load_identities(settings.identities_file)
    return store, engine, settings, registry


def _second_demo_document(tmp_path: Path) -> Path:
    """第二份文档：不同文件名与正文、保留同名局部 key（S1..S4/P1/P2）的虚构载荷。"""
    payload = json.loads(DEMO.read_text(encoding="utf-8"))
    payload["document"]["filename"] = "另一份虚构操作手册.docx"
    for draft in payload["proposed_objects"]:
        draft["body"] = "第二来源：" + draft["body"]
    (tmp_path / "assets").mkdir(exist_ok=True)
    for svg in (DEMO.parent / "assets").iterdir():
        shutil.copyfile(svg, tmp_path / "assets" / svg.name)
    path = tmp_path / "second_manual.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _build_task(store: Store, engine, registry, paths, task_id: str):
    doc_ids = [register_document(store, store.settings, p) for p in paths]
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="alice", document_ids=doc_ids))
    run_task(store, engine, task_id, registry.actor("alice"))
    return store.get_task(task_id)


def _scope_objects(store: Store, task):
    return [store.get_object(oid, ver) for oid, ver in task.scope["object_versions"].items()]


def _approve_all(store, engine, registry, task) -> None:
    for oid, ver in task.scope["object_versions"].items():
        approve(store, engine, registry.actor("bob"), oid, ver)


# ---- R1：多文档 key 冲突 ----

def test_multiple_documents_keep_document_local_object_keys(env, tmp_path):
    """两份文档各自使用相同局部 key → 4 个流程各保有 3 条步骤关系，无跨文档串引。"""
    store, engine, _, registry = env
    task = _build_task(store, engine, registry, (DEMO, _second_demo_document(tmp_path)),
                       "task_r1_multi")
    flows = [o for o in _scope_objects(store, task) if o.otype == ObjectType.PROCESS]
    assert len(flows) == 4
    lengths = [len(store.get_flow_relations(f.object_id, f.version)) for f in flows]
    assert lengths == [3, 3, 3, 3], f"4 个导入流程的关系数={lengths}（修复前 [0,0,3,3]）"
    # 步骤对象 = 每文档 4 步 × 2 文档：同名 key 不合并为同一对象
    steps = {o.object_id for o in _scope_objects(store, task) if o.otype == ObjectType.STEP}
    assert len(steps) == 8
    # 每个流程的关系都解析到本任务对象：无丢失、无跨文档外引
    referenced = {r.step_object_id for f in flows
                  for r in store.get_flow_relations(f.object_id, f.version)}
    assert referenced == steps


def test_duplicate_key_within_one_document_rejected(env):
    """同文档内重复 key → checks 事务内明确拒绝（指名 key），任务转 failed、零落库。"""
    store, engine, _, registry = env
    payload = {
        "simulated": True,
        "sections": [{"id": "sec_dup", "text": "重复键演示（虚构）", "context": "x"}],
        "images": [],
        "proposed_objects": [
            {"otype": "step", "key": "D1", "title": "重复键步骤甲（虚构）",
             "body": "甲步骤正文，内容刻意与乙不同（虚构演示）。", "image_refs": [],
             "applicability": {}, "access_labels": ["general"],
             "source": {"locator": {"section": "sec_dup"}}},
            {"otype": "step", "key": "D1", "title": "重复键步骤乙（虚构）",
             "body": "乙步骤正文与甲完全不同（虚构演示内容）。", "image_refs": [],
             "applicability": {}, "access_labels": ["general"],
             "source": {"locator": {"section": "sec_dup"}}},
        ],
    }
    doc_id = ids.new_doc_id()
    store.insert_document(ImportedDocument(
        doc_id=doc_id, filename="dup_keys.json", format="json", parse_payload=payload,
        payload_sha256=sha256_hex(json.dumps(payload).encode("utf-8")), simulated=True))
    store.create_task(BuildTask(task_id="task_r1_dup", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    with pytest.raises(ReferenceValidationError, match="D1"):
        run_task(store, engine, "task_r1_dup", registry.actor("alice"),
                 adapters={"parse": FakeParser(payload=payload)})
    assert store.get_task("task_r1_dup").status == TaskStatus.FAILED
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM object_versions")).scalar() == 0
        assert conn.execute(text("SELECT COUNT(*) FROM flow_steps")).scalar() == 0
        assert conn.execute(text("SELECT COUNT(*) FROM findings")).scalar() == 0


def test_process_step_key_must_resolve_in_same_document(env):
    """流程草案引用同文档不存在的 step_key → 指名道姓拒绝，不静默跨文档解析。"""
    store, engine, _, registry = env
    payload = {
        "simulated": True,
        "sections": [{"id": "sec_ghost", "text": "幽灵步骤演示（虚构）", "context": "x"}],
        "images": [],
        "proposed_objects": [
            {"otype": "process", "key": "P1", "title": "引用缺失步骤的流程（虚构）",
             "body": "引用同文档不存在的步骤 key（虚构演示）。", "image_refs": [],
             "applicability": {}, "access_labels": ["general"],
             "relations": [{"step_key": "S_missing", "position": 1, "conditions": {}}]},
        ],
    }
    doc_id = ids.new_doc_id()
    store.insert_document(ImportedDocument(
        doc_id=doc_id, filename="ghost_step.json", format="json", parse_payload=payload,
        payload_sha256=sha256_hex(json.dumps(payload).encode("utf-8")), simulated=True))
    store.create_task(BuildTask(task_id="task_r1_ghost", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    with pytest.raises(ReferenceValidationError, match="S_missing"):
        run_task(store, engine, "task_r1_ghost", registry.actor("alice"),
                 adapters={"parse": FakeParser(payload=payload)})
    assert store.get_task("task_r1_ghost").status == TaskStatus.FAILED
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM flow_steps")).scalar() == 0


# ---- R2：流程内容修订保关系 + 空流程不判完整 ----

def test_process_text_revision_preserves_relations(env):
    """process 只改标题 → v2 关系内容与 v1 一致、哈希不同、批准后查询不丢步。"""
    store, engine, _, registry = env
    bob = registry.actor("bob")
    task = _build_task(store, engine, registry, (DEMO,), "task_r2")
    _approve_all(store, engine, registry, task)
    flow = next(o for o in _scope_objects(store, task) if o.otype == ObjectType.PROCESS)
    old = store.get_flow_relations(flow.object_id, 1)
    new = edit_draft(store, engine, bob, flow.object_id, 1,
                     title="仅改标题的流程修订（虚构）", reason="review")
    assert new.version == 2
    approve(store, engine, bob, new.object_id, new.version)
    # v2 步骤关系与 v1 内容一致（step 引用/版本/position/conditions 原样）
    new_rels = store.get_flow_relations(flow.object_id, new.version)
    assert [(r.step_object_id, r.step_version, r.position, r.conditions) for r in new_rels] == \
        [(r.step_object_id, r.step_version, r.position, r.conditions) for r in old]
    # 关系快照纳入内容哈希：v2 ≠ v1
    assert store.get_object_hash(flow.object_id, 2) != store.get_object_hash(flow.object_id, 1)
    result = query_flow(store, bob, flow.object_id, version=2)
    assert len(result["order"]) == len(old), (
        f"before={len(old)} after={len(result['order'])}; complete={result['complete']}")
    assert result["complete"] is True


def test_query_flow_zero_step_flow_is_incomplete(env):
    """0 步流程不得判完整：complete=False + no_steps 缺项 + note 说明（R2 加固）。"""
    store, _, _, registry = env
    version = ObjectVersion(object_id=ids.new_object_id(), version=1,
                            otype=ObjectType.PROCESS, title="空流程（虚构）",
                            body="没有任何步骤关系的流程对象（测试用）。",
                            access_labels=["general"], review_state=ReviewState.APPROVED,
                            created_in_task="task_r2_empty")
    store.insert_object(version, canonical_hash(object_content_payload(version, {})))
    result = query_flow(store, registry.actor("alice"), version.object_id)
    assert result["complete"] is False
    assert {"step_object_id": None, "reason": "no_steps"} in result["missing"]
    assert "空流程" in result["note"]


# ---- R3：导出对象/关系版本一致 ----

def test_export_override_locks_relation_version_to_exported_process(env):
    """scope_override 选流程 v2 导出 → 包内关系 flow_version = 对象版本 = 2 且步骤新序。"""
    store, engine, settings, registry = env
    bob = registry.actor("bob")
    task = _build_task(store, engine, registry, (DEMO,), "task_r3")
    _approve_all(store, engine, registry, task)
    flow = next(o for o in _scope_objects(store, task) if o.otype == ObjectType.PROCESS)
    old = store.get_flow_relations(flow.object_id, 1)
    entries = [{"step_object_id": s.step_object_id, "step_version": s.step_version,
                "position": i + 1, "conditions": dict(s.conditions)}
               for i, s in enumerate(reversed(old))]
    revised = revise_flow(store, engine, bob, flow.object_id, 1, entries,
                          reason="reverse order")
    approve(store, engine, bob, revised.object_id, revised.version)
    new_scope = {**task.scope["object_versions"], flow.object_id: revised.version}
    exported = export_package(store, engine, settings, bob, task.task_id,
                              scope_override=new_scope)
    pkg_dir = Path(exported["dir"])
    obj = json.loads((pkg_dir / f"objects/{flow.object_id}.json").read_bytes())
    rel = json.loads((pkg_dir / f"relations/{flow.object_id}.json").read_bytes())
    assert rel["flow_version"] == obj["version"] == 2, (
        f"包内对象 v{obj['version']} 但关系 v{rel['flow_version']}")
    assert [s["step_object_id"] for s in rel["steps"]] == [s.step_object_id for s in reversed(old)]
    # manifest 的关系范围同步为派生版本（与对象版本一致）
    manifest = store.get_snapshot(exported["snapshot_id"])["manifest"]
    assert manifest["scope"]["relations"][flow.object_id] == 2


def test_export_rejects_zero_relation_process_before_any_persist(env):
    """R3 收尾锚点：范围内流程对象没有任何步骤关系行 → _build_business 于写快照
    前拒绝（ExportInconsistentError）——export_snapshots 0 行、导出目录无包文件
    落盘，仅留 failed attempt 痕迹。"""
    store, engine, settings, registry = env
    bob = registry.actor("bob")
    version = ObjectVersion(object_id=ids.new_object_id(), version=1,
                            otype=ObjectType.PROCESS, title="零关系流程（虚构）",
                            body="没有任何步骤关系行的流程对象（测试用）。",
                            access_labels=["general"], review_state=ReviewState.APPROVED,
                            created_in_task="task_r3_zero_rel")
    store.insert_object(version, canonical_hash(object_content_payload(version, {})))
    store.create_task(BuildTask(
        task_id="task_r3_zero_rel", status=TaskStatus.APPROVED, created_by="alice",
        document_ids=[],
        scope={"object_versions": {version.object_id: 1},
               "relations": {version.object_id: 1}}))
    with pytest.raises(ExportInconsistentError, match="没有任何步骤关系行"):
        export_package(store, engine, settings, bob, "task_r3_zero_rel")
    # 写快照前拒绝：零快照行、无包文件落盘
    assert store.snapshots_for_task("task_r3_zero_rel", "package") == []
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM export_snapshots")).scalar() == 0
    assert not settings.exports_dir.exists() or not any(settings.exports_dir.iterdir())
