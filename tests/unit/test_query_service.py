"""查询 Service 测试（计划 Task 16）：preview/formal 双态、版本锁定与选版消歧、
流程展开去重、完整性缺项、ACL 占位/拒绝。

环境复用 Task 11/12 的 env/_import 模式：真实跑通 demo / demo_conflicts 任务；
流程补充场景（含受限步骤的流程、含未批准步骤的流程）按 test_review_service 的
手工落库 + approve 服务模式构造（案例 G 的 demo_conflicts 数据无流程对象，
流程 P3 为测试补充——已在实现记录中注明）。

与计划测试代码的最小修正（数据形状冲突，均已在实现记录中注明）：
- mallory（未配置身份）在 registry.actor() 即抛 UnknownIdentityError（auth T6 实现），
  计划预期的 (PermissionDeniedError, VersionNotApprovedError) 不含该类型 → 改为
  pytest.raises(UnknownIdentityError)；
- 计划用 flow_p1_id 驱动 mallory 用例，本环境 blinded 场景无 demo 流程 → 任传
  库中流程 ID 等价（错误发生在身份解析，先于任何读取）。
"""
import json
from pathlib import Path

import pytest

from brflow.auth.service import load_identities
from brflow.errors import (AmbiguousVersionError, BrflowError,
                           PermissionDeniedError, UnknownIdentityError,
                           VersionNotApprovedError)
from brflow.hashing import canonical_hash, object_content_payload
from brflow.models.enums import ObjectType, ReviewState, TaskStatus
from brflow.models.objects import ObjectVersion
from brflow.models.relations import FlowStepRef
from brflow.models.tasks import BuildTask
from brflow.pipeline.runner import run_task
from brflow.query.service import query_flow, query_step
from brflow.review.service import approve
from brflow.storage import ids
from brflow.storage.db import make_engine
from brflow.storage.repo import Store
from brflow.storage.schema import upgrade_to_head

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"

P1_TITLE = "受试者数据查询流程（虚构）"
P2_TITLE = "数据导出流程（虚构）"
S2_TITLE = "输入查询条件（虚构）"


@pytest.fixture()
def env(settings, tmp_path):
    settings.data_root.mkdir(parents=True, exist_ok=True)  # 前序约定：测试建库先 mkdir data_root
    engine = make_engine(f"sqlite:///{settings.data_root / 'query.sqlite3'}")
    upgrade_to_head(engine)
    store = Store(engine, settings)
    seed = tmp_path / "identities.json"
    seed.write_text((Path(__file__).resolve().parents[2] / "config" / "identities.example.json").read_text(encoding="utf-8"), encoding="utf-8")
    registry = load_identities(seed)
    return store, engine, registry


def _import(store, payload_path: Path, assets_dir: Path) -> str:
    import hashlib

    from brflow.models.assets import Asset
    from brflow.models.documents import ImportedDocument
    from brflow.models.enums import AssetOrigin

    payload = json.loads(payload_path.read_text(encoding="utf-8"))
    doc_id = ids.new_doc_id()
    raw = payload_path.read_bytes()
    doc = ImportedDocument(doc_id=doc_id, filename=payload["document"]["filename"],
                           format=payload["document"]["format"], parse_payload=payload,
                           payload_sha256=hashlib.sha256(raw).hexdigest(), simulated=True)
    store.insert_document(doc)
    for img in payload["images"]:
        svg = assets_dir / img["asset_ref"]
        data = svg.read_bytes()
        store.insert_asset(Asset(asset_id="ast_" + img["asset_ref"].replace(".svg", "").replace("-", "_"),
                                 rel_path=str(svg), sha256=hashlib.sha256(data).hexdigest(),
                                 byte_size=len(data), origin=AssetOrigin.SIMULATED,
                                 access_labels=img.get("access_labels", ["general"])))
    return doc_id


def _run_to_pending(store, engine, registry, example: str, payload_name: str):
    doc_id = _import(store, EXAMPLES / example / payload_name, EXAMPLES / example / "assets")
    task_id = ids.new_task_id()
    store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    run_task(store, engine, task_id, registry.actor("alice"))
    return store.get_task(task_id)


