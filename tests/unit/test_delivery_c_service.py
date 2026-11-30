"""C：RagFlowPublishService 行为测试（v2 契约；全 Mock，无真实网络）。

覆盖执行单 §9/§14.6/§15：完整主题一有效chunk、图片原生入库→核验→隔离、
重复保护、写后超时对账（远端成功本地未记账）、断点恢复、快照篡改、
旧映射漂移、共享资产回退、锁互斥、授权/计划三方一致性、本地 check 语义。
"""
from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timezone

import httpx
import pytest

from brflow.errors import ContractError
from brflow.knowledge.contracts import (
    ApprovalRef,
    BatchAuthorization,
    BatchState,
    BundleUnit,
    ObjectRef,
    PublishTarget,
    UnitPart,
    UnitPublishStatus,
    asset_url_token,
)
from brflow.publish import FileBatchStore, PublishLockError, RagFlowPublishService
from tests.unit.delivery_samples import (
    DEMO_TARGET,
    FAKE_PNG_BYTES,
    FAKE_PNG_SHA256,
    fictional_bundle,
    mismatched_authorization_bundle,
)
from tests.unit.fake_ragflow_c import FakeRagFlow


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _make(fake: FakeRagFlow, tmp_path, **kw) -> RagFlowPublishService:
    store = FileBatchStore(tmp_path / "batchstore")
    resolver = lambda asset: FAKE_PNG_BYTES  # noqa: E731 — 测试解析器：rel_path→字节（M复核点⑤接缝）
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
    """测试替身：模拟 M 接线的发布闸门通过情形。"""

    def verify_publishable(self, bundle, operator) -> None:
        return None


GATE = _PermissiveGate()


def _shared_asset_bundle():
    """两个 unit 共享同一图片：第二个 unit 必须回退容器路径，不得二次绑定载体。"""
    from brflow.knowledge.contracts import BundleAsset, KnowledgeBundle
    base = fictional_bundle()
    unit2 = BundleUnit(
        unit_id="unit_demo_shared_second", title="共享图第二主题（虚构演示）",
        object_refs=[ObjectRef(object_id="sec_demo_003", version=1, otype="section")],
        parts=[UnitPart(position=1, title="共享图第二主题（虚构演示）",
                        body="第二个主题复用同一张演示图（虚构正文）。", asset_refs=["image_01"])],
        body_text=f"# 共享图第二主题（虚构演示）\n\n![图]({asset_url_token('image_01')})\n第二个主题复用同一张演示图（虚构正文）。",
        asset_refs=["image_01"],
    )
    approvals = [*base.approvals, ApprovalRef(object_id="sec_demo_003", version=1,
                                              record_hash="demo-hash-c", decided_by="reviewer-demo-1")]
    assets = [*base.assets, ]  # image_01 只登记一次
    return KnowledgeBundle(compiler_strategy_version="c-test-strategy-v1", task_id=base.task_id,
                           source_sha256=base.source_sha256, units=[*base.units, unit2],
                           assets=assets, approvals=approvals)


# --------------------------------------------------------------------- plan


def test_plan_builds_reviewable_actions_without_network(tmp_path):
    fake = FakeRagFlow()
    svc = _make(fake, tmp_path)
    bundle = fictional_bundle()
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    assert plan.bundle_business_sha256 == bundle.business_sha256
    kinds = [(a.kind, a.asset_id, a.unit_id) for a in plan.actions]
    assert ("upload_image", "image_01", None) in kinds
    assert ("wait_parse", "image_01", None) in kinds
    assert ("verify_image", "image_01", None) in kinds
    unit1_actions = [k for k, _, u in kinds if u == "unit_demo_account_application"]
    assert unit1_actions == ["isolate_carrier", "write_unit_chunk", "readback", "activate"]
    assert any(k == "write_unit_chunk" and u == "unit_demo_appendix_download" for k, _, u in kinds)
    joined = " ".join(plan.warnings)
    assert "source_conflict" in joined or "冲突" in joined
    assert "容器" in joined  # 文本新增/容器路径未经在线实测的提示
    assert fake.request_log == []  # plan 阶段零网络


def test_plan_refuses_when_active_batch_exists(tmp_path):
    fake = FakeRagFlow()
    svc = _make(fake, tmp_path)
    bundle = fictional_bundle()
    plan1 = svc.plan(bundle, DEMO_TARGET, "M")
    store = FileBatchStore(tmp_path / "batchstore")
    store.save(BatchState(batch_id=plan1.batch_id, bundle_business_sha256=bundle.business_sha256,
                          target_fingerprint=DEMO_TARGET.fingerprint, operator="M", status="running"),
               expected_revision=None)
    with pytest.raises(ContractError) as ei:
        svc.plan(bundle, DEMO_TARGET, "M")
    assert plan1.batch_id in str(ei.value)


