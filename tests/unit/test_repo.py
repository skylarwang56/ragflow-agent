import sqlalchemy as sa
import pytest

from brflow.models.assets import Asset
from brflow.models.documents import ImportedDocument
from brflow.models.enums import (AssetOrigin, FindingKind, FindingResolution,
                                 FindingSeverity, ObjectType, ReviewState,
                                 TaskStatus)
from brflow.models.objects import ObjectVersion
from brflow.models.relations import FlowStepRef
from brflow.models.review import Finding
from brflow.models.tasks import AdapterCall, BuildTask, Checkpoint, CheckpointItem
from brflow.storage import ids
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import upgrade_to_head


@pytest.fixture()
def store(settings):
    settings.data_root.mkdir(parents=True, exist_ok=True)  # 测试自备目录；make_engine 不得静默建库
    engine = make_engine(f"sqlite:///{settings.data_root / 'r.sqlite3'}")
    upgrade_to_head(engine)
    return Store(engine, settings)


def _obj(**over):
    base = dict(object_id="obj_s1", version=1, otype=ObjectType.STEP, title="t", body="b",
                image_refs=[], applicability={}, source_refs=[], access_labels=["general"],
                review_state=ReviewState.DRAFT, revision_of=None, created_in_task=None)
    base.update(over)
    return ObjectVersion(**base)


def test_ids_prefixes_and_token():
    assert ids.new_object_id().startswith("obj_")
    assert ids.new_task_id().startswith("task_")
    assert ids.new_asset_id().startswith("ast_")
    assert ids.new_review_id().startswith("rev_")
    assert ids.new_finding_id().startswith("fnd_")
    assert ids.new_snapshot_id().startswith("snap_")
    assert ids.new_doc_id().startswith("doc_")
    assert ids.new_und_id().startswith("und_")
    assert ids.new_call_id().startswith("cal_")
    assert len(ids.new_object_id()) == len("obj_") + 8
    assert len(ids.new_event_id()) == len("evt_") + 12
    token = ids.new_token()
    assert len(token) == 32 and all(c in "0123456789abcdef" for c in token)


def test_object_roundtrip_and_upsert_current_version(store):
    store.insert_object(_obj(), content_hash="h1")
    store.insert_object(_obj(version=2, body="b2"), content_hash="h2")
    assert store.get_object("obj_s1", 1).body == "b"
    assert store.latest_versions(["obj_s1"])["obj_s1"].version == 2
    assert store.get_object_hash("obj_s1", 1) == "h1"


def test_list_versions_ordered(store):
    store.insert_object(_obj(), content_hash="h1")
    store.insert_object(_obj(version=2, body="b2"), content_hash="h2")
    vs = store.list_versions("obj_s1")
    assert [v.version for v in vs] == [1, 2]
    assert vs[1].body == "b2"


def test_update_review_state_roundtrip(store):
    store.insert_object(_obj(), content_hash="h1")
    store.update_review_state("obj_s1", 1, ReviewState.PENDING_REVIEW)
    assert store.get_object("obj_s1", 1).review_state == ReviewState.PENDING_REVIEW


def test_flow_relations_replace_and_query(store):
    store.insert_object(_obj(object_id="obj_p1", otype=ObjectType.PROCESS), content_hash="hp")
    store.insert_object(_obj(object_id="obj_s1"), content_hash="hs1")
    steps = [
        FlowStepRef(flow_object_id="obj_p1", flow_version=1, step_object_id="obj_s1", step_version=1, position=1),
        FlowStepRef(flow_object_id="obj_p1", flow_version=1, step_object_id="obj_s1", step_version=1, position=2, conditions={"note": "复核"}),
    ]
    store.replace_flow_relations("obj_p1", 1, steps)
    got = store.get_flow_relations("obj_p1", 1)
    assert [g.position for g in got] == [1, 2]
    refs = store.flows_referencing("obj_s1", 1)
    assert len(refs) == 2  # 同一步骤两处引用


