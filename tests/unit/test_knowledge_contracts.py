"""阶段0冻结契约的最小守护测试（M 维护；执行单 §14.3）。

v3 修订（M.md §R3，关闭"原地修改已授权 Bundle 仍通过校验"缺口）：
- bundle 及全部内容模型冻结：执行副本不可原地修改（正文/资产/版本/哈希）；
- 信任边界重算：verify_* 一律按当前内容重算业务哈希，不信任 bundle.business_sha256 字段
  （含 model_construct 绕过校验器的伪造路径）；
- verify_apply_inputs 统一入口：plan↔bundle↔authorization↔target 四方一致 +
  plan.batch_id == authorization.batch_id；
- PublicationGate 协议：批准状态有效性、当前内容哈希、受控身份与权限由 M 接线层
  在发布边界核验；bundle.approvals 只是编译时证据快照，不等于当前有效批准。

只验证契约本身可运行、样例有效、签名与不变量未被破坏；
编译/发布的行为测试归 B（test_delivery_b_*）与 C（test_delivery_c_*）。
"""
from __future__ import annotations

import inspect

import pytest
from pydantic import BaseModel, ValidationError

from brflow.errors import ContractError
from brflow.knowledge import contracts
from brflow.knowledge.contracts import (
    ApprovalRef,
    BatchAuthorization,
    BatchState,
    ObjectRef,
    PlanAction,
    PublishPlan,
    PublishTarget,
    BundleUnit,
    compile_bundle,
    compute_business_hash,
    is_asset_url_token,
    normalize_asset_rel_path,
    verify_apply_inputs,
    verify_authorization,
    verify_plan_matches_bundle,
)
from tests.unit.delivery_samples import (
    DEMO_TARGET,
    FAKE_PNG_SHA256,
    fictional_bundle,
    fictional_compile_inputs,
    fictional_unit_remote_state,
    mismatched_authorization_bundle,
)

_FROZEN_EXC = (ValidationError, TypeError, AttributeError)


def test_contract_version_frozen():
    assert contracts.CONTRACT_VERSION == "knowledge-contracts-v3"
    assert contracts.BUNDLE_SCHEMA_VERSION == "brflow-knowledge-v1"


def test_bundle_rejects_stale_contract_version():
    data = fictional_bundle().model_dump(mode="json")
    data["contract_version"] = "knowledge-contracts-v2"
    with pytest.raises((ContractError, ValidationError)):
        contracts.KnowledgeBundle.model_validate(data)


# ---------------------------------------------------------------------------
# 签名冻结
# ---------------------------------------------------------------------------


def test_compile_entry_signature_frozen():
    sig = inspect.signature(compile_bundle)
    assert list(sig.parameters) == ["inputs"]
    assert sig.return_annotation in ("KnowledgeBundle", contracts.KnowledgeBundle)
    # v3-R4：契约入口委托 B 的实现（已 READY）；样例输入必须产出合法 v3 bundle
    bundle = compile_bundle(fictional_compile_inputs())
    assert bundle.contract_version == contracts.CONTRACT_VERSION
    assert bundle.business_sha256 == compute_business_hash(bundle.units, bundle.assets)
    assert [p.position for p in bundle.units[0].parts] == sorted(
        p.position for p in bundle.units[0].parts)


def test_publish_service_protocol_members_frozen():
    for member in {"plan", "apply", "resume", "check", "__init__"}:
        assert hasattr(contracts.PublishService, member), member
    assert list(inspect.signature(contracts.PublishService.plan).parameters) == [
        "self", "bundle", "target", "operator"]
    assert list(inspect.signature(contracts.PublishService.apply).parameters) == [
        "self", "plan", "authorization", "bundle", "credentials", "gate"]
    assert list(inspect.signature(contracts.PublishService.resume).parameters) == [
        "self", "batch_id", "credentials", "gate"]
    assert list(inspect.signature(contracts.PublishService.check).parameters) == [
        "self", "batch_id"]


def test_publication_gate_protocol_frozen():
    assert hasattr(contracts.PublicationGate, "verify_publishable")
    assert list(inspect.signature(contracts.PublicationGate.verify_publishable).parameters) == [
        "self", "bundle", "operator"]


# ---------------------------------------------------------------------------
# 复核点2：来源网址不误拒；图片仍只能走占位符
# ---------------------------------------------------------------------------