def _approve_all(store, engine, registry, task):
    """批准任务范围内全部 pending_review 对象（demo 世界 → 任务 approved）。"""
    bob = registry.actor("bob")
    for oid, ver in task.scope["object_versions"].items():
        if store.get_object(oid, ver).review_state == ReviewState.PENDING_REVIEW:
            approve(store, engine, bob, oid, ver)


def _all_by_title(store, task, title: str) -> list[ObjectVersion]:
    out = []
    for oid, ver in task.scope["object_versions"].items():
        o = store.get_object(oid, ver)
        if o.title == title:
            out.append(o)
    return out


def _one(store, task, title: str, applicability=None) -> ObjectVersion:
    """按标题（可加 applicability 消歧，S6a/S6b 同名）唯一定位对象。"""
    matches = _all_by_title(store, task, title)
    if applicability is not None:
        matches = [o for o in matches if o.applicability == applicability]
    assert len(matches) == 1, (title, applicability, len(matches))
    return matches[0]


def _insert_step(store, title: str, body: str, access_labels: list[str],
                 state: ReviewState) -> ObjectVersion:
    v = ObjectVersion(object_id=ids.new_object_id(), version=1, otype=ObjectType.STEP,
                      title=title, body=body, image_refs=[], applicability={},
                      source_refs=[], access_labels=access_labels, review_state=state)
    store.insert_object(v, canonical_hash(object_content_payload(v, {})))
    return v


def _insert_flow(store, engine, registry, title: str, rel_specs: list[tuple],
                 access_labels: list[str] | None = None,
                 approve_flow: bool = True):
    """手工落流程对象（pending_review）+ 流程关系；approve_flow=True 时经 approve
    服务批准，False 时保留 pending_review（显式 flow_version 校验用）。

    rel_specs: [(step_object_id, step_version, position, conditions)]；
    content_hash 含关系快照（与 runner 的流程哈希口径一致）。
    """
    bob = registry.actor("bob")
    flow_id = ids.new_object_id()
    rels = [FlowStepRef(flow_object_id=flow_id, flow_version=1,
                        step_object_id=sid, step_version=ver, position=pos,
                        conditions=cond) for sid, ver, pos, cond in rel_specs]
    flow = ObjectVersion(object_id=flow_id, version=1, otype=ObjectType.PROCESS,
                         title=title, body="流程正文（虚构）", image_refs=[],
                         applicability={}, source_refs=[],
                         access_labels=access_labels or ["general"],
                         review_state=ReviewState.PENDING_REVIEW)
    payload = object_content_payload(flow, {}, relation_snapshot=[r.model_dump() for r in rels])
    store.insert_object(flow, canonical_hash(payload))
    store.replace_flow_relations(flow_id, 1, rels)
    if approve_flow:
        approve(store, engine, bob, flow_id, 1)
    return flow_id


def _revise_step_to_v2(store, oid: str, state: ReviewState) -> None:
    """同对象手工落 v2（模拟 draft edit 产物，同 test_review_service 模式）。"""
    v1 = store.get_object(oid, 1)
    v2 = ObjectVersion(object_id=oid, version=2, otype=v1.otype,
                       title=v1.title + "（修订）", body="修订正文（虚构）",
                       image_refs=[], applicability=v1.applicability, source_refs=[],
                       access_labels=v1.access_labels, review_state=state,
                       revision_of={"object_id": oid, "version": 1})
    store.insert_object(v2, canonical_hash(object_content_payload(v2, {})))


@pytest.fixture()
def env_approved_world(env):
    """demo 全链 approved 世界：S1–S4 + P1/P2 全部批准（案例 G 前置的对照世界）。"""
    store, engine, registry = env
    task = _run_to_pending(store, engine, registry, "demo", "parse_result_manual.json")
    _approve_all(store, engine, registry, task)
    return store, engine, registry, task


