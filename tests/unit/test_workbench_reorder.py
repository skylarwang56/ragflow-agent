"""检查工作台流程步骤重排测试（W2）：顺序属流程关系（新流程版本），不改共享步骤全局序号。

边界依据：用户启动 Prompt §三2（调整所属流程内的步骤顺序；流程中的步骤顺序
属于流程关系，不能改成共享步骤的全局序号）。
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from brflow.errors import BrflowError  # noqa: E402
from brflow.models.enums import TaskStatus  # noqa: E402
from brflow.models.tasks import BuildTask  # noqa: E402
from brflow.pipeline.ingest import register_document  # noqa: E402
from brflow.pipeline.runner import run_task  # noqa: E402
from brflow.review.workbench import reorder_flow_steps  # noqa: E402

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
    store.create_task(BuildTask(task_id="t_ro", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    run_task(store, engine, "t_ro", registry.actor("alice"))
    return store.get_task("t_ro")


def _obj_by_title(store, task, prefix):
    for oid, ver in task.scope["object_versions"].items():
        obj = store.get_object(oid, ver)
        if obj.title.startswith(prefix):
            return obj
    raise AssertionError(f"未找到 {prefix!r}")


def test_reorder_creates_new_flow_version_scoped_to_flow(env, task):
    store, engine, settings, registry = env
    p1 = _obj_by_title(store, task, "受试者数据查询流程")
    rels = store.get_flow_relations(p1.object_id, p1.version)
    old_order = [r.step_object_id for r in rels]
    new_order = list(reversed(old_order))
    alice = registry.actor("alice")
    flow_v2 = reorder_flow_steps(store, engine, alice, "t_ro", p1.object_id,
                                 p1.version, new_order)
    assert flow_v2.version == p1.version + 1
    scope = store.get_task("t_ro").scope
    assert scope["object_versions"][p1.object_id] == flow_v2.version
    assert scope["relations"][p1.object_id] == flow_v2.version
    rels2 = store.get_flow_relations(p1.object_id, flow_v2.version)
    assert [r.step_object_id for r in rels2] == new_order
    assert [r.position for r in rels2] == [1, 2, 3]
    # 步骤版本钉住原引用版本（重排不改步骤自身版本）
    by_obj = {r.step_object_id: r.step_version for r in rels}
    assert all(r.step_version == by_obj[r.step_object_id] for r in rels2)
    # 共享步骤 S2 的另一流程 P2 不受影响（顺序属流程关系，非全局序号）
    p2 = _obj_by_title(store, task, "数据导出流程")
    p2_rels = store.get_flow_relations(p2.object_id, p2.version)
    assert [r.position for r in p2_rels] == [1, 2, 3]  # 旧版本行原样
    assert store.get_task("t_ro").scope["relations"][p2.object_id] == p2.version


def test_reorder_with_added_or_missing_steps_rejected(env, task):
    store, engine, settings, registry = env
    p1 = _obj_by_title(store, task, "受试者数据查询流程")
    rels = store.get_flow_relations(p1.object_id, p1.version)
    ids = [r.step_object_id for r in rels]
    alice = registry.actor("alice")
    with pytest.raises(BrflowError, match="一致"):
        reorder_flow_steps(store, engine, alice, "t_ro", p1.object_id, p1.version, ids + ["obj_x"])
    with pytest.raises(BrflowError, match="一致"):
        reorder_flow_steps(store, engine, alice, "t_ro", p1.object_id, p1.version, ids[:2])


def test_reorder_with_duplicate_step_refs_rejected(env, task):
    """P2 含同一步骤的两次条件化引用（S2×2），重排无法用对象列表表达 → 明确拒绝。"""
    store, engine, settings, registry = env
    p2 = _obj_by_title(store, task, "数据导出流程")
    rels = store.get_flow_relations(p2.object_id, p2.version)
    ids = [r.step_object_id for r in rels]
    with pytest.raises(BrflowError, match="重复"):
        reorder_flow_steps(store, engine, registry.actor("alice"), "t_ro",
                           p2.object_id, p2.version, ids)


def test_reorder_not_a_flow_rejected(env, task):
    store, engine, settings, registry = env
    s1 = _obj_by_title(store, task, "登录系统")
    with pytest.raises(BrflowError, match="流程"):
        reorder_flow_steps(store, engine, registry.actor("alice"), "t_ro",
                           s1.object_id, s1.version, [s1.object_id])