def test_task_acquire_and_executor_commit(store):
    t = BuildTask(task_id="task_1", status=TaskStatus.NEW, created_by="alice")
    store.create_task(t)
    got, token = store.try_acquire_task("task_1", {"new"}, None)
    assert got.status == TaskStatus.PROCESSING and token
    assert store.commit_as_executor("task_1", "wrong-token", "processing", {"checkpoint": {}}) is False
    assert store.commit_as_executor("task_1", token, "processing", {"checkpoint": {"stage": "parse"}}) is True
    t2 = store.get_task("task_1")
    assert t2.checkpoint.stage == "parse" and t2.generation == 1
    # 接管：第二次 acquire（遗留 processing）
    got2, token2 = store.try_acquire_task("task_1", {"processing"}, token)
    assert token2 != token
    assert store.commit_as_executor("task_1", token, "processing", {"checkpoint": {}}) is False  # 旧执行者被拒
    assert store.commit_as_executor("task_1", token2, "processing", {"checkpoint": {"stage": "vision"}}) is True


def test_update_task_roundtrip(store):
    t = BuildTask(task_id="task_2", status=TaskStatus.NEW, created_by="alice",
                  checkpoint=Checkpoint(stage="parse", input_fingerprint="fp"))
    store.create_task(t)
    t2 = t.model_copy(update={
        "status": TaskStatus.PENDING_REVIEW,
        "checkpoint": Checkpoint(stage="vision", input_fingerprint="fp",
                                 items=[CheckpointItem(key="img:a", status="done", result_ref="und_1")]),
    })
    store.update_task(t2)
    got = store.get_task("task_2")
    assert got.status == TaskStatus.PENDING_REVIEW
    assert got.checkpoint.items[0].key == "img:a" and got.checkpoint.items[0].result_ref == "und_1"


def test_review_binding_idempotent(store):
    from brflow.models.review import ReviewRecord

    r = ReviewRecord(review_id="rev_1", object_id="obj_s1", version=1, content_hash="h1",
                     decision="approved", reviewer="bob", decided_at="2026-10-23T00:00:00Z")
    assert store.insert_review(r) is True
    assert store.insert_review(r) is False  # 唯一绑定冲突
    assert store.get_review("obj_s1", 1, "h1", "approved") is not None
    r2 = r.model_copy(update={"review_id": "rev_2", "decision": "rejected"})
    assert store.insert_review(r2) is True


def test_approvals_for_filters_approved(store):
    from brflow.models.review import ReviewRecord

    store.insert_object(_obj(object_id="obj_a"), content_hash="ha")
    store.insert_object(_obj(object_id="obj_b"), content_hash="hb")
    store.insert_review(ReviewRecord(review_id="rev_a", object_id="obj_a", version=1,
                                     content_hash="ha", decision="approved", reviewer="bob",
                                     decided_at="2026-10-23T00:00:00Z"))
    store.insert_review(ReviewRecord(review_id="rev_b", object_id="obj_b", version=1,
                                     content_hash="hb", decision="rejected", reviewer="bob",
                                     decided_at="2026-10-23T00:00:00Z"))
    got = store.approvals_for(["obj_a", "obj_b"])
    assert [g.review_id for g in got] == ["rev_a"]


def test_asset_and_document_roundtrip(store):
    a = Asset(asset_id="ast_1", rel_path="img/a.svg", sha256="x" * 64, byte_size=10,
              origin=AssetOrigin.SIMULATED, access_labels=["general"])
    store.insert_asset(a)
    assert store.get_asset("ast_1").sha256 == "x" * 64
    assert store.asset_hash_map(["ast_1", "nope"]) == {"ast_1": "x" * 64}
    d = ImportedDocument(doc_id="doc_1", filename="f.docx", format="docx",
                         parse_payload={}, payload_sha256="p" * 64)
    assert store.insert_document(d) == "doc_1"
    assert store.get_document("doc_1").filename == "f.docx"