@pytest.fixture()
def env_flow_with_v2(env_approved_world):
    """案例 H：S2 出 v2（pending_review）后，流程 v1 关系仍锁定 S2 v1。"""
    store, engine, registry, task = env_approved_world
    s2 = _one(store, task, S2_TITLE)
    _revise_step_to_v2(store, s2.object_id, ReviewState.PENDING_REVIEW)
    return store, engine, registry, task, s2.object_id


@pytest.fixture()
def env_two_approved_versions(env_approved_world):
    """消歧场景：S2 v1/v2 均已批准且可见 → 不指定版本必须请求澄清。"""
    store, engine, registry, task = env_approved_world
    s2 = _one(store, task, S2_TITLE)
    _revise_step_to_v2(store, s2.object_id, ReviewState.PENDING_REVIEW)
    approve(store, engine, registry.actor("bob"), s2.object_id, 2)
    return store, engine, registry, task, s2.object_id


@pytest.fixture()
def env_pending_flow(env_approved_world):
    """未批准流程 P5（pending_review）引用已批准步骤——显式 flow_version 路径的
    复现环境（评审修复：显式版本同样必须过流程的批准+可见校验）。"""
    store, engine, registry, task = env_approved_world
    s2 = _one(store, task, S2_TITLE)
    p5_id = _insert_flow(
        store, engine, registry, "未发布流程（虚构）",
        [(s2.object_id, 1, 1, {"secret": "未批准流程的机密条件（虚构）"})],
        approve_flow=False)
    return store, engine, registry, task, p5_id, s2.object_id


@pytest.fixture()
def env_blinded_labels(env):
    """案例 G：demo_conflicts 世界，S5 及其资产标 blinded_sim（alice/bob 可见、
    carol 不可见）；补构造流程 P3（general）= S6a(pos1) + S5(pos2)，P3 已批准。"""
    store, engine, registry = env
    task = _run_to_pending(store, engine, registry, "demo_conflicts",
                           "parse_result_blinding.json")
    bob = registry.actor("bob")
    s5 = _one(store, task, "执行揭盲操作（虚构）")
    s6a = _one(store, task, "系统备份（虚构）", {"env": "A"})
    approve(store, engine, bob, s5.object_id, 1)   # 阻断 finding 只挡任务级推进，不挡对象批准
    approve(store, engine, bob, s6a.object_id, 1)
    p3_id = _insert_flow(store, engine, registry, "备份与揭盲流程（虚构）",
                         [(s6a.object_id, 1, 1, {}), (s5.object_id, 1, 2, {})])
    return store, engine, registry, task, p3_id, s5.object_id, s6a.object_id


@pytest.fixture()
def env_flow_with_unapproved_step(env_approved_world):
    """完整性场景：已批准流程 P4 引用未批准步骤 S9（可见）+ 已批准 S1。"""
    store, engine, registry, task = env_approved_world
    s1 = _one(store, task, "登录系统（虚构）")
    s9 = _insert_step(store, "参数确认（虚构）", "确认参数设置（虚构演示步骤）。",
                      ["general"], ReviewState.PENDING_REVIEW)
    p4_id = _insert_flow(store, engine, registry, "参数确认流程（虚构）",
                         [(s9.object_id, 1, 1, {}), (s1.object_id, 1, 2, {})])
    return store, engine, registry, task, p4_id, s9.object_id


# ---- 用例 1：流程有序展开 + 对象集合去重（案例 C：P2 共享步骤 S2 两位置） ----

