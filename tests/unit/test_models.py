import pytest

from brflow.models.actor import ActorContext
from brflow.models.enums import ObjectType, ReviewState, Role, TaskStatus
from brflow.models.objects import ObjectVersion
from brflow.models.relations import FlowStepRef
from brflow.models.review import Finding
from brflow.models.enums import FindingKind, FindingResolution, FindingSeverity
from brflow.hashing import canonical_hash, object_content_payload


def _version(**over):
    base = dict(
        object_id="obj_s1", version=1, otype=ObjectType.STEP, title="登录系统（虚构）",
        body="步骤正文", image_refs=["ast_1"], applicability={"env": "A"},
        source_refs=[], access_labels=["general"], review_state=ReviewState.DRAFT,
        revision_of=None, created_in_task=None,
    )
    base.update(over)
    return ObjectVersion(**base)


def test_content_payload_whitelist_excludes_state():
    v1 = _version(review_state=ReviewState.DRAFT)
    v2 = _version(review_state=ReviewState.APPROVED)
    payload = object_content_payload(v1, {"ast_1": "deadbeef"})
    assert object_content_payload(v2, {"ast_1": "deadbeef"}) == payload
    assert "review_state" not in payload and "content_hash" not in payload
    assert payload["image_assets"] == [{"asset_id": "ast_1", "sha256": "deadbeef"}]


def test_content_payload_changes_with_body_and_asset_hash():
    p1 = object_content_payload(_version(), {"ast_1": "a" * 64})
    p2 = object_content_payload(_version(body="改过的正文"), {"ast_1": "a" * 64})
    p3 = object_content_payload(_version(), {"ast_1": "b" * 64})
    assert len({canonical_hash(p1), canonical_hash(p2), canonical_hash(p3)}) == 3


def test_flow_relation_snapshot_in_hash():
    rel = [FlowStepRef(flow_object_id="obj_p1", flow_version=1, step_object_id="obj_s1",
                       step_version=1, position=1, conditions={}).model_dump()]
    p = object_content_payload(
        _version(object_id="obj_p1", otype=ObjectType.PROCESS), {}, relation_snapshot=rel)
    rel2 = [FlowStepRef(flow_object_id="obj_p1", flow_version=1, step_object_id="obj_s1",
                        step_version=2, position=1, conditions={}).model_dump()]
    p2 = object_content_payload(
        _version(object_id="obj_p1", otype=ObjectType.PROCESS), {}, relation_snapshot=rel2)
    assert canonical_hash(p) != canonical_hash(p2)


def test_enums_reserved_states_exist_but_unused():
    assert TaskStatus.PUBLISHING.value == "publishing"  # P2+ 预留
    assert TaskStatus.PUBLISHED.value == "published"


def test_finding_defaults_open():
    f = Finding(finding_id="fnd_1", task_id="task_1", kind=FindingKind.OCR_VISION_CONFLICT,
                severity=FindingSeverity.BLOCKING, subject_type="asset", subject_id="ast_x",
                subject_version=None, evidence={})
    assert f.resolution == FindingResolution.OPEN


def test_actor_context():
    a = ActorContext(user_id="alice", roles=[Role.ADMIN], allowed_labels=["general"])
    assert a.roles[0] == Role.ADMIN