def test_bundle_allows_source_urls_in_body():
    data = fictional_bundle().model_dump(mode="json")
    data["units"][1]["parts"][0]["body"] += "\n下载地址：https://demo.example.invalid/manual（源文原文）"
    data["units"][1]["body_text"] += "\n下载地址：https://demo.example.invalid/manual（源文原文）"
    rebuilt = contracts.KnowledgeBundle.model_validate(data)
    assert "https://demo.example.invalid/manual" in rebuilt.units[1].body_text


def test_bundle_still_rejects_unknown_asset_token():
    data = fictional_bundle().model_dump(mode="json")
    data["units"][0]["body_text"] = "图：{{asset_url:image_404}}"
    with pytest.raises((ContractError, ValidationError)):
        contracts.KnowledgeBundle.model_validate(data)


def test_bundle_rejects_markdown_image_with_raw_url():
    data = fictional_bundle().model_dump(mode="json")
    data["units"][0]["body_text"] = "![x](https://cdn.example.invalid/image_01.png)"
    with pytest.raises((ContractError, ValidationError)):
        contracts.KnowledgeBundle.model_validate(data)


# ---------------------------------------------------------------------------
# v3：执行副本冻结——原地修改正文/资产/版本/哈希一律拒绝
# ---------------------------------------------------------------------------


def test_bundle_frozen_against_in_place_body_edit():
    bundle = fictional_bundle()
    with pytest.raises(_FROZEN_EXC):
        bundle.units[0].body_text = "授权后原地篡改正文"


def test_bundle_frozen_against_in_place_asset_edit():
    bundle = fictional_bundle()
    with pytest.raises(_FROZEN_EXC):
        bundle.assets[0].sha256 = "0" * 64


def test_bundle_frozen_against_in_place_version_edit():
    bundle = fictional_bundle()
    with pytest.raises(_FROZEN_EXC):
        bundle.units[0].object_refs[0].version = 2


def test_bundle_frozen_against_in_place_hash_edit():
    bundle = fictional_bundle()
    with pytest.raises(_FROZEN_EXC):
        bundle.business_sha256 = "0" * 64


def test_plan_authorization_target_frozen():
    bundle = fictional_bundle()
    plan = _sample_plan(bundle)
    authz = _sample_authz(bundle)
    with pytest.raises(_FROZEN_EXC):
        plan.bundle_business_sha256 = "0" * 64
    with pytest.raises(_FROZEN_EXC):
        authz.bundle_business_sha256 = "0" * 64
    with pytest.raises(_FROZEN_EXC):
        DEMO_TARGET.dataset_id = "evil-ds"


# ---------------------------------------------------------------------------
# v3：信任边界重算——即使绕过冻结伪造哈希字段也按当前内容拒绝
# ---------------------------------------------------------------------------


def _forged_bundle_with_stale_hash():
    """model_construct 绕过校验器：内容已篡改、哈希字段保持旧值的伪造实例。"""
    bundle = fictional_bundle()
    tampered_unit = BundleUnit.model_construct(
        unit_id=bundle.units[0].unit_id, title=bundle.units[0].title,
        object_refs=list(bundle.units[0].object_refs),
        parts=list(bundle.units[0].parts),
        body_text="授权后被篡改的正文（伪造实例，哈希字段未重算）",
        applicability={}, access_labels=[], warnings=[],
        source_refs=[], asset_refs=list(bundle.units[0].asset_refs))
    return contracts.KnowledgeBundle.model_construct(
        schema_version=bundle.schema_version, contract_version=bundle.contract_version,
        compiler_strategy_version=bundle.compiler_strategy_version,
        task_id=bundle.task_id, source_sha256=bundle.source_sha256,
        compiled_at=bundle.compiled_at, business_sha256=bundle.business_sha256,
        units=[tampered_unit, bundle.units[1]],
        assets=list(bundle.assets), approvals=list(bundle.approvals))


def _sample_plan(bundle, target=DEMO_TARGET, batch_id="batch_demo_001"):
    return PublishPlan(
        batch_id=batch_id, bundle_business_sha256=bundle.business_sha256,
        target=target, operator="M", created_at="2026-10-30T10:00:00+08:00",
        actions=[PlanAction(seq=1, kind="write_unit_chunk",
                            unit_id=bundle.units[0].unit_id)])


def _sample_authz(bundle, target=DEMO_TARGET, batch_id="batch_demo_001"):
    return BatchAuthorization(
        batch_id=batch_id, bundle_business_sha256=bundle.business_sha256,
        target_fingerprint=target.fingerprint,
        granted_by="M", granted_at="2026-10-30T00:00:00+08:00")