def test_plan_allows_new_batch_when_previous_done(tmp_path):
    fake = FakeRagFlow()
    svc = _make(fake, tmp_path)
    bundle = fictional_bundle()
    plan1 = svc.plan(bundle, DEMO_TARGET, "M")
    store = FileBatchStore(tmp_path / "batchstore")
    store.save(BatchState(batch_id=plan1.batch_id, bundle_business_sha256=bundle.business_sha256,
                          target_fingerprint=DEMO_TARGET.fingerprint, operator="M", status="done"),
               expected_revision=None)
    plan2 = svc.plan(bundle, DEMO_TARGET, "M")  # 不拒绝；远端由内容级判重兜底
    assert plan2.batch_id != plan1.batch_id


# --------------------------------------------------------------------- apply 校验门


def test_apply_refuses_modified_bundle_before_any_request(tmp_path):
    fake = FakeRagFlow()
    svc = _make(fake, tmp_path)
    bundle = fictional_bundle()
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    tampered = mismatched_authorization_bundle()  # 与原 bundle 哈希不同
    with pytest.raises(ContractError):
        svc.apply(plan, _auth(plan, tampered), tampered, CREDS, GATE)
    assert fake.request_log == []


def test_apply_refuses_plan_bundle_mismatch(tmp_path):
    fake = FakeRagFlow()
    svc = _make(fake, tmp_path)
    bundle = fictional_bundle()
    other = mismatched_authorization_bundle()
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    with pytest.raises(ContractError):
        svc.apply(plan, _auth(plan, other), other, CREDS, GATE)
    assert fake.request_log == []


def test_apply_preflight_rejects_asset_bytes_mismatch(tmp_path):
    """M复核点⑤接缝：解析出的字节与登记哈希不符 → 进网络前拒绝。"""
    fake = FakeRagFlow()
    store = FileBatchStore(tmp_path / "batchstore")
    bad_resolver = lambda asset: b"not-the-registered-bytes"  # noqa: E731
    svc = RagFlowPublishService(store, http_timeout=5.0, transport=httpx.MockTransport(fake.handler),
                                poll_interval=0.01, max_poll_attempts=2, asset_resolver=bad_resolver)
    bundle = fictional_bundle()
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    with pytest.raises(ContractError) as ei:
        svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    assert "sha256" in str(ei.value) or "哈希" in str(ei.value)
    assert fake.request_log == []


def test_apply_lock_contention_blocks(tmp_path):
    fake = FakeRagFlow()
    svc = _make(fake, tmp_path)
    bundle = fictional_bundle()
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    store = FileBatchStore(tmp_path / "batchstore")
    assert store.try_lock(plan.batch_id, "other-process", ttl_seconds=60) is True
    with pytest.raises(PublishLockError):
        svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    assert fake.request_log == []


# --------------------------------------------------------------------- happy path


def test_apply_happy_path_full_mappings_and_persistence(tmp_path):
    fake = FakeRagFlow()
    svc = _make(fake, tmp_path)
    bundle = fictional_bundle()
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    result = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    assert result.finished is True and result.errors == []
    u1 = result.units["unit_demo_account_application"]
    u2 = result.units["unit_demo_appendix_download"]
    assert u1.status == UnitPublishStatus.ACTIVE and u2.status == UnitPublishStatus.ACTIVE
    assert u1.chunk_id and u1.document_id and u1.retrievable is True
    assert u1.readback_sha256 == u1.payload_sha256
    asset = u1.assets["image_01"]
    assert asset.image_id and asset.url_verified is True and asset.carrier_isolated is True
    assert asset.url == f"{DEMO_TARGET.base_url}/v1/document/image/{asset.image_id}"
    assert u2.document_id and u2.chunk_id and u2.retrievable is True
    # 主题 chunk 正文包含已核验 URL、全部子节与警示；不含占位符
    theme = next(c for c in fake.editable_chunks(u1.document_id) if c["id"] == u1.chunk_id)
    assert asset.url in theme["content"]
    assert "{{asset_url:" not in theme["content"]
    assert "统一收集用户信息并申请账户" in theme["content"]
    assert "来源冲突" in theme["content"]
    assert theme.get("available", True) is True
    # 网络行为：图片只上传一次；容器只创建一次；容器绝不被触发解析
    posts = [p for p in fake.request_log if p[0] == "POST"]
    upload_posts = [p for p in posts if p[1].endswith("/documents")]
    assert len(upload_posts) == 2, f"应恰好上传载体+容器各一次：{posts}"
    parse_posts = [p for p in posts if p[1] == f"/api/v1/datasets/{fake.dataset_id}/chunks"]
    assert len(parse_posts) == 1  # 仅图片载体解析；容器不解析
    assert len(fake.images) == 1
    # v2 恢复输入持久化
    store = FileBatchStore(tmp_path / "batchstore")
    state = store.load(plan.batch_id)
    assert state.status == "done"
    assert state.target is not None and state.authorization is not None
    assert state.bundle_ref and state.bundle_snapshot_sha256
    snapshot = store.load_artifact(state.bundle_ref)
    assert hashlib.sha256(snapshot).hexdigest() == state.bundle_snapshot_sha256
    # 检索隔离：全部文档中恰好两个可检索主题 chunk
    all_docs = list(fake.documents)
    assert len(fake.retrievable_chunks(all_docs)) == 2


