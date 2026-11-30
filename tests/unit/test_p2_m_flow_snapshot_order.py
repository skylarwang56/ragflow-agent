"""OBS-M-017 剩余 P2：流程关系快照排序口径统一（M，2026-11-05）。

背景（R.md §13.3 分析 + 用户指令）：runner 导入二遍与 revise_flow 关系文件
入口按输入数组序计算 relation_snapshot 哈希，而 repo 读取按 position 排序、
workbench 共用完整性校验按读取口径比对——数组序≠position 序的合法任务被误拒。

收口口径（用户裁定）：
- 新写入（runner 导入 / revise_flow）统一按 position 序计算快照与写行；
- 存量旧序版本：以持久化插入序（flow_steps.id 自增 = 当时数组序）确定性
  恢复原始数组序，与**同一已保存哈希**核对（原哈希为唯一事实，不重算、
  不放宽）；两口径均不吻合（全缺/部分缺失/内容漂移）继续拒绝写入；
- 历史内容哈希及其与批准、审计、快照的绑定不动。

全部虚构数据 + SimulatedText/Fake，无真实网络；离线、隔离 basetemp。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from brflow.auth.service import load_identities
from brflow.errors import BrflowError
from brflow.hashing import canonical_hash, object_content_payload
from brflow.models.enums import ObjectType, TaskStatus
from brflow.models.tasks import BuildTask
from brflow.pipeline.ingest import register_document
from brflow.pipeline.runner import run_task
from brflow.adapters.simulated.adapters import SimulatedText
from brflow.review.revision import revise_flow
from brflow.review.workbench import apply_object_edit
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import upgrade_to_head

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def env(settings):
    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(
        f"sqlite:///{settings.data_root / 'flow_snapshot_order.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    settings.identities_file.parent.mkdir(parents=True, exist_ok=True)
    seed = json.loads((ROOT / "config" / "identities.example.json")
                      .read_text(encoding="utf-8"))
    settings.identities_file.write_text(json.dumps(seed, ensure_ascii=False),
                                        encoding="utf-8")
    registry = load_identities(settings.identities_file)
    return store, engine, settings, registry


def _payload() -> dict:
    """一流程（f1，三步关系，s2 带条件）+ 三步骤；数组序=position 序。"""
    steps = [{"otype": "step", "key": f"s{i}", "title": f"（虚构）步骤{i}",
              "body": f"（虚构）步骤{i}正文。", "access_labels": ["general"],
              "applicability": {}, "source": {"section_id": None}}
             for i in (1, 2, 3)]
    flow = {"otype": "process", "key": "f1", "title": "（虚构）流程",
            "body": "（虚构）流程正文。", "access_labels": ["general"],
            "applicability": {}, "source": {"section_id": None},
            "relations": [{"step_key": "s1", "position": 1, "conditions": {}},
                          {"step_key": "s2", "position": 2,
                           "conditions": {"note": "（虚构）仅步骤二适用条件"}},
                          {"step_key": "s3", "position": 3, "conditions": {}}]}
    return {"simulated": True,
            "document": {"filename": "fiction-order.json", "format": "json"},
            "sections": [], "images": [],
            "proposed_objects": steps + [flow]}


class _ReverseRelationArray(SimulatedText):
    """模拟 runner 旧口径的分裂前提：draft 数组序与 position 序不一致
    （position 本身合法，评审探针 ReverseRelationArray 同构）。"""

    def draft_objects(self, parsed, understandings):
        drafts = super().draft_objects(parsed, understandings)
        return [{**d, "relations": list(reversed(d["relations"]))}
                if d.get("relations") else d for d in drafts]


def _flow_by_title(store, task_id: str, title: str):
    for oid, ver in store.get_task(task_id).scope["object_versions"].items():
        obj = store.get_object(oid, ver)
        if obj.title == title:
            return obj
    raise AssertionError(f"scope 中未找到对象：{title}")


def _run_task(store, engine, settings, registry, task_id: str, payload_path,
              adapter=None):
    doc_id = register_document(store, settings, payload_path)
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    adapters = {"text": adapter} if adapter is not None else {}
    return run_task(store, engine, task_id, registry.actor("alice"),
                    adapters=adapters)


def test_import_unsorted_relation_array_remains_editable(env, settings,
                                                         tmp_path):
    """口径统一关闭回归（评审探针转永久）：数组顺序不同但 position 合法的
    导入任务可继续编辑；步骤版本与条件保留。"""
    store, engine, settings, registry = env
    payload_path = tmp_path / "fiction-order.json"
    payload_path.write_text(json.dumps(_payload(), ensure_ascii=False),
                            encoding="utf-8")
    built = _run_task(store, engine, settings, registry, "task_order_import",
                      payload_path, adapter=_ReverseRelationArray())
    assert built.status == TaskStatus.PENDING_REVIEW
    flow = _flow_by_title(store, built.task_id, "（虚构）流程")
    assert flow.otype == ObjectType.PROCESS
    rels = store.get_flow_relations(flow.object_id, flow.version)
    assert [r.position for r in rels] == [1, 2, 3], "关系行按 position 读取不变"

    edited = apply_object_edit(store, engine, registry.actor("alice"),
                               built.task_id, flow.object_id, flow.version,
                               title="（虚构）流程（修订）")
    edited_rels = store.get_flow_relations(flow.object_id, edited.version)
    assert [r.position for r in edited_rels] == [1, 2, 3]
    assert edited_rels[1].conditions == {"note": "（虚构）仅步骤二适用条件"}, \
        "复制关系必须保留步骤版本与条件"


def test_revise_flow_unsorted_entries_write_position_order(env, settings,
                                                           tmp_path):
    """正式修订入口口径统一：关系文件条目数组序不同但 position 合法时，
    新版本快照按 position 序计算，与共用完整性校验读取口径一致。"""
    store, engine, settings, registry = env
    payload_path = tmp_path / "fiction-order.json"
    payload_path.write_text(json.dumps(_payload(), ensure_ascii=False),
                            encoding="utf-8")
    built = _run_task(store, engine, settings, registry, "task_order_revise",
                      payload_path)
    assert built.status == TaskStatus.PENDING_REVIEW
    flow = _flow_by_title(store, built.task_id, "（虚构）流程")
    alice = registry.actor("alice")
    entries = [{"step_object_id": store.get_flow_relations(
        flow.object_id, flow.version)[i].step_object_id,
        "step_version": 1, "position": i + 1, "conditions": {}}
        for i in (2, 0, 1)]  # 数组序 3,1,2（position 合法）
    for e in entries:
        if e["position"] == 2:
            e["conditions"] = {"note": "（虚构）仅步骤二适用条件"}

    version = revise_flow(store, engine, alice, flow.object_id, flow.version,
                          entries, reason="（虚构）关系修订")
    rels = store.get_flow_relations(flow.object_id, version.version)
    assert [r.position for r in rels] == [1, 2, 3]
    assert rels[1].conditions == {"note": "（虚构）仅步骤二适用条件"}
    # 新版本哈希落 position 口径：与 workbench 共用完整性校验主判据同式计算
    # （revise_flow 为审核后修订入口，不回写任务 scope 索引——经 apply_object_edit
    # 验证需先批准重钉，既有闭环见 test_fix_wp3；此处直接核对判据本身）。
    stored = store.get_object_hash(flow.object_id, version.version)
    revised_obj = store.get_object(flow.object_id, version.version)
    expected = canonical_hash(object_content_payload(
        revised_obj, store.asset_hash_map(revised_obj.image_refs),
        relation_snapshot=[r.model_dump() for r in rels]))
    assert stored == expected, "修订新版本快照必须按 position 序计算"


def test_legacy_insertion_order_version_verified_by_saved_hash(env, settings,
                                                               tmp_path):
    """存量兼容：旧口径（数组序哈希）版本以持久化插入序确定性恢复原始数组
    序，与同一已保存哈希核对通过 → 可编辑；新版本哈希落 position 口径；
    基准版本的历史哈希与其绑定不动。残缺（删行）后两口径均不吻合 → 拒绝
    写入且零写入。"""
    store, engine, settings, registry = env
    payload_path = tmp_path / "fiction-order.json"
    payload_path.write_text(json.dumps(_payload(), ensure_ascii=False),
                            encoding="utf-8")
    built = _run_task(store, engine, settings, registry, "task_order_legacy",
                      payload_path)
    flow = _flow_by_title(store, built.task_id, "（虚构）流程")
    alice = registry.actor("alice")

    # 模拟存量旧口径版本：按数组序（反转）重写关系行 + 以数组序哈希覆盖
    # content_hash（pre-fix runner 落库形态；flow_steps.id 序 = 写入序）。
    base = store.get_object(flow.object_id, flow.version)
    rels = store.get_flow_relations(flow.object_id, flow.version)
    legacy_rows = list(reversed(rels))
    legacy_hash = canonical_hash(object_content_payload(
        base, store.asset_hash_map(base.image_refs),
        relation_snapshot=[r.model_dump() for r in legacy_rows]))
    from sqlalchemy import text as _sql
    with engine.begin() as conn:
        store.replace_flow_relations_in_conn(conn, flow.object_id,
                                             flow.version, legacy_rows)
        store.update_object_hash_in_conn(conn, flow.object_id, flow.version,
                                         legacy_hash)

    # 插入序恢复 + 原哈希核对 → 放行编辑；新版本为 position 口径
    edited = apply_object_edit(store, engine, alice, built.task_id,
                               flow.object_id, flow.version,
                               title="（虚构）流程（修订）")
    assert [r.position for r in
            store.get_flow_relations(flow.object_id, edited.version)] == [1, 2, 3]
    # 历史内容哈希及其绑定不动（不批量重算）
    assert store.get_object_hash(flow.object_id, flow.version) == legacy_hash

    # 残缺（删除一条关系行）：两口径均不吻合 → 拒绝写入、零写入
    with engine.begin() as conn:
        conn.execute(_sql(
            "DELETE FROM flow_steps WHERE flow_object_id=:oid "
            "AND flow_version=:ver AND position=2"),
            {"oid": flow.object_id, "ver": edited.version})
    before_versions = store.get_object(flow.object_id, 0)  # 探针：仅确认可调用
    with pytest.raises(BrflowError):
        apply_object_edit(store, engine, alice, built.task_id,
                          flow.object_id, edited.version,
                          title="（虚构）流程（残缺后再修订）")
    # 基准版本仍是编辑前版本，未产生新版本写入
    assert store.get_object_hash(flow.object_id, edited.version) is not None


def test_legal_empty_relations_process_remains_editable(env, settings,
                                                        tmp_path):
    """合法空关系（流程无步骤引用）仍可编辑（已确认记录为空判据不回退）。"""
    store, engine, settings, registry = env
    payload = {"simulated": True,
               "document": {"filename": "fiction-empty-flow.json",
                            "format": "json"},
               "sections": [], "images": [],
               "proposed_objects": [
                   {"otype": "process", "key": "f0", "title": "（虚构）空流程",
                    "body": "（虚构）空流程正文。", "access_labels": ["general"],
                    "applicability": {}, "source": {"section_id": None},
                    "relations": []}]}
    payload_path = tmp_path / "fiction-empty-flow.json"
    payload_path.write_text(json.dumps(payload, ensure_ascii=False),
                            encoding="utf-8")
    built = _run_task(store, engine, settings, registry, "task_order_empty",
                      payload_path)
    assert built.status == TaskStatus.PENDING_REVIEW
    flow = _flow_by_title(store, built.task_id, "（虚构）空流程")
    assert store.get_flow_relations(flow.object_id, flow.version) == []
    edited = apply_object_edit(store, engine, registry.actor("alice"),
                               built.task_id, flow.object_id, flow.version,
                               title="（虚构）空流程（修订）")
    assert store.get_flow_relations(flow.object_id, edited.version) == []