def test_verify_functions_recompute_hash_not_field():
    """伪造实例（内容已变、哈希字段仍旧值）必须被信任边界拒绝。"""
    forged = _forged_bundle_with_stale_hash()
    assert forged.business_sha256 == fictional_bundle().business_sha256  # 字段仍旧值
    with pytest.raises(ContractError):
        verify_authorization(_sample_authz(fictional_bundle()), forged, DEMO_TARGET)
    with pytest.raises(ContractError):
        verify_plan_matches_bundle(_sample_plan(fictional_bundle()), forged)
    with pytest.raises(ContractError):
        verify_apply_inputs(_sample_plan(fictional_bundle()),
                            _sample_authz(fictional_bundle()), forged, DEMO_TARGET)


def test_verify_apply_inputs_full_pass_returns_recomputed_hash():
    bundle = fictional_bundle()
    got = verify_apply_inputs(_sample_plan(bundle), _sample_authz(bundle), bundle, DEMO_TARGET)
    assert got == bundle.business_sha256 == compute_business_hash(bundle.units, bundle.assets)


def test_verify_apply_inputs_batch_id_consistency():
    bundle = fictional_bundle()
    with pytest.raises(ContractError):
        verify_apply_inputs(_sample_plan(bundle, batch_id="batch_A"),
                            _sample_authz(bundle, batch_id="batch_B"),
                            bundle, DEMO_TARGET)


def test_verify_apply_inputs_plan_target_mismatch():
    bundle = fictional_bundle()
    other = DEMO_TARGET.model_copy(update={"dataset_id": "another-ds"})
    with pytest.raises(ContractError):
        verify_apply_inputs(_sample_plan(bundle, target=other),
                            _sample_authz(bundle), bundle, DEMO_TARGET)


def test_authorization_match_and_mismatch():
    bundle = fictional_bundle()
    authz = _sample_authz(bundle)
    verify_authorization(authz, bundle, DEMO_TARGET)  # 不抛即通过
    with pytest.raises(ContractError):
        verify_authorization(authz, mismatched_authorization_bundle(), DEMO_TARGET)
    other_target = DEMO_TARGET.model_copy(update={"dataset_id": "another-ds"})
    with pytest.raises(ContractError):
        verify_authorization(authz, bundle, other_target)


def test_verify_plan_matches_bundle_passes_and_rejects():
    bundle = fictional_bundle()
    verify_plan_matches_bundle(_sample_plan(bundle), bundle)  # 不抛即通过
    with pytest.raises(ContractError):
        verify_plan_matches_bundle(_sample_plan(bundle), mismatched_authorization_bundle())


# ---------------------------------------------------------------------------
# 复核点3：恢复输入持久化
# ---------------------------------------------------------------------------


def test_batch_state_carries_resume_inputs():
    bundle = fictional_bundle()
    authz = _sample_authz(bundle)
    state = BatchState(
        batch_id="batch_demo_001",
        bundle_business_sha256=bundle.business_sha256,
        target_fingerprint=DEMO_TARGET.fingerprint,
        operator="M",
        target=DEMO_TARGET,
        authorization=authz,
        bundle_ref="tasks/task_demo_001/knowledge.json",
        bundle_snapshot_sha256="deadbeef",
    )
    revived = BatchState.model_validate_json(state.model_dump_json())
    assert revived.target == DEMO_TARGET
    assert revived.authorization is not None
    assert revived.authorization.bundle_business_sha256 == bundle.business_sha256
    assert revived.bundle_ref == "tasks/task_demo_001/knowledge.json"
    assert revived.bundle_snapshot_sha256 == "deadbeef"
    revived.units["unit_demo_account_application"] = fictional_unit_remote_state(
        "unit_demo_account_application")
    assert "unit_demo_account_application" in revived.units


# ---------------------------------------------------------------------------
# 复核点4：批准证据快照（有效性核验归 PublicationGate/M 接线层，见 M.md §R3）
# ---------------------------------------------------------------------------


def test_bundle_requires_approval_evidence_for_every_object():
    bundle = fictional_bundle()
    assert bundle.approvals, "样例必须携带批准证据"
    covered = {(a.object_id, a.version) for a in bundle.approvals}
    for u in bundle.units:
        for r in u.object_refs:
            assert (r.object_id, r.version) in covered


def test_bundle_rejects_unapproved_object():
    data = fictional_bundle().model_dump(mode="json")
    data["units"][0]["object_refs"].append(
        {"object_id": "sec_demo_404", "version": 1, "otype": "section"})
    with pytest.raises((ContractError, ValidationError)):
        contracts.KnowledgeBundle.model_validate(data)


