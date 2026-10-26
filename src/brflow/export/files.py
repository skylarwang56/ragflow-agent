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
                   filename: str = "artifact.bin", extra_files: dict[str, bytes] | None = None,
                   on_ready=None, crash_after: str | None = None) -> Path:
    """单文件（或多文件产物 + 主清单文件）完成协议。

    Task 15 对象包扩展（向后兼容，缺省 extra_files=None 行为不变）：多文件产物
    以 manifest.json 等主文件走既有协议，附属文件（extra_files，相对快照目录的
    路径，可含子目录）在主文件原子替换后、事务B前写出并**统一回读校验**——
    任一附属文件缺失/哈希不符 → 快照 failed + ArtifactError，不进入事务B
    （不产生 ready）。配套 recover_pending 按 manifest["files"] 逐文件复核，
    崩溃恢复同样不会把缺文件/坏文件的产物补成 ready。
    """
    expected = sha256_hex(payload)
    expected_extra = {rel: sha256_hex(data) for rel, data in (extra_files or {}).items()}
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
    # 附属文件写出（事务A后、事务B前）+ 全量回读校验：任一失败 → failed，无 ready
    for rel, data in (extra_files or {}).items():
        p = final_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        _fsync_write(p, data)
    for rel, want in expected_extra.items():
        p = final_dir / rel
        if not p.exists() or sha256_hex(p.read_bytes()) != want:
            store.update_snapshot_status(snapshot_id, "failed", error=f"导出物校验失败：{rel}")
            raise ArtifactError(f"导出物校验失败：{final_dir / rel}")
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

    单文件产物（manifest 无 files 清单，语义不变）：
    - 最终文件在且哈希匹配 → 补 ready；
    - 哈希不匹配 → failed；
    - 只有临时文件/无文件 → 保留 preparing，进可恢复清单等待重试。

    多文件产物（manifest.files 存在，Task 15 对象包）：逐文件对照 manifest 记录
    的哈希 + manifest.json 对照 DB manifest_hash：
    - 全部命中 → 补 ready；
    - 任一文件存在但哈希不符 → failed（不产生"缺文件的成功记录"）；
    - 有文件缺失（半成品）→ 保留 preparing 等待重试。
    """
    recoverable: list[str] = []
    for snap in store.pending_preparing_snapshots():
        root = exports_dir / snap["artifact_root"]
        manifest = snap.get("manifest")
        files_map = manifest.get("files") if isinstance(manifest, dict) else None
        if snap["artifact_root"] and root.exists() and files_map:
            main = root / "manifest.json"
            if not main.exists():
                recoverable.append(snap["id"])  # 半成品：保留，等待重试
                continue
            problems = []
            if sha256_hex(main.read_bytes()) != snap["manifest_hash"]:
                problems.append("mismatch")
            for rel, want in files_map.items():
                p = root / rel
                if not p.exists():
                    problems.append("missing")
                elif sha256_hex(p.read_bytes()) != want:
                    problems.append("mismatch")
            if "mismatch" in problems:
                store.update_snapshot_status(snap["id"], "failed", error="恢复时哈希不一致")
            elif problems:
                recoverable.append(snap["id"])  # 有文件缺失（半成品）：保留，等待重试
            else:
                with store.engine.begin() as conn:
                    store.update_snapshot_status_in_conn(conn, snap["id"], "ready")
            continue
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
