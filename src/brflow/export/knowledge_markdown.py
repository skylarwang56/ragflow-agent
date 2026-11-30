"""统一 Markdown 任务导出（P2 会话C；一任务一主 .md，计划 §6.1）。

复用既有文件完成协议（``export/files.write_artifact``：preparing → 临时 →
原子改名 → 回读校验 → ready + ``recover_pending`` 恢复），登记导出快照表
新 ``kind="knowledge_markdown"``，不建第二套协议、不改表结构。

边界：
- MD 内容由 ``brflow.knowledge.p2_serialization.serialize_markdown`` 唯一派生
  （可读正文 + 唯一规范 JSON 块，同快照）；本模块不拼装第二套正文；
- 前置校验（敏感键/本机绝对路径/围栏嵌套）发生在任何落库之前——校验拒绝
  不产生快照行、不产生目录（与 package 导出"先校验后落库"同一纪律）；
- 不覆盖历史：每次导出独立 ``snap_<id>`` 子目录；同 bundle 字节稳定；
- 下载交付（免批准语义）与发布（批准门槛）分开：本模块只登记导出物与审计
  事件（``publish=False``），不推进任务状态、不写批准记录；
- Word 兼容通道（``export/docx.py``）不受影响；不再生成每 Object 一份
  Word/JSON 散件（P2 格式已由用户确定，计划 §6.1）。
"""
from __future__ import annotations

from pathlib import Path

from ..hashing import canonical_hash
from ..storage import ids
from ..util import utc_now_iso
from ..knowledge.contracts import CheckDisposition, KnowledgeBundle
from ..knowledge.p2_serialization import serialize_markdown

MD_EXPORT_KIND = "knowledge_markdown"
MD_EXPORT_FILENAME = "knowledge.md"

# business_hash 覆盖的 manifest 字段（剔除 generated_at/filename/snapshot_id；
# payload_sha256 入列：处置注记变化是导出物业务身份的一部分）
_BUSINESS_FIELDS = (
    "kind", "task_id", "schema_version", "contract_version",
    "p2_contracts_version", "md_snapshot_version",
    "compiler_strategy_version", "source_sha256", "business_sha256",
    "payload_sha256", "unit_count", "asset_count", "disposition_count",
)


def markdown_export_manifest(
    bundle: KnowledgeBundle, *, dispositions: list[CheckDisposition] | None = None,
    payload_sha256: str = "",
) -> dict:
    """导出物 meta：大小、版本与哈希记录（不含时间戳）。"""
    from ..knowledge.p2_serialization import MD_SNAPSHOT_VERSION

    return {
        "kind": MD_EXPORT_KIND,
        "task_id": bundle.task_id,
        "schema_version": bundle.schema_version,
        "contract_version": bundle.contract_version,
        "p2_contracts_version": _p2_version(),
        "md_snapshot_version": MD_SNAPSHOT_VERSION,
        "compiler_strategy_version": bundle.compiler_strategy_version,
        "source_sha256": bundle.source_sha256,
        "business_sha256": bundle.business_sha256,
        "payload_sha256": payload_sha256,
        "unit_count": len(bundle.units),
        "asset_count": len(bundle.assets),
        "disposition_count": len(dispositions or []),
        "filename": MD_EXPORT_FILENAME,
    }


def _p2_version() -> str:
    from ..knowledge.contracts import P2_CONTRACTS_VERSION

    return P2_CONTRACTS_VERSION


def markdown_export_payload(
    bundle: KnowledgeBundle, *, dispositions: list[CheckDisposition] | None = None
) -> tuple[bytes, dict]:
    """统一 MD 字节与 manifest。序列化校验（安全/围栏）先于任何落库。"""
    text = serialize_markdown(bundle, dispositions=dispositions)
    from ..knowledge.p2_serialization import canonical_payload, payload_digest

    manifest = markdown_export_manifest(
        bundle, dispositions=dispositions,
        payload_sha256=payload_digest(canonical_payload(bundle, dispositions=dispositions)))
    return text.encode("utf-8"), manifest


def write_knowledge_markdown(
    store,
    engine,
    bundle: KnowledgeBundle,
    operator: str,
    *,
    task_id: str | None = None,
    exports_dir=None,
    dispositions: list[CheckDisposition] | None = None,
    on_ready=None,
    crash_after: str | None = None,
) -> dict:
    """按既有文件完成协议写统一 MD，返回快照行（dict）。

    仅登记 kind="knowledge_markdown" 导出快照与审计事件；不推进任务状态、
    不写任何批准记录（下载交付 ≠ 发布；发布走发布服务 plan/apply + 批次授权）。
    ``crash_after`` 透传 ``write_artifact`` 故障注入点，供恢复测试使用。
    """
    from ..audit.service import append_event
    from ..export.files import write_artifact

    payload, manifest = markdown_export_payload(bundle, dispositions=dispositions)
    task_id = task_id or bundle.task_id
    exports_dir = exports_dir if exports_dir is not None else store.settings.exports_dir
    now = utc_now_iso()
    snapshot_id = ids.new_snapshot_id()
    manifest["snapshot_id"] = snapshot_id
    manifest["generated_at"] = now
    store.insert_snapshot({
        "id": snapshot_id, "kind": MD_EXPORT_KIND, "ts": now,
        "operator": operator, "task_id": task_id,
        "manifest": manifest, "manifest_hash": canonical_hash(manifest),
        "business_hash": canonical_hash({k: manifest[k] for k in _BUSINESS_FIELDS}),
        "prev_snapshot_id": None,
    })
    if on_ready is None:
        def on_ready(conn):  # noqa: F811 — 默认审计：免批准下载交付登记（非发布事件）
            append_event(conn, actor=operator,
                         action="knowledge_markdown_exported",
                         entity_type="task", entity_id=task_id, task_id=task_id,
                         details={"snapshot_id": snapshot_id,
                                  "business_sha256": bundle.business_sha256,
                                  "payload_sha256": manifest["payload_sha256"],
                                  "unit_count": manifest["unit_count"],
                                  "publish": False})
    write_artifact(store, engine, snapshot_id, exports_dir, payload,
                   filename=MD_EXPORT_FILENAME, on_ready=on_ready,
                   crash_after=crash_after)
    snap = store.get_snapshot(snapshot_id)
    snap["artifact_root"] = str(Path(snap["artifact_root"]).as_posix())
    return snap


__all__ = [
    "MD_EXPORT_KIND",
    "MD_EXPORT_FILENAME",
    "markdown_export_manifest",
    "markdown_export_payload",
    "write_knowledge_markdown",
]
