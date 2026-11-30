"""P2-C：批次租约失效守卫（验收 P09：旧owner不得继续写，不只延长TTL）。

边界：
- 批次锁持有者以 (owner, 未过期) 判定：锁缺失/他人持有/已过期 → 旧owner的
  进度写入必须立即失败，不产生任何磁盘写入（受控停止，走既有 resume 恢复）；
- 新owner安全接管（P1 过期接管语义保持）；旧owner的 release 不误删新owner的锁；
- 接管打断后的 resume：先对账、按内容哈希去重续跑，不产生重复有效内容。
"""
from __future__ import annotations

import time
from datetime import datetime, timezone

import httpx
import pytest

from brflow.publish import FileBatchStore, PublishLockError, RagFlowPublishService
from brflow.knowledge.contracts import UnitPublishStatus
from tests.unit.delivery_samples import DEMO_TARGET, FAKE_PNG_BYTES, fictional_bundle
from tests.unit.fake_ragflow_c import FakeRagFlow


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


class _Creds:
    def auth_headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer fictional-test-key"}


CREDS = _Creds()


class _PermissiveGate:
    def verify_publishable(self, bundle, operator) -> None:
        return None


GATE = _PermissiveGate()


# --------------------------------------------------------------------- store


def test_assert_lock_owner_semantics(tmp_path):
    store = FileBatchStore(tmp_path / "bs")
    assert store.assert_lock_owner("b1", "A") is False  # 无锁
    assert store.try_lock("b1", "A", 0.05) is True
    assert store.assert_lock_owner("b1", "A") is True
    assert store.assert_lock_owner("b1", "B") is False  # 他人持有
    time.sleep(0.08)
    assert store.assert_lock_owner("b1", "A") is False  # 已过期


def test_release_lock_never_removes_new_owner_lock(tmp_path):
    store = FileBatchStore(tmp_path / "bs")
    assert store.try_lock("b1", "A", 0.05) is True
    time.sleep(0.08)
    assert store.try_lock("b1", "B", 60) is True  # 过期接管
    store.release_lock("b1", "A")  # 旧owner释放：不得误删新owner锁
    assert store.assert_lock_owner("b1", "B") is True


# --------------------------------------------------------------------- service


class _TakeoverFake:
    """在首个 retrieval 之后出现的第一个 documents 清单读上模拟租约丢失：
    直接移除批次锁文件（模拟接管者抢占后停止/锁以任何方式消失）——确定性触发，
    不依赖时钟；此后旧 owner 的下一次落盘必须失败（P09）。
    过期接管（try_lock 过期路径）由 store 级用例覆盖。"""

    def __init__(self, inner: FakeRagFlow, store: FileBatchStore, batch_holder: dict):
        self.inner = inner
        self.store = store
        self.batch_holder = batch_holder  # plan 装入后可读 batch_id
        self.retrievals_seen = 0
        self.takeover_fired = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/api/v1/retrieval":
            self.retrievals_seen += 1
        if (not self.takeover_fired and self.retrievals_seen >= 1
                and request.method == "GET" and path.endswith("/documents")):
            self.takeover_fired = True
            batch_id = self.batch_holder["batch_id"]
            self.store._lock_path(batch_id).unlink(missing_ok=True)  # 租约丢失
        return self.inner.handler(request)


def _make_service(fake, tmp_path):
    store = FileBatchStore(tmp_path / "batchstore")
    svc = RagFlowPublishService(
        store, http_timeout=5.0, transport=httpx.MockTransport(fake.handler),
        poll_interval=0.01, max_poll_attempts=4,
        asset_resolver=lambda asset: FAKE_PNG_BYTES)
    return store, svc


def test_lease_lost_owner_stops_writing_and_resume_takes_over(tmp_path):
    bundle = fictional_bundle()
    inner = FakeRagFlow()
    holder: dict = {}
    store, svc = _make_service(inner, tmp_path)
    takeover = _TakeoverFake(inner, store, holder)
    svc_raider = RagFlowPublishService(
        store, http_timeout=5.0, transport=httpx.MockTransport(takeover.handler),
        poll_interval=0.01, max_poll_attempts=4,
        asset_resolver=lambda asset: FAKE_PNG_BYTES)

    plan = svc.plan(bundle, DEMO_TARGET, "M")
    holder["batch_id"] = plan.batch_id
    from brflow.knowledge.contracts import BatchAuthorization

    authorization = BatchAuthorization(
        batch_id=plan.batch_id, bundle_business_sha256=bundle.business_sha256,
        target_fingerprint=DEMO_TARGET.fingerprint, granted_by="M", granted_at=_utc())
    with pytest.raises(PublishLockError, match="租约"):
        svc_raider.apply(plan, authorization, bundle, CREDS, GATE)
    assert takeover.takeover_fired is True

    # 旧owner停止后：磁盘状态保持最后有效记账（unit1 完成、unit2 中途）
    state = store.load(plan.batch_id)
    assert state is not None and state.status == "running"
    assert state.units["unit_demo_account_application"].status == UnitPublishStatus.ACTIVE
    assert state.units["unit_demo_appendix_download"].status != UnitPublishStatus.ACTIVE

    # 新owner经既有恢复入口接管：先对账，已落地内容按哈希采用，不重复写
    docs_before = len(inner.documents)
    chunks_before = sum(len(v) for v in inner.chunks.values())
    fresh = RagFlowPublishService(
        FileBatchStore(tmp_path / "batchstore"), http_timeout=5.0,
        transport=httpx.MockTransport(inner.handler),
        poll_interval=0.01, max_poll_attempts=4,
        asset_resolver=lambda asset: FAKE_PNG_BYTES)
    result = fresh.resume(plan.batch_id, CREDS, GATE)
    assert result.finished is True
    assert result.units["unit_demo_appendix_download"].status == UnitPublishStatus.ACTIVE
    # 远端文件不因接管重跑而增加；有效内容不重复
    assert len(inner.documents) == docs_before
    assert sum(len(v) for v in inner.chunks.values()) == chunks_before
    final = store.load(plan.batch_id)
    assert final.status == "done"