def test_flow_ordered_full_and_dedup(env_approved_world):
    store, engine, registry, task = env_approved_world
    alice = registry.actor("alice")
    p1 = _one(store, task, P1_TITLE)
    p2 = _one(store, task, P2_TITLE)
    s1 = _one(store, task, "登录系统（虚构）")
    s2 = _one(store, task, S2_TITLE)
    s3 = _one(store, task, "查看结果列表（虚构）")
    s4 = _one(store, task, "选择导出格式（虚构）")

    r1 = query_flow(store, alice, p1.object_id)
    assert [o["position"] for o in r1["order"]] == [1, 2, 3]
    assert r1["complete"] is True and r1["missing"] == []
    assert r1["flow"]["object_id"] == p1.object_id and r1["flow"]["version"] == 1
    assert {k.split("@")[0] for k in r1["objects"]} == {s1.object_id, s2.object_id, s3.object_id}

    r2 = query_flow(store, alice, p2.object_id)
    assert [o["step_object_id"] for o in r2["order"]] == [s2.object_id, s4.object_id, s2.object_id]
    assert len(r2["objects"]) == 2  # 去重对象集合：S2、S4
    assert {k.split("@")[0] for k in r2["objects"]} == {s2.object_id, s4.object_id}
    # 同一步骤两位置各自保留 position/conditions（不因去重丢位）
    assert r2["order"][2]["conditions"] == {"note": "导出前复核查询条件（虚构）"}


# ---- 用例 2：单步聚焦 + related_flows（共享步骤合并视图载体；不展开全流程） ----

def test_step_focus_with_related_flows(env_approved_world):
    store, engine, registry, task = env_approved_world
    alice = registry.actor("alice")
    p1 = _one(store, task, P1_TITLE)
    p2 = _one(store, task, P2_TITLE)
    s2 = _one(store, task, S2_TITLE)

    r = query_step(store, alice, s2.object_id)
    assert r["object"]["object_id"] == s2.object_id
    assert r["object"]["version"] == 1
    assert r["object"]["images"]  # 配图（s2_query 资产 general）对 alice 可见
    assert {f["flow_id"] for f in r["related_flows"]} == {p1.object_id, p2.object_id}
    assert r["related_flows"][0]["position"] in (1, 2)  # 各流程自己的 position/conditions
    # 单步问题不无条件展开全流程：响应不含任何流程的步骤序列
    assert "order" not in r and "objects" not in r

    # --in-flow 给定 → 取该流程关系上的 position/conditions 作为前置
    r2 = query_step(store, alice, s2.object_id, in_flow=p1.object_id, flow_version=1)
    assert r2["in_flow"][0]["flow_id"] == p1.object_id
    assert r2["in_flow"][0]["position"] == 2 and r2["in_flow"][0]["conditions"] == {}
    # in_flow 不带 flow_version → 流程版本自动选择（恰一已批准版本）
    r3 = query_step(store, alice, s2.object_id, in_flow=p1.object_id)
    assert r3["in_flow"][0]["flow_version"] == 1


# ---- 用例 3：案例 H——修订出 v2 后，流程查询仍按关系快照锁定 v1 ----

def test_version_lock_after_revision(env_flow_with_v2):
    store, engine, registry, task, s2_id = env_flow_with_v2
    alice = registry.actor("alice")
    p1 = _one(store, task, P1_TITLE)

    r = query_flow(store, alice, p1.object_id, version=1)
    assert all(ref["step_version"] == 1 for ref in r["order"] if ref["step_object_id"] == s2_id)
    # 锁定的是 v1 内容：对象集合中 S2 载荷版本仍为 1（不取最新）
    s2_key = [k for k in r["objects"] if k.split("@")[0] == s2_id]
    assert s2_key == [f"{s2_id}@1"]
    # 默认选版同样只落在流程 v1 关系锁定的步骤版本上
    r_default = query_flow(store, alice, p1.object_id)
    assert all(ref["step_version"] == 1 for ref in r_default["order"]
               if ref["step_object_id"] == s2_id)
    # v2 未批准：直接检索 v2 → 明确拒绝
    with pytest.raises(VersionNotApprovedError):
        query_step(store, alice, s2_id, version=2)


# ---- 用例 4：案例 G——ACL 占位不泄漏 + 直接读取拒绝 + 未配置身份 ----