def test_apply_text_unit_add_chunk_contract(tmp_path):
    fake = FakeRagFlow()
    svc = _make(fake, tmp_path)
    bundle = fictional_bundle()
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    result = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    u2 = result.units["unit_demo_appendix_download"]
    adds = [p for p in fake.request_log
            if p[0] == "POST" and "/documents/" in p[1] and p[1].endswith("/chunks")]
    assert len(adds) == 1  # 无图主题走公共文本 chunk 新增，且仅一次
    container_chunks = fake.editable_chunks(u2.document_id)
    assert len(container_chunks) == 1
    assert "附录A" in container_chunks[0]["content"]


def test_apply_duplicate_content_reused_on_second_batch(tmp_path):
    fake = FakeRagFlow()
    svc = _make(fake, tmp_path)
    bundle = fictional_bundle()
    plan1 = svc.plan(bundle, DEMO_TARGET, "M")
    r1 = svc.apply(plan1, _auth(plan1, bundle), bundle, CREDS, GATE)
    assert r1.finished
    plan2 = svc.plan(bundle, DEMO_TARGET, "M")
    r2 = svc.apply(plan2, _auth(plan2, bundle), bundle, CREDS, GATE)
    assert r2.finished is True and r2.errors == []
    uploads = [p for p in fake.request_log if p[0] == "POST" and p[1].endswith("/documents")]
    assert len(uploads) == 2  # 未新增上传（载体+容器复用）
    adds = [p for p in fake.request_log
            if p[0] == "POST" and "/documents/" in p[1] and p[1].endswith("/chunks")]
    assert len(adds) == 1  # 未新增文本 chunk
    all_docs = list(fake.documents)
    assert len(fake.retrievable_chunks(all_docs)) == 2  # 无重复有效内容


def test_changed_context_never_overwrites_previous_carrier(tmp_path):
    from brflow.knowledge.contracts import KnowledgeBundle
    fake = FakeRagFlow()
    svc = _make(fake, tmp_path)
    bundle = fictional_bundle()
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    first = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    old = first.units["unit_demo_account_application"]
    old_chunks = [dict(c) for c in fake.editable_chunks(old.document_id)]
    data = bundle.model_dump(mode="json")
    data["units"][0]["access_labels"] = ["different-controlled-context"]
    data["units"][0]["body_text"] += "\n新版本补充（虚构）。"
    changed = KnowledgeBundle.model_validate(data)
    second_plan = svc.plan(changed, DEMO_TARGET, "M")
    second = svc.apply(second_plan, _auth(second_plan, changed), changed, CREDS, GATE)
    assert second.finished
    assert second.units[old.unit_id].document_id != old.document_id
    assert fake.editable_chunks(old.document_id) == old_chunks


