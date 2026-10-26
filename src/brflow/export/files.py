"""文件完成协议：preparing → 临时文件 → 原子 rename → 回读校验 → ready + 恢复。

崩溃/中断语义（AGENTS.md §5 工具写入重试与重复执行保护）：
- 事务A 先落 preparing + 预期哈希 + 唯一子目录（snap_<id>/），任何后续崩溃都不会
  产生"缺文件的成功记录"；
- 临时文件 `<name>.tmp<pid>` 写入后 flush+fsync，`os.replace` 同目录原子改名；
- 回读哈希必须等于预期，不等 → failed + ArtifactError；
- 事务B 同一事务内置 ready 并执行 on_ready（追加事件/任务推进）；
- recover_pending 只补状态，不删除任何临时文件（可恢复证据保留）。
"""
import os
from pathlib import Path

from ..errors import ArtifactError
from ..hashing import sha256_hex


def _fsync_write(path: Path, payload: bytes) -> None:
    with open(path, "wb") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())


def write_artifact(store, engine, snapshot_id: str, exports_dir: Path, payload: bytes, *,
                   filename: str = "artifact.bin", on_ready=None,
                   crash_after: str | None = None) -> Path:
    expected = sha256_hex(payload)
    rel_root = snapshot_id  # 唯一子目录，不覆盖历史导出物
    final_dir = exports_dir / rel_root
    final_dir.mkdir(parents=True, exist_ok=True)
    final_path = final_dir / filename
    tmp_path = final_dir / (filename + f".tmp{os.getpid()}")
    # 事务A：先声明"正在准备 + 预期哈希 + 落点"，崩溃后 recover 有据可查
    store.update_snapshot_status(snapshot_id, "preparing")
    store.update_snapshot_expected(snapshot_id, expected_sha256=expected, artifact_root=rel_root)
    if crash_after == "prepare":
        raise RuntimeError("注入：prepare 后崩溃")
    _fsync_write(tmp_path, payload)
    if crash_after == "write":
        raise RuntimeError("注入：写入后崩溃")
    os.replace(tmp_path, final_path)  # 同文件系统原子
    if crash_after == "replace":
        raise RuntimeError("注入：rename 后崩溃")
    actual = sha256_hex(final_path.read_bytes())
    if actual != expected:
        store.update_snapshot_status(snapshot_id, "failed", error="回读哈希不一致")
        raise ArtifactError(f"导出物校验失败：{final_path}")
    if crash_after == "verify":
        raise RuntimeError("注入：校验后崩溃")
    # 事务B：ready + on_ready 同事务
    with engine.begin() as conn:
        store.update_snapshot_status_in_conn(conn, snapshot_id, "ready")
        if on_ready:
            on_ready(conn)
    return final_path


def recover_pending(store, exports_dir: Path) -> list[str]:
    """遍历 preparing 快照补状态；只判定、不删除（临时文件是可恢复证据）。

    - 最终文件在且哈希匹配 → 补 ready；
    - 哈希不匹配 → failed；
    - 只有临时文件/无文件 → 保留 preparing，进可恢复清单等待重试。
    """
    recoverable: list[str] = []
    for snap in store.pending_preparing_snapshots():
        root = exports_dir / snap["artifact_root"]
        final = None
        if snap["artifact_root"]:
            candidates = [p for p in root.iterdir()] if root.exists() else []
            # 注：临时文件名形如 <name>.tmp<pid>，不能只用 endswith(".tmp") 判定，
            # 否则带 pid 后缀的临时文件会被误认为最终文件（write 阶段崩溃后
            # 错误补 ready）——按 ".tmp" 子串排除。
            finals = [p for p in candidates if p.is_file() and ".tmp" not in p.name]
            final = finals[0] if finals else None
        if final is not None and snap["expected_sha256"]:
            if sha256_hex(final.read_bytes()) == snap["expected_sha256"]:
                with store.engine.begin() as conn:
                    store.update_snapshot_status_in_conn(conn, snap["id"], "ready")
                continue
            store.update_snapshot_status(snap["id"], "failed", error="恢复时哈希不一致")
            continue
        recoverable.append(snap["id"])  # 只有临时文件：保留，等待重试
    return recoverable