def test_understanding_roundtrip(store):
    store.insert_asset(Asset(asset_id="ast_u1", rel_path="img/u.svg", sha256="u" * 64,
                             byte_size=5, origin=AssetOrigin.SIMULATED))  # FK 前置
    from brflow.models.assets import VisionUnderstanding

    u = VisionUnderstanding(und_id="und_1", asset_id="ast_u1", task_id="task_1",
                            description="示意图（虚构）", ocr_text="OCR 文本",
                            conflict_detected=True, adapter="sim-vision", adapter_version="0.1.0")
    store.insert_understanding(u)
    with store.engine.connect() as conn:
        row = conn.execute(sa.text(
            "SELECT asset_id, description, ocr_text, conflict_detected, adapter "
            "FROM vision_understandings WHERE id='und_1'")).mappings().first()
    assert row["asset_id"] == "ast_u1" and row["conflict_detected"] == 1
    assert row["description"] == "示意图（虚构）" and row["ocr_text"] == "OCR 文本"
    assert row["adapter"] == "sim-vision"


def test_adapter_call_roundtrip(store):
    c = AdapterCall(call_id="cal_1", task_id="task_1", stage="vision",
                    checkpoint_item_key="img:a", adapter="sim-vision", adapter_version="0.1.0",
                    model_identifier=None, model_id_status="not_applicable",
                    input_fingerprint="fp1", usage={"status": "unknown"},
                    duration_ms=12, attempts=1, status="ok")
    store.insert_adapter_call(c)
    got = store.list_adapter_calls("task_1")
    assert len(got) == 1 and got[0].call_id == "cal_1"
    assert got[0].usage == {"status": "unknown"}
    assert got[0].duration_ms == 12 and got[0].checkpoint_item_key == "img:a"
    assert store.list_adapter_calls("nope") == []


def test_finding_roundtrip_and_resolution(store):
    f = Finding(finding_id="fnd_1", task_id="task_1", kind=FindingKind.OCR_VISION_CONFLICT,
                severity=FindingSeverity.BLOCKING, subject_type="asset", subject_id="ast_1",
                subject_version=None, evidence={"ocr_text": "x"})
    assert store.insert_finding(f) == "fnd_1"
    got = store.findings_for_task("task_1")
    assert len(got) == 1
    assert got[0].severity == FindingSeverity.BLOCKING
    assert got[0].resolution == FindingResolution.OPEN
    assert got[0].evidence == {"ocr_text": "x"}
    store.resolve_finding("fnd_1", FindingResolution.RESOLVED_BY_REVISION, "bob", "2026-10-23T01:00:00Z")
    assert store.findings_for_task("task_1")[0].resolution == FindingResolution.RESOLVED_BY_REVISION
    with store.engine.connect() as conn:  # Finding 模型不含 resolved_*，旁路核对落库值
        row = conn.execute(sa.text(
            "SELECT resolved_by, resolved_at FROM findings WHERE id='fnd_1'")).mappings().first()
    assert row["resolved_by"] == "bob" and row["resolved_at"] == "2026-10-23T01:00:00Z"


def test_snapshot_roundtrip(store):
    store.insert_snapshot({"id": "snap_1", "kind": "report", "ts": "2026-10-23T00:00:00Z",
                           "operator": "alice", "task_id": "task_1",
                           "manifest": {"objects": []}, "manifest_hash": "m" * 64,
                           "business_hash": "b" * 64})
    got = store.get_snapshot("snap_1")
    assert got["manifest"] == {"objects": []} and got["artifact_status"] == "preparing"
    store.update_snapshot_status("snap_1", "ready")
    assert store.get_snapshot("snap_1")["artifact_status"] == "ready"
    store.insert_snapshot({"id": "snap_2", "kind": "package", "ts": "2026-10-23T00:01:00Z",
                           "operator": "alice", "task_id": "task_1", "manifest": {},
                           "manifest_hash": "x", "business_hash": "y"})
    assert [s["id"] for s in store.snapshots_for_task("task_1", "report")] == ["snap_1"]
    store.insert_attempt("task_1", "2026-10-23T00:00:00Z", "alice", "created", "snap_1", None)
    with store.engine.connect() as conn:
        row = conn.execute(sa.text(
            "SELECT outcome, snapshot_id FROM export_attempts WHERE task_id='task_1'")).mappings().first()
    assert row["outcome"] == "created" and row["snapshot_id"] == "snap_1"


def test_store_satisfies_protocol(store):
    from brflow.repositories.base import Store as StoreProtocol

    assert isinstance(store, StoreProtocol)
