import json
from pathlib import Path

import pytest
from sqlalchemy import text

from brflow.auth.service import load_identities
from brflow.errors import ReferenceValidationError, StateTransitionError
from brflow.models.enums import FindingKind, ReviewState, TaskStatus
from brflow.pipeline.runner import compute_input_fingerprint, run_task
from brflow.storage.repo import Store
from brflow.storage.db import make_engine
from brflow.storage.schema import upgrade_to_head

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


@pytest.fixture()
def env(settings, tmp_path):
    settings.data_root.mkdir(parents=True, exist_ok=True)  # 前序约定：测试建库先 mkdir data_root
    engine = make_engine(f"sqlite:///{settings.data_root / 'run.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    seed = tmp_path / "identities.json"
    seed.write_text((Path(__file__).resolve().parents[2] / "config" / "identities.example.json").read_text(encoding="utf-8"), encoding="utf-8")
    registry = load_identities(seed)
    return store, engine, registry


def _import(store, payload_path: Path, assets_dir: Path) -> str:
    import hashlib

    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    from brflow.models.documents import ImportedDocument
    from brflow.storage import ids

    doc_id = ids.new_doc_id()
    raw = payload_path.read_bytes()
    doc = ImportedDocument(doc_id=doc_id, filename=payload["document"]["filename"],
                           format=payload["document"]["format"], parse_payload=payload,
                           payload_sha256=hashlib.sha256(raw).hexdigest(), simulated=True)
    store.insert_document(doc)
    for img in payload["images"]:
        svg = assets_dir / img["asset_ref"]
        data = svg.read_bytes()
        from brflow.models.assets import Asset
        from brflow.models.enums import AssetOrigin

        store.insert_asset(Asset(asset_id="ast_" + img["asset_ref"].replace(".svg", "").replace("-", "_"),
                                 rel_path=str(svg), sha256=hashlib.sha256(data).hexdigest(),
                                 byte_size=len(data), origin=AssetOrigin.SIMULATED,
                                 access_labels=img.get("access_labels", ["general"])))
    return doc_id


def test_run_normal_path_to_pending_review(env):
    store, engine, registry = env
    alice = registry.actor("alice")
    doc_id = _import(store, EXAMPLES / "demo" / "parse_result_manual.json",
                     EXAMPLES / "demo" / "assets")
    from brflow.models.tasks import BuildTask

    store.create_task(BuildTask(task_id="task_1", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    task = run_task(store, engine, "task_1", alice)
    assert task.status == TaskStatus.PENDING_REVIEW
    objs = {oid: v for oid, v in task.scope["object_versions"].items()}
    assert len(objs) == 6  # S1..S4 + P1 + P2
    flow_p2 = store.get_flow_relations([k for k, o in store.latest_versions(list(objs)).items()
                                        if o.otype == "process" and "导出" in o.title][0], 1)
    assert [f.step_object_id for f in flow_p2].count(flow_p2[0].step_object_id) == 2  # S2 在 P2 两位置（案例 C）
    assert len({f.position for f in flow_p2}) == 3
    for oid in objs:
        assert store.get_object(oid, 1).review_state == ReviewState.PENDING_REVIEW
    assert store.findings_for_task("task_1") == []
    # 配置快照记录执行时适配器与代码版本（后续配置变化不改写）
    snap = task.config_snapshot
    assert snap["adapters"]["parse"]["name"] == "sim-parser" and "code_version" in snap


def test_run_conflict_path_blocks_with_findings(env):
    store, engine, registry = env
    alice = registry.actor("alice")
    doc_id = _import(store, EXAMPLES / "demo_conflicts" / "parse_result_blinding.json",
                     EXAMPLES / "demo_conflicts" / "assets")
    from brflow.models.tasks import BuildTask

    store.create_task(BuildTask(task_id="task_2", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    run_task(store, engine, "task_2", alice)
    kinds = {f.kind for f in store.findings_for_task("task_2")}
    assert FindingKind.OCR_VISION_CONFLICT in kinds      # A
    assert FindingKind.MISSING_CONTEXT in kinds          # E
    assert FindingKind.VERSION_CONFLICT in kinds         # D
    # needs_context 草案：对应对象 review_state = needs_context，且不随批次晋升
    states = [o.review_state for o in store.latest_versions(
        list(store.get_task("task_2").scope["object_versions"])).values()]
    assert ReviewState.NEEDS_CONTEXT in states
    assert ReviewState.PENDING_REVIEW in states


def test_interrupt_then_resume_only_pending_items(env):
    store, engine, registry = env
    alice = registry.actor("alice")
    doc_id = _import(store, EXAMPLES / "demo" / "parse_result_manual.json",
                     EXAMPLES / "demo" / "assets")
    from brflow.adapters.fake.adapters import FakeParser
    from brflow.models.tasks import BuildTask

    store.create_task(BuildTask(task_id="task_3", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    with pytest.raises(RuntimeError, match="注入故障"):
        run_task(store, engine, "task_3", alice, adapters={"parse": FakeParser(fail_on="parse")})
    assert store.get_task("task_3").status == TaskStatus.FAILED
    task = run_task(store, engine, "task_3", alice)  # resume：默认适配器
    assert task.status == TaskStatus.PENDING_REVIEW
    assert task.generation >= 2  # 首次领取 + 接管续跑各 +1


def test_resume_after_takeover_rejects_old_executor(env):
    store, engine, registry = env
    alice = registry.actor("alice")
    doc_id = _import(store, EXAMPLES / "demo" / "parse_result_manual.json",
                     EXAMPLES / "demo" / "assets")
    from brflow.adapters.fake.adapters import FakeParser
    from brflow.models.tasks import BuildTask

    store.create_task(BuildTask(task_id="task_4", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    with pytest.raises(RuntimeError):
        run_task(store, engine, "task_4", alice, adapters={"parse": FakeParser(fail_on="parse")})
    # 另一执行者接管续跑成功
    task = run_task(store, engine, "task_4", registry.actor("bob"))
    assert task.status == TaskStatus.PENDING_REVIEW
    assert task.generation >= 2


def test_input_fingerprint_change_blocks_resume(env):
    store, engine, registry = env
    alice = registry.actor("alice")
    doc_id = _import(store, EXAMPLES / "demo" / "parse_result_manual.json",
                     EXAMPLES / "demo" / "assets")
    from brflow.models.tasks import BuildTask

    t = BuildTask(task_id="task_5", status=TaskStatus.NEW, created_by="alice",
                  document_ids=[doc_id], input_fingerprint="stale")
    store.create_task(t)
    with pytest.raises(StateTransitionError, match="输入已变化"):
        run_task(store, engine, "task_5", alice)


def test_unknown_actor_rejected(env):
    store, engine, registry = env
    with pytest.raises(Exception):
        run_task(store, engine, "nope", registry.actor("mallory"))


def test_unregistered_asset_ref_rejected_before_persist(env):
    """Review Focus #4 集成钉子：载荷引用未注册资产 → 引用校验拒绝、任务 failed、
    库中无任何对象落库（校验发生在 parse 阶段，先于任何业务写入）。"""
    store, engine, registry = env
    alice = registry.actor("alice")
    doc_id = _import(store, EXAMPLES / "demo" / "parse_result_manual.json",
                     EXAMPLES / "demo" / "assets")
    from brflow.adapters.fake.adapters import FakeParser
    from brflow.models.tasks import BuildTask

    payload = {
        "simulated": True,
        "sections": [{"id": "sec_ghost", "text": "幽灵小节（虚构）", "context": "引用校验演示"}],
        "images": [{"asset_ref": "ghost.svg", "ocr_text": "幽灵截图", "section_id": "sec_ghost",
                    "access_labels": ["general"]}],
        "proposed_objects": [
            {"otype": "step", "key": "G1", "title": "幽灵步骤（虚构）",
             "body": "引用未注册资产的演示步骤。", "image_refs": ["ghost.svg"],
             "applicability": {}, "access_labels": ["general"],
             "source": {"locator": {"section": "sec_ghost"}}},
        ],
    }
    store.create_task(BuildTask(task_id="task_6", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    with pytest.raises(ReferenceValidationError, match="ghost"):
        run_task(store, engine, "task_6", alice, adapters={"parse": FakeParser(payload=payload)})
    assert store.get_task("task_6").status == TaskStatus.FAILED
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM object_versions")).scalar() == 0
        assert conn.execute(text("SELECT COUNT(*) FROM flow_steps")).scalar() == 0
        assert conn.execute(text("SELECT COUNT(*) FROM findings")).scalar() == 0
    # 失败调用留痕（观测记录含坏引用信息），供排查；检查点未标 done，可接管重跑
    calls = store.list_adapter_calls("task_6")
    assert calls and calls[-1].status == "error" and "ghost.svg" in calls[-1].error


def test_checks_transaction_rollback_discipline(env, monkeypatch):
    """同事务纪律钉子：checks 事务内异常 → 对象、关系、findings、事件全部回滚，
    不留半批次；任务转 failed 可接管重跑。"""
    store, engine, registry = env
    alice = registry.actor("alice")
    doc_id = _import(store, EXAMPLES / "demo" / "parse_result_manual.json",
                     EXAMPLES / "demo" / "assets")
    from brflow.models.enums import FindingSeverity
    from brflow.models.review import Finding
    from brflow.models.tasks import BuildTask

    store.create_task(BuildTask(task_id="task_7", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    dup = Finding(finding_id="fnd_dup", task_id="task_7", kind=FindingKind.OCR_VISION_CONFLICT,
                  severity=FindingSeverity.BLOCKING, subject_type="asset", subject_id="ast_s1_login",
                  evidence={"rule": "回滚注入：同 ID 两条，第二条触发主键冲突"})
    monkeypatch.setattr("brflow.pipeline.runner.run_checks",
                        lambda *a, **k: ([dup, dup.model_copy()], set()))
    with pytest.raises(Exception):
        run_task(store, engine, "task_7", alice)
    assert store.get_task("task_7").status == TaskStatus.FAILED
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM object_versions")).scalar() == 0
        assert conn.execute(text("SELECT COUNT(*) FROM flow_steps")).scalar() == 0
        assert conn.execute(text("SELECT COUNT(*) FROM findings")).scalar() == 0
        assert conn.execute(text("SELECT COUNT(*) FROM audit_events WHERE action='objects_drafted'")).scalar() == 0
        assert conn.execute(text("SELECT COUNT(*) FROM audit_events WHERE action='finding_created'")).scalar() == 0


def test_compute_input_fingerprint_stable(env):
    store, engine, registry = env
    doc_id = _import(store, EXAMPLES / "demo" / "parse_result_manual.json",
                     EXAMPLES / "demo" / "assets")
    fp1 = compute_input_fingerprint([doc_id], store)
    fp2 = compute_input_fingerprint([doc_id], store)
    assert fp1 == fp2 and len(fp1) == 64
    with pytest.raises(Exception):
        compute_input_fingerprint(["doc_missing"], store)