def test_acl_placeholder_and_denial(env_blinded_labels):
    store, engine, registry, task, p3_id, s5_id, s6a_id = env_blinded_labels
    carol = registry.actor("carol")  # 仅 general，无 blinded_sim

    r = query_flow(store, carol, p3_id)  # 展开中含受限步骤 S5
    masked = [o for o in r["order"] if o.get("placeholder")]
    assert masked and "object_id" not in masked[0] and "title" not in masked[0]
    assert masked[0]["note"] == "无权限（已过滤）"
    # 整个响应不出现受限步骤的 ID/标题（占位与缺项均不泄漏）
    dumped = json.dumps(r, ensure_ascii=False)
    assert s5_id not in dumped and "执行揭盲操作" not in dumped
    # 缺项清单：no_permission 不泄漏步骤 ID；明确提示流程可能不完整
    assert r["complete"] is False
    assert any(m["reason"] == "no_permission" and m["step_object_id"] is None
               for m in r["missing"])
    assert "流程可能不完整" in r["note"]
    # 可见步骤正常返回（S6a）
    assert [o["step_object_id"] for o in r["order"] if not o.get("placeholder")] == [s6a_id]

    with pytest.raises(PermissionDeniedError):
        query_step(store, carol, s5_id)  # 直接读取 → 拒绝
    with pytest.raises(UnknownIdentityError):  # 未配置身份（计划笔误修正，见模块 docstring）
        query_flow(store, registry.actor("mallory"), p3_id)

    # 对照：bob 具备 blinded_sim → S5 正常展开，流程完整
    bob = registry.actor("bob")
    r_bob = query_flow(store, bob, p3_id)
    assert not any(o.get("placeholder") for o in r_bob["order"])
    assert r_bob["complete"] is True
    r_step = query_step(store, bob, s5_id)
    assert r_step["object"]["object_id"] == s5_id


# ---- 用例 5：formal 对未发布（approved）内容返回空集 + 原因（P0 无发布通道；approved ≠ published） ----

def test_formal_empty_with_reason(env_approved_world):
    store, engine, registry, task = env_approved_world
    alice = registry.actor("alice")
    p1 = _one(store, task, P1_TITLE)
    s2 = _one(store, task, S2_TITLE)

    r = query_flow(store, alice, p1.object_id, mode="formal")
    assert r["results"] == [] and r["complete"] is False and "formal" in r["reason"]
    rs = query_step(store, alice, s2.object_id, mode="formal")
    assert rs["results"] == [] and "formal" in rs["reason"]


# ---- 用例 5b（PR-4）：formal 资源级过滤钩子（交付说明 §1.6） ----
# P1 无发布通道：以 store 直插 PUBLISHED 状态对象为测试桩，使资源级过滤可测；
# 发布通道落地属 P2，届时 formal 流程展开另行裁决（台账 Ruling）。

def _insert_published(store, title: str, access_labels: list[str],
                      otype: ObjectType = ObjectType.STEP) -> ObjectVersion:
    """测试桩：直插 PUBLISHED 状态对象（approve/runner 均不可达该状态）。"""
    v = ObjectVersion(object_id=ids.new_object_id(), version=1, otype=otype,
                      title=title, body="已发布正文（虚构）", image_refs=[],
                      applicability={}, source_refs=[], access_labels=access_labels,
                      review_state=ReviewState.PUBLISHED)
    store.insert_object(v, canonical_hash(object_content_payload(v, {})))
    return v


def test_formal_filters_published_by_acl(env_approved_world):
    """已发布但不可见 → 空集 + filtered_count（计数透明、证据过滤，同 findings ACL）。"""
    store, engine, registry, task = env_approved_world
    blind = _insert_published(store, "已发布揭盲步骤（虚构）", ["blinded_sim"])
    carol = registry.actor("carol")  # 仅 general，无 blinded_sim

    r = query_step(store, carol, blind.object_id, mode="formal")
    assert r["results"] == [] and r["filtered_count"] == 1
    assert r["complete"] is False and "reason" in r
    # 响应不出现受限对象的 ID/标题（调用方已知的 ID 不回显，标题正文零泄漏）
    dumped = json.dumps(r, ensure_ascii=False)
    assert blind.object_id not in dumped and "揭盲" not in dumped

    # 对照：bob 具备 blinded_sim → 单版本载荷
    r_bob = query_step(store, registry.actor("bob"), blind.object_id, mode="formal")
    assert r_bob["complete"] is True and len(r_bob["results"]) == 1
    assert r_bob["results"][0]["object_id"] == blind.object_id