def test_approval_ref_carries_decision_evidence():
    ref = ApprovalRef(object_id="x", version=1, record_hash="h",
                      decided_by="reviewer-1", decided_at="2026-10-29T18:00:00+08:00")
    assert ref.decided_by == "reviewer-1"


# ---------------------------------------------------------------------------
# 复核点5：资产路径约定
# ---------------------------------------------------------------------------


def test_bundle_asset_rejects_bad_paths():
    for bad in ("C:\\data\\assets\\a.png", "/abs/a.png", "../a.png", "assets\\a.png", ""):
        data = fictional_bundle().model_dump(mode="json")
        data["assets"][0]["rel_path"] = bad
        with pytest.raises((ContractError, ValidationError)):
            contracts.KnowledgeBundle.model_validate(data)


def test_normalize_asset_rel_path():
    root = "C:\\data\\assets"
    assert normalize_asset_rel_path("C:\\data\\assets\\demo\\a.png", root) == "demo/a.png"
    assert normalize_asset_rel_path("demo/a.png", root) == "demo/a.png"
    with pytest.raises(ContractError):
        normalize_asset_rel_path("C:\\other\\a.png", root)
    with pytest.raises(ContractError):
        normalize_asset_rel_path("..\\a.png", root)


def test_normalize_asset_rel_path_relative_root_backslash():
    """相对数据根（工作台 bat 直启的默认形态 data\assets）下的存量落盘路径：
    _register_asset_file 存 str(dst) → Windows 相对反斜杠路径（用户实测缺陷
    2026-11-09：统一 MD 下载编译时"资产路径必须用正斜杠"）。规范化必须对
    相对路径同样成立：归一分隔符、剥离 assets_root 前缀为根相对 POSIX 名。"""
    root = "data\\assets"
    assert normalize_asset_rel_path("data\\assets\\img_x.png", root) == "img_x.png", \
        "存量反斜杠相对路径（用户实测形态）必须规范化"
    assert normalize_asset_rel_path("data/assets/img_x.png", root) == "img_x.png", \
        "正斜杠但带根前缀的相对路径必须剥前缀（否则发布侧二次拼接越界）"
    assert normalize_asset_rel_path("data\\assets\\demo\\a.png", root) == "demo/a.png", \
        "根下子目录相对路径同样剥前缀"
    assert normalize_asset_rel_path("img_x.png", root) == "img_x.png", \
        "纯根相对名原样通过"
    assert normalize_asset_rel_path("uploads\\img_x.png", root) == "uploads/img_x.png", \
        "不在根内的相对路径按原样 POSIX 化（既定相对语义）"
    with pytest.raises(ContractError):
        normalize_asset_rel_path("data\\assets\\..\\escape.png", root), \
            "分隔符归一后仍拒绝上跳"


# ---------------------------------------------------------------------------
# 样例与序列化不变量
# ---------------------------------------------------------------------------


def test_fictional_bundle_invariants():
    bundle = fictional_bundle()
    assert bundle.business_sha256 == compute_business_hash(bundle.units, bundle.assets)
    account = bundle.units[0]
    assert [p.position for p in account.parts] == [1, 2]
    assert len(account.parts) == 2
    assert account.asset_refs == ["image_01"]
    tokens = [w for w in account.body_text.split("{{") if w.startswith("asset_url:")]
    assert tokens and is_asset_url_token("{{" + tokens[0].split("}}")[0] + "}}")
    assert bundle.assets[0].sha256 == FAKE_PNG_SHA256
    assert bundle.assets[0].consistency == contracts.ConsistencyStatus.SOURCE_CONFLICT
    assert all(not u.asset_refs for u in bundle.units[1:])


def test_bundle_serialization_roundtrip():
    bundle = fictional_bundle()
    revived = contracts.KnowledgeBundle.model_validate_json(bundle.model_dump_json())
    assert revived.business_sha256 == bundle.business_sha256
    assert revived.model_dump(mode="json") == bundle.model_dump(mode="json")


def test_bundle_rejects_unknown_asset_ref():
    data = fictional_bundle().model_dump(mode="json")
    data["units"][0]["asset_refs"] = ["image_404"]
    with pytest.raises((ContractError, ValidationError)):
        contracts.KnowledgeBundle.model_validate(data)


def test_compile_inputs_sample_valid():
    inputs = fictional_compile_inputs()
    assert {o.object_id for o in inputs.objects} == {"sec_demo_001", "sec_demo_002"}
    assert inputs.approvals and len(inputs.approvals) == len(inputs.objects)
    assert inputs.assets_root, "样例必须提供资产根目录供相对化"
