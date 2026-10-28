"""P0 全量表定义（13 张表；日期一律 UTC ISO-8601 字符串）。

以 docs/superpowers/plans/2026-10-23-brflow-p0-implementation.md Task 3 列定义为准；
后续仓储/业务层按表名与列名消费，勿擅自改名。
"""
from sqlalchemy import (JSON, Boolean, Column, ForeignKey, Integer, MetaData,
                        String, Table, Text, UniqueConstraint)

metadata = MetaData()

knowledge_objects = Table(
    "knowledge_objects", metadata,
    Column("id", String, primary_key=True),
    Column("otype", String, nullable=False),
    Column("current_version", Integer, nullable=False, default=0),
)

object_versions = Table(
    "object_versions", metadata,
    Column("object_id", String, ForeignKey("knowledge_objects.id"), primary_key=True),
    Column("version", Integer, primary_key=True),
    Column("otype", String, nullable=False),
    Column("title", Text, nullable=False, default=""),
    Column("body", Text, nullable=False, default=""),
    Column("image_refs", JSON, nullable=False, default=list),
    Column("applicability", JSON, nullable=False, default=dict),
    Column("source_refs", JSON, nullable=False, default=list),
    Column("access_labels", JSON, nullable=False, default=list),
    Column("content_hash", String, nullable=False),
    Column("review_state", String, nullable=False, default="draft"),
    Column("revision_of", JSON, nullable=True),
    Column("created_in_task", String, nullable=True),
    Column("created_at", String, nullable=False),
    UniqueConstraint("object_id", "version", name="uq_object_version"),
)

flow_steps = Table(
    "flow_steps", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("flow_object_id", String, ForeignKey("knowledge_objects.id"), nullable=False),
    Column("flow_version", Integer, nullable=False),
    Column("step_object_id", String, ForeignKey("knowledge_objects.id"), nullable=False),
    Column("step_version", Integer, nullable=False),
    Column("position", Integer, nullable=False),
    Column("conditions", JSON, nullable=False, default=dict),
    UniqueConstraint("flow_object_id", "flow_version", "position", name="uq_flow_position"),
)

assets = Table(
    "assets", metadata,
    Column("id", String, primary_key=True),
    Column("kind", String, nullable=False, default="image"),
    Column("rel_path", String, nullable=False),
    Column("sha256", String, nullable=False),
    Column("byte_size", Integer, nullable=False),
    Column("origin", String, nullable=False),
    Column("source_ref", JSON, nullable=False, default=dict),
    Column("access_labels", JSON, nullable=False, default=list),
    Column("created_at", String, nullable=False),
)

vision_understandings = Table(
    "vision_understandings", metadata,
    Column("id", String, primary_key=True),
    Column("asset_id", String, ForeignKey("assets.id"), nullable=False),
    Column("task_id", String, nullable=False),
    Column("source_locator", JSON, nullable=False, default=dict),
    Column("context_ref", JSON, nullable=False, default=dict),
    Column("description", Text, nullable=False),
    Column("ocr_text", Text, nullable=True),
    Column("conflict_detected", Boolean, nullable=False, default=False),
    Column("adapter", String, nullable=False),
    Column("adapter_version", String, nullable=False),
    Column("created_at", String, nullable=False),
)

