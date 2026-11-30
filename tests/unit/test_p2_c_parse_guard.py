"""P2-C：原生解析等待的状态优先守卫（OBS-C-002）。

边界（P1 语义收紧，不降级）：
- ``run=FAIL`` 优先于一切碎片采用：即使残留带 image_id 的碎片也判失败并隔离
  （残留可能来自更早的解析尝试，不得作为成功证据）；
- 解析未完成（UNSTART/RUNNING）：不采用任何碎片、不改动远端内容，保持等待；
- 仅 ``run=DONE`` 才允许采用原生 image_id（既有成功路径保持不变）。

验收红线：视觉失败不得报图文成功（AGENTS.md §3：不能把猜测写成已确认事实）。
"""
from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest

from brflow.knowledge.contracts import (
    BatchAuthorization,
    PublishTarget,
    UnitPublishStatus,
)
from brflow.publish import FileBatchStore, RagFlowPublishService
from tests.unit.delivery_samples import (
    DEMO_TARGET,
    FAKE_PNG_BYTES,
    fictional_bundle,
)
from tests.unit.fake_ragflow_c import FakeRagFlow


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _make(fake: FakeRagFlow, tmp_path, **kw) -> RagFlowPublishService:
    store = FileBatchStore(tmp_path / "batchstore")
    resolver = lambda asset: FAKE_PNG_BYTES  # noqa: E731 — 测试解析器
    return RagFlowPublishService(
        store, http_timeout=5.0, transport=httpx.MockTransport(fake.handler),
        poll_interval=0.01, max_poll_attempts=4, asset_resolver=resolver, **kw
    )


def _auth(plan, bundle) -> BatchAuthorization:
    return BatchAuthorization(
        batch_id=plan.batch_id, bundle_business_sha256=bundle.business_sha256,
        target_fingerprint=plan.target.fingerprint, granted_by="M", granted_at=_utc(),
        note="虚构演示批次授权",
    )


class _Creds:
    def auth_headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer fictional-test-key"}


CREDS = _Creds()


class _PermissiveGate:
    def verify_publishable(self, bundle, operator) -> None:
        return None


GATE = _PermissiveGate()


def _apply_image_unit(fake: FakeRagFlow, tmp_path):
    bundle = fictional_bundle()
    svc = _make(fake, tmp_path)
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    result = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    return result, bundle


def test_parse_fail_with_residual_image_chunk_is_failure_not_success(tmp_path):
    """run=FAIL ＋ 残留有效 image_id 碎片：必须判失败，不得进入成功发布路径。"""
    fake = FakeRagFlow()
    fake.parse_mode = "fail_with_image"
    result, bundle = _apply_image_unit(fake, tmp_path)
    u1 = result.units["unit_demo_account_application"]
    assert u1.status == UnitPublishStatus.FAILED
    assert u1.chunk_id is None  # 业务正文 chunk 未写出
    assert result.finished is False
    assert any("FAIL" in e or "解析失败" in e for e in result.errors)
    # 残留碎片（含 image_id）必须被隔离，不得泄漏为可检索片段
    carrier = u1.assets["image_01"].carrier_document_id
    assert carrier is not None
    assert fake.chunks[carrier], "前置：该场景远端确有残留碎片"
    assert all(c.get("available") is False for c in fake.chunks[carrier])
    # 该主题没有任何业务正文被写出（不把失败当成功）
    for chunks in fake.chunks.values():
        for c in chunks:
            assert "账号申请" not in c.get("content", "")


def test_running_parse_with_early_image_chunk_is_not_adopted(tmp_path):
    """解析仍 RUNNING：提前出现的图片碎片不得被采用、不得被改动。"""
    fake = FakeRagFlow()
    fake.parse_mode = "running_image"
    result, bundle = _apply_image_unit(fake, tmp_path)
    u1 = result.units["unit_demo_account_application"]
    # 有限轮询内解析未完成 → 阶段保留（UNRESOLVED），而不是提前采用判成功
    assert u1.status == UnitPublishStatus.UNRESOLVED
    assert u1.assets["image_01"].image_id is None  # 未采用任何 image_id
    assert u1.chunk_id is None  # 未据"提前可见的图片"继续写出业务正文
    # 解析中的远端内容未被提前修改（不在 RUNNING 中隔离/禁用碎片）
    carrier = u1.assets["image_01"].carrier_document_id
    assert carrier is not None
    assert fake.chunks[carrier], "前置：RUNNING 中碎片已提前可见"
    assert all(c.get("available", True) for c in fake.chunks[carrier])


def test_done_after_running_still_adopts_image(tmp_path):
    """控制组：RUNNING 结束后 DONE ＋ 原生 image_id 仍被正常采用（成功路径不变）。"""
    fake = FakeRagFlow()
    fake.parse_mode = "normal"
    result, bundle = _apply_image_unit(fake, tmp_path)
    u1 = result.units["unit_demo_account_application"]
    assert u1.status == UnitPublishStatus.ACTIVE
    asset = u1.assets["image_01"]
    assert asset.image_id and asset.url_verified is True
    assert asset.url == f"{DEMO_TARGET.base_url}/v1/document/image/{asset.image_id}"


@pytest.mark.parametrize("mode", ["fail_with_image", "running_image"])
def test_guard_never_writes_business_text_on_image_failure_paths(tmp_path, mode):
    """两条失败/等待路径都不得把该主题的业务正文写成可检索 chunk。"""
    fake = FakeRagFlow()
    fake.parse_mode = mode
    result, bundle = _apply_image_unit(fake, tmp_path)
    u1 = result.units["unit_demo_account_application"]
    assert u1.status in (UnitPublishStatus.FAILED, UnitPublishStatus.UNRESOLVED)
    assert result.finished is False
    for chunks in fake.chunks.values():
        for c in chunks:
            assert "账号申请" not in c.get("content", "")
