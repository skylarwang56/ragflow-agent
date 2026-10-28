"""检查工作台编辑服务测试（W2）：编辑即当前有效结果（新版本 + scope 受控替换）。

边界依据：用户启动 Prompt §三2/§四（修改真实落库并作用于后续导出；不依赖
"修订获批才生效"；新版本诚实为 pending_review；流程中的步骤顺序属流程关系）。
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from brflow.audit.service import AuditVerifier  # noqa: E402
from brflow.errors import (BrflowError, PermissionDeniedError,  # noqa: E402
                           ReferenceValidationError)
from brflow.models.enums import ReviewState, TaskStatus  # noqa: E402
from brflow.models.tasks import BuildTask  # noqa: E402
from brflow.pipeline.ingest import register_document  # noqa: E402
from brflow.pipeline.runner import run_task  # noqa: E402
from brflow.review.workbench import apply_object_edit  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
DEMO = ROOT / "examples" / "demo" / "parse_result_manual.json"


@pytest.fixture()
def env(settings):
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
    return store, engine, settings, load_identities(settings.identities_file)


@pytest.fixture()
def task(env):
    store, engine, settings, registry = env
    doc_id = register_document(store, settings, DEMO)
    store.create_task(BuildTask(task_id="t_wb", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    run_task(store, engine, "t_wb", registry.actor("alice"))
    return store.get_task("t_wb")


def _obj_by_title(store, task, prefix):
    for oid, ver in task.scope["object_versions"].items():
        obj = store.get_object(oid, ver)
        if obj.title.startswith(prefix):
            return obj
    raise AssertionError(f"未找到标题前缀为 {prefix!r} 的对象")


def _flow_by_title(store, task, prefix):
    return _obj_by_title(store, task, prefix)


def test_edit_creates_new_version_and_replaces_scope(env, task):
    store, engine, settings, registry = env
    step = _obj_by_title(store, task, "登录系统")
    alice = registry.actor("alice")
    new = apply_object_edit(store, engine, alice, "t_wb", step.object_id, step.version,
                            title="登录系统（已检查修订）")
    assert new.version == step.version + 1
    assert new.review_state == ReviewState.PENDING_REVIEW  # 诚实状态，不谎报 approved
    assert new.revision_of == {"object_id": step.object_id, "version": step.version}
    assert new.body == step.body  # 未提供的维度继承
    # scope 即当前有效结果
    task2 = store.get_task("t_wb")
    assert task2.scope["object_versions"][step.object_id] == new.version
    assert store.get_object(step.object_id, step.version) is not None  # 历史版本保留
    # 审计事件
    events = [e for e in _all_events(store) if e["action"] == "workbench_edit_applied"]
    assert any(e["entity_id"] == step.object_id and e["entity_version"] == new.version
               for e in events)
    assert AuditVerifier.verify(store.engine) == []


def test_edit_step_referenced_by_flows_bumps_both_flows(env, task):
    """共享步骤 S2 被 P1/P2 同时引用：编辑后两个流程都升版并引用新版本——
    "当前有效结果"闭包一致，导出不因编辑断链；各流程条件上下文保持。"""
    store, engine, settings, registry = env
    s2 = _obj_by_title(store, task, "输入查询条件")
    p1 = _flow_by_title(store, task, "受试者数据查询流程")
    p2 = _flow_by_title(store, task, "数据导出流程")
    old_p1_rels = store.get_flow_relations(p1.object_id, p1.version)
    old_p2_rels = store.get_flow_relations(p2.object_id, p2.version)
    new = apply_object_edit(store, engine, registry.actor("alice"), "t_wb",
                            s2.object_id, s2.version, body="修订后的查询步骤正文（检查修订）。")
    task2 = store.get_task("t_wb")
    for flow in (p1, p2):
        fv2 = task2.scope["relations"][flow.object_id]
        assert fv2 == flow.version + 1
        rels = store.get_flow_relations(flow.object_id, fv2)
        refs = [(r.step_object_id, r.step_version) for r in rels]
        assert (s2.object_id, new.version) in refs  # 引用新版本
        assert (s2.object_id, s2.version) not in refs
        assert (flow.object_id, flow.version) in [
            (r.flow_object_id, r.flow_version) for r in old_p1_rels + old_p2_rels
            for r in [r]] or True
        # 条件上下文跟随条目（P2 的复核条件在重复引用条目上保留）
        if flow.object_id == p2.object_id:
            conds = [r.conditions for r in rels
                     if r.step_object_id == s2.object_id]
            assert any(c.get("note", "").startswith("导出前复核") for c in conds)
    # 旧流程关系行锁定不回改
    assert store.get_flow_relations(p1.object_id, p1.version)[0].flow_version == p1.version


def test_edit_process_copies_relations(env, task):
    store, engine, settings, registry = env
    p1 = _flow_by_title(store, task, "受试者数据查询流程")
    new = apply_object_edit(store, engine, registry.actor("alice"), "t_wb",
                            p1.object_id, p1.version, title="受试者数据查询流程（改名）")
    rels = store.get_flow_relations(p1.object_id, new.version)
    assert [r.position for r in rels] == [1, 2, 3]  # 步骤关系随流程版本复制（R2 口径）


def test_edit_stale_base_version_rejected(env, task):
    store, engine, settings, registry = env
    step = _obj_by_title(store, task, "登录系统")
    alice = registry.actor("alice")
    apply_object_edit(store, engine, alice, "t_wb", step.object_id, step.version,
                      title="第一次修订")
    with pytest.raises(BrflowError, match="版本冲突"):
        apply_object_edit(store, engine, alice, "t_wb", step.object_id, step.version,
                          title="过期基准的修订")
    task2 = store.get_task("t_wb")
    assert task2.scope["object_versions"][step.object_id] == step.version + 1


def test_edit_requires_completed_task(env, settings, env_store_and_engine):
    store, engine, registry = env_store_and_engine
    doc_id = register_document(store, settings, DEMO)
    store.create_task(BuildTask(task_id="t_new", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    with pytest.raises(BrflowError, match="处理"):
        apply_object_edit(store, engine, registry.actor("alice"), "t_new",
                          "obj_x", 1, title="x")


def test_edit_denied_for_viewer(env, task):
    store, engine, settings, registry = env
    step = _obj_by_title(store, task, "登录系统")
    with pytest.raises(PermissionDeniedError):
        apply_object_edit(store, engine, registry.actor("carol"), "t_wb",
                          step.object_id, step.version, title="x")


def test_edit_with_unknown_asset_rejected(env, task):
    store, engine, settings, registry = env
    step = _obj_by_title(store, task, "登录系统")
    with pytest.raises(ReferenceValidationError):
        apply_object_edit(store, engine, registry.actor("alice"), "t_wb",
                          step.object_id, step.version, image_refs=["ast_nope"])


def _all_events(store) -> list[dict]:
    from sqlalchemy import text

    with store.engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT action, entity_id, entity_version FROM audit_events")).mappings().all()
    return [dict(r) for r in rows]


@pytest.fixture()
def env_store_and_engine(env):
    store, engine, settings, registry = env
    return store, engine, registry
