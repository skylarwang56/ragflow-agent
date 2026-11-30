"""C：FileBatchStore（发布批次进度持久化）行为测试。

覆盖执行单 §9/§14.6：CAS 乐观锁、新建冲突、跨进程 try_lock 互斥、TTL 过期、
原子落盘（远端成功/本地未记账的对账基础是"意图先记账"可持久化）。
仅虚构数据；独立 tmp_path 数据库/目录（M.md §6）。
"""
from __future__ import annotations

import json
import time
import subprocess
import sys

import pytest

from brflow.errors import ContractError
from brflow.knowledge.contracts import BatchConflictError, BatchState
from brflow.publish import FileBatchStore


def _state(batch_id: str = "pb_demo_0001", status: str = "running") -> BatchState:
    return BatchState(
        batch_id=batch_id,
        bundle_business_sha256="a" * 64,
        target_fingerprint="f" * 64,
        operator="C",
        status=status,  # type: ignore[arg-type]
    )


def test_atomic_write_retries_transient_permission_error(tmp_path, monkeypatch):
    """Windows 下 os.replace 可被杀软/并发句柄瞬时拒绝（WinError 5）：
    落盘必须短重试吸收，避免"意图先记账"被环境噪声打断（AGENTS.md §5）。"""
    import os as _os

    store = FileBatchStore(tmp_path / "bs")
    target = tmp_path / "bs" / "batch-pb_retry_0001.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    real_replace = _os.replace
    calls = {"n": 0}

    def flaky_replace(src, dst):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError(5, "拒绝访问。")
        return real_replace(src, dst)

    monkeypatch.setattr(_os, "replace", flaky_replace)
    store._atomic_write_json(target, {"a": 1})
    assert calls["n"] == 2  # 首次被拒后重试成功
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 1}


def test_atomic_write_raises_after_retries_exhausted(tmp_path, monkeypatch):
    import os as _os

    store = FileBatchStore(tmp_path / "bs")
    target = tmp_path / "bs" / "batch-pb_retry_0002.json"
    target.parent.mkdir(parents=True, exist_ok=True)

    def always_denied(src, dst):
        raise PermissionError(5, "拒绝访问。")

    monkeypatch.setattr(_os, "replace", always_denied)
    monkeypatch.setattr("brflow.publish.store.time.sleep", lambda s: None)
    with pytest.raises(PermissionError):
        store._atomic_write_json(target, {"a": 1})
    assert not target.exists()  # 不半写目标文件；重试耗尽如实抛出


def test_save_new_then_load_roundtrip(tmp_path):
    store = FileBatchStore(tmp_path)
    state = _state()
    store.save(state, expected_revision=None)
    loaded = store.load("pb_demo_0001")
    assert loaded is not None
    assert loaded.batch_id == "pb_demo_0001"
    assert loaded.revision == 1  # 新建即 revision=1
    assert loaded.status == "running"
    assert loaded.updated_at  # 落盘时间已记录


def test_save_new_conflicts_when_already_exists(tmp_path):
    store = FileBatchStore(tmp_path)
    store.save(_state(), expected_revision=None)
    with pytest.raises(BatchConflictError):
        store.save(_state(), expected_revision=None)


def test_cas_revision_mismatch_rejected_correct_accepted(tmp_path):
    store = FileBatchStore(tmp_path)
    store.save(_state(), expected_revision=None)
    stale = _state()
    stale.status = "done"
    with pytest.raises(BatchConflictError):
        store.save(stale, expected_revision=0)  # 旧版本号，拒绝
    fresh = store.load("pb_demo_0001")
    assert fresh is not None
    fresh.status = "done"
    store.save(fresh, expected_revision=fresh.revision)
    loaded = store.load("pb_demo_0001")
    assert loaded is not None
    assert loaded.status == "done"
    assert loaded.revision == 2


def test_cas_rejects_expected_revision_when_missing(tmp_path):
    store = FileBatchStore(tmp_path)
    state = _state()
    with pytest.raises(BatchConflictError):
        store.save(state, expected_revision=3)  # 批次不存在却带版本号


def test_save_is_atomic_json_document(tmp_path):
    store = FileBatchStore(tmp_path)
    store.save(_state(), expected_revision=None)
    raw = json.loads((tmp_path / "batch-pb_demo_0001.json").read_text(encoding="utf-8"))
    assert raw["batch_id"] == "pb_demo_0001"


def test_try_lock_mutex_and_ttl_expiry(tmp_path):
    store = FileBatchStore(tmp_path)
    assert store.try_lock("pb_1", owner="proc-a", ttl_seconds=60) is True
    assert store.try_lock("pb_1", owner="proc-b", ttl_seconds=60) is False
    assert store.try_lock("pb_2", owner="proc-b", ttl_seconds=60) is True  # 不同批次互不影响


def test_try_lock_expired_allows_takeover(tmp_path):
    store = FileBatchStore(tmp_path)
    assert store.try_lock("pb_1", owner="proc-a", ttl_seconds=1) is True
    time.sleep(1.1)
    assert store.try_lock("pb_1", owner="proc-b", ttl_seconds=60) is True


def test_release_lock_only_by_owner(tmp_path):
    store = FileBatchStore(tmp_path)
    store.try_lock("pb_1", owner="proc-a", ttl_seconds=60)
    store.release_lock("pb_1", owner="proc-b")  # 非持有者不能释放
    assert store.try_lock("pb_1", owner="proc-c", ttl_seconds=60) is False
    store.release_lock("pb_1", owner="proc-a")
    assert store.try_lock("pb_1", owner="proc-c", ttl_seconds=60) is True


def test_find_active_by_content(tmp_path):
    """plan 级重复防护：同 (业务哈希, 目标指纹) 活跃批次可被找到。"""
    store = FileBatchStore(tmp_path)
    assert store.find_active("a" * 64, "f" * 64) is None
    store.save(_state(status="running"), expected_revision=None)
    found = store.find_active("a" * 64, "f" * 64)
    assert found is not None and found.status == "running"
    done = _state("pb_demo_0002", status="done")
    done.bundle_business_sha256 = "b" * 64
    store.save(done, expected_revision=None)
    assert store.find_active("b" * 64, "f" * 64) is None  # done 不算活跃


def test_batch_id_path_safety(tmp_path):
    store = FileBatchStore(tmp_path)
    weird = "../../evil"
    with pytest.raises(ContractError):
        store.save(_state(weird), expected_revision=None)


def test_lock_excludes_another_process(tmp_path):
    store = FileBatchStore(tmp_path)
    assert store.try_lock("pb_process", "parent", 60)
    code = (
        "from brflow.publish import FileBatchStore; import sys; "
        "s=FileBatchStore(sys.argv[1]); "
        "print(s.try_lock('pb_process', 'child', 60))"
    )
    result = subprocess.run([sys.executable, "-c", code, str(tmp_path)],
                            capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "False"
    store.release_lock("pb_process", "parent")
    result = subprocess.run([sys.executable, "-c", code, str(tmp_path)],
                            capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "True"