def test_formal_returns_visible_published(env_approved_world):
    """已发布且可见 → 单版本载荷（对象级完整服务）。"""
    store, engine, registry, task = env_approved_world
    pub = _insert_published(store, "已发布公开步骤（虚构）", ["general"])
    carol = registry.actor("carol")

    r = query_step(store, carol, pub.object_id, mode="formal")
    assert r["complete"] is True and len(r["results"]) == 1
    payload = r["results"][0]
    assert payload["object_id"] == pub.object_id and payload["version"] == 1
    assert payload["title"] == "已发布公开步骤（虚构）" and payload["body"]
    assert "reason" not in r and "filtered_count" not in r


def test_formal_serves_only_published_not_approved(env_approved_world):
    """approved ≠ published：formal 只认 PUBLISHED（spec D8，防 approved 冒充）。"""
    store, engine, registry, task = env_approved_world
    s2 = _one(store, task, S2_TITLE)  # approved：preview 可检索，但未发布
    alice = registry.actor("alice")

    r_prev = query_step(store, alice, s2.object_id)  # 对照：preview 正常可读
    assert r_prev["object"]["object_id"] == s2.object_id

    # formal 空集+原因（不区分"不存在/未发布"，formal 不可探测对象存在性）
    r = query_step(store, alice, s2.object_id, mode="formal")
    assert r["results"] == [] and "reason" in r and "filtered_count" not in r
    r2 = query_step(store, alice, "obj_missing", mode="formal")
    assert r2["results"] == [] and "reason" in r2 and "filtered_count" not in r2


def test_formal_multiple_published_requires_clarification(env_approved_world):
    """多个已发布版本 → 请求澄清（AGENTS.md §4；候选已过可见性过滤）。"""
    store, engine, registry, task = env_approved_world
    v1 = _insert_published(store, "已发布步骤（虚构）", ["general"])
    v2 = ObjectVersion(object_id=v1.object_id, version=2, otype=v1.otype,
                       title=v1.title, body="已发布正文 v2（虚构）", image_refs=[],
                       applicability={}, source_refs=[], access_labels=["general"],
                       review_state=ReviewState.PUBLISHED)
    store.insert_object(v2, canonical_hash(object_content_payload(v2, {})))
    alice = registry.actor("alice")

    with pytest.raises(AmbiguousVersionError) as ei:
        query_step(store, alice, v1.object_id, mode="formal")
    assert {c["version"] for c in ei.value.candidates} == {1, 2}
    # 指定版本后可读取
    r = query_step(store, alice, v1.object_id, version=2, mode="formal")
    assert r["results"][0]["version"] == 2


def test_formal_flow_per_object_without_expansion(env_approved_world):
    """query_flow formal = 流程对象级视图：发布流程对象本身 → 单载荷；
    步骤展开（order/objects/完整性）属 P2，响应不含之。未发布 → 空集+原因。"""
    store, engine, registry, task = env_approved_world
    alice = registry.actor("alice")
    p1 = _one(store, task, P1_TITLE)  # approved 流程，未发布

    r0 = query_flow(store, alice, p1.object_id, mode="formal")
    assert r0["results"] == [] and "reason" in r0 and "filtered_count" not in r0

    pf = _insert_published(store, "已发布流程（虚构）", ["general"], otype=ObjectType.PROCESS)
    r = query_flow(store, alice, pf.object_id, mode="formal")
    assert r["complete"] is True and len(r["results"]) == 1
    assert r["results"][0]["otype"] == "process"
    assert "order" not in r and "objects" not in r


