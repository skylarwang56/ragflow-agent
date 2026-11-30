"""B 交付：knowledge.json 快照测试（执行单 §8）。

验证边界：
- 复用现有文件完成协议（export/files.write_artifact，preparing→临时→原子改名→
  回读校验→ready），kind="knowledge"，不建第二套协议；
- 不覆盖历史产物：每次快照独立子目录；
- 快照内容 = bundle 规范化 JSON + meta（大小/超长风险/策略与契约版本）；
- 崩溃恢复：replace 后崩溃由 recover_pending 补 ready，哈希不符不误补。
"""
from __future__ import annotations

import json

import pytest

from brflow.knowledge.compiler import compile_bundle
from brflow.knowledge.snapshot import (
    SNAPSHOT_FILENAME,
    SNAPSHOT_KIND,
    snapshot_manifest,
    write_knowledge_snapshot,
)
from tests.unit.test_delivery_b_compile import _account_inputs

READY = "ready"


@pytest.fixture()
def env(settings):
    from brflow.storage.db import make_engine
    from brflow.storage.repo import Store
    from brflow.storage.schema import upgrade_to_head

    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.db_url)
    upgrade_to_head(engine)
    return Store(engine, settings), engine, settings


def _bundle():
    return compile_bundle(_account_inputs())


def test_snapshot_manifest_records_sizes_and_versions():
    bundle = _bundle()
    manifest = snapshot_manifest(bundle)
    assert manifest["kind"] == SNAPSHOT_KIND
    assert manifest["schema_version"] == bundle.schema_version
    assert manifest["contract_version"] == bundle.contract_version
    assert manifest["compiler_strategy_version"] == bundle.compiler_strategy_version
    assert manifest["business_sha256"] == bundle.business_sha256
    sizes = manifest["unit_sizes"]
    assert set(sizes) == {u.unit_id for u in bundle.units}
    assert all(s > 0 for s in sizes.values())
    assert manifest["total_chars"] == sum(sizes.values())
    # 大小与超长风险如实记录（阈值 None 时标明由发布侧策略决定）
    assert manifest["max_unit_chars"] is None
    assert manifest["size_risk"] == "threshold_undeclared"


def test_snapshot_write_ready_and_content(env):
    store, engine, settings = env
    bundle = _bundle()
    snap = write_knowledge_snapshot(store, engine, bundle, operator="B",
                                    task_id=bundle.task_id)
    assert snap["kind"] == SNAPSHOT_KIND
    assert snap["artifact_status"] == READY
    f = settings.exports_dir / snap["artifact_root"] / SNAPSHOT_FILENAME
    assert f.is_file()
    payload = f.read_bytes()
    from brflow.hashing import sha256_hex

    assert sha256_hex(payload) == snap["expected_sha256"]
    data = json.loads(payload.decode("utf-8"))
    # 顶层即 bundle 规范化字段（§3 示意结构）+ meta
    assert data["schema_version"] == "brflow-knowledge-v1"
    assert data["business_sha256"] == bundle.business_sha256
    assert len(data["units"]) == 2 and len(data["assets"]) == 1
    assert data["meta"]["task_id"] == bundle.task_id
    assert set(data["meta"]["unit_sizes"]) == {u.unit_id for u in bundle.units}


def test_snapshot_never_overwrites_history(env):
    store, engine, settings = env
    bundle = _bundle()
    s1 = write_knowledge_snapshot(store, engine, bundle, operator="B",
                                  task_id=bundle.task_id)
    s2 = write_knowledge_snapshot(store, engine, bundle, operator="B",
                                  task_id=bundle.task_id)
    assert s1["id"] != s2["id"]
    assert s1["artifact_root"] != s2["artifact_root"]
    for s in (s1, s2):
        f = settings.exports_dir / s["artifact_root"] / SNAPSHOT_FILENAME
        assert f.is_file()
        assert store.get_snapshot(s["id"])["artifact_status"] == READY
    # 同秒写入时 ts 平局按随机 id 排序，不断言跨行顺序，只断言两次都登记
    rows = store.snapshots_for_task(bundle.task_id, SNAPSHOT_KIND)
    assert {r["id"] for r in rows} == {s1["id"], s2["id"]}


def test_snapshot_crash_after_replace_recovers_to_ready(env):
    from brflow.export.files import recover_pending

    store, engine, settings = env
    bundle = _bundle()
    # 故障注入点在 write_artifact 内部：rename 后抛 RuntimeError 模拟崩溃
    with pytest.raises(RuntimeError):
        write_knowledge_snapshot(store, engine, bundle, operator="B",
                                 task_id=bundle.task_id, crash_after="replace")
    rows = store.snapshots_for_task(bundle.task_id, SNAPSHOT_KIND)
    snap = store.get_snapshot(rows[0]["id"])
    # 崩溃点：文件已原子改名，但状态仍是 preparing（无"缺文件的成功记录"）
    assert snap["artifact_status"] == "preparing"
    f = settings.exports_dir / snap["artifact_root"] / SNAPSHOT_FILENAME
    assert f.is_file()
    assert recover_pending(store, settings.exports_dir) == []
    assert store.get_snapshot(snap["id"])["artifact_status"] == READY