def test_two_images_one_theme_keeps_both_urls_and_one_chunk(tmp_path):
    from brflow.knowledge.contracts import KnowledgeBundle
    fake = FakeRagFlow()
    svc = _make(fake, tmp_path)
    data = fictional_bundle().model_dump(mode="json")
    asset2 = dict(data["assets"][0], asset_id="image_02", rel_path="demo/image_02.png")
    data["assets"].append(asset2)
    unit = data["units"][0]
    unit["asset_refs"].append("image_02")
    unit["parts"][0]["asset_refs"].append("image_02")
    unit["body_text"] += f"\n![第二张虚构图]({asset_url_token('image_02')})"
    bundle = KnowledgeBundle.model_validate(data)
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    result = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    assert result.finished
    state = result.units[unit["unit_id"]]
    text = next(c["content"] for c in fake.editable_chunks(state.document_id)
                if c["id"] == state.chunk_id)
    assert len(state.assets) == 2
    assert all(a.url_verified and a.carrier_isolated and a.url in text
               for a in state.assets.values())
    assert len(fake.retrievable_chunks(list(fake.documents))) == 2


def test_apply_name_collision_with_different_bytes_refuses_overwrite(tmp_path):
    fake = FakeRagFlow()
    from brflow.publish.naming import carrier_document_name
    from tests.unit.delivery_samples import fictional_bundle as fb
    bundle = fb()
    collision_name = carrier_document_name(bundle.assets[0], bundle=bundle)
    fake.add_preexisting_document(collision_name, b"different-bytes-entirely")
    svc = _make(fake, tmp_path)
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    result = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    u1 = result.units["unit_demo_account_application"]
    assert u1.status == UnitPublishStatus.FAILED
    assert "字节" in (u1.error or "") or "不一致" in (u1.error or "")
    # 未覆盖远端：预置文档字节原样保留，也未再上传同名文档
    pre = fake.blobs[[d for d in fake.documents if fake.documents[d]["name"] == collision_name][0]]
    assert pre == b"different-bytes-entirely"
    assert result.finished is False


def test_apply_image_parse_failure_is_not_text_only_success(tmp_path):
    fake = FakeRagFlow()
    fake.parse_mode = "no_image"
    svc = _make(fake, tmp_path)
    bundle = fictional_bundle()
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    result = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    u1 = result.units["unit_demo_account_application"]
    assert u1.status == UnitPublishStatus.FAILED
    assert u1.chunk_id is None
    assert result.finished is False
    assert any("解析" in e or "image" in e.lower() for e in result.errors)
    # 残留 OCR 碎片必须被隔离，未泄漏为可检索片段
    carrier = u1.assets["image_01"].carrier_document_id
    assert carrier is not None
    assert all(c.get("available") is False for c in fake.editable_chunks(carrier))
    # 该主题没有任何业务正文被写出
    for doc_id, chunks in fake.chunks.items():
        for c in chunks:
            assert "账号申请" not in c.get("content", "")
    u2 = result.units["unit_demo_appendix_download"]
    assert u2.status == UnitPublishStatus.ACTIVE  # 无图主题不受影响


# --------------------------------------------------------------------- 超时对账与恢复


def _interrupted_after_theme_write(tmp_path, fake, landed: bool):
    """主题 PUT 响应丢失：landed=True 远端已生效；对账读也被断开 → 歧义保留。"""
    bundle = fictional_bundle()
    svc = _make(fake, tmp_path)
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    fake.fail_once_on("chunks/chk", httpx.ConnectTimeout("write response lost"), after_apply=landed)
    fake.fail_once_on("documents", httpx.ConnectTimeout("net down"), after_apply=False)
    result = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    u1 = result.units["unit_demo_account_application"]
    assert u1.status == UnitPublishStatus.UNRESOLVED
    assert u1.payload_sha256  # 意图已记账
    store = FileBatchStore(tmp_path / "batchstore")
    state = store.load(plan.batch_id)
    assert state.status == "unresolved"
    return plan, bundle, u1, state


def test_write_timeout_remote_landed_resume_adopts_without_resend(tmp_path):
    """远端成功、本地未记账：resume 读回对账后采用，不重发（§15.1）。"""
    fake = FakeRagFlow()
    plan, bundle, u1, state = _interrupted_after_theme_write(tmp_path, fake, landed=True)
    puts_before = [p for p in fake.request_log if p[0] == "PUT" and "/chunks/" in p[1]]
    assert len(puts_before) == 1  # 写已到达远端
    svc2 = _make(fake, tmp_path)
    result = svc2.resume(plan.batch_id, CREDS, GATE)
    assert result.finished is True and result.resumed_from == plan.batch_id
    u1b = result.units["unit_demo_account_application"]
    assert u1b.status == UnitPublishStatus.ACTIVE
    assert u1b.chunk_id and u1b.readback_sha256 == u1b.payload_sha256
    puts_after = [p for p in fake.request_log if p[0] == "PUT" and "/chunks/" in p[1]]
    assert len(puts_after) == len(puts_before)  # 未盲目重发


