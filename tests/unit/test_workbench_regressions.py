"""工作台本轮缺陷回归（OBS-M-013/014/017/018/019；R 会话专属测试）。

每一项先以揭露旧行为的永久测试定红，再做最小修复定绿；编号沿用监控登记。
边界依据：交接文档 OpenCode-P2-修复交接-2026-11-03.md §4（保持公开签名、
结果结构与 P1 语义；检查编辑不是正式批准；不能靠删除关系/图片/权限让测试通过）。
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import docxkit  # noqa: E402

from brflow.errors import (BrflowError, PermissionDeniedError,  # noqa: E402
                           StateTransitionError)
from brflow.models.enums import TaskStatus  # noqa: E402
from brflow.models.tasks import BuildTask  # noqa: E402
from brflow.export.docx import export_organized_docx  # noqa: E402
from brflow.pipeline.ingest import register_document  # noqa: E402
from brflow.pipeline.runner import run_task  # noqa: E402
from brflow.review.workbench import (  # noqa: E402
    apply_object_edit, merge_objects, split_object)

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def env(settings):
    from brflow.auth.service import load_identities
    from brflow.storage.db import make_engine
    from brflow.storage.repo import Store
    from brflow.storage.schema import upgrade_to_head

    settings.data_root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.db_url)
    upgrade_to_head(engine)
    store = Store(engine, settings)
    settings.identities_file.parent.mkdir(parents=True, exist_ok=True)
    seed = json.loads((ROOT / "config" / "identities.example.json").read_text(encoding="utf-8"))
    seed["users"] += [
        {"user_id": "limited", "roles": ["reviewer"], "allowed_labels": ["general"]}]
    settings.identities_file.write_text(json.dumps(seed, ensure_ascii=False), encoding="utf-8")
    return store, engine, settings, load_identities(settings.identities_file)


@pytest.fixture()
def task(env):
    store, engine, settings, registry = env
    src = docxkit.build_manual(store.settings.data_root.parent / "src_manual_reg.docx")
    doc_id = register_document(store, settings, src, fictional=True)
    store.create_task(BuildTask(task_id="t_reg", status=TaskStatus.NEW,
                                created_by="alice", document_ids=[doc_id]))
    run_task(store, engine, "t_reg", registry.actor("alice"))
    return store.get_task("t_reg")


def _obj_by_title(store, task, prefix):
    for oid, ver in task.scope["object_versions"].items():
        obj = store.get_object(oid, ver)
        if prefix in obj.title:
            return obj
    raise AssertionError(f"未找到标题含 {prefix!r} 的对象")


def _all_events(store) -> list[dict]:
    from sqlalchemy import text

    with store.engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT action, entity_id, entity_version FROM audit_events")).mappings().all()
    return [dict(r) for r in rows]


def _object_version_count(store) -> int:
    from sqlalchemy import text

    with store.engine.connect() as conn:
        return conn.execute(text("SELECT COUNT(*) FROM object_versions")).scalar()


def _scope_fingerprint(store, task_id: str) -> str:
    return json.dumps(store.get_task(task_id).scope, ensure_ascii=False, sort_keys=True)


def _install_stale_first_reads(monkeypatch, store, stale_task, stale_reads: int = 2) -> None:
    """可控交错：模拟“旧基准准备（外部读到旧 scope）→ 另一编辑先提交 → 旧操作
    尝试提交”。操作函数的外部预读（任务状态 + scope 基准检查）返回旧快照，
    CAS 事务内的重读返回真实（已变化）scope。确定性模拟，无 sleep、无真线程竞态。"""
    real_get_task = store.get_task
    calls = {"n": 0}

    def patched(task_id):
        calls["n"] += 1
        if calls["n"] <= stale_reads:
            return stale_task.model_copy(deep=True)
        return real_get_task(task_id)

    monkeypatch.setattr(store, "get_task", patched)


# ---------------------------------------------------------------------------
# OBS-M-017：流程版本与关系索引不同步，后续级联覆盖新正文（P1）
# ---------------------------------------------------------------------------

def test_process_edit_then_step_edit_keeps_new_flow_content(env, task):
    """流程正文/标题编辑 → 步骤编辑 → 读回与 Word 导出，新流程内容不回退。"""
    store, engine, settings, registry = env
    alice = registry.actor("alice")
    p1 = _obj_by_title(store, task, "受试者数据查询流程")
    s1 = _obj_by_title(store, task, "登录系统")
    renamed = "受试者数据查询流程（检查修订名）"

    flow_v2 = apply_object_edit(store, engine, alice, "t_reg", p1.object_id,
                                p1.version, title=renamed)
    # 两个版本索引必须同步（旧代码只更新 object_versions，relations 停留旧版本 → 红）
    scope_now = store.get_task("t_reg").scope
    assert scope_now["object_versions"][p1.object_id] == flow_v2.version
    assert scope_now["relations"][p1.object_id] == flow_v2.version

    # 后续步骤编辑触发流程级联：级联必须从当前流程版本重建，不复活旧标题/旧正文
    s1_v2 = apply_object_edit(store, engine, alice, "t_reg", s1.object_id,
                              s1.version, body="修订后的登录步骤正文（检查修订）。")
    scope2 = store.get_task("t_reg").scope
    flow_ver = scope2["relations"][p1.object_id]
    assert flow_ver == scope2["object_versions"][p1.object_id]  # 两索引一致
    flow_now = store.get_object(p1.object_id, flow_ver)
    assert flow_now.title == renamed  # 旧代码级联按旧关系版本复制旧标题 → 红
    rels = store.get_flow_relations(p1.object_id, flow_ver)
    assert [r.position for r in rels] == [1, 2, 3]  # 步骤与位置保留
    assert (s1.object_id, s1_v2.version) in [
        (r.step_object_id, r.step_version) for r in rels]

    # Word 导出（免批准通道）不回退到旧流程内容
    snap = export_organized_docx(store, engine, registry.actor("carol"), "t_reg")
    from docx import Document

    doc = Document(str(Path(settings.exports_dir) / snap["artifact_root"] / "整理文档.docx"))
    headings1 = [p.text for p in doc.paragraphs if p.style.name == "Heading 1"]
    assert renamed in headings1


# ---------------------------------------------------------------------------
# OBS-M-019：CAS 重新读取 scope，未重新核验请求基准（P2）
# ---------------------------------------------------------------------------

def test_split_with_stale_baseline_conflicts_controlled(env, task, monkeypatch):
    """旧基准拆分已准备 → 另一编辑先提交 → 旧操作尝试提交：必须受控冲突退出，
    不移除新版本、不留下悬空流程、无额外审计（旧代码把旧操作强套到新 scope → 红）。"""
    store, engine, settings, registry = env
    alice = registry.actor("alice")
    s1 = _obj_by_title(store, task, "登录系统")
    stale = store.get_task("t_reg")  # 基准准备时快照（s1 → v1）
    scope_before = _scope_fingerprint(store, "t_reg")
    versions_before = _object_version_count(store)
    events_before = [(e["action"], e["entity_id"]) for e in _all_events(store)]

    # 另一编辑先提交：s1 → v2（真实落库，含流程级联升版）
    s1_v2 = apply_object_edit(store, engine, alice, "t_reg", s1.object_id,
                              s1.version, title="并发修订后的登录系统")
    assert store.get_task("t_reg").scope["object_versions"][s1.object_id] == s1_v2.version
    versions_after_concurrent = _object_version_count(store)
    events_concurrent = [(e["action"], e["entity_id"]) for e in _all_events(store)]

    _install_stale_first_reads(monkeypatch, store, stale, stale_reads=2)
    with pytest.raises(StateTransitionError, match="版本冲突"):
        split_object(store, engine, alice, "t_reg", s1.object_id, s1.version,
                     head_title="拆分上（过期基准）", tail_title="拆分下（过期基准）",
                     body_head=s1.body[:10], body_tail=s1.body[10:],
                     head_image_refs=[])

    # 受控冲突：scope 与并发编辑后状态一致（s1 仍是 v2，未被移除），零额外写入
    assert store.get_task("t_reg").scope["object_versions"][s1.object_id] == s1_v2.version
    assert _object_version_count(store) == versions_after_concurrent  # 无拆分产物
    events_after = [(e["action"], e["entity_id"]) for e in _all_events(store)]
    assert events_after == events_concurrent  # 无额外审计（拆分事件随事务回滚）


def test_merge_with_stale_baseline_conflicts_controlled(env, task, monkeypatch):
    """旧基准合并已准备 → 另一编辑先提交 → 旧操作尝试提交：受控冲突，零写入。"""
    store, engine, settings, registry = env
    alice = registry.actor("alice")
    s1 = _obj_by_title(store, task, "登录系统")
    s3 = _obj_by_title(store, task, "查看结果列表")
    stale = store.get_task("t_reg")
    versions_before = _object_version_count(store)
    events_before = [(e["action"], e["entity_id"]) for e in _all_events(store)]

    s1_v2 = apply_object_edit(store, engine, alice, "t_reg", s1.object_id,
                              s1.version, title="并发修订后的登录系统")
    versions_after_concurrent = _object_version_count(store)
    events_concurrent = [(e["action"], e["entity_id"]) for e in _all_events(store)]

    _install_stale_first_reads(monkeypatch, store, stale, stale_reads=3)
    with pytest.raises(StateTransitionError, match="版本冲突"):
        merge_objects(store, engine, alice, "t_reg",
                      (s1.object_id, s1.version), (s3.object_id, s3.version),
                      title="过期基准合并（应被拒）")

    scope_after = store.get_task("t_reg").scope
    assert scope_after["object_versions"][s1.object_id] == s1_v2.version
    assert scope_after["object_versions"][s3.object_id] == s3.version  # 未被移除
    assert _object_version_count(store) == versions_after_concurrent  # 无合并产物
    assert [(e["action"], e["entity_id"]) for e in _all_events(store)] == events_concurrent


# ---------------------------------------------------------------------------
# OBS-M-013：重排未核验每个步骤资源（P1）
# ---------------------------------------------------------------------------

def _set_object_labels(store, engine, oid: str, ver: int, labels: list[str]) -> None:
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(text(
            "UPDATE object_versions SET access_labels=:l "
            "WHERE object_id=:o AND version=:v"),
            {"l": json.dumps(labels), "o": oid, "v": ver})


def _reseal_flow_hash(store, engine, flow_id: str, ver: int) -> None:
    """测试装置：按管线同口径重算并回写该流程版本的内容哈希，保持
    "已保存哈希 == 关系快照"的登记一致（等价一次关系修订的落库）。"""
    from sqlalchemy import text

    from brflow.hashing import canonical_hash, object_content_payload

    obj = store.get_object(flow_id, ver)
    rows = store.get_flow_relations(flow_id, ver)
    new_hash = canonical_hash(object_content_payload(
        obj, store.asset_hash_map(obj.image_refs),
        relation_snapshot=[r.model_dump() for r in rows]))
    with engine.begin() as conn:
        conn.execute(text(
            "UPDATE object_versions SET content_hash=:h "
            "WHERE object_id=:o AND version=:v"),
            {"h": new_hash, "o": flow_id, "v": ver})


def _set_step_conditions(store, engine, flow_id: str, flow_version: int,
                         step_object_id: str, conditions: dict) -> None:
    """测试装置：就地改写步骤引用条件后重封该版本内容哈希（统一基准关系
    校验 OBS-M-017 补充⑤以登记一致为放行前提）。"""
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(text(
            "UPDATE flow_steps SET conditions=:c WHERE flow_object_id=:f "
            "AND flow_version=:v AND step_object_id=:s"),
            {"c": json.dumps(conditions, ensure_ascii=False), "f": flow_id,
             "v": flow_version, "s": step_object_id})
    _reseal_flow_hash(store, engine, flow_id, flow_version)


def _rels_fingerprint(store, flow_id: str, flow_version: int):
    return [(r.step_object_id, r.step_version, r.position,
             json.dumps(r.conditions, sort_keys=True))
            for r in store.get_flow_relations(flow_id, flow_version)]


def test_reorder_restricted_step_denied_for_partial_reviewer(env, task):
    """可见流程引用受限步骤：知道完整步骤 ID 的部分权限 reviewer 被拒，
    版本/scope/审计零变化（旧代码只查流程级权限 → 红）。"""
    from brflow.review.workbench import reorder_flow_steps

    store, engine, settings, registry = env
    p1 = _obj_by_title(store, task, "受试者数据查询流程")
    s2 = _obj_by_title(store, task, "输入查询条件")
    _set_object_labels(store, engine, s2.object_id, s2.version, ["blinded_sim"])
    rels = store.get_flow_relations(p1.object_id, p1.version)
    new_order = [r.step_object_id for r in reversed(rels)]
    scope_before = _scope_fingerprint(store, "t_reg")
    events_before = [(e["action"], e["entity_id"]) for e in _all_events(store)]
    rels_before = _rels_fingerprint(store, p1.object_id, p1.version)

    with pytest.raises(PermissionDeniedError):
        reorder_flow_steps(store, engine, registry.actor("limited"), "t_reg",
                           p1.object_id, p1.version, new_order)

    # 版本/scope/审计零变化
    assert _scope_fingerprint(store, "t_reg") == scope_before
    assert store.get_object(p1.object_id, p1.version + 1) is None  # 未生成新流程版本
    assert _rels_fingerprint(store, p1.object_id, p1.version) == rels_before
    assert [(e["action"], e["entity_id"]) for e in _all_events(store)] == events_before


def test_reorder_full_permission_succeeds_and_keeps_conditions(env, task):
    """全权限者重排成功：新流程版本 + 条件保留（关闭回归的对照面）。"""
    from brflow.review.workbench import reorder_flow_steps

    store, engine, settings, registry = env
    p1 = _obj_by_title(store, task, "受试者数据查询流程")
    s2 = _obj_by_title(store, task, "输入查询条件")
    gate = {"gate": "乙（虚构条件）"}
    _set_step_conditions(store, engine, p1.object_id, p1.version,
                         s2.object_id, gate)
    rels = store.get_flow_relations(p1.object_id, p1.version)
    new_order = [r.step_object_id for r in reversed(rels)]

    flow_v2 = reorder_flow_steps(store, engine, registry.actor("bob"), "t_reg",
                                 p1.object_id, p1.version, new_order)
    scope = store.get_task("t_reg").scope
    assert scope["object_versions"][p1.object_id] == flow_v2.version
    assert scope["relations"][p1.object_id] == flow_v2.version
    rels2 = store.get_flow_relations(p1.object_id, flow_v2.version)
    assert [r.step_object_id for r in rels2] == new_order
    assert [r.position for r in rels2] == [1, 2, 3]
    assert next(r.conditions for r in rels2
                if r.step_object_id == s2.object_id) == gate  # 条件保留


def test_reorder_missing_step_version_denied(env, task):
    """流程引用的步骤版本无法解析 → 默认拒绝（旧代码不查步骤资源 → 红）。
    篡改引用后重封哈希（登记一致），使拒绝来自步骤解析而非关系校验。"""
    from sqlalchemy import text

    from brflow.review.workbench import reorder_flow_steps

    store, engine, settings, registry = env
    p1 = _obj_by_title(store, task, "受试者数据查询流程")
    s2 = _obj_by_title(store, task, "输入查询条件")
    with engine.begin() as conn:
        conn.execute(text(
            "UPDATE flow_steps SET step_version=99 WHERE flow_object_id=:f "
            "AND flow_version=:v AND step_object_id=:s"),
            {"f": p1.object_id, "v": p1.version, "s": s2.object_id})
    _reseal_flow_hash(store, engine, p1.object_id, p1.version)
    rels = store.get_flow_relations(p1.object_id, p1.version)
    new_order = [r.step_object_id for r in rels]
    scope_before = _scope_fingerprint(store, "t_reg")

    with pytest.raises(BrflowError, match="对象版本不存在"):
        reorder_flow_steps(store, engine, registry.actor("alice"), "t_reg",
                           p1.object_id, p1.version, new_order)
    assert _scope_fingerprint(store, "t_reg") == scope_before


# ---------------------------------------------------------------------------
# OBS-M-014：合并继承第一份标签，降低第二份限制（P1）
# ---------------------------------------------------------------------------

def test_merge_mixed_label_sets_rejected_both_directions(env, task):
    """general + blinded_sim 两个合并方向均拒绝（不生成扩大可见范围的对象），
    拒绝零写入（旧代码取第一份标签 → 红）。"""
    store, engine, settings, registry = env
    alice = registry.actor("alice")
    s1 = _obj_by_title(store, task, "登录系统")
    s2 = _obj_by_title(store, task, "输入查询条件")
    _set_object_labels(store, engine, s2.object_id, s2.version, ["blinded_sim"])
    scope_before = _scope_fingerprint(store, "t_reg")
    versions_before = _object_version_count(store)
    events_before = [(e["action"], e["entity_id"]) for e in _all_events(store)]

    with pytest.raises(BrflowError, match="权限标签"):
        merge_objects(store, engine, alice, "t_reg",
                      (s1.object_id, s1.version), (s2.object_id, s2.version),
                      title="混合标签合并（应被拒）")
    with pytest.raises(BrflowError, match="权限标签"):
        merge_objects(store, engine, alice, "t_reg",
                      (s2.object_id, s2.version), (s1.object_id, s1.version),
                      title="混合标签合并（反向，应被拒）")

    assert _scope_fingerprint(store, "t_reg") == scope_before
    assert _object_version_count(store) == versions_before
    assert [(e["action"], e["entity_id"]) for e in _all_events(store)] == events_before


# ---------------------------------------------------------------------------
# OBS-M-018：步骤合并丢弃后续流程关系条件（P1）
# ---------------------------------------------------------------------------

def test_merge_conflicting_flow_conditions_rejected(env, task):
    """同一流程内两目标步骤携带不同条件：合并不得静默丢约束，拒绝零写入
    （旧代码只保留第一次出现的条件 → 红）。"""
    store, engine, settings, registry = env
    alice = registry.actor("alice")
    p1 = _obj_by_title(store, task, "受试者数据查询流程")
    s1 = _obj_by_title(store, task, "登录系统")
    s3 = _obj_by_title(store, task, "查看结果列表")
    cond_a = {"gate": "甲（虚构条件）"}
    cond_b = {"gate": "乙（虚构条件）"}
    _set_step_conditions(store, engine, p1.object_id, p1.version, s1.object_id, cond_a)
    _set_step_conditions(store, engine, p1.object_id, p1.version, s3.object_id, cond_b)
    scope_before = _scope_fingerprint(store, "t_reg")
    versions_before = _object_version_count(store)
    rels_before = _rels_fingerprint(store, p1.object_id, p1.version)
    events_before = [(e["action"], e["entity_id"]) for e in _all_events(store)]

    with pytest.raises(BrflowError, match="条件"):
        merge_objects(store, engine, alice, "t_reg",
                      (s1.object_id, s1.version), (s3.object_id, s3.version),
                      title="条件冲突合并（应被拒）")

    assert _scope_fingerprint(store, "t_reg") == scope_before
    assert _object_version_count(store) == versions_before  # 无合并对象、无流程升版
    assert _rels_fingerprint(store, p1.object_id, p1.version) == rels_before  # 条件原样
    assert [(e["action"], e["entity_id"]) for e in _all_events(store)] == events_before


def test_merge_consistent_flow_conditions_coalesce_faithfully(env, task):
    """普通兼容合并（条件一致）保持可用：单一合并引用携带共同条件，位置紧凑。"""
    store, engine, settings, registry = env
    p1 = _obj_by_title(store, task, "受试者数据查询流程")
    s1 = _obj_by_title(store, task, "登录系统")
    s3 = _obj_by_title(store, task, "查看结果列表")
    cond = {"gate": "共同（虚构条件）"}
    _set_step_conditions(store, engine, p1.object_id, p1.version, s1.object_id, cond)
    _set_step_conditions(store, engine, p1.object_id, p1.version, s3.object_id, cond)

    merged = merge_objects(store, engine, registry.actor("alice"), "t_reg",
                           (s1.object_id, s1.version), (s3.object_id, s3.version),
                           title="同条件合并（可用）")
    scope = store.get_task("t_reg").scope
    assert scope["object_versions"][merged.object_id] == 1
    fv2 = scope["relations"][p1.object_id]
    assert fv2 == p1.version + 1
    rels2 = store.get_flow_relations(p1.object_id, fv2)
    refs = [(r.step_object_id, r.conditions) for r in rels2]
    assert (merged.object_id, cond) in refs  # 共同条件保真保留
    assert s1.object_id not in [r.step_object_id for r in rels2]
    assert s3.object_id not in [r.step_object_id for r in rels2]
    assert [r.position for r in rels2] == [1, 2]  # 位置紧凑


# ---------------------------------------------------------------------------
# 退回修复轮 R-2b（评审探针对应项）
# ---------------------------------------------------------------------------

def _force_legacy_scope(store, engine, task_id: str, flow_id: str,
                        stale_ver: int) -> dict:
    """把任务 scope 改写成"旧版代码遗留"状态：有效版本索引领先于关系索引。"""
    current = store.get_task(task_id).scope
    legacy = {**current,
              "relations": {**current["relations"], flow_id: stale_ver}}
    with engine.begin() as conn:
        assert store.update_scope_in_conn(
            conn, task_id, old_scope=current, new_scope=legacy,
            allowed_statuses={"pending_review"})
    return legacy


def test_merge_conflict_error_hides_conditions_of_invisible_flow(env, task):
    """（R-2b · OBS-M-018 补充）部分权限者合并可见步骤、条件冲突被拒时，
    错误消息不得泄露其无权查看流程的条件原文与流程 ID；拒绝与回滚保持。
    可见流程的操作者仍获得指名道姓的详情。"""
    store, engine, settings, registry = env
    p1 = _obj_by_title(store, task, "受试者数据查询流程")
    s1 = _obj_by_title(store, task, "登录系统")
    s3 = _obj_by_title(store, task, "查看结果列表")
    _set_object_labels(store, engine, p1.object_id, p1.version, ["blinded_sim"])
    _set_step_conditions(store, engine, p1.object_id, p1.version,
                         s1.object_id, {"gate": "SECRET_GATES"})
    _set_step_conditions(store, engine, p1.object_id, p1.version,
                         s3.object_id, {"gate": "SECRET_GATEB"})
    scope_before = _scope_fingerprint(store, "t_reg")

    with pytest.raises(BrflowError, match="已拒绝") as exc:
        merge_objects(store, engine, registry.actor("limited"), "t_reg",
                      (s1.object_id, s1.version), (s3.object_id, s3.version),
                      title="受限流程泄露检查")
    msg = str(exc.value)
    assert "SECRET_GATES" not in msg and "SECRET_GATEB" not in msg, msg
    assert p1.object_id not in msg, msg  # 不可见流程的 ID 一并隐藏
    assert _scope_fingerprint(store, "t_reg") == scope_before  # 回滚保持

    # 对照：能查看该流程的操作者获得完整详情（条件原文 + 流程 ID）
    with pytest.raises(BrflowError, match="SECRET_GATES") as exc2:
        merge_objects(store, engine, registry.actor("alice"), "t_reg",
                      (s1.object_id, s1.version), (s3.object_id, s3.version),
                      title="可见流程详情对照")
    assert "SECRET_GATEB" in str(exc2.value)
    assert p1.object_id in str(exc2.value)


def test_step_edit_on_legacy_scope_preserves_flow_content(env, task):
    """（R-2b · OBS-M-017 补充）存量任务索引不一致（旧版代码遗留：有效版本
    v2、关系索引停留 v1）时，步骤编辑的级联必须从当前有效版本重建流程，
    不把已保存的标题/正文回退成旧内容；级联后两索引收敛。"""
    store, engine, settings, registry = env
    alice = registry.actor("alice")
    p1 = _obj_by_title(store, task, "受试者数据查询流程")
    s1 = _obj_by_title(store, task, "登录系统")
    s2 = _obj_by_title(store, task, "输入查询条件")

    p2 = apply_object_edit(store, engine, alice, "t_reg", p1.object_id,
                           p1.version, title="存量修订标题", body="存量修订正文")
    assert store.get_task("t_reg").scope["relations"][p1.object_id] == p2.version
    _force_legacy_scope(store, engine, "t_reg", p1.object_id, p1.version)

    s1_v2 = apply_object_edit(store, engine, alice, "t_reg", s1.object_id,
                              s1.version, title="步骤新标题")
    scope = store.get_task("t_reg").scope
    cur_ver = scope["object_versions"][p1.object_id]
    assert cur_ver == scope["relations"][p1.object_id]  # 级联后两索引收敛
    p3 = store.get_object(p1.object_id, cur_ver)
    assert (p3.title, p3.body) == ("存量修订标题", "存量修订正文")  # 不回退
    rels = store.get_flow_relations(p1.object_id, cur_ver)
    refs = [(r.step_object_id, r.step_version) for r in rels]
    assert (s1.object_id, s1_v2.version) in refs
    assert (s2.object_id, s2.version) in refs
    assert [r.position for r in rels] == [1, 2, 3]


def test_step_edit_on_unconfirmable_flow_index_refuses(env, task):
    """（R-2b · OBS-M-017 补充）有效版本指向不存在的版本行（无法确认当前
    构成）→ 拒绝写入并提示修复，不按旧关系版本回退内容；拒绝零写入。"""
    store, engine, settings, registry = env
    alice = registry.actor("alice")
    p1 = _obj_by_title(store, task, "受试者数据查询流程")
    s1 = _obj_by_title(store, task, "登录系统")
    current = store.get_task("t_reg").scope
    legacy = {**current,
              "object_versions": {**current["object_versions"],
                                  p1.object_id: 99},
              "relations": {**current["relations"], p1.object_id: p1.version}}
    with engine.begin() as conn:
        store.update_scope_in_conn(conn, "t_reg", old_scope=current,
                                   new_scope=legacy,
                                   allowed_statuses={"pending_review"})
    scope_before = _scope_fingerprint(store, "t_reg")
    events_before = [(e["action"], e["entity_id"]) for e in _all_events(store)]

    with pytest.raises(BrflowError, match="索引不一致") as exc:
        apply_object_edit(store, engine, alice, "t_reg", s1.object_id,
                          s1.version, title="不应落库")
    msg = str(exc.value)
    assert "已拒绝本次写入" in msg and "转人工" in msg, msg
    assert _scope_fingerprint(store, "t_reg") == scope_before  # 零写入
    assert [(e["action"], e["entity_id"]) for e in _all_events(store)] == events_before


def test_step_edit_on_invisible_legacy_flow_refuses_generically(env, task):
    """（R-2b · OBS-M-017 补充）不可见流程的存量索引不一致：拒绝消息为通用
    错误，不回显流程 ID 与版本号（默认拒绝纪律在错误通道同样适用）。"""
    store, engine, settings, registry = env
    p1 = _obj_by_title(store, task, "受试者数据查询流程")
    s1 = _obj_by_title(store, task, "登录系统")
    _set_object_labels(store, engine, p1.object_id, p1.version, ["blinded_sim"])
    current = store.get_task("t_reg").scope
    legacy = {**current,
              "object_versions": {**current["object_versions"],
                                  p1.object_id: 99},
              "relations": {**current["relations"], p1.object_id: p1.version}}
    with engine.begin() as conn:
        store.update_scope_in_conn(conn, "t_reg", old_scope=current,
                                   new_scope=legacy,
                                   allowed_statuses={"pending_review"})
    scope_before = _scope_fingerprint(store, "t_reg")

    with pytest.raises(BrflowError, match="已拒绝本次写入") as exc:
        apply_object_edit(store, engine, registry.actor("limited"), "t_reg",
                          s1.object_id, s1.version, title="不应落库")
    msg = str(exc.value)
    assert p1.object_id not in msg, msg
    assert "99" not in msg.replace(str(s1.version), ""), msg  # 不回显版本号
    assert _scope_fingerprint(store, "t_reg") == scope_before


def test_concurrent_commit_unique_violation_maps_to_version_conflict(
        env, task, monkeypatch):
    """（R-2b · OBS-M-019 补充）另一编辑在本方外层读取之后、事务写入之前
    提交时，陈旧闭包的版本 INSERT 撞唯一约束——必须识别为受控版本冲突
    （StateTransitionError → 409），不得让 IntegrityError 冒泡成 500。"""
    store, engine, settings, registry = env
    alice = registry.actor("alice")
    s1 = _obj_by_title(store, task, "登录系统")
    read_task = store.get_task
    calls = {"n": 0}

    def interleaved_read(task_id):
        snapshot = read_task(task_id)
        calls["n"] += 1
        if calls["n"] == 3:  # _cas_commit 事务外重读：另一编辑恰在此前提交
            apply_object_edit(store, engine, alice, "t_reg", s1.object_id,
                              s1.version, title="并发赢家")
        return snapshot

    monkeypatch.setattr(store, "get_task", interleaved_read)
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(StateTransitionError, match="版本冲突"):
        try:
            apply_object_edit(store, engine, alice, "t_reg", s1.object_id,
                              s1.version, title="过期挑战者")
        except IntegrityError as raw:
            raise AssertionError(
                f"唯一约束冲突未转换为受控版本冲突（将冒泡成 500）：{raw}") from raw

    # 赢家保留、挑战者零落库（事务回滚）
    winner_ver = read_task("t_reg").scope["object_versions"][s1.object_id]
    assert winner_ver == s1.version + 1
    assert store.get_object(s1.object_id, winner_ver).title == "并发赢家"
    assert store.get_object(s1.object_id, winner_ver + 1) is None


def test_api_concurrent_edit_conflict_maps_to_409(env, task, monkeypatch):
    """（R-2b · OBS-M-019 补充，API 层）同一竞态窗口经 HTTP 接口必须返回 409
    （评审探针在旧实现下实测 500）；赢家内容保留。状态映射：app._status_for
    将 StateTransitionError 映射为 409（app.py:85-88）。"""
    from fastapi.testclient import TestClient

    from brflow.web.app import create_app

    store, engine, settings, registry = env
    s1 = _obj_by_title(store, task, "登录系统")
    read_task = store.get_task
    calls = {"n": 0}

    def interleaved_read(task_id):
        snapshot = read_task(task_id)
        calls["n"] += 1
        if calls["n"] == 3:  # PATCH 路由不预读任务：第 3 次即 _cas_commit 事务外重读
            apply_object_edit(store, engine, registry.actor("alice"), "t_reg",
                              s1.object_id, s1.version, title="并发赢家")
        return snapshot

    monkeypatch.setattr(store, "get_task", interleaved_read)
    settings.web_actor = "alice"
    with TestClient(create_app(store, registry, settings), base_url="http://127.0.0.1",
                    raise_server_exceptions=False) as client:
        resp = client.patch(f"/api/tasks/t_reg/objects/{s1.object_id}",
                            json={"base_version": s1.version, "title": "过期挑战者"})
    assert resp.status_code == 409, (resp.status_code, resp.text)
    winner_ver = read_task("t_reg").scope["object_versions"][s1.object_id]
    assert winner_ver == s1.version + 1
    assert store.get_object(s1.object_id, winner_ver).title == "并发赢家"


# ---------------------------------------------------------------------------
# 复审边界轮 R-3（评审 R2b-edge 探针对应项）
# ---------------------------------------------------------------------------

def _delete_flow_relations(store, engine, flow_id: str, ver: int) -> None:
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(text(
            "DELETE FROM flow_steps WHERE flow_object_id=:f AND flow_version=:v"),
            {"f": flow_id, "v": ver})


def _craft_unconfirmable_flow(env, task):
    """构造复审探针同款存量状态：有效版本 v2 有对象行但步骤关系行缺失、
    关系索引停留 v1（3 条步骤关系可读）。返回 (store, engine, registry, p1, s1, p2)。"""
    store, engine, settings, registry = env
    alice = registry.actor("alice")
    p1 = _obj_by_title(store, task, "受试者数据查询流程")
    s1 = _obj_by_title(store, task, "登录系统")
    p2 = apply_object_edit(store, engine, alice, "t_reg", p1.object_id,
                           p1.version, title="存量流程修订")
    _force_legacy_scope(store, engine, "t_reg", p1.object_id, p1.version)
    _delete_flow_relations(store, engine, p1.object_id, p2.version)
    return store, engine, registry, p1, s1, p2


def test_flow_revision_with_unconfirmable_relations_blocked(env, task):
    """（R-3 · OBS-M-017 补充②）有效版本缺少步骤关系时：步骤编辑按既有拒绝
    消息引导重提流程修订，但该重提也必须被拒——不生成零步骤关系的当前版本，
    引导人工处理；原 3 条步骤关系保持可读、两次拒绝均零写入。"""
    store, engine, registry, p1, s1, p2 = _craft_unconfirmable_flow(env, task)
    alice = registry.actor("alice")
    versions_before = _object_version_count(store)

    with pytest.raises(BrflowError, match="重新提交一次修订"):
        apply_object_edit(store, engine, alice, "t_reg", s1.object_id,
                          s1.version, title="步骤编辑")

    with pytest.raises(BrflowError, match="步骤关系"):
        apply_object_edit(store, engine, alice, "t_reg", p1.object_id,
                          p2.version, title="按旧提示重提修订")

    assert _object_version_count(store) == versions_before  # 两次拒绝均零写入
    cur = store.get_task("t_reg").scope["object_versions"][p1.object_id]
    assert cur == p2.version  # 未产生零步骤关系的新当前版本
    assert len(store.get_flow_relations(p1.object_id, p1.version)) == 3  # 原关系可读


def test_reorder_with_unconfirmable_relations_blocked(env, task):
    """（R-3 · OBS-M-017 补充②）同款存量状态下重排：空步骤集合不得生成
    零步骤关系的新当前版本，拒绝并引导人工处理。"""
    from brflow.review.workbench import reorder_flow_steps

    store, engine, registry, p1, _, p2 = _craft_unconfirmable_flow(env, task)
    versions_before = _object_version_count(store)

    with pytest.raises(BrflowError, match="步骤关系"):
        reorder_flow_steps(store, engine, registry.actor("alice"), "t_reg",
                           p1.object_id, p2.version, [])

    assert _object_version_count(store) == versions_before
    assert len(store.get_flow_relations(p1.object_id, p1.version)) == 3


def test_non_version_unique_integrity_error_not_converted(env, task, monkeypatch):
    """（R-3 · OBS-M-019 补充②）唯一约束转换只限 object_versions(object_id,
    version) 签名：flow_steps 等其他唯一约束违例原样抛出（接口层保持 500，
    真实缺陷不被误报成并发版本冲突），事务回滚零写入。"""
    from sqlalchemy.exc import IntegrityError

    store, engine, settings, registry = env
    p1 = _obj_by_title(store, task, "受试者数据查询流程")
    original_replace = store.replace_flow_relations_in_conn

    def write_duplicate_position(conn, flow_id, ver, steps):
        original_replace(conn, flow_id, ver, [*steps, steps[0]])

    monkeypatch.setattr(store, "replace_flow_relations_in_conn",
                        write_duplicate_position)
    scope_before = _scope_fingerprint(store, "t_reg")

    with pytest.raises(IntegrityError, match=r"flow_steps\.flow_object_id"):
        apply_object_edit(store, engine, registry.actor("alice"), "t_reg",
                          p1.object_id, p1.version, title="故障注入")

    assert _scope_fingerprint(store, "t_reg") == scope_before


# ---------------------------------------------------------------------------
# 兼容轮 R-4 与完整性轮 R-5（评审 R3-compat / R4-integrity 探针对应项）
# ---------------------------------------------------------------------------

def _craft_recorded_empty_flow(store, engine, task_id: str, flow):
    """以管线同口径（runner 对批次空步骤流程的记录形态）构造"已确认记录为空"
    的当前版本：新版本诞生时关系即为空，内容哈希按空关系快照计算，两索引
    同步指向该版本；不改写历史版本。返回新版本的 ObjectVersion。"""
    from brflow.hashing import canonical_hash, object_content_payload
    from brflow.models.objects import ObjectVersion

    empty_hash = canonical_hash(object_content_payload(
        flow, store.asset_hash_map(flow.image_refs), relation_snapshot=[]))
    nxt = ObjectVersion(**{**flow.model_dump(), "version": flow.version + 1})
    current = store.get_task(task_id).scope
    new_scope = {**current,
                 "object_versions": {**current["object_versions"],
                                     flow.object_id: nxt.version},
                 "relations": {**current["relations"],
                               flow.object_id: nxt.version}}
    with engine.begin() as conn:
        store.insert_object_in_conn(conn, nxt, empty_hash)
        assert store.update_scope_in_conn(
            conn, task_id, old_scope=current, new_scope=new_scope,
            allowed_statuses={"pending_review"})
    made = store.get_object(flow.object_id, nxt.version)
    # 构造自检：已保存哈希与空关系快照一致（"原本为空"可由哈希确证）
    assert store.get_object_hash(flow.object_id, nxt.version) == canonical_hash(
        object_content_payload(made, store.asset_hash_map(made.image_refs),
                               relation_snapshot=[]))
    return made


def test_recorded_empty_flow_allows_text_edit(env, task):
    """（R-4③/R-5④/R-6⑤ 修订）"已确认记录为空"（版本诞生时关系即为空、
    内容哈希按空关系快照计算——批次导入空步骤流程的记录口径）：标题/正文
    编辑必须可用，空关系随新版本保留；不受该编辑影响的空流程即使遗留索引
    不一致也不被级联触碰（不重定向、不拒绝），由其自身操作的基准校验自愈。"""
    store, engine, settings, registry = env
    alice = registry.actor("alice")
    p1 = _obj_by_title(store, task, "受试者数据查询流程")
    s1 = _obj_by_title(store, task, "登录系统")
    p2 = _craft_recorded_empty_flow(store, engine, "t_reg", p1)

    p3 = apply_object_edit(store, engine, alice, "t_reg", p1.object_id,
                           p2.version, title="空步骤流程改名")
    scope = store.get_task("t_reg").scope
    assert scope["object_versions"][p1.object_id] == p3.version
    assert scope["relations"][p1.object_id] == p3.version  # 两索引同步
    assert store.get_flow_relations(p1.object_id, p3.version) == []  # 空关系保留
    assert p3.title == "空步骤流程改名"

    p4 = apply_object_edit(store, engine, alice, "t_reg", p1.object_id,
                           p3.version, body="空步骤流程正文修订")
    assert store.get_flow_relations(p1.object_id, p4.version) == []  # 可重复编辑

    # 级联只更新受影响流程的索引（R-6 · 补充⑤）：空流程不受该步骤编辑影响，
    # 其遗留的索引不一致不被级联触碰（不重定向、不拒绝、不改写），
    # 步骤编辑照常生效。
    _force_legacy_scope(store, engine, "t_reg", p1.object_id, p3.version)
    s2 = apply_object_edit(store, engine, alice, "t_reg", s1.object_id,
                           s1.version, title="步骤编辑照常生效")
    scope = store.get_task("t_reg").scope
    assert scope["object_versions"][s1.object_id] == s2.version
    assert scope["object_versions"][p1.object_id] == p4.version
    assert scope["relations"][p1.object_id] == p3.version  # 级联未触碰不受影响流程

    # 遗留不一致由流程自身操作的基准校验自愈：已确认空 → 放行并同步两索引
    p5 = apply_object_edit(store, engine, alice, "t_reg", p1.object_id,
                           p4.version, body="空流程直接修订同步索引")
    scope = store.get_task("t_reg").scope
    assert scope["object_versions"][p1.object_id] == \
        scope["relations"][p1.object_id] == p5.version
    assert store.get_flow_relations(p1.object_id, p5.version) == []


def test_reorder_recorded_empty_flow_noop_allowed(env, task):
    """（R-4③/R-5④ 修订）已确认记录为空的流程允许空重排（R-3 前兼容行为，
    语义为无操作升版）；两索引同步、空关系保留。"""
    from brflow.review.workbench import reorder_flow_steps

    store, engine, settings, registry = env
    alice = registry.actor("alice")
    p1 = _obj_by_title(store, task, "受试者数据查询流程")
    p2 = _craft_recorded_empty_flow(store, engine, "t_reg", p1)

    v3 = reorder_flow_steps(store, engine, alice, "t_reg", p1.object_id,
                            p2.version, [])
    scope = store.get_task("t_reg").scope
    assert scope["object_versions"][p1.object_id] == v3.version
    assert scope["relations"][p1.object_id] == v3.version
    assert store.get_flow_relations(p1.object_id, v3.version) == []


def test_index_consistency_alone_cannot_confirm_empty(env, task):
    """（R-5 · OBS-M-017 补充④，评审 R4-integrity 探针同构）两索引一致只能
    证明它们指向同一版本，不能证明关系未丢失：基准版本哈希按原 3 条关系
    计算、关系行被损坏删除后，文本编辑与空重排都必须拒绝——不生成零步骤
    关系的新当前版本，零写入，已保存哈希不被触碰。"""
    from brflow.hashing import canonical_hash, object_content_payload
    from brflow.review.workbench import reorder_flow_steps

    store, engine, settings, registry = env
    alice = registry.actor("alice")
    flow = _obj_by_title(store, task, "受试者数据查询流程")
    scope = store.get_task("t_reg").scope
    assert scope["object_versions"][flow.object_id] == \
        scope["relations"][flow.object_id] == flow.version
    rels = store.get_flow_relations(flow.object_id, flow.version)
    assert len(rels) == 3
    assets = store.asset_hash_map(flow.image_refs)
    saved = store.get_object_hash(flow.object_id, flow.version)
    # "原本非空"可由哈希确证：与原 3 条关系一致、与空快照不同
    assert saved == canonical_hash(object_content_payload(
        flow, assets, relation_snapshot=[r.model_dump() for r in rels]))
    assert saved != canonical_hash(object_content_payload(flow, assets,
                                                          relation_snapshot=[]))
    _delete_flow_relations(store, engine, flow.object_id, flow.version)
    versions_before = _object_version_count(store)
    scope_before = _scope_fingerprint(store, "t_reg")

    with pytest.raises(BrflowError, match="步骤关系"):
        apply_object_edit(store, engine, alice, "t_reg", flow.object_id,
                          flow.version, title="损坏状态文本编辑")
    with pytest.raises(BrflowError, match="步骤关系"):
        reorder_flow_steps(store, engine, alice, "t_reg", flow.object_id,
                           flow.version, [])

    assert _object_version_count(store) == versions_before  # 两次拒绝零写入
    assert _scope_fingerprint(store, "t_reg") == scope_before
    assert store.get_object_hash(flow.object_id, flow.version) == saved


def test_hash_missing_blocks_unverifiable_relations(env, task):
    """（R-5④/R-6⑤ 统一判据）基准版本内容哈希缺失（登记损坏为空串）→ 无法
    验证关系完整性：关系在场（3 条）与关系为空同样拒绝写入（无法确认所读
    即所存）；哈希吻合的正常修订不受影响。文本编辑与重排同判据。"""
    from sqlalchemy import text

    from brflow.review.workbench import reorder_flow_steps

    store, engine, settings, registry = env
    alice = registry.actor("alice")
    flow = _obj_by_title(store, task, "受试者数据查询流程")

    # 对照：哈希吻合的正常修订放行，3 条关系完整拷贝
    ok = apply_object_edit(store, engine, alice, "t_reg", flow.object_id,
                           flow.version, title="哈希吻合正常修订")
    assert len(store.get_flow_relations(flow.object_id, ok.version)) == 3

    def _wipe_hash(oid: str, ver: int) -> None:
        with engine.begin() as conn:
            conn.execute(text(
                "UPDATE object_versions SET content_hash='' "
                "WHERE object_id=:o AND version=:v"), {"o": oid, "v": ver})

    # 关系在场 + 哈希缺失：无法验证在场关系即所存构成 → 拒绝
    _wipe_hash(flow.object_id, ok.version)
    versions_before = _object_version_count(store)
    scope_before = _scope_fingerprint(store, "t_reg")
    with pytest.raises(BrflowError, match="步骤关系"):
        apply_object_edit(store, engine, alice, "t_reg", flow.object_id,
                          ok.version, title="哈希缺失在场修订")
    with pytest.raises(BrflowError, match="步骤关系"):
        reorder_flow_steps(store, engine, alice, "t_reg", flow.object_id,
                           ok.version,
                           [r.step_object_id for r in
                            store.get_flow_relations(flow.object_id, ok.version)])

    # 关系为空 + 哈希缺失：无法确认"原本为空" → 同判据拒绝
    _delete_flow_relations(store, engine, flow.object_id, ok.version)
    with pytest.raises(BrflowError, match="步骤关系"):
        apply_object_edit(store, engine, alice, "t_reg", flow.object_id,
                          ok.version, title="哈希缺失空关系修订")

    assert _object_version_count(store) == versions_before  # 拒绝零写入
    assert _scope_fingerprint(store, "t_reg") == scope_before


# ---------------------------------------------------------------------------
# 完整性收口轮 R-6（总体评审探针对应项：部分关系缺失）
# ---------------------------------------------------------------------------

def _delete_flow_relation_at_position(store, engine, flow_id: str, ver: int,
                                      position: int) -> None:
    from sqlalchemy import text

    with engine.begin() as conn:
        result = conn.execute(text(
            "DELETE FROM flow_steps WHERE flow_object_id=:f AND flow_version=:v "
            "AND position=:p"), {"f": flow_id, "v": ver, "p": position})
        assert result.rowcount == 1


def test_cascade_refuses_partially_missing_base_relations(env, task):
    """（R-6 · OBS-M-017 补充⑤，总体评审探针 test_legacy_rebase_does_not_
    reseal_partially_missing_links 同构）级联不再把"查到关系行"当成"关系完整"：
    有效版本关系部分缺失（3 条剩 2 条）且与已保存哈希不符时，受影响流程的
    级联重建拒绝写入——不生成只剩部分关系、带新哈希的新当前版本，零写入。"""
    store, engine, settings, registry = env
    alice = registry.actor("alice")
    flow = _obj_by_title(store, task, "受试者数据查询流程")
    step = _obj_by_title(store, task, "登录系统")
    flow_v2 = apply_object_edit(store, engine, alice, "t_reg", flow.object_id,
                                flow.version, title="存量修订标题")
    _force_legacy_scope(store, engine, "t_reg", flow.object_id, flow.version)
    _delete_flow_relation_at_position(store, engine, flow.object_id,
                                      flow_v2.version, 3)
    assert len(store.get_flow_relations(flow.object_id, flow_v2.version)) == 2
    versions_before = _object_version_count(store)
    scope_before = _scope_fingerprint(store, "t_reg")

    with pytest.raises(BrflowError, match="重新提交一次修订"):
        apply_object_edit(store, engine, alice, "t_reg", step.object_id,
                          step.version, title="部分缺失状态步骤编辑")

    assert _object_version_count(store) == versions_before  # 拒绝零写入
    assert _scope_fingerprint(store, "t_reg") == scope_before
    # 残缺构成未被重新密封：关系索引仍指向流程 v1（未被级联重指/升版）
    assert store.get_task("t_reg").scope["relations"][flow.object_id] == flow.version


def test_direct_revision_refuses_partially_missing_relations(env, task):
    """（R-6 · OBS-M-017 补充⑤）索引一致、关系部分缺失（3 剩 2）且哈希不符：
    统一基准校验同时关闭一致索引下的部分丢失通道——文本编辑与重排都拒绝，
    不把残缺构成拷贝成带新哈希的新当前版本，零写入。"""
    from brflow.review.workbench import reorder_flow_steps

    store, engine, settings, registry = env
    alice = registry.actor("alice")
    flow = _obj_by_title(store, task, "受试者数据查询流程")
    _delete_flow_relation_at_position(store, engine, flow.object_id,
                                      flow.version, 3)
    surviving = [r.step_object_id
                 for r in store.get_flow_relations(flow.object_id, flow.version)]
    assert len(surviving) == 2
    versions_before = _object_version_count(store)
    scope_before = _scope_fingerprint(store, "t_reg")

    with pytest.raises(BrflowError, match="步骤关系"):
        apply_object_edit(store, engine, alice, "t_reg", flow.object_id,
                          flow.version, title="部分缺失文本编辑")
    with pytest.raises(BrflowError, match="步骤关系"):
        reorder_flow_steps(store, engine, alice, "t_reg", flow.object_id,
                           flow.version, surviving)

    assert _object_version_count(store) == versions_before
    assert _scope_fingerprint(store, "t_reg") == scope_before


# ---------------------------------------------------------------------------
# 完整性收口轮 R-7（评审 R-6 退回 P1：关系索引缺失不得绕过校验）
# ---------------------------------------------------------------------------

def test_missing_relation_index_does_not_bypass_hash_check(env, task):
    """（R-7 · OBS-M-017 补充⑥，评审探针 test_missing_relation_index_does_
    not_bypass_hash_check 同构）基准关系校验必经，不以关系索引在册为前提：
    流程已从对象版本索引解析为 PROCESS，就执行共用校验。索引缺失 + 关系
    部分缺失（3 剩 2）→ 编辑拒绝、零写入；对照：索引缺失但构成完整（哈希
    吻合）→ 放行，且 apply 顺带自愈关系索引。"""
    from sqlalchemy import text

    store, engine, settings, registry = env
    alice = registry.actor("alice")
    flow = _obj_by_title(store, task, "受试者数据查询流程")
    scope = task.scope
    rel_index = {k: v for k, v in scope["relations"].items()
                 if k != flow.object_id}
    with engine.begin() as conn:
        assert store.update_scope_in_conn(conn, task.task_id, old_scope=scope,
                                          new_scope={**scope,
                                                     "relations": rel_index},
                                          allowed_statuses={"pending_review"})
        result = conn.execute(text(
            "DELETE FROM flow_steps WHERE flow_object_id=:oid "
            "AND flow_version=:version AND position=3"),
            {"oid": flow.object_id, "version": flow.version})
        assert result.rowcount == 1
    before = (_scope_fingerprint(store, "t_reg"), _object_version_count(store))

    with pytest.raises(BrflowError, match="步骤关系"):
        apply_object_edit(store, engine, alice, "t_reg", flow.object_id,
                          flow.version, title="索引缺失残缺编辑")

    assert (_scope_fingerprint(store, "t_reg"),
            _object_version_count(store)) == before  # 拒绝零写入

    # 对照：索引缺失但构成完整（哈希吻合）→ 放行，并自愈关系索引
    flow2 = _obj_by_title(store, task, "数据导出流程")
    scope = store.get_task("t_reg").scope
    rel_index2 = {k: v for k, v in scope["relations"].items()
                  if k != flow2.object_id}
    with engine.begin() as conn:
        assert store.update_scope_in_conn(conn, task.task_id, old_scope=scope,
                                          new_scope={**scope,
                                                     "relations": rel_index2},
                                          allowed_statuses={"pending_review"})
    edited = apply_object_edit(store, engine, alice, "t_reg", flow2.object_id,
                               flow2.version, title="索引缺失完整编辑")
    scope = store.get_task("t_reg").scope
    assert scope["relations"][flow2.object_id] == edited.version  # 索引自愈
    assert scope["object_versions"][flow2.object_id] == edited.version
    assert len(store.get_flow_relations(flow2.object_id, edited.version)) == 2
