"""P2-C：单文档承载发布（single_document_v1）+ 资产接口请求契约 + 探针纪律。

硬目标（M.md §7 / 验收 P01–P05）：
- 一份来源文档一个发布版本 → 远端**恰一个** document；不随 Object/图片数增长；
  不接受一图一文件（plan.layout 必须显式 single_document_v1）；
- image_id↔asset 映射以【读回字节 sha256】为唯一证据，不凭列表顺序猜测；
- 缺图 / 转码字节不符 / 归属不明 / 视觉端点 404 → 一律失败，不降级纯文字；
- 原生 OCR 碎片隔离，不进入检索；图链（原图端点）独立可读；
- 重复发布不增加有效内容。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

import httpx
import pytest

from brflow.errors import ContractError
from brflow.knowledge.contracts import (
    ApprovalRef,
    BatchAuthorization,
    BatchCheck,
    BundleAsset,
    BundleUnit,
    KnowledgeBundle,
    ObjectRef,
    PublishTarget,
    REMOTE_LAYOUT_SINGLE_DOCUMENT,
    UnitPart,
    UnitPublishStatus,
    asset_url_token,
)
from brflow.adapters.asset_store import AssetStore, AssetStoreError, MockAssetStore
from brflow.publish import FileBatchStore, PublishLockError
from brflow.publish.single_doc import (
    SingleDocumentPublishService,
    build_single_document_docx,
    single_document_name,
)
from tests.unit.delivery_samples import (
    DEMO_TARGET,
    ConsistencyStatus,
    fictional_png_bytes,
)
from tests.unit.fake_ragflow_c import FakeRagFlow


# --------------------------------------------------------------------- 夹具


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _multi_image_bundle(n_units: int = 3, images: int = 3) -> KnowledgeBundle:
    """不同字节的虚构多图 Bundle：unit1/2 各带图，末位 unit 纯文本（缺图对照）。"""
    assets: list[BundleAsset] = []
    units: list[BundleUnit] = []
    approvals: list[ApprovalRef] = []
    aids = [f"image_s{i:02d}" for i in range(1, images + 1)]
    for idx, aid in enumerate(aids):
        data = fictional_png_bytes(variant=0x30 + idx)
        assets.append(BundleAsset(
            asset_id=aid, rel_path=f"demo/single/{aid}.png",
            sha256=hashlib.sha256(data).hexdigest(), byte_size=len(data), kind="image",
            source_caption=f"（虚构图注）单文档演示图{idx + 1}",
            consistency=ConsistencyStatus.SOURCE_CONFLICT, access_labels=["general"],
        ))
    for i in range(n_units):
        # 图分配：unit1 起依次各带一图；末图额外挂到 unit1（缺图对照时不株连他人）；
        # 最后一个 unit 恒为纯文本（对照不受缺图影响）。
        ref_ids = ([aids[i]] if i < images and i < n_units - 1 else [])
        if i == 0 and images > 1 and n_units > 1:
            ref_ids = ref_ids + [aids[-1]]
        body = f"# 单文档主题{i + 1}（虚构演示）\n\n演示正文{i + 1}（虚构）。\n"
        for aid in ref_ids:
            body += f"\n![（虚构图注）{aid}]({asset_url_token(aid)})\n"
        units.append(BundleUnit(
            unit_id=f"unit_single_{i + 1:02d}",
            title=f"单文档主题{i + 1}（虚构演示）",
            object_refs=[ObjectRef(object_id=f"sec_single_{i + 1:02d}", version=1,
                                   otype="section")],
            parts=[UnitPart(position=1, title=f"单文档主题{i + 1}（虚构演示）",
                            body=f"演示正文{i + 1}（虚构）。", asset_refs=ref_ids,
                            applicability={},
                            source_refs=[])],
            body_text=body,
            applicability={}, access_labels=["general"], warnings=[],
            source_refs=[], asset_refs=ref_ids,
        ))
        approvals.append(ApprovalRef(object_id=f"sec_single_{i + 1:02d}", version=1,
                                     record_hash=f"hash-single-{i + 1:02d}",
                                     decided_by="reviewer-demo-1", decided_at=_utc()))
    return KnowledgeBundle(compiler_strategy_version="single-doc-test-v1",
                           task_id="task_single_doc_001",
                           source_sha256=hashlib.sha256(b"fictional-single-doc").hexdigest(),
                           units=units, assets=assets, approvals=approvals)


def _resolver_for(bundle: KnowledgeBundle):
    """测试解析器：按资产声明的 sha256 从虚构字节池取对应文件（模拟来源落盘读取）。"""
    pool = {}
    for i in range(16):
        data = fictional_png_bytes(variant=0x30 + i)
        pool[hashlib.sha256(data).hexdigest()] = data

    def resolve(asset):
        data = pool.get(asset.sha256)
        if data is None:
            raise AssertionError(f"测试字节池缺资产声明 sha：{asset.sha256[:12]}…")
        return data
    return resolve


def _make(fake: FakeRagFlow, bundle: KnowledgeBundle, tmp_path, **kw):
    store = FileBatchStore(tmp_path / "batchstore")
    svc = SingleDocumentPublishService(
        store, http_timeout=5.0, transport=httpx.MockTransport(fake.handler),
        poll_interval=0.01, max_poll_attempts=6,
        asset_resolver=_resolver_for(bundle), **kw)
    return store, svc


def _auth(plan, bundle) -> BatchAuthorization:
    return BatchAuthorization(
        batch_id=plan.batch_id, bundle_business_sha256=bundle.business_sha256,
        target_fingerprint=plan.target.fingerprint, granted_by="M", granted_at=_utc(),
        note="虚构单文档批次授权")


class _Creds:
    def auth_headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer fictional-test-key"}


class _PermissiveGate:
    def verify_publishable(self, bundle, operator) -> None:
        return None


CREDS = _Creds()
GATE = _PermissiveGate()


# --------------------------------------------------------------------- plan / 载荷


def test_plan_declares_single_document_layout(tmp_path):
    """P2 新计划必须显式携带 single_document_v1，且上传动作恰一个（不随图数增长）。"""
    bundle = _multi_image_bundle(images=3)
    _, svc = _make(FakeRagFlow(), bundle, tmp_path)
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    assert plan.layout == REMOTE_LAYOUT_SINGLE_DOCUMENT
    uploads = [a for a in plan.actions if a.kind == "upload_image"]
    assert len(uploads) == 1  # 恰一个承载 document
    assert plan.actions  # 计划非空


def test_docx_payload_byte_deterministic_and_name_binds_business_hash(tmp_path):
    """同一 bundle+图片字节两次构建逐字节一致；名称绑定业务哈希（内容一变即新文档）。"""
    bundle = _multi_image_bundle(images=2)
    bytes_map = {a.asset_id: _resolver_for(bundle)(a) for a in bundle.assets}
    b1 = build_single_document_docx(bundle, bytes_map)
    b2 = build_single_document_docx(bundle, bytes_map)
    assert b1 == b2
    assert single_document_name(bundle) == (
        f"BRFLOW_DOC_task_single_doc_001_{bundle.business_sha256[:12]}.docx")
    # 内容变更 → 名称不同（不同版本不共用承载文档）
    data = bundle.model_dump(mode="json")
    data["units"][0]["body_text"] += "\n（内容变更）"
    changed = KnowledgeBundle.model_validate(data)
    assert single_document_name(changed) != single_document_name(bundle)


# --------------------------------------------------------------------- 发布主路径


def test_multi_image_publish_adds_exactly_one_document(tmp_path):
    """多图多主题发布：远端 document 增量恰为 1；全部 unit ACTIVE；路线=native_parse。"""
    fake = FakeRagFlow()
    bundle = _multi_image_bundle(n_units=3, images=3)
    _, svc = _make(fake, bundle, tmp_path)
    docs_before = len(fake.documents)
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    result = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    assert result.finished is True, result.errors
    assert len(fake.documents) - docs_before == 1  # 硬目标：document 增量 == 1
    doc = next(iter(fake.documents.values()))
    chunks = fake.chunks[doc["id"]]
    image_chunks = [c for c in chunks if c.get("image_id")]
    unit_chunks = [c for c in chunks if f"单文档主题" in c.get("content", "")]
    assert len(image_chunks) == 3  # 每张嵌入图一个原生 image chunk
    assert len(unit_chunks) == 3  # 每个 unit 一个业务 chunk（同一 document）
    for uid in ("unit_single_01", "unit_single_02"):
        st = result.units[uid]
        assert st.status == UnitPublishStatus.ACTIVE
        assert st.document_id == doc["id"]
        for aid, asset in st.assets.items():
            assert asset.via == "native_parse"
            assert asset.image_id and asset.url_verified is True
    # 纯文本 unit 同样落在该 document 上
    assert result.units["unit_single_03"].status == UnitPublishStatus.ACTIVE


def test_missing_image_fails_without_text_only_success(tmp_path):
    """解析少产出一张图：涉图 unit FAILED，不降级纯文字；纯文本 unit 不受影响。"""
    fake = FakeRagFlow()
    fake.native_mutation = "drop_last"
    bundle = _multi_image_bundle(n_units=3, images=3)
    _, svc = _make(fake, bundle, tmp_path)
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    result = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    assert result.finished is False
    failed_units = [uid for uid, st in result.units.items()
                    if st.status == UnitPublishStatus.FAILED]
    assert failed_units, "缺图必须产生显式失败"
    for uid, st in result.units.items():
        if st.status == UnitPublishStatus.FAILED:
            assert st.chunk_id is None
            assert any(aid in (st.error or "") or "缺图" in (st.error or "")
                       for aid in st.assets) or "缺图" in (st.error or "")
    # 纯文本 unit 不被株连
    assert result.units["unit_single_03"].status == UnitPublishStatus.ACTIVE
    # 失败 unit 的业务正文未写出（不把失败当图文成功）
    for chunks in fake.chunks.values():
        for c in chunks:
            assert "演示正文1（虚构）" not in c.get("content", "")


def test_transcoded_bytes_fail_mapping(tmp_path):
    """读回字节与嵌入不符（转码）：映射无证据即失败，不得凭顺序猜测归属。"""
    fake = FakeRagFlow()
    fake.native_mutation = "transcode"
    bundle = _multi_image_bundle(n_units=2, images=2)
    _, svc = _make(fake, bundle, tmp_path)
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    result = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    assert result.finished is False
    for uid in ("unit_single_01", "unit_single_02"):
        st = result.units[uid]
        assert st.status == UnitPublishStatus.FAILED
        assert st.chunk_id is None


def test_unknown_extra_image_refuses_document(tmp_path):
    """文档中出现 bundle 之外的未知图：无法证明其余内容干净 → 整文档拒绝。"""
    fake = FakeRagFlow()
    fake.native_mutation = "extra"
    bundle = _multi_image_bundle(n_units=3, images=3)
    _, svc = _make(fake, bundle, tmp_path)
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    result = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    assert result.finished is False
    assert any("归属" in e or "未知" in e for e in result.errors)
    # 未写出任何业务正文 chunk
    for chunks in fake.chunks.values():
        for c in chunks:
            assert "演示正文" not in c.get("content", "")


def test_duplicate_byte_reuse_is_ambiguous_and_refused(tmp_path):
    """两个 asset 同字节（刻意复用）：读回无法归属 → 明确失败，不猜测分配。"""
    bundle = _multi_image_bundle(n_units=2, images=2)
    data = bundle.model_dump(mode="json")
    # image_s02 改为与 image_s01 同字节（同 sha、不同 asset_id/上下文）
    same_sha = data["assets"][0]["sha256"]
    data["assets"][1]["sha256"] = same_sha
    data["assets"][1]["byte_size"] = data["assets"][0]["byte_size"]
    reused = KnowledgeBundle.model_validate(data)
    fake = FakeRagFlow()
    _, svc = _make(fake, reused, tmp_path)
    plan = svc.plan(reused, DEMO_TARGET, "M")
    result = svc.apply(plan, _auth(plan, reused), reused, CREDS, GATE)
    assert result.finished is False
    assert any("归属" in e or "同字节" in e for e in result.errors)


def test_visual_endpoint_404_fails(tmp_path):
    """图片端点 404：视觉证据不可读 → 涉图 unit FAILED，不报图文成功。"""
    fake = FakeRagFlow()
    fake.image_endpoint_404 = True
    bundle = _multi_image_bundle(n_units=2, images=2)
    _, svc = _make(fake, bundle, tmp_path)
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    result = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    assert result.finished is False
    st = result.units["unit_single_01"]  # 唯一涉图 unit（带全部两张图）
    assert st.status == UnitPublishStatus.FAILED
    assert st.chunk_id is None
    # 涉图主题的业务正文未写出（不把失败当图文成功）
    for chunks in fake.chunks.values():
        for c in chunks:
            assert "演示正文1（虚构）" not in c.get("content", "")


# --------------------------------------------------------------------- 不变量


def test_repeat_apply_adds_no_new_effective_content(tmp_path):
    """同批次重复 apply：不新增 document/chunk，重复保护按内容哈希采用。"""
    fake = FakeRagFlow()
    bundle = _multi_image_bundle(n_units=2, images=2)
    store, svc = _make(fake, bundle, tmp_path)
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    authz = _auth(plan, bundle)
    r1 = svc.apply(plan, authz, bundle, CREDS, GATE)
    assert r1.finished is True
    docs_after_first = len(fake.documents)
    chunks_after_first = sum(len(v) for v in fake.chunks.values())
    svc2 = SingleDocumentPublishService(
        store, http_timeout=5.0, transport=httpx.MockTransport(fake.handler),
        poll_interval=0.01, max_poll_attempts=6, asset_resolver=_resolver_for(bundle))
    r2 = svc2.apply(plan, authz, bundle, CREDS, GATE)
    assert r2.finished is True
    assert len(fake.documents) == docs_after_first
    assert sum(len(v) for v in fake.chunks.values()) == chunks_after_first


def test_image_chain_independently_readable_and_fragments_isolated(tmp_path):
    """成功发布后：原图端点逐 asset 独立可读（sha 一致）；原生碎片被隔离不进检索。"""
    fake = FakeRagFlow()
    bundle = _multi_image_bundle(n_units=2, images=2)
    _, svc = _make(fake, bundle, tmp_path)
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    result = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    assert result.finished is True
    creds = _Creds()
    from brflow.adapters.ragflow import RagFlowClient

    client = RagFlowClient(DEMO_TARGET.base_url, creds,
                           dataset_id=DEMO_TARGET.dataset_id,
                           transport=httpx.MockTransport(fake.handler))
    for st in result.units.values():
        for aid, asset in st.assets.items():
            assert asset.image_id and asset.url_verified is True
            blob, content_type = client.read_image(asset.image_id)
            assert content_type == "image/png"
            assert hashlib.sha256(blob).hexdigest() == next(
                a.sha256 for a in bundle.assets if a.asset_id == aid)
    doc_id = result.units["unit_single_01"].document_id
    chunks = fake.chunks[doc_id]
    unit_chunk_ids = {st.chunk_id for st in result.units.values() if st.chunk_id}
    fragments = [c for c in chunks
                 if not c.get("image_id") and c["id"] not in unit_chunk_ids]
    assert fragments  # 前置：确有原生 OCR 残片
    assert all(c.get("available") is False for c in fragments)
    hits = client.retrieve("单文档主题1", document_ids=[doc_id], similarity_threshold=0.0)
    hit_ids = {h.get("id") for h in hits}
    assert not hit_ids & {c["id"] for c in fragments}  # 残片不进检索
    assert result.units["unit_single_01"].chunk_id in hit_ids  # 业务 chunk 可见


def test_native_image_ocr_chunks_isolated_business_retrievable_images_readable(tmp_path):
    """OBS-C-010：原生 image chunk（含 OCR 正文）同样隔离——全部非业务 chunk
    不进召回；业务 chunk 可检索；全部图片仍可独立读回（图片可读性独立于
    chunk 可检索性）。"""
    fake = FakeRagFlow()
    bundle = _multi_image_bundle(n_units=3, images=3)
    _, svc = _make(fake, bundle, tmp_path)
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    result = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    assert result.finished is True, [st.error for st in result.units.values()]
    doc_id = result.units["unit_single_01"].document_id
    chunks = fake.chunks[doc_id]
    unit_chunk_ids = {st.chunk_id for st in result.units.values() if st.chunk_id}
    native = [c for c in chunks if c["id"] not in unit_chunk_ids]
    assert native  # 前置：确有原生 chunk
    assert any(c.get("image_id") for c in native)  # 前置：确有原生 image chunk
    assert all(c.get("available") is False for c in native), \
        "原生 image chunk 未隔离：其 OCR 正文仍可参与召回（OBS-C-010）"
    retrievable = fake.retrievable_chunks([doc_id])
    assert unit_chunk_ids <= {c["id"] for c in retrievable}  # 业务 chunk 可检索
    assert not ({c["id"] for c in native} & {c["id"] for c in retrievable})
    assert not any("虚构OCR" in c.get("content", "") for c in retrievable)  # OCR 不进召回
    from brflow.adapters.ragflow import RagFlowClient

    client = RagFlowClient(DEMO_TARGET.base_url, _Creds(),
                           dataset_id=DEMO_TARGET.dataset_id,
                           transport=httpx.MockTransport(fake.handler))
    for st in result.units.values():  # 全部图片仍可独立读回（sha 一致）
        for aid, asset in st.assets.items():
            assert asset.image_id and asset.url_verified is True
            blob, _ct = client.read_image(asset.image_id)
            assert hashlib.sha256(blob).hexdigest() == next(
                a.sha256 for a in bundle.assets if a.asset_id == aid)


def test_no_asset_document_publishes_via_text_path(tmp_path):
    """OBS-C-011：无资产文档走单文档正文路径——不要求 image chunk；发布、
    读回、重复 apply 与 resume 恢复均成立；原生文本残片仍全部隔离。"""
    fake = FakeRagFlow()
    bundle = _multi_image_bundle(n_units=2, images=0)
    store, svc = _make(fake, bundle, tmp_path)
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    auth = _auth(plan, bundle)  # 重复 apply 复用同一授权对象（granted_at 变化即不同授权）
    result = svc.apply(plan, auth, bundle, CREDS, GATE)
    assert result.finished is True, [st.error for st in result.units.values()]
    doc_id = result.units["unit_single_01"].document_id
    chunks = fake.chunks[doc_id]
    unit_chunk_ids = {st.chunk_id for st in result.units.values() if st.chunk_id}
    native = [c for c in chunks if c["id"] not in unit_chunk_ids]
    assert native  # 前置：纯文本解析仍产出文本残片
    assert all(c.get("available") is False for c in native)  # 且全部隔离
    assert unit_chunk_ids <= {c["id"] for c in fake.retrievable_chunks([doc_id])}
    name = single_document_name(bundle)
    assert len(fake.uploads_by_name(name)) == 1
    result2 = svc.apply(plan, auth, bundle, CREDS, GATE)  # 重复 apply
    assert result2.finished is True
    assert len(fake.uploads_by_name(name)) == 1
    result3 = _svc_plain(store, bundle, fake).resume(plan.batch_id, CREDS, GATE)
    assert result3.finished is True  # resume 对 done 批次短路
    assert len(fake.uploads_by_name(name)) == 1


def _remote_factory(fake: FakeRagFlow):
    """远端核对客户端工厂（模拟 M 接线的凭据注入点）：按 target 构造客户端。"""
    from brflow.adapters.ragflow import RagFlowClient

    def build(target: PublishTarget) -> RagFlowClient:
        return RagFlowClient(target.base_url, _Creds(),
                             dataset_id=target.dataset_id,
                             transport=httpx.MockTransport(fake.handler))
    return build


def test_check_reports_missing_batch(tmp_path):
    """check：不存在的批次如实 exists=False。"""
    store = FileBatchStore(tmp_path / "check-missing")
    svc = SingleDocumentPublishService(store)
    result = svc.check("batch_nonexistent")
    assert isinstance(result, BatchCheck)
    assert result.exists is False
    assert result.finished is False
    assert result.consistent is None


def test_check_unfinished_batch_reports_unconfirmed(tmp_path):
    """check：未完成批次——本地照实核对，远端不核对，consistent=None（未确认）。"""
    fake = FakeRagFlow()
    fake.delay_doc_visibility_queue = [999]
    bundle = _multi_image_bundle(n_units=3, images=3)
    store, svc = _make_lossy(fake, bundle, tmp_path, kind="document")
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)  # 上传丢失 → unresolved
    result = svc.check(plan.batch_id)
    assert result.exists is True
    assert result.finished is False
    assert result.consistent is None
    assert result.details["status"] == "unresolved"
    assert result.details["local"]["snapshot_intact"] is True  # 快照完整性仍照实核对
    assert "未完成" in result.details["note"]


def test_check_finished_without_credentials_reports_unconfirmed(tmp_path):
    """check：完成批次但未注入远端核对工厂——本地真实核对，远端如实未确认。"""
    fake = FakeRagFlow()
    bundle = _multi_image_bundle(n_units=3, images=3)
    _, svc = _make(fake, bundle, tmp_path)
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    result = svc.check(plan.batch_id)
    assert result.exists is True
    assert result.finished is True
    assert result.consistent is None  # 不固定报成功
    assert result.details["remote"]["executed"] is False
    assert "remote_check_client_factory" in result.details["remote"]["reason"]
    assert result.details["local"]["units_ok"] is True


def test_check_finished_consistent_with_remote_factory(tmp_path):
    """check：完成批次 + 远端核对工厂——文档唯一/unit 映射/正文读回/全量隔离/
    图片读回逐项核对，全部一致 → consistent=True。"""
    fake = FakeRagFlow()
    bundle = _multi_image_bundle(n_units=3, images=3)
    _, svc = _make(fake, bundle, tmp_path,
                   remote_check_client_factory=_remote_factory(fake))
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    result = svc.check(plan.batch_id)
    assert result.exists is True
    assert result.finished is True
    assert result.consistent is True, result.details
    remote = result.details["remote"]
    assert remote["executed"] is True
    for name in ("document_unique", "unit_mapping", "unit_readback",
                 "business_chunks_enabled", "business_retrievable_now",
                 "native_chunks_isolated", "images_readable"):
        assert remote[name]["ok"] is True, (name, remote[name])


def test_check_detects_remote_drift(tmp_path):
    """check：远端漂移逐项报 inconsistent=False——正文漂移、原生 chunk 复活、
    图片字节漂移；恢复一致后回到 True（只读，不改远端）。"""
    fake = FakeRagFlow()
    bundle = _multi_image_bundle(n_units=3, images=3)
    _, svc = _make(fake, bundle, tmp_path,
                   remote_check_client_factory=_remote_factory(fake))
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    applied = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    doc_id = applied.units["unit_single_01"].document_id
    business_ids = {st.chunk_id for st in applied.units.values() if st.chunk_id}
    chunks = fake.chunks[doc_id]
    business = next(c for c in chunks if c["id"] in business_ids)
    native = next(c for c in chunks if c["id"] not in business_ids)
    image_id = next(c["image_id"] for c in chunks if c.get("image_id"))
    original_content, original_image = business["content"], fake.images[image_id]

    business["content"] = "（漂移）远端正文被篡改"  # 正文漂移
    result = svc.check(plan.batch_id)
    assert result.consistent is False
    assert result.details["remote"]["unit_readback"]["ok"] is False

    business["content"] = original_content
    native["available"] = True  # 原生 chunk 复活
    result = svc.check(plan.batch_id)
    assert result.consistent is False
    assert result.details["remote"]["native_chunks_isolated"]["ok"] is False

    native["available"] = False
    fake.images[image_id] = b"drift-bytes"  # 图片字节漂移
    result = svc.check(plan.batch_id)
    assert result.consistent is False
    assert result.details["remote"]["images_readable"]["ok"] is False

    fake.images[image_id] = original_image
    assert svc.check(plan.batch_id).consistent is True  # 恢复一致（check 只读）


def test_check_flags_disabled_business_chunk_without_mutating_state(tmp_path):
    """check（OBS-C-009 复审）：完成发布后仅将一个业务 chunk 远端禁用——
    正文与 ID 不变也必须报不一致（远端有效状态 + 当前检索实测，
    不以本地历史 retrievable=True 代替）；且检查过程不修改任何状态。"""
    fake = FakeRagFlow()
    bundle = _multi_image_bundle(n_units=3, images=3)
    store, svc = _make(fake, bundle, tmp_path,
                       remote_check_client_factory=_remote_factory(fake))
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    applied = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    doc_id = applied.units["unit_single_01"].document_id
    business_ids = {st.chunk_id for st in applied.units.values() if st.chunk_id}
    victim_id = sorted(business_ids)[0]
    victim = next(c for c in fake.chunks[doc_id] if c["id"] == victim_id)

    victim["available"] = False  # 仅禁用一个业务 chunk（正文/ID 不变）
    state_before = store.load(plan.batch_id).model_dump_json()
    remote_before = json.dumps(fake.chunks[doc_id], sort_keys=True)

    result = svc.check(plan.batch_id)
    assert result.finished is True
    assert result.consistent is False, result.details
    remote = result.details["remote"]
    assert remote["business_chunks_enabled"]["ok"] is False
    assert remote["business_chunks_enabled"]["disabled"] == [victim_id]
    assert remote["business_retrievable_now"]["ok"] is False

    # 检查过程零状态修改：本地记账与远端内容逐一相等（仅剩本轮人为禁用位）
    assert store.load(plan.batch_id).model_dump_json() == state_before
    assert json.dumps(fake.chunks[doc_id], sort_keys=True) == remote_before

    victim["available"] = True
    assert svc.check(plan.batch_id).consistent is True  # 恢复后回一致


def test_check_detects_local_bookkeeping_tamper(tmp_path):
    """check：本地记账被篡改（读回哈希不一致/上传标记残留）→ consistent=False，
    与远端工厂是否注入无关。"""
    fake = FakeRagFlow()
    bundle = _multi_image_bundle(n_units=3, images=3)
    store, svc = _make(fake, bundle, tmp_path)
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    state = store.load(plan.batch_id)
    uid = next(iter(state.units))
    tampered = state.model_copy(update={
        "units": {**state.units,
                  uid: state.units[uid].model_copy(update={
                      "readback_sha256": "0" * 64})}})
    store.save(tampered, state.revision)
    result = svc.check(plan.batch_id)
    assert result.finished is True
    assert result.consistent is False
    assert result.details["local"]["units_ok"] is False


# --------------------------------------------------------------------- 资产接口契约（路线1，Mock）


def test_mock_asset_store_roundtrip_and_dedup():
    store = MockAssetStore()
    data = fictional_png_bytes(variant=0x77)
    sha = hashlib.sha256(data).hexdigest()
    h1 = store.put_asset("image_s01", content=data, content_sha256=sha,
                         caption="（虚构图注）")
    assert store.read_asset(h1.ref) == data
    assert store.asset_url(h1.ref).startswith("mock://")
    h2 = store.put_asset("image_s01", content=data, content_sha256=sha)
    assert h2.ref == h1.ref  # 同字节去重：同一稳定引用，不重复存储
    assert len(store.stored_refs()) == 1


def test_mock_asset_store_refuses_sha_mismatch():
    store = MockAssetStore()
    data = fictional_png_bytes(variant=0x78)
    with pytest.raises(AssetStoreError, match="sha256|哈希"):
        store.put_asset("image_s01", content=data,
                        content_sha256="0" * 64)  # 声明哈希与字节不符


def test_asset_store_protocol_conformance():
    """Mock 满足请求契约 Protocol（真实接口 schema 待外部确认后按同一契约替换）。"""
    assert isinstance(MockAssetStore(), AssetStore)


# --------------------------------------------------------------------- 探针纪律


def _probe_client_factory(fake):
    from brflow.adapters.ragflow import RagFlowClient

    class _ProbeCreds:
        def auth_headers(self) -> dict[str, str]:
            return {"Authorization": "Bearer probe-fictional"}

    def factory(base_url, credentials, **kw):
        return RagFlowClient(base_url, _ProbeCreds(), **{
            "dataset_id": kw.get("dataset_id"), "timeout": kw.get("timeout", 5.0),
            "transport": httpx.MockTransport(fake.handler)})
    return factory


def test_probe_single_doc_plan_copies_execution_bundle(tmp_path):
    """plan 阶段只读：持久化执行副本（含确定性 DOCX 与完整计划，layout 冻结）。"""
    from brflow.publish import probe_single_doc

    fake = FakeRagFlow()
    plan_path = tmp_path / "probe-plan.json"
    rc = probe_single_doc.main(
        ["--base-url", DEMO_TARGET.base_url, "--dataset-id", DEMO_TARGET.dataset_id,
         "--phase", "plan", "--store-root", str(tmp_path / "store"),
         "--plan-file", str(plan_path)],
        key="probe-fictional", client_factory=_probe_client_factory(fake))
    assert rc == 0
    assert len(fake.documents) == 0  # plan 零写路径
    payload = json.loads(plan_path.read_text(encoding="utf-8"))
    assert payload["layout"] == REMOTE_LAYOUT_SINGLE_DOCUMENT
    assert payload["docx"]["sha256"]
    assert payload["bundle"]["business_sha256"]


def test_probe_single_doc_apply_rejects_mismatched_approval_before_network(tmp_path):
    """apply 校验前置：批准绑定不一致 → rc=2 且零请求（不产生任何写路径）。"""
    from brflow.publish import probe_single_doc

    fake = FakeRagFlow()
    plan_path = tmp_path / "probe-plan.json"
    store_root = str(tmp_path / "store")
    base = ["--base-url", DEMO_TARGET.base_url, "--dataset-id", DEMO_TARGET.dataset_id,
            "--store-root", store_root]
    rc = probe_single_doc.main(
        [*base, "--phase", "plan", "--plan-file", str(plan_path)],
        key="probe-fictional", client_factory=_probe_client_factory(fake))
    assert rc == 0
    payload = json.loads(plan_path.read_text(encoding="utf-8"))
    rc = probe_single_doc.main(
        [*base, "--phase", "apply", "--plan-file", str(plan_path),
         "--approve-batch", "pb_wrong_batch"],
        key="probe-fictional", client_factory=_probe_client_factory(fake))
    assert rc == 2
    assert len(fake.documents) == 0  # 零请求：拒绝先于任何网络活动


def test_probe_single_doc_apply_runs_against_mock(tmp_path):
    """探针 apply（Mock 传输）：执行副本校验通过后完整走单文档链路并读回核验。"""
    from brflow.publish import probe_single_doc

    fake = FakeRagFlow()
    plan_path = tmp_path / "probe-plan.json"
    store_root = str(tmp_path / "store")
    base = ["--base-url", DEMO_TARGET.base_url, "--dataset-id", DEMO_TARGET.dataset_id,
            "--store-root", store_root]
    rc = probe_single_doc.main(
        [*base, "--phase", "plan", "--plan-file", str(plan_path)],
        key="probe-fictional", client_factory=_probe_client_factory(fake))
    assert rc == 0
    payload = json.loads(plan_path.read_text(encoding="utf-8"))
    rc = probe_single_doc.main(
        [*base, "--phase", "apply", "--plan-file", str(plan_path),
         "--approve-batch", payload["batch_id"]],
        key="probe-fictional", client_factory=_probe_client_factory(fake))
    assert rc == 0
    assert len(fake.documents) == 1  # 恰一个承载 document
    report_path = sorted((tmp_path / "store").glob("probe-report-*.json"))[-1]
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["finished"] is True


# --------------------------------------------- 评审缺陷回归（OBS-C-004～007）


def _svc_plain(store, bundle, fake):
    """同一存储目录上的普通服务（resume/plan 用；直连 fake，无缺陷注入）。"""
    return SingleDocumentPublishService(
        store, http_timeout=5.0, transport=httpx.MockTransport(fake.handler),
        poll_interval=0.01, max_poll_attempts=6,
        asset_resolver=_resolver_for(bundle))


def _active_count(state) -> int:
    return sum(1 for st in state.units.values() if st.status == UnitPublishStatus.ACTIVE)


def _business_contents(fake: FakeRagFlow, doc_id: str) -> list[str]:
    """远端业务正文清单（不含原生残片/图 chunk），用于重复与可检索性断言。"""
    return [c.get("content", "") for c in fake.chunks[doc_id]
            if not c.get("image_id") and "演示正文" in c.get("content", "")]


class _LossyPost:
    """传输替身：首个匹配的 POST 先在远端生效，再抛传输错误（写后响应丢失）。"""

    def __init__(self, fake: FakeRagFlow, kind: str):  # kind: "document" | "chunk"
        self._fake = fake
        self._kind = kind
        self.armed = True

    def _hits(self, request: httpx.Request) -> bool:
        if request.method != "POST" or not self.armed:
            return False
        path = request.url.path
        if self._kind == "document":
            return path.endswith("/documents")
        # 业务 chunk 新增是 POST {ds}/documents/{id}/chunks；解析触发是 POST {ds}/chunks
        return path.endswith("/chunks") and "/documents/" in path

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self._hits(request):
            self.armed = False
            response = self._fake.handler(request)  # 远端已生效（写后歧义）
            raise httpx.ConnectError("mock：写后响应丢失", request=request)
        return self._fake.handler(request)


def _make_lossy(fake: FakeRagFlow, bundle: KnowledgeBundle, tmp_path, kind: str):
    store = FileBatchStore(tmp_path / "batchstore")
    svc = SingleDocumentPublishService(
        store, http_timeout=5.0, transport=httpx.MockTransport(_LossyPost(fake, kind)),
        poll_interval=0.01, max_poll_attempts=6,
        asset_resolver=_resolver_for(bundle))
    return store, svc


class _CrashOnSave:
    """存储替身：第 ``after`` 次"满足条件"的 save 成功后，下一次满足条件即抛错
    （模拟进程在两次记账之间被中断；其余 save 原样透传）。"""

    def __init__(self, inner: FileBatchStore, matches, after: int = 1):
        self._inner = inner
        self._matches = matches
        self._after = after
        self._seen = 0

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def save(self, state, expected_revision):
        if self._matches(state):
            self._seen += 1
            if self._seen > self._after:
                raise RuntimeError("模拟进程中断：记账之间停止")
        return self._inner.save(state, expected_revision)


class _CrashAfterUploadSuccess:
    """上传 POST 成功响应送达后、下一个远端请求（parser 配置 PUT）之前模拟
    进程级中断：本地「清除上传意图标记」（及修复后的映射记账）均已发生，
    文档清单仍延迟可见——正是 OBS-C-006 第三轮指出的恢复窗口。"""

    def __init__(self, inner: FakeRagFlow):
        self.inner = inner
        self.upload_seen = False
        self.fired = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.upload_seen and not self.fired:
            self.fired = True
            raise RuntimeError("模拟进程中断：上传成功后、后续远端操作前停止")
        response = self.inner.handler(request)
        if request.method == "POST" and request.url.path.endswith("/documents"):
            self.upload_seen = True  # 上传成功响应已送达
        return response


class _LeaseLossAfterSecondRetrieval:
    """第 2 次检索（unit1 激活校验）响应送达后移除批次锁文件——确定性失租；
    此后旧 owner 的下一次落盘必须失败，且不得再发出任何远端写请求。"""

    def __init__(self, inner: FakeRagFlow, store: FileBatchStore, holder: dict):
        self.inner = inner
        self.store = store
        self.holder = holder
        self.retrievals_seen = 0
        self.fired = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        response = self.inner.handler(request)
        if request.method == "POST" and request.url.path == "/api/v1/retrieval":
            self.retrievals_seen += 1
            if self.retrievals_seen >= 2 and not self.fired:
                self.fired = True
                self.store._lock_path(self.holder["batch_id"]).unlink(missing_ok=True)
        return response


def test_lease_lost_owner_stops_single_doc_pipeline(tmp_path):
    """OBS-C-004：单文档链路失租后旧 owner 不得落盘、不得再发远端写请求；resume 接管续跑。"""
    fake = FakeRagFlow()
    bundle = _multi_image_bundle(n_units=3, images=3)
    store, svc = _make(fake, bundle, tmp_path)
    holder: dict = {"batch_id": None}
    lossy = _LeaseLossAfterSecondRetrieval(fake, store, holder)
    svc_lossy = SingleDocumentPublishService(
        store, http_timeout=5.0, transport=httpx.MockTransport(lossy),
        poll_interval=0.01, max_poll_attempts=6,
        asset_resolver=_resolver_for(bundle))
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    holder["batch_id"] = plan.batch_id
    with pytest.raises(PublishLockError, match="租约"):
        svc_lossy.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    assert lossy.fired is True
    # 失租点之后零请求：最后一条请求日志就是触发失租的激活检索
    assert fake.request_log[-1] == ("POST", "/api/v1/retrieval")
    state = store.load(plan.batch_id)
    assert state.status == "running"
    assert state.units["unit_single_01"].status == UnitPublishStatus.READBACK
    assert state.units["unit_single_02"].status == UnitPublishStatus.PENDING
    # 新 owner 经既有恢复入口接管：续跑完成，恰一个承载文档
    result = _svc_plain(store, bundle, fake).resume(plan.batch_id, CREDS, GATE)
    assert result.finished is True, result.errors
    assert all(st.status == UnitPublishStatus.ACTIVE for st in result.units.values())
    assert store.load(plan.batch_id).status == "done"
    assert len(fake.uploads_by_name(single_document_name(bundle))) == 1


def test_resume_keeps_first_unit_chunk_retrievable_after_crash(tmp_path):
    """OBS-C-005：unit1 完成后进程中断，resume 不得禁用已发布业务 chunk，且续跑全绿。"""
    fake = FakeRagFlow()
    bundle = _multi_image_bundle(n_units=3, images=3)
    inner_store = FileBatchStore(tmp_path / "batchstore")
    crashing = _CrashOnSave(
        inner_store,
        lambda st: (st.status == "running" and _active_count(st) == 1
                    and st.units["unit_single_02"].chunk_id is not None), after=1)
    svc = SingleDocumentPublishService(
        crashing, http_timeout=5.0, transport=httpx.MockTransport(fake.handler),
        poll_interval=0.01, max_poll_attempts=6,
        asset_resolver=_resolver_for(bundle))
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    with pytest.raises(RuntimeError, match="中断"):
        svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    state = inner_store.load(plan.batch_id)
    assert state.units["unit_single_01"].status == UnitPublishStatus.ACTIVE
    kept_chunk_id = state.units["unit_single_01"].chunk_id
    doc_id = state.units["unit_single_01"].document_id
    result = _svc_plain(inner_store, bundle, fake).resume(plan.batch_id, CREDS, GATE)
    assert result.finished is True, result.errors
    chunk = next(c for c in fake.chunks[doc_id] if c["id"] == kept_chunk_id)
    assert chunk.get("available", True) is True  # 未被碎片隔离禁用
    retrieved = fake.retrievable_chunks([doc_id])
    assert kept_chunk_id in {c["id"] for c in retrieved}
    contents = _business_contents(fake, doc_id)
    assert len(contents) == 3 and len(set(contents)) == 3


def test_resume_after_all_active_before_finalize_keeps_chunks(tmp_path):
    """OBS-C-005：全部 unit ACTIVE、最终记账前中断 → resume 保住全部业务 chunk 且收尾。"""
    fake = FakeRagFlow()
    bundle = _multi_image_bundle(n_units=3, images=3)
    inner_store = FileBatchStore(tmp_path / "batchstore")
    crashing = _CrashOnSave(
        inner_store,
        lambda st: (st.status in ("running", "done")
                    and _active_count(st) == len(st.units)), after=1)
    svc = SingleDocumentPublishService(
        crashing, http_timeout=5.0, transport=httpx.MockTransport(fake.handler),
        poll_interval=0.01, max_poll_attempts=6,
        asset_resolver=_resolver_for(bundle))
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    with pytest.raises(RuntimeError, match="中断"):
        svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    state = inner_store.load(plan.batch_id)
    assert state.status == "running"
    before = {uid: st.chunk_id for uid, st in state.units.items()}
    assert all(before.values())
    result = _svc_plain(inner_store, bundle, fake).resume(plan.batch_id, CREDS, GATE)
    assert result.finished is True, result.errors
    doc_id = state.units["unit_single_01"].document_id
    after = {uid: st.chunk_id for uid, st in result.units.items()}
    assert after == before  # 业务映射不变：不新增、不改写
    for cid in before.values():
        chunk = next(c for c in fake.chunks[doc_id] if c["id"] == cid)
        assert chunk.get("available", True) is True
    retrieved = {c["id"] for c in fake.retrievable_chunks([doc_id])}
    assert set(before.values()) <= retrieved
    contents = _business_contents(fake, doc_id)
    assert len(contents) == 3 and len(set(contents)) == 3


class _LeaseLossAfterFragmentsListing:
    """首个图片读回之后的第一个 chunks 清单 GET 响应送达后移除批次锁文件。

    该清单正是碎片隔离禁用（update_chunk PUT）的直接依据——失租点与远端写
    之间只隔本地校验；旧 owner 不得发出任何后续 PUT/POST。
    """

    def __init__(self, inner: FakeRagFlow, store: FileBatchStore, holder: dict):
        self.inner = inner
        self.store = store
        self.holder = holder
        self.seen_image_read = False
        self.fired = False
        self.writes_forbidden_from: int | None = None  # 失租点之后的请求下标起点

    def __call__(self, request: httpx.Request) -> httpx.Response:
        response = self.inner.handler(request)
        path = request.url.path
        if path.startswith("/v1/document/image/"):
            self.seen_image_read = True
        if (self.seen_image_read and not self.fired
                and request.method == "GET" and "/chunks" in path):
            self.fired = True
            self.writes_forbidden_from = len(self.inner.request_log)
            self.store._lock_path(self.holder["batch_id"]).unlink(missing_ok=True)
        return response


def test_lease_lost_after_fragments_listing_blocks_remote_writes(tmp_path):
    """OBS-C-004（第二轮）：碎片清单 GET 后失租 → 零 PUT/POST、零本地记账；resume 接管完成。"""
    fake = FakeRagFlow()
    bundle = _multi_image_bundle(n_units=3, images=3)
    store, svc = _make(fake, bundle, tmp_path)
    holder: dict = {"batch_id": None}
    lossy = _LeaseLossAfterFragmentsListing(fake, store, holder)
    svc_lossy = SingleDocumentPublishService(
        store, http_timeout=5.0, transport=httpx.MockTransport(lossy),
        poll_interval=0.01, max_poll_attempts=6,
        asset_resolver=_resolver_for(bundle))
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    holder["batch_id"] = plan.batch_id
    with pytest.raises(PublishLockError, match="租约"):
        svc_lossy.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    assert lossy.fired is True
    tail = fake.request_log[lossy.writes_forbidden_from:]
    assert not any(method in ("PUT", "POST") for method, _path in tail), tail
    state = store.load(plan.batch_id)
    assert state.status == "running"
    assert all(st.status == UnitPublishStatus.PENDING
               for st in state.units.values())  # 零本地记账推进
    result = _svc_plain(store, bundle, fake).resume(plan.batch_id, CREDS, GATE)
    assert result.finished is True, result.errors
    assert len(fake.uploads_by_name(single_document_name(bundle))) == 1
    assert not store.read_upload_intent(plan.batch_id)  # 成功路径标记清除


def test_upload_intent_persists_until_visible_no_second_upload(tmp_path):
    """OBS-C-006（第二轮）：上传意图先记账且跨 resume 保持——多次恢复窗口未见不补传；
    文档最终可见后采用原文档完成恢复（上传次数恒为 1）。"""
    fake = FakeRagFlow()
    fake.delay_doc_visibility_queue = [999]  # 持续不可见：远端成功但清单长期延迟
    bundle = _multi_image_bundle(n_units=3, images=3)
    store, svc = _make_lossy(fake, bundle, tmp_path, kind="document")
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    result1 = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    name = single_document_name(bundle)
    assert result1.finished is False
    assert len(fake.uploads_by_name(name)) == 1
    # 状态字面量保持契约合法（OBS-C-008）；在途上传由 store 标记文件持久化
    assert store.load(plan.batch_id).status == "unresolved"
    assert store.read_upload_intent(plan.batch_id) is True
    for _round in range(2):  # 连续多次恢复窗口仍未见：不得补传
        result = _svc_plain(store, bundle, fake).resume(plan.batch_id, CREDS, GATE)
        assert result.finished is False
        assert len(fake.uploads_by_name(name)) == 1  # 现状会在这里重传第二份
        assert store.read_upload_intent(plan.batch_id) is True
    fake._hidden_docs.clear()  # 延迟结束：文档可见
    result = _svc_plain(store, bundle, fake).resume(plan.batch_id, CREDS, GATE)
    assert result.finished is True, result.errors
    assert len(fake.uploads_by_name(name)) == 1  # 采用原文档，始终未补传
    assert all(st.status == UnitPublishStatus.ACTIVE for st in result.units.values())
    assert not store.read_upload_intent(plan.batch_id)  # 采纳后标记清除


def test_crash_after_upload_success_marker_cleared_no_second_upload(tmp_path):
    """OBS-C-006（第三轮）：收到上传成功响应、清除标记后进程中断（文档清单仍
    延迟可见）——恢复须凭持久化的远端映射证据继续对账，连续恢复不补传；
    文档可见后采用原文档（上传次数恒为 1）。"""
    fake = FakeRagFlow()
    fake.delay_doc_visibility_queue = [999]  # 上传成功但清单持续延迟可见
    bundle = _multi_image_bundle(n_units=3, images=3)
    store = FileBatchStore(tmp_path / "batchstore")
    crasher = _CrashAfterUploadSuccess(fake)
    svc = SingleDocumentPublishService(
        store, http_timeout=5.0, transport=httpx.MockTransport(crasher),
        poll_interval=0.01, max_poll_attempts=6,
        asset_resolver=_resolver_for(bundle))
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    with pytest.raises(RuntimeError, match="进程中断"):
        svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    name = single_document_name(bundle)
    assert len(fake.uploads_by_name(name)) == 1
    # 中断窗口现场：标记已清；远端映射必须已先于清标记落盘（可恢复证据）
    assert not store.read_upload_intent(plan.batch_id)
    state = store.load(plan.batch_id)
    assert all(st.document_id for st in state.units.values()), \
        "上传成功后映射未持久化——清标记与映射落盘之间的中断窗口不可恢复"
    for _round in range(2):  # 连续恢复窗口不可见：凭映射证据只对账，不补传
        result = _svc_plain(store, bundle, fake).resume(plan.batch_id, CREDS, GATE)
        assert result.finished is False
        assert len(fake.uploads_by_name(name)) == 1  # 现状会在这里重传第二份
    fake._hidden_docs.clear()  # 延迟结束：文档可见
    result = _svc_plain(store, bundle, fake).resume(plan.batch_id, CREDS, GATE)
    assert result.finished is True, result.errors
    assert len(fake.uploads_by_name(name)) == 1  # 采用原文档，始终未补传
    assert all(st.status == UnitPublishStatus.ACTIVE for st in result.units.values())


def test_upload_response_lost_adopts_on_reconcile_without_duplicate(tmp_path):
    """OBS-C-006：上传响应丢失（远端已成功、清单延迟可见）→ 有界对账采用，不补发第二份。"""
    fake = FakeRagFlow()
    fake.delay_doc_visibility_queue = [3]  # 上传产生的文档对清单隐藏 3 次读
    bundle = _multi_image_bundle(n_units=3, images=3)
    _, svc = _make_lossy(fake, bundle, tmp_path, kind="document")
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    result = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    assert result.finished is True, result.errors
    assert len(fake.uploads_by_name(single_document_name(bundle))) == 1


def test_upload_response_lost_delayed_visibility_resolves_on_resume(tmp_path):
    """OBS-C-006：清单延迟超出对账窗口 → unresolved 停下；resume 对账采用，不重复上传。"""
    fake = FakeRagFlow()
    fake.delay_doc_visibility_queue = [11]
    bundle = _multi_image_bundle(n_units=3, images=3)
    store, svc = _make_lossy(fake, bundle, tmp_path, kind="document")
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    result1 = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    name = single_document_name(bundle)
    assert result1.finished is False
    assert len(fake.uploads_by_name(name)) == 1  # 未盲目补发第二份
    assert store.load(plan.batch_id).status == "unresolved"  # 保留对账入口
    assert store.read_upload_intent(plan.batch_id) is True  # 上传意图标记（OBS-C-006）
    result2 = _svc_plain(store, bundle, fake).resume(plan.batch_id, CREDS, GATE)
    assert result2.finished is True, result2.errors
    assert len(fake.uploads_by_name(name)) == 1  # 恢复采用既有文档，不重复上传
    assert all(st.status == UnitPublishStatus.ACTIVE for st in result2.units.values())


def test_chunk_write_response_lost_adopts_without_duplicate(tmp_path):
    """OBS-C-006：业务 chunk 新增响应丢失（远端已写入）→ 内容哈希对账采用，不重复新增。"""
    fake = FakeRagFlow()
    fake.delay_chunk_visibility_queue = [2]  # 该 chunk 对清单隐藏 2 次读
    bundle = _multi_image_bundle(n_units=3, images=3)
    _, svc = _make_lossy(fake, bundle, tmp_path, kind="chunk")
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    result = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    assert result.finished is True, result.errors
    doc_id = result.units["unit_single_01"].document_id
    contents = _business_contents(fake, doc_id)
    assert len(contents) == 3 and len(set(contents)) == 3


def test_chunk_write_response_lost_delayed_resume_adopts_without_duplicate(tmp_path):
    """OBS-C-006：业务 chunk 清单延迟超窗 → 保留意图停下；resume 对账采用，不重复新增。"""
    fake = FakeRagFlow()
    fake.delay_chunk_visibility_queue = [12]
    bundle = _multi_image_bundle(n_units=3, images=3)
    store, svc = _make_lossy(fake, bundle, tmp_path, kind="chunk")
    plan = svc.plan(bundle, DEMO_TARGET, "M")
    result1 = svc.apply(plan, _auth(plan, bundle), bundle, CREDS, GATE)
    assert result1.finished is False
    assert store.load(plan.batch_id).status == "unresolved"
    result2 = _svc_plain(store, bundle, fake).resume(plan.batch_id, CREDS, GATE)
    assert result2.finished is True, result2.errors
    doc_id = result2.units["unit_single_01"].document_id
    contents = _business_contents(fake, doc_id)
    assert len(contents) == 3 and len(set(contents)) == 3  # 现状会重复新增同一正文


# ------------------------------------------------- 探针独立读回核验（OBS-C-007）


def _probe_fixture():
    """手搓三 unit 全 ACTIVE 的读回核验夹具（不经网络；供 _verify_remote 注入异常）。"""
    from types import SimpleNamespace

    from brflow.knowledge.contracts import AssetRemoteState, UnitRemoteState
    from brflow.publish.payloads import build_unit_payload, payload_sha256

    bundle = _multi_image_bundle(n_units=3, images=3)
    bytes_of = {f"image_s{i:02d}": fictional_png_bytes(variant=0x30 + i - 1)
                for i in range(1, 4)}
    verified = {a.asset_id: f"https://mock.invalid/v1/document/image/img_{a.asset_id}"
                for a in bundle.assets}
    units_state = {}
    for unit in bundle.units:
        expected, _meta = build_unit_payload(unit, verified)
        units_state[unit.unit_id] = UnitRemoteState(
            unit_id=unit.unit_id, status=UnitPublishStatus.ACTIVE,
            document_id="doc1", chunk_id=f"chk_{unit.unit_id}",
            payload_sha256=payload_sha256(expected),
            assets={aid: AssetRemoteState(
                asset_id=aid, via="native_parse", carrier_document_id="doc1",
                image_id=f"img_{aid}", url=verified[aid], url_verified=True)
                for aid in unit.asset_refs})
    chunks = [{"id": "chk_frag_1", "content": "（虚构OCR）残片（无 image_id）",
               "available": False}]
    for unit in bundle.units:
        content, _meta = build_unit_payload(unit, verified)
        chunks.append({"id": f"chk_{unit.unit_id}", "content": content,
                       "available": True})
    images = {f"img_{aid}": data for aid, data in bytes_of.items()}
    docs = [{"id": "doc1", "name": single_document_name(bundle)}]
    result = SimpleNamespace(units=units_state)
    return bundle, result, docs, chunks, images


class _StubProbeClient:
    """``_verify_remote`` 单测替身：注入异常数据（无网络），实现其用到的只读面。"""

    def __init__(self, docs, chunks, images, retrievals=None):
        self._docs = docs
        self._chunks = chunks
        self._images = images
        self._retrievals = retrievals if retrievals is not None else [
            {"id": c["id"]} for c in chunks if c.get("available", True)]

    def list_documents(self, page_size=1000):
        return list(self._docs), len(self._docs)

    def list_chunks(self, doc_id):
        return list(self._chunks)

    def read_image(self, image_id):
        from brflow.adapters.ragflow import RagFlowApiError

        blob = self._images.get(image_id)
        if blob is None:
            raise RagFlowApiError("image not found（stub）")
        return blob, "image/png"

    def retrieve(self, query, document_ids, similarity_threshold=0.0):
        return list(self._retrievals)


def test_probe_verify_rejects_drifted_unit_content():
    """OBS-C-007：同 ID chunk 正文漂移 → 探针读回必须拒绝（不能只看 ID 被召回）。"""
    from brflow.publish import probe_single_doc

    bundle, result, docs, chunks, images = _probe_fixture()
    chunks[1]["content"] += "（漂移）"  # chunks[1] 是 unit1 的业务 chunk
    checks = probe_single_doc._verify_remote(
        _StubProbeClient(docs, chunks, images), result, bundle)
    by_name = {c["name"]: c for c in checks}
    assert by_name["unit_content:unit_single_01"]["ok"] is False
    assert by_name["unit_content:unit_single_02"]["ok"] is True
    assert not all(c["ok"] for c in checks)


def test_probe_verify_rejects_second_unit_image_mismatch():
    """OBS-C-007：第二单元图片字节与声明不符 → 必须拒绝（不得只核验首个 unit）。"""
    from brflow.publish import probe_single_doc

    bundle, result, docs, chunks, images = _probe_fixture()
    images["img_image_s02"] = fictional_png_bytes(variant=0x77)  # 与声明不符
    checks = probe_single_doc._verify_remote(
        _StubProbeClient(docs, chunks, images), result, bundle)
    by_name = {c["name"]: c for c in checks}
    assert by_name["image_chain:unit_single_02:image_s02"]["ok"] is False
    assert by_name["image_chain:unit_single_01:image_s01"]["ok"] is True
    assert not all(c["ok"] for c in checks)


def test_probe_repeat_snapshot_rejects_new_or_drifted_chunks():
    """OBS-C-007：重复检查必须比对有效 chunk 集合（同 ID 漂移或新增 chunk 都拒绝）。"""
    from brflow.publish import probe_single_doc

    bundle, _result, docs, chunks, images = _probe_fixture()
    client = _StubProbeClient(docs, chunks, images)
    name = single_document_name(bundle)
    before = probe_single_doc._effective_chunk_snapshot(client, name)
    assert before is not None and len(before) == 4  # 1 残片 + 3 业务
    drifted = _StubProbeClient(docs, [dict(c) for c in chunks], images)
    drifted._chunks[1]["content"] += "（漂移）"
    assert probe_single_doc._effective_chunk_snapshot(drifted, name) != before
    grown = _StubProbeClient(docs, [dict(c) for c in chunks], images)
    grown._chunks.append({"id": "chk_extra", "content": "重复正文", "available": True})
    assert probe_single_doc._effective_chunk_snapshot(grown, name) != before
    dupdocs = docs + [{"id": "doc2", "name": name}]
    assert probe_single_doc._effective_chunk_snapshot(
        _StubProbeClient(dupdocs, chunks, images), name) is None