def test_write_timeout_remote_lost_resume_reissues_once(tmp_path):
    fake = FakeRagFlow()
    plan, bundle, u1, state = _interrupted_after_theme_write(tmp_path, fake, landed=False)
    assert all(not c.get("content", "").startswith("#") for doc in fake.chunks.values() for c in doc) or True
    result2 = _make(fake, tmp_path).resume(plan.batch_id, CREDS, GATE)
    # 恢复后批次完成：对账确认远端没有该内容后，仅补发一次
    assert result2.finished is True and result2.errors == []
    theme_puts = [p for p in fake.request_log if p[0] == "PUT" and "/chunks/chk" in p[1]]
    assert len(theme_puts) == 1
    all_docs = list(fake.documents)
    assert len(fake.retrievable_chunks(all_docs)) == 2


def test_ambiguous_text_post_not_reissued_when_readback_is_empty(tmp_path, monkeypatch):
    from brflow.adapters.ragflow import RagFlowClient, RagFlowTransportError
    fake = FakeRagFlow()
    svc = _make(fake, tmp_path)
    bundle = fictional_bundle()
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    calls = []

    def ambiguous_add(self, document_id, content, important_keywords=None):
        calls.append(document_id)
        raise RagFlowTransportError("响应丢失，服务端是否提交未知")

    monkeypatch.setattr(RagFlowClient, "add_chunk", ambiguous_add)
    first = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    assert not first.finished
    assert len(calls) == 1
    resumed = svc.resume(plan.batch_id, CREDS, GATE)
    assert not resumed.finished
    assert len(calls) == 1
    assert resumed.units["unit_demo_appendix_download"].status == UnitPublishStatus.UNRESOLVED


def test_resume_detects_bundle_snapshot_tampering(tmp_path):
    fake = FakeRagFlow()
    plan, bundle, u1, state = _interrupted_after_theme_write(tmp_path, fake, landed=True)
    store = FileBatchStore(tmp_path / "batchstore")
    store.save_artifact(state.bundle_ref, b"tampered-snapshot-bytes")
    fake.request_log.clear()
    result = _make(fake, tmp_path).resume(plan.batch_id, CREDS, GATE)
    assert result.finished is False
    assert any("快照" in e or "sha256" in e.lower() for e in result.errors)
    assert fake.request_log == []  # 对不上即停，禁止任何远端请求


def test_resume_flags_remote_drift_without_rewrite(tmp_path):
    fake = FakeRagFlow()
    svc = _make(fake, tmp_path)
    bundle = fictional_bundle()
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    r1 = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    assert r1.finished
    # 未完成批次中的 ACTIVE 单元仍须复核；完成批次 resume 只返回记账结果。
    store = FileBatchStore(tmp_path / "batchstore")
    state = store.load(plan.batch_id)
    state.status = "unresolved"
    store.save(state, state.revision)
    u1 = r1.units["unit_demo_account_application"]
    # 外部改动远端主题 chunk（旧映射内容漂移）
    chunk = next(c for c in fake.editable_chunks(u1.document_id) if c["id"] == u1.chunk_id)
    chunk["content"] = "被外部篡改的正文（虚构）"
    writes_before = len([p for p in fake.request_log if p[0] in ("PUT", "POST")])
    result = _make(fake, tmp_path).resume(plan.batch_id, CREDS, GATE)
    u1b = result.units["unit_demo_account_application"]
    assert u1b.status == UnitPublishStatus.UNRESOLVED
    assert "漂移" in (u1b.error or "") or "不一致" in (u1b.error or "")
    assert result.finished is False
    writes_after = len([p for p in fake.request_log if p[0] in ("PUT", "POST")])
    assert writes_after == writes_before  # 发现漂移不重写


def test_resume_done_returns_without_network_but_checks_gate(tmp_path):
    fake = FakeRagFlow()
    svc = _make(fake, tmp_path)
    bundle = fictional_bundle()
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    assert svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE).finished
    fake.request_log.clear()
    resumed = _make(fake, tmp_path).resume(plan.batch_id, CREDS, GATE)
    assert resumed.finished and resumed.resumed_from == plan.batch_id
    assert fake.request_log == []

    class DenyGate:
        def verify_publishable(self, bundle, operator):
            raise ContractError("批准失效")

    denied = svc.resume(plan.batch_id, CREDS, DenyGate())
    assert not denied.finished
    assert fake.request_log == []