def test_flow_object_itself_invisible_denied(env_blinded_labels):
    """案例 G 补测（交付说明 §1.3）：流程对象自身整体不可见 → preview 直接拒绝，
    拒绝信息不泄漏流程标题/内容。"""
    store, engine, registry, task, p3_id, s5_id, s6a_id = env_blinded_labels
    carol = registry.actor("carol")
    blind_flow = _insert_flow(store, engine, registry, "整体受限流程（虚构）",
                              [(s6a_id, 1, 1, {})], access_labels=["blinded_sim"])
    with pytest.raises(PermissionDeniedError) as ei:
        query_flow(store, carol, blind_flow)
    assert blind_flow in str(ei.value) and "整体受限流程" not in str(ei.value)


# ---- 用例 6：多批准版本必须请求澄清，候选已过 ACL ----

def test_ambiguity_requires_clarification(env_two_approved_versions):
    store, engine, registry, task, s2_id = env_two_approved_versions
    alice = registry.actor("alice")

    with pytest.raises(AmbiguousVersionError) as ei:
        query_step(store, alice, s2_id)
    assert len(ei.value.candidates) == 2  # v1/v2 均已批准且可见
    assert {c["version"] for c in ei.value.candidates} == {1, 2}
    assert all("title" in c for c in ei.value.candidates)
    # 指定版本后可正常读取
    r = query_step(store, alice, s2_id, version=2)
    assert r["object"]["version"] == 2


# ---- 用例 7：含未批准步骤的流程 → complete=False + not_approved 缺项 ----

def test_incomplete_flow_flags_missing(env_flow_with_unapproved_step):
    store, engine, registry, task, p4_id, s9_id = env_flow_with_unapproved_step
    alice = registry.actor("alice")

    r = query_flow(store, alice, p4_id)
    assert r["complete"] is False
    m = [x for x in r["missing"] if x["reason"] == "not_approved"]
    assert m and m[0]["step_object_id"] == s9_id and m[0]["version"] == 1
    # 未批准内容不进入可检索对象集合（P0：approved 即已发布）
    assert all(k.split("@")[0] != s9_id for k in r["objects"])
    assert "流程可能不完整" in r["note"]


# ---- 评审修复：显式 flow_version 同样必须过流程的批准+可见校验 ----

def test_explicit_flow_version_still_requires_approval(env_pending_flow):
    store, engine, registry, task, p5_id, s2_id = env_pending_flow
    alice = registry.actor("alice")

    # 显式 flow_version ≠ 免检：未批准流程 → 拒绝（拒绝理由为"未批准"，
    # 与版本不存在/未引用措辞区分），未发布流程的关系条件不得泄漏
    with pytest.raises(VersionNotApprovedError) as ei:
        query_step(store, alice, s2_id, in_flow=p5_id, flow_version=1)
    assert "未批准" in str(ei.value)
    assert "机密条件" not in str(ei.value)
    # 自动选版路径同规则（既有行为，回归钉住）
    with pytest.raises(VersionNotApprovedError):
        query_step(store, alice, s2_id, in_flow=p5_id)
    # 版本不存在 → 单独措辞（"不存在"），不混为"未引用"
    with pytest.raises(VersionNotApprovedError) as ei2:
        query_step(store, alice, s2_id, in_flow=p5_id, flow_version=99)
    assert "不存在" in str(ei2.value) and "未引用" not in str(ei2.value)

    # 批准该流程后同一调用成功（重开路径不堵死），前置条件正常返回
    approve(store, engine, registry.actor("bob"), p5_id, 1)
    r = query_step(store, alice, s2_id, in_flow=p5_id, flow_version=1)
    assert r["in_flow"][0]["flow_id"] == p5_id
    assert r["in_flow"][0]["flow_version"] == 1
    assert r["in_flow"][0]["conditions"] == {"secret": "未批准流程的机密条件（虚构）"}


# ---- 建议改进：mode 参数 service 层兜底校验 ----

def test_invalid_mode_rejected(env_approved_world):
    store, engine, registry, task = env_approved_world
    alice = registry.actor("alice")
    p1 = _one(store, task, P1_TITLE)

    with pytest.raises(BrflowError, match="preview\\|formal"):
        query_flow(store, alice, p1.object_id, mode="auto")
    with pytest.raises(BrflowError, match="preview\\|formal"):
        query_step(store, alice, p1.object_id, mode="")
