import hashlib

import pytest

from brflow.export.files import recover_pending, write_artifact


def _payload():
    return b"report-bytes-" + b"x" * 32


def _make_store(settings, dbname):
    from brflow.storage.db import make_engine
    from brflow.storage.repo import Store
    from brflow.storage.schema import upgrade_to_head

    settings.data_root.mkdir(parents=True, exist_ok=True)  # 前序约定：测试建库先 mkdir data_root
    engine = make_engine(f"sqlite:///{settings.data_root / dbname}")
    upgrade_to_head(engine)
    return Store(engine, settings), engine


def _tmp_files(exports) -> set:
    """exports 下全部 .tmp 临时文件（相对路径集合），用于断言恢复不删除临时文件。"""
    return {str(p.relative_to(exports)) for p in exports.rglob("*")
            if p.is_file() and ".tmp" in p.name}


def test_happy_path_ready(tmp_path, settings):
    store, engine = _make_store(settings, "f.sqlite3")
    store.insert_snapshot({"id": "snap_1", "kind": "report", "ts": "t", "operator": "a",
                           "task_id": "t1", "manifest": {}, "manifest_hash": "m",
                           "business_hash": "b"})
    events = []
    path = write_artifact(store, engine, "snap_1", tmp_path / "exports", _payload(),
                          on_ready=lambda conn: events.append("ready"))
    assert path.exists()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == hashlib.sha256(_payload()).hexdigest()
    assert events == ["ready"]
    assert store.get_snapshot("snap_1")["artifact_status"] == "ready"


@pytest.mark.parametrize("stage", ["prepare", "write", "replace", "verify"])
def test_crash_then_recover(tmp_path, settings, stage):
    store, engine = _make_store(settings, f"f_{stage}.sqlite3")
    store.insert_snapshot({"id": f"snap_{stage}", "kind": "report", "ts": "t", "operator": "a",
                           "task_id": "t1", "manifest": {}, "manifest_hash": "m",
                           "business_hash": "b"})
    with pytest.raises(RuntimeError, match="注入"):
        write_artifact(store, engine, f"snap_{stage}", tmp_path / "exports", _payload(),
                       on_ready=lambda conn: None, crash_after=stage)
    snap = store.get_snapshot(f"snap_{stage}")
    assert snap["artifact_status"] == "preparing" or stage == "prepare"
    # 恢复：不出现"缺文件的成功记录"
    exports = tmp_path / "exports"
    before = _tmp_files(exports)
    recovered = recover_pending(store, exports)
    if stage in ("replace", "verify"):
        assert store.get_snapshot(f"snap_{stage}")["artifact_status"] == "ready"  # 文件已在，补 ready
    else:
        assert f"snap_{stage}" in recovered or store.get_snapshot(f"snap_{stage}")["artifact_status"] == "preparing"
    # 临时文件不被删除（加强：恢复前后 .tmp 文件集合不变；计划原断言 isinstance(list) 恒真）
    assert _tmp_files(exports) == before


def test_corrupted_final_file_marks_failed(tmp_path, settings):
    store, engine = _make_store(settings, "f_c.sqlite3")
    store.insert_snapshot({"id": "snap_c", "kind": "report", "ts": "t", "operator": "a",
                           "task_id": "t1", "manifest": {}, "manifest_hash": "m",
                           "business_hash": "b"})
    write_artifact(store, engine, "snap_c", tmp_path / "exports", _payload(), on_ready=lambda c: None)
    # 偏离注明：计划原为 next(rglob("*.html")) or next(rglob("*"))——artifact 默认名是
    # artifact.bin，rglob("*.html") 为空时 next() 直接抛 StopIteration，or 不会生效；
    # 最小修正为直接 rglob("*") 过滤文件。
    target = next(p for p in (tmp_path / "exports").rglob("*") if p.is_file())
    data = bytearray(target.read_bytes())
    data[0] ^= 0xFF
    target.write_bytes(bytes(data))
    store.update_snapshot_status("snap_c", "preparing")
    recover_pending(store, tmp_path / "exports")
    assert store.get_snapshot("snap_c")["artifact_status"] == "failed"
