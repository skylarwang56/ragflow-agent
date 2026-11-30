"""knowledge.json 快照（会话B；执行单 §8）。

边界：
- 快照是现有对象库的**固定派生物**（KnowledgeBundle 规范化 JSON + meta），
  不是第二套权威库；可变发布进度不写进快照（归发布侧 BatchStore）；
- 复用现有文件完成协议（``export/files.write_artifact``：preparing → 临时文件 →
  原子改名 → 回读校验 → ready，``recover_pending`` 恢复），登记为快照表新
  ``kind="knowledge"``，不建第二套协议、不改表结构；
- 不覆盖历史：每次快照写入独立 ``snap_<id>`` 子目录；
- 远端 URL 不入编译快照：图片在正文里只有 ``{{asset_url:<id>}}`` 占位，
  远端映射（document/chunk/image_id/已核验 URL）由发布侧 BatchState 记录；
- meta 如实记录大小与超长风险：``max_unit_chars`` 未声明时标
  ``threshold_undeclared``，不假装已有容量结论；
- 快照文件字节只由 bundle 决定（同一 bundle 可复现同一文件）；时间戳只记在
  快照表行（ts / manifest.generated_at），不进文件 meta。
"""
from __future__ import annotations

from pathlib import Path

from ..hashing import canonical_hash, canonical_json
from ..storage import ids
from ..util import utc_now_iso
from .contracts import KnowledgeBundle

SNAPSHOT_KIND = "knowledge"
SNAPSHOT_FILENAME = "knowledge.json"

# business_hash 覆盖的 manifest 字段（剔除 generated_at/filename/snapshot_id，
# 与导出快照"剔除时间戳后幂等比较"语义一致）
_BUSINESS_FIELDS = (
    "schema_version", "contract_version", "compiler_strategy_version",
    "task_id", "source_sha256", "business_sha256", "unit_count",
    "asset_count", "unit_sizes", "total_chars", "max_unit_chars", "size_risk",
)


def snapshot_manifest(
    bundle: KnowledgeBundle, *, max_unit_chars: int | None = None
) -> dict:
    """快照 meta：大小、版本与哈希记录（不含时间戳）。"""
    unit_sizes = {u.unit_id: len(u.body_text) for u in bundle.units}
    total = sum(unit_sizes.values())
    if max_unit_chars is None:
        size_risk = "threshold_undeclared"
    elif all(s <= max_unit_chars for s in unit_sizes.values()):
        size_risk = "within_threshold"
    else:  # 阈值在编译期已阻断，此分支为防御记录
        size_risk = "over_threshold"
    return {
        "kind": SNAPSHOT_KIND,
        "task_id": bundle.task_id,
        "schema_version": bundle.schema_version,
        "contract_version": bundle.contract_version,
        "compiler_strategy_version": bundle.compiler_strategy_version,
        "source_sha256": bundle.source_sha256,
        "business_sha256": bundle.business_sha256,
        "unit_count": len(bundle.units),
        "asset_count": len(bundle.assets),
        "unit_sizes": unit_sizes,
        "total_chars": total,
        "max_unit_chars": max_unit_chars,
        "size_risk": size_risk,
        "filename": SNAPSHOT_FILENAME,
    }


def snapshot_payload(
    bundle: KnowledgeBundle, *, max_unit_chars: int | None = None
) -> tuple[bytes, dict]:
    """规范化快照字节与 manifest：顶层即 bundle 字段（§3 示意结构）+ meta。"""
    manifest = snapshot_manifest(bundle, max_unit_chars=max_unit_chars)
    data = bundle.model_dump(mode="json")
    data["meta"] = manifest
    return canonical_json(data), manifest


def write_knowledge_snapshot(
    store,
    engine,
    bundle: KnowledgeBundle,
    operator: str,
    *,
    task_id: str | None = None,
    exports_dir=None,
    max_unit_chars: int | None = None,
    on_ready=None,
    crash_after: str | None = None,
) -> dict:
    """按现有文件完成协议写 knowledge.json，返回快照行（dict）。

    仅登记 kind="knowledge" 的导出快照与审计事件；不推进任务状态、不写任何
    批准记录（编译产物 ≠ 发布；发布走发布服务的 plan/apply + 批次授权）。
    ``crash_after`` 透传 ``write_artifact`` 的故障注入点，供恢复测试使用。
    """
    from ..audit.service import append_event
    from ..export.files import write_artifact

    task_id = task_id or bundle.task_id
    exports_dir = exports_dir if exports_dir is not None else store.settings.exports_dir
    payload, manifest = snapshot_payload(bundle, max_unit_chars=max_unit_chars)
    now = utc_now_iso()
    snapshot_id = ids.new_snapshot_id()
    manifest["snapshot_id"] = snapshot_id
    manifest["generated_at"] = now
    store.insert_snapshot({
        "id": snapshot_id, "kind": SNAPSHOT_KIND, "ts": now,
        "operator": operator, "task_id": task_id,
        "manifest": manifest, "manifest_hash": canonical_hash(manifest),
        "business_hash": canonical_hash({k: manifest[k] for k in _BUSINESS_FIELDS}),
        "prev_snapshot_id": None,
    })
    if on_ready is None:
        def on_ready(conn):  # noqa: F811 — 默认审计：编译产物登记（非发布事件）
            append_event(conn, actor=operator,
                         action="knowledge_snapshot_compiled",
                         entity_type="task", entity_id=task_id, task_id=task_id,
                         details={"snapshot_id": snapshot_id,
                                  "business_sha256": bundle.business_sha256,
                                  "unit_count": manifest["unit_count"],
                                  "publish": False})
    write_artifact(store, engine, snapshot_id, exports_dir, payload,
                   filename=SNAPSHOT_FILENAME, on_ready=on_ready,
                   crash_after=crash_after)
    snap = store.get_snapshot(snapshot_id)
    snap["artifact_root"] = str(Path(snap["artifact_root"]).as_posix())
    return snap