build_tasks = Table(
    "build_tasks", metadata,
    Column("id", String, primary_key=True),
    Column("status", String, nullable=False),
    Column("run_token", String, nullable=True),
    Column("generation", Integer, nullable=False, default=0),
    Column("checkpoint", JSON, nullable=True),
    # 阶段结果旁路存储（Task 11）：与 checkpoint 条件写同事务落库，
    # 供 resume 跳过已完成项后仍能取到解析载荷/草案等完整结果。
    Column("stage_results", JSON, nullable=False, default=dict),
    Column("input_fingerprint", String, nullable=False, default=""),
    Column("config_snapshot", JSON, nullable=False, default=dict),
    Column("document_ids", JSON, nullable=False, default=list),
    Column("scope", JSON, nullable=False, default=dict),
    Column("created_by", String, nullable=False),
    Column("created_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
)

review_records = Table(
    "review_records", metadata,
    Column("review_id", String, primary_key=True),
    Column("object_id", String, nullable=False),
    Column("version", Integer, nullable=False),
    Column("content_hash", String, nullable=False),
    Column("decision", String, nullable=False),
    Column("reviewer", String, nullable=False),
    Column("decided_at", String, nullable=False),
    Column("note", Text, nullable=False, default=""),
    UniqueConstraint("object_id", "version", "content_hash", "decision", name="uq_review_binding"),
)

findings = Table(
    "findings", metadata,
    Column("id", String, primary_key=True),
    Column("task_id", String, nullable=False),
    Column("kind", String, nullable=False),
    Column("severity", String, nullable=False),
    Column("subject_type", String, nullable=False),
    Column("subject_id", String, nullable=False),
    Column("subject_version", Integer, nullable=True),
    Column("subject_labels", JSON, nullable=True),
    Column("evidence", JSON, nullable=False, default=dict),
    Column("resolution", String, nullable=False, default="open"),
    Column("created_at", String, nullable=False),
    Column("resolved_at", String, nullable=True),
    Column("resolved_by", String, nullable=True),
)

audit_events = Table(
    "audit_events", metadata,
    Column("seq", Integer, primary_key=True, autoincrement=True),
    Column("event_id", String, nullable=False, unique=True),
    Column("ts", String, nullable=False),
    Column("actor", String, nullable=False),
    Column("action", String, nullable=False),
    Column("entity_type", String, nullable=False),
    Column("entity_id", String, nullable=False),
    Column("entity_version", Integer, nullable=True),
    Column("content_hash", String, nullable=True),
    Column("task_id", String, nullable=True),
    Column("details", JSON, nullable=False, default=dict),
    # R4（并发追加保护）：合法链中每个 hash 只能作为 prev 出现一次——并发第二个
    # 追加必然 IntegrityError（语句级中止），由 append_event 在同事务重读链头重试。
    Column("prev_hash", String, nullable=False, unique=True),
    Column("hash", String, nullable=False),
)

export_snapshots = Table(
    "export_snapshots", metadata,
    Column("id", String, primary_key=True),
    Column("kind", String, nullable=False),  # report | package
    Column("ts", String, nullable=False),
    Column("operator", String, nullable=False),
    Column("task_id", String, nullable=False),
    Column("manifest", JSON, nullable=False),
    Column("manifest_hash", String, nullable=False),
    Column("business_hash", String, nullable=False),  # 剔除 ts/operator/id 后的业务清单哈希，幂等比较用
    Column("prev_snapshot_id", String, nullable=True),
    Column("artifact_status", String, nullable=False, default="preparing"),
    Column("artifact_root", String, nullable=False, default=""),
    Column("expected_sha256", String, nullable=False, default=""),
    Column("error", Text, nullable=True),
)

export_attempts = Table(
    "export_attempts", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("task_id", String, nullable=False),
    Column("ts", String, nullable=False),
    Column("operator", String, nullable=False),
    Column("outcome", String, nullable=False),  # reused | created | failed
    Column("snapshot_id", String, nullable=True),
    Column("error", Text, nullable=True),
)

imported_documents = Table(
    "imported_documents", metadata,
    Column("id", String, primary_key=True),
    Column("filename", String, nullable=False),
    Column("format", String, nullable=False),
    Column("parse_payload", JSON, nullable=False),
    Column("payload_sha256", String, nullable=False),
    Column("simulated", Boolean, nullable=False, default=True),
    Column("source_label", String, nullable=False, default=""),
    Column("imported_at", String, nullable=False),
)

adapter_calls = Table(
    "adapter_calls", metadata,
    Column("id", String, primary_key=True),
    Column("task_id", String, nullable=False),
    Column("stage", String, nullable=False),
    Column("checkpoint_item_key", String, nullable=True),
    Column("adapter", String, nullable=False),
    Column("adapter_version", String, nullable=False),
    Column("model_identifier", String, nullable=True),
    Column("model_id_status", String, nullable=False, default="not_applicable"),
    Column("prompt_version", String, nullable=True),
    Column("input_fingerprint", String, nullable=False, default=""),
    Column("usage", JSON, nullable=False, default=dict),
    Column("duration_ms", Integer, nullable=False, default=0),
    Column("attempts", Integer, nullable=False, default=1),
    Column("status", String, nullable=False),
    Column("error", Text, nullable=True),
    Column("created_at", String, nullable=False),
)