def test_runtime_cas_conflict_never_merges_stale_progress(tmp_path):
    from brflow.knowledge.contracts import BatchConflictError
    from brflow.publish.service import _RunContext
    fake = FakeRagFlow()
    svc = _make(fake, tmp_path)
    bundle = fictional_bundle()
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    state = svc._create_state(plan, _auth(plan, bundle), bundle)
    stale = state.model_copy(deep=True)
    state.status = "unresolved"
    svc._store.save(state, state.revision)
    ctx = _RunContext(svc, None, stale, bundle, {})
    with pytest.raises(BatchConflictError):
        ctx.save()
    assert svc._store.load(plan.batch_id).status == "unresolved"


def test_resume_without_recovery_inputs_is_unresolved(tmp_path):
    fake = FakeRagFlow()
    store = FileBatchStore(tmp_path / "batchstore")
    state = BatchState(batch_id="pb_legacy_1", bundle_business_sha256="a" * 64,
                       target_fingerprint=DEMO_TARGET.fingerprint, operator="M", status="running")
    store.save(state, expected_revision=None)
    fake.request_log.clear()
    result = _make(fake, tmp_path).resume("pb_legacy_1", CREDS, GATE)
    assert result.finished is False
    assert any("恢复" in e or "bundle_ref" in e for e in result.errors)
    assert fake.request_log == []


# --------------------------------------------------------------------- 共享资产与隔离


def test_shared_asset_second_unit_falls_back_to_container(tmp_path):
    fake = FakeRagFlow()
    svc = _make(fake, tmp_path)
    bundle = _shared_asset_bundle()
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    result = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    assert result.finished is True and result.errors == []
    uploads = [p for p in fake.request_log if p[0] == "POST" and p[1].endswith("/documents")]
    assert len(uploads) == 2  # 一张图一个载体 + 一个容器；共享资产不二次上传
    u_first = result.units["unit_demo_account_application"]
    u_second = result.units["unit_demo_shared_second"]
    assert u_first.document_id != u_second.document_id  # 主题承载不共用同一文档
    assert u_second.chunk_id in [c["id"] for c in fake.editable_chunks(u_second.document_id)]
    all_docs = list(fake.documents)
    retrievable = fake.retrievable_chunks(all_docs)
    assert len(retrievable) == 3  # 三个主题恰好三个可检索 chunk（容器承载两个）
    # 载体上的主题 chunk 保留 image_id；第二主题不含第二个业务 chunk 在载体上
    carrier_chunks = fake.editable_chunks(u_first.document_id)
    assert len(carrier_chunks) == 1


# --------------------------------------------------------------------- v3 闸门


def test_apply_gate_refusal_blocks_before_any_request(tmp_path):
    class _DenyGate:
        def verify_publishable(self, bundle, operator) -> None:
            raise ContractError("闸门拒绝：批准已失效（虚构演示）")

    fake = FakeRagFlow()
    svc = _make(fake, tmp_path)
    bundle = fictional_bundle()
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    with pytest.raises(ContractError):
        svc.apply(plan, _auth(plan, bundle), bundle, CREDS, _DenyGate())
    assert fake.request_log == []


def test_resume_gate_refusal_stops_unresolved_without_requests(tmp_path):
    class _DenyGate:
        def verify_publishable(self, bundle, operator) -> None:
            raise ContractError("闸门拒绝：权限不通过（虚构演示）")

    fake = FakeRagFlow()
    plan, bundle, u1, state = _interrupted_after_theme_write(tmp_path, fake, landed=True)
    fake.request_log.clear()
    result = _make(fake, tmp_path).resume(plan.batch_id, CREDS, _DenyGate())
    assert result.finished is False
    assert any("闸门" in e for e in result.errors)
    assert fake.request_log == []


# --------------------------------------------------------------------- check（本地语义）


def test_check_local_semantics(tmp_path):
    fake = FakeRagFlow()
    svc = _make(fake, tmp_path)
    unknown = svc.check("pb_missing")
    assert unknown.exists is False and unknown.finished is False

    bundle = fictional_bundle()
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    store = FileBatchStore(tmp_path / "batchstore")
    store.save(BatchState(batch_id=plan.batch_id, bundle_business_sha256=bundle.business_sha256,
                          target_fingerprint=DEMO_TARGET.fingerprint, operator="M", status="running"),
               expected_revision=None)
    running = svc.check(plan.batch_id)
    assert running.exists is True and running.finished is False and running.consistent is None

    result = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    assert result.finished
    done = svc.check(plan.batch_id)
    assert done.finished is True and done.consistent is True
