"""FileBatchStore：发布批次进度的文件持久化（会话C所有，形态待M确认）。

选择文件形态（而非新增数据库表）的证据（M.md §5 迁移预留）：
- 发布进度是每批次一个小 JSON 文档，读改写频率低（逐阶段记账），无关系查询需求；
- 与现有任务数据目录形态一致，跨进程可用，随任务数据一起备份/保留；
- 避免为本轮最小增量引入迁移 0004（旧库升级/停写窗口）——执行单 §0"默认不做
  额外数据库设计"。若 M 评估需要 SQLite 表形态，接口已按契约 BatchStore 隔离，
  替换实现不影响服务层。

并发语义：
- ``save`` 以 ``expected_revision`` 做 CAS：内部短 TTL 独占锁 + 锁内重读校验 +
  临时文件原子替换（os.replace）；冲突抛 ``BatchConflictError``；
- ``try_lock``：``O_CREAT|O_EXCL`` 锁文件 + 过期时间戳，跨进程互斥；
- 意图先记账（intent-first）由服务层配合本存储实现：每阶段先写状态再发请求，
  覆盖"远端成功、本地未记账"的对账恢复（执行单 §15.1）；
- 在途上传标记（``uploadintent-*.json``）是状态外补充记账：上传请求前落盘，
  恢复只对账不补发（OBS-C-006/OBS-C-008——契约 status Literal 冻结，不扩字面量）。
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from brflow.errors import ContractError, StorageCorruptError

# os.replace 瞬时拒绝（WinError 5）的短重试上限与基础退避秒数
_REPLACE_MAX_ATTEMPTS = 5
_REPLACE_RETRY_SECONDS = 0.02

from brflow.knowledge.contracts import (
    BatchConflictError,
    BatchState,
)

_BATCH_FILE_PREFIX = "batch-"
_LOCK_FILE_PREFIX = "lock-"
_CAS_LOCK_PREFIX = "caslock-"  # save 临界区短锁：与批次级服务互斥锁（lock-）相互独立
_UPLOAD_INTENT_PREFIX = "uploadintent-"  # 在途上传标记（OBS-C-006，服务层读写）
_BATCH_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_ARTIFACT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9/._-]*$")
_ACTIVE_STATUSES = {"planned", "running", "unresolved"}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _require_safe_batch_id(batch_id: str) -> None:
    if not _BATCH_ID_RE.fullmatch(batch_id or ""):
        raise ContractError(f"非法批次标识：{batch_id!r}")


class FileBatchStore:
    """契约 ``BatchStore`` 的文件实现 + 制品（快照/资产字节）存取扩展。"""

    def __init__(self, root: Path | str):
        self._root = Path(root)
        self._root.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ 路径
    def _batch_path(self, batch_id: str) -> Path:
        _require_safe_batch_id(batch_id)
        return self._root / f"{_BATCH_FILE_PREFIX}{batch_id}.json"

    def _lock_path(self, batch_id: str, prefix: str = _LOCK_FILE_PREFIX) -> Path:
        _require_safe_batch_id(batch_id)
        return self._root / f"{prefix}{batch_id}.json"

    def _artifact_path(self, rel_ref: str) -> Path:
        if not _ARTIFACT_RE.fullmatch(rel_ref or "") or ".." in rel_ref:
            raise ContractError(f"非法制品引用：{rel_ref!r}")
        path = (self._root / rel_ref).resolve()
        root = self._root.resolve()
        if not str(path).startswith(str(root)):
            raise ContractError(f"制品引用越界：{rel_ref!r}")
        return path

    # ------------------------------------------------------------------ BatchStore
    def load(self, batch_id: str) -> BatchState | None:
        path = self._batch_path(batch_id)
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return BatchState.model_validate(raw)
        except (ValueError, json.JSONDecodeError) as exc:
            raise StorageCorruptError(f"批次状态文件损坏：{path.name}（{exc}）") from exc

    def save(self, state: BatchState, expected_revision: int | None) -> None:
        _require_safe_batch_id(state.batch_id)
        with self._exclusive(state.batch_id):
            current = self._read_unlocked(state.batch_id)
            if expected_revision is None:
                if current is not None:
                    raise BatchConflictError(f"批次已存在，拒绝重复创建：{state.batch_id}")
                state.revision = 1
            else:
                if current is None or current.revision != expected_revision:
                    observed = "不存在" if current is None else f"rev{current.revision}"
                    raise BatchConflictError(
                        f"CAS 冲突：期望 rev{expected_revision}，实际 {observed}（{state.batch_id}）")
                state.revision = expected_revision + 1
            state.updated_at = utc_now_iso()
            self._atomic_write_json(self._batch_path(state.batch_id), state.model_dump(mode="json"))

    def try_lock(self, batch_id: str, owner: str, ttl_seconds: int | float) -> bool:
        return self._acquire_lock_file(batch_id, owner, ttl_seconds, _LOCK_FILE_PREFIX)

    def _acquire_lock_file(self, batch_id: str, owner: str, ttl_seconds: int | float,
                           prefix: str) -> bool:
        _require_safe_batch_id(batch_id)
        lock_path = self._lock_path(batch_id, prefix)
        deadline = time.monotonic() + 2.0  # 过期接管的重试窗口
        while True:
            payload = json.dumps({
                "owner": owner,
                "expires_at": time.time() + float(ttl_seconds),
            }, ensure_ascii=False).encode("utf-8")
            try:
                fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if self._lock_expired(lock_path):
                    try:
                        lock_path.unlink()
                    except OSError:
                        pass
                    if time.monotonic() < deadline:
                        continue
                return False
            else:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(payload)
                return True

    def release_lock(self, batch_id: str, owner: str) -> None:
        lock_path = self._lock_path(batch_id, _LOCK_FILE_PREFIX)
        try:
            data = json.loads(lock_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if data.get("owner") == owner:
            try:
                lock_path.unlink()
            except OSError:
                pass

    def assert_lock_owner(self, batch_id: str, owner: str) -> bool:
        """租约持有校验（P09/OBS-租约）：owner 匹配且未过期才为 True。

        锁缺失、他人持有、已过期一律 False——调用方必须停止写入（受控停止，
        走既有 resume 恢复），不得只延长 TTL 或继续落盘。
        """
        _require_safe_batch_id(batch_id)
        lock_path = self._lock_path(batch_id, _LOCK_FILE_PREFIX)
        try:
            data = json.loads(lock_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return data.get("owner") == owner and time.time() < float(data.get("expires_at", 0))

    # ------------------------------------------------ 上传意图标记（OBS-C-006/008）
    def _upload_intent_path(self, batch_id: str) -> Path:
        _require_safe_batch_id(batch_id)
        return self._root / f"{_UPLOAD_INTENT_PREFIX}{batch_id}.json"

    def write_upload_intent(self, batch_id: str, owner: str = "") -> None:
        """在途上传标记（intent-first）：上传请求发出前落盘（OBS-C-006）。

        覆盖"远端上传成功后进程中断、尚未来得及记录异常"的恢复：带标记的批次
        只按名对账采用，不补发第二份。标记文件独立于 BatchState.status（契约
        Literal 冻结，OBS-C-008）；旧批次无标记文件 → 视为无在途上传，向后兼容
        （本服务尚未投产，不存在携带在途上传的旧库）。
        """
        path = self._upload_intent_path(batch_id)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps({"owner": owner, "recorded_at": utc_now_iso()},
                                  ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)  # 原子落盘：半写文件不会冒充标记

    def read_upload_intent(self, batch_id: str) -> bool:
        """标记存在即在途上传未对账清楚；文件损坏也按存在读——宁保守不冒进。"""
        return self._upload_intent_path(batch_id).exists()

    def clear_upload_intent(self, batch_id: str) -> None:
        """上传歧义消解（采纳/成功/远端明确拒绝）后清除标记；幂等。"""
        self._upload_intent_path(batch_id).unlink(missing_ok=True)

    # ------------------------------------------------------------------ 扩展能力
    def find_active(self, bundle_business_sha256: str, target_fingerprint: str) -> BatchState | None:
        """plan 级重复防护：同 (业务哈希, 目标指纹) 的活跃批次。"""
        for path in self._root.glob(f"{_BATCH_FILE_PREFIX}*.json"):
            try:
                state = BatchState.model_validate(json.loads(path.read_text(encoding="utf-8")))
            except (ValueError, json.JSONDecodeError):
                continue
            if (state.bundle_business_sha256 == bundle_business_sha256
                    and state.target_fingerprint == target_fingerprint
                    and state.status in _ACTIVE_STATUSES):
                return state
        return None

    def save_artifact(self, rel_name: str, data: bytes) -> str:
        """内容制品（bundle 快照/资产字节）原子写入，返回受控相对引用。"""
        path = self._artifact_path(rel_name)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".tmp-{uuid.uuid4().hex[:8]}")
        tmp.write_bytes(data)
        os.replace(tmp, path)
        return rel_name

    def load_artifact(self, rel_ref: str) -> bytes:
        path = self._artifact_path(rel_ref)
        if not path.is_file():
            raise ContractError(f"制品不存在：{rel_ref}")
        return path.read_bytes()

    def has_artifact(self, rel_ref: str) -> bool:
        return self._artifact_path(rel_ref).is_file()

    # ------------------------------------------------------------------ 内部
    def _read_unlocked(self, batch_id: str) -> BatchState | None:
        path = self._batch_path(batch_id)
        if not path.is_file():
            return None
        try:
            return BatchState.model_validate(json.loads(path.read_text(encoding="utf-8")))
        except (ValueError, json.JSONDecodeError) as exc:
            raise StorageCorruptError(f"批次状态文件损坏：{path.name}（{exc}）") from exc

    def _atomic_write_json(self, path: Path, payload: dict) -> None:
        tmp = path.with_name(path.name + f".tmp-{uuid.uuid4().hex[:8]}")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        # Windows 下 os.replace 可能被杀软/并发句柄瞬时拒绝（WinError 5）：
        # 短重试吸收环境噪声；重试耗尽如实抛出（不半写目标，不吞错）。
        last_exc: PermissionError | None = None
        for attempt in range(_REPLACE_MAX_ATTEMPTS):
            try:
                os.replace(tmp, path)
                return
            except PermissionError as exc:
                last_exc = exc
                if attempt < _REPLACE_MAX_ATTEMPTS - 1:
                    time.sleep(_REPLACE_RETRY_SECONDS * (attempt + 1))
        assert last_exc is not None
        try:
            tmp.unlink(missing_ok=True)  # 清理临时文件，不留脏影
        except OSError:
            pass
        raise last_exc

    def _lock_expired(self, lock_path: Path) -> bool:
        try:
            data = json.loads(lock_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return True
        return time.time() >= float(data.get("expires_at", 0))

    def _exclusive(self, batch_id: str):
        """save 内部短临界区：保证 CAS 读改写原子。拿不到锁视为冲突。"""
        return _ExclusiveGuard(self, batch_id)


class _ExclusiveGuard:
    def __init__(self, store: FileBatchStore, batch_id: str):
        self._store = store
        self._batch_id = batch_id
        self._owner = f"cas:{uuid.uuid4().hex[:8]}"

    def __enter__(self) -> "_ExclusiveGuard":
        if not self._store._acquire_lock_file(self._batch_id, self._owner,
                                              ttl_seconds=10, prefix=_CAS_LOCK_PREFIX):
            raise BatchConflictError(f"批次状态写入繁忙（另一写入持有 CAS 锁）：{self._batch_id}")
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        lock_path = self._store._lock_path(self._batch_id, _CAS_LOCK_PREFIX)
        try:
            data = json.loads(lock_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if data.get("owner") == self._owner:
            try:
                lock_path.unlink()
            except OSError:
                pass
