"""迁移库检查（计划 Task 18）。

P0 ``--check`` 核心语义为**迁移版本检查**（head 读取失败 / 未初始化 / 落后 /
一致）。P1 PR-6 增 ``--full`` 全量逻辑复核（交付说明 §1.1 收敛项）：逐对象按
内容白名单重算 content_hash 与存储值比对；默认 ``--check`` 维持快检，不破坏
既有契约。"SQLite 自测，不代表 MySQL 兼容"的声明由 CLI 呈现层附加。
"""
import sqlalchemy as sa
from sqlalchemy.exc import OperationalError

from ..hashing import canonical_hash, object_content_payload
from ..models.objects import ObjectVersion
from ..models.relations import FlowStepRef
from ..storage.schema import current_revision, head_revision
from ..storage.tables import assets, flow_steps, object_versions

_UNINITIALIZED_TABLE = "库未初始化（缺少迁移版本表）：请先运行 brflow init"
_UNINITIALIZED_ROW = "库未初始化（无迁移版本记录）：请先运行 brflow init"


def migrate_check(engine) -> dict:
    """迁移版本检查，返回 ``{ok, current, head, mismatch_reason}``：

    - head 读取失败（迁移脚本目录缺失/损坏等）→ ok=False + "head 读取失败"
      （PR-5 设防：诊断边界自身不抛，doctor/migrate-db 渲染层按失败项呈现）；
    - 库未初始化（无 alembic_version 表或无版本记录）→ ok=False + init 提示
      （复用 T17 open_store/upgrade_store 的守卫语义文案）；
    - 版本落后（current != head）→ ok=False，指名 current 与 head；
    - 一致 → ok=True，mismatch_reason=None。
    """
    try:
        head = head_revision()
    except Exception as exc:  # 诊断边界：坏安装/坏脚本目录不得裸崩（交付说明 §1.7）
        return {"ok": False, "current": None, "head": None,
                "mismatch_reason": f"迁移版本：head 读取失败（{exc}）"}
    try:
        current = current_revision(engine)
    except OperationalError:
        return {"ok": False, "current": None, "head": head,
                "mismatch_reason": _UNINITIALIZED_TABLE}
    if current is None:
        return {"ok": False, "current": None, "head": head,
                "mismatch_reason": _UNINITIALIZED_ROW}
    if current != head:
        return {"ok": False, "current": current, "head": head,
                "mismatch_reason": (f"库结构版本落后（当前 {current}，代码需要 {head}）："
                                    "请运行 brflow db upgrade")}
    return {"ok": True, "current": current, "head": head, "mismatch_reason": None}


def full_object_hash_check(engine) -> dict:
    """全量逻辑复核（PR-6）：逐对象重算 content_hash 并与存储值比对。

    口径与 runner/revision 一致（object_content_payload）：图片引用落为登记的
    资产哈希（assets.sha256，不重读文件——本检查复核"对象逻辑内容 ↔ 存储哈希"
    一致性，资产文件级完整性属备份/快照职责）；仅流程对象计入关系快照，快照
    主判据按 position 排序（与 revise_flow 读路径同序）。OBS-M-017 剩余 P2
    （M 2026-11-05）起与写入侧共用完整性判据对齐：position 序不吻合时按持久
    化插入序（flow_steps.id，runner 旧口径的数组序）以**同一已保存哈希**复核，
    两口径均不吻合才计入 mismatches；仅插入序吻合的存量行计入
    legacy_order_verified（如实披露，不改写历史哈希）。只读、不修复；不一致时
    指名 (object_id, version)，不猜测原因。大库耗时与对象数线性（全表重算），
    性能注记见版本文档。
    """
    with engine.connect() as conn:
        asset_hashes = dict(conn.execute(
            sa.select(assets.c.id, assets.c.sha256)).all())
        rel_rows = conn.execute(sa.select(
            flow_steps.c.id, flow_steps.c.flow_object_id, flow_steps.c.flow_version,
            flow_steps.c.step_object_id, flow_steps.c.step_version,
            flow_steps.c.position, flow_steps.c.conditions,
        ).order_by(flow_steps.c.position)).mappings().all()
        obj_rows = conn.execute(sa.select(object_versions)).mappings().all()

    rows_by_key: dict[tuple[str, int], list] = {}
    for r in rel_rows:
        rows_by_key.setdefault((r["flow_object_id"], r["flow_version"]),
                               []).append(r)

    def _snapshot(rows, key_fn):
        return [FlowStepRef(flow_object_id=rows[0]["flow_object_id"],
                            flow_version=rows[0]["flow_version"],
                            step_object_id=r["step_object_id"],
                            step_version=r["step_version"],
                            position=r["position"],
                            conditions=r["conditions"]).model_dump()
                for r in sorted(rows, key=key_fn)]

    snapshots: dict[tuple[str, int], list[dict]] = {
        k: _snapshot(rows, lambda r: r["position"])
        for k, rows in rows_by_key.items()}
    legacy_snapshots: dict[tuple[str, int], list[dict]] = {
        k: _snapshot(rows, lambda r: r["id"])
        for k, rows in rows_by_key.items()}

    mismatches: list[dict] = []
    legacy_order_verified: list[dict] = []
    for row in obj_rows:
        v = ObjectVersion(
            object_id=row["object_id"], version=row["version"], otype=row["otype"],
            title=row["title"], body=row["body"], image_refs=row["image_refs"],
            applicability=row["applicability"], source_refs=row["source_refs"],
            access_labels=row["access_labels"], review_state=row["review_state"],
            revision_of=row["revision_of"])
        is_process = v.otype.value == "process"
        relation = (snapshots.get((v.object_id, v.version))
                    if is_process else None)
        payload = object_content_payload(v, asset_hashes,
                                         relation_snapshot=relation)
        if canonical_hash(payload) == row["content_hash"]:
            continue
        legacy_ok = False
        if is_process:
            legacy_relation = legacy_snapshots.get((v.object_id, v.version))
            if legacy_relation is not None and legacy_relation != relation:
                legacy_ok = canonical_hash(object_content_payload(
                    v, asset_hashes,
                    relation_snapshot=legacy_relation)) == row["content_hash"]
        if legacy_ok:
            legacy_order_verified.append(
                {"object_id": v.object_id, "version": v.version})
        else:
            mismatches.append({"object_id": v.object_id, "version": v.version})
    return {"ok": not mismatches, "checked": len(obj_rows),
            "mismatches": mismatches,
            "legacy_order_verified": legacy_order_verified}
