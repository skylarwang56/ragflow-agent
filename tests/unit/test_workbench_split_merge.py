"""检查工作台拆分/合并测试（W2）：新对象入 scope、来源与图片不丢失、流程引用联动。

边界依据：用户启动 Prompt §三2（拆分或合并内容单元；修改不能丢失来源和图片，
也不能静默跨版本合并；流程中的步骤顺序属于流程关系）。
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from brflow.errors import BrflowError, PermissionDeniedError  # noqa: E402
from brflow.models.enums import ReviewState, TaskStatus  # noqa: E402
from brflow.models.tasks import BuildTask  # noqa: E402
from brflow.pipeline.ingest import register_document  # noqa: E402
from brflow.pipeline.runner import run_task  # noqa: E402
from brflow.review.workbench import merge_objects, split_object  # noqa: E402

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
    store.create_task(BuildTask(task_id="t_sp", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    run_task(store, engine, "t_sp", registry.actor("alice"))
    return store.get_task("t_sp")


def _obj_by_title(store, task, prefix):
    for oid, ver in task.scope["object_versions"].items():
        obj = store.get_object(oid, ver)
        if obj.title.startswith(prefix):
            return obj
    raise AssertionError(f"未找到 {prefix!r}")


def test_split_preserves_sources_images_and_flow_refs(env, task):
    store, engine, settings, registry = env
    s2 = _obj_by_title(store, task, "输入查询条件")  # 带一张配图、被 P1/P2 引用
    p1 = _obj_by_title(store, task, "受试者数据查询流程")
    body_lines = s2.body.splitlines(keepends=True)
    head_body = body_lines[0] if body_lines else s2.body
    alice = registry.actor("alice")
    head, tail = split_object(
        store, engine, alice, "t_sp", s2.object_id, s2.version,
        head_title="输入查询条件（上）", tail_title="输入查询条件（下）",
        body_head=head_body, body_tail=s2.body[len(head_body):],
        head_image_refs=list(s2.image_refs))
    assert head.version == 1 and tail.version == 1
    assert head.object_id != tail.object_id != s2.object_id
    assert head.review_state == ReviewState.PENDING_REVIEW
    # 来源不丢失：两个新对象都继承原来源
    assert head.source_refs == s2.source_refs
    assert tail.source_refs == s2.source_refs
    # 图片不丢失：并集等于原图片集合
    assert sorted(head.image_refs + tail.image_refs) == sorted(s2.image_refs)
    # scope：旧对象移除、两个新对象加入
    scope = store.get_task("t_sp").scope["object_versions"]
    assert s2.object_id not in scope
    assert scope[head.object_id] == 1 and scope[tail.object_id] == 1
    # 引用旧版本的流程升版，引用替换为（上）（下）连续两条，位置保持顺序
    fv2 = store.get_task("t_sp").scope["relations"][p1.object_id]
    rels = store.get_flow_relations(p1.object_id, fv2)
    ref_objs = [r.step_object_id for r in rels]
    assert ref_objs.count(head.object_id) == 1 and ref_objs.count(tail.object_id) == 1
    assert ref_objs.index(head.object_id) + 1 == ref_objs.index(tail.object_id)
    assert [r.position for r in rels] == list(range(1, len(rels) + 1))
    # 历史流程关系行锁定不回改
    assert store.get_flow_relations(p1.object_id, p1.version) != []


def test_split_process_rejected(env, task):
    store, engine, settings, registry = env
    p1 = _obj_by_title(store, task, "受试者数据查询流程")
    with pytest.raises(BrflowError, match="流程"):
        split_object(store, engine, registry.actor("alice"), "t_sp", p1.object_id,
                     p1.version, head_title="a", tail_title="b",
                     body_head="x", body_tail="y", head_image_refs=[])


def test_split_stale_base_rejected(env, task):
    store, engine, settings, registry = env
    s1 = _obj_by_title(store, task, "登录系统")
    with pytest.raises(BrflowError, match="版本冲突"):
        split_object(store, engine, registry.actor("alice"), "t_sp", s1.object_id,
                     99, head_title="a", tail_title="b",
                     body_head="x", body_tail="y", head_image_refs=[])


def test_split_denied_for_viewer(env, task):
    store, engine, settings, registry = env
    s1 = _obj_by_title(store, task, "登录系统")
    with pytest.raises(PermissionDeniedError):
        split_object(store, engine, registry.actor("carol"), "t_sp", s1.object_id,
                     s1.version, head_title="a", tail_title="b",
                     body_head="x", body_tail="y", head_image_refs=[])


def test_merge_combines_content_sources_images_and_flow_refs(env, task):
    store, engine, settings, registry = env
    s1 = _obj_by_title(store, task, "登录系统")
    s3 = _obj_by_title(store, task, "查看结果列表")
    p1 = _obj_by_title(store, task, "受试者数据查询流程")
    merged = merge_objects(store, engine, registry.actor("alice"), "t_sp",
                           (s1.object_id, s1.version), (s3.object_id, s3.version),
                           title="登录并查看结果（合并）")
    assert merged.otype == s1.otype
    assert merged.body.startswith(s1.body.splitlines()[0])
    assert "查看结果列表" in merged.body or s3.body.splitlines()[0] in merged.body
    # 来源并集不丢失
    src_docs = {r.document_id for r in merged.source_refs}
    assert src_docs == {r.document_id for r in s1.source_refs} | {r.document_id for r in s3.source_refs}
    scope = store.get_task("t_sp").scope["object_versions"]
    assert s1.object_id not in scope and s3.object_id not in scope
    assert scope[merged.object_id] == 1
    fv2 = store.get_task("t_sp").scope["relations"][p1.object_id]
    rels = store.get_flow_relations(p1.object_id, fv2)
    ref_objs = [r.step_object_id for r in rels]
    assert merged.object_id in ref_objs
    assert s1.object_id not in ref_objs and s3.object_id not in ref_objs
    assert [r.position for r in rels] == list(range(1, len(rels) + 1))


def test_merge_across_object_types_rejected(env, task):
    store, engine, settings, registry = env
    s1 = _obj_by_title(store, task, "登录系统")
    p1 = _obj_by_title(store, task, "受试者数据查询流程")
    with pytest.raises(BrflowError, match="类型"):
        merge_objects(store, engine, registry.actor("alice"), "t_sp",
                      (s1.object_id, s1.version), (p1.object_id, p1.version),
                      title="x")


def test_merge_not_in_scope_rejected(env, task):
    store, engine, settings, registry = env
    s1 = _obj_by_title(store, task, "登录系统")
    with pytest.raises(BrflowError, match="版本冲突"):
        merge_objects(store, engine, registry.actor("alice"), "t_sp",
                      (s1.object_id, s1.version), ("obj_missing", 1), title="x")
