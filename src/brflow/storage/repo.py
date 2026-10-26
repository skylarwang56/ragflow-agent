"""仓储层唯一 SQLAlchemy 实现（接口 Protocol 见 brflow.repositories.base）。

每个公开方法在独立的连接/事务内完成并返回 Pydantic 模型；状态推进类方法
（try_acquire_task / commit_as_executor）以条件 UPDATE + rowcount 判定结果，
保证 run_token 不匹配或状态漂移时拒绝写入。
"""
from sqlalchemy import bindparam, text
from sqlalchemy.engine import Engine

from ..models.assets import Asset, VisionUnderstanding
from ..models.documents import ImportedDocument
from ..models.objects import ObjectVersion
from ..models.relations import FlowStepRef
from ..models.review import Finding, ReviewRecord
from ..models.tasks import AdapterCall, BuildTask, Checkpoint
from ..util import utc_now_iso
from . import ids
from .tables import (adapter_calls, assets, build_tasks, export_attempts,
                     export_snapshots, findings, flow_steps, imported_documents,
                     knowledge_objects, object_versions, review_records,
                     vision_understandings)


class Store:
    def __init__(self, engine: Engine, settings):
        self.engine = engine
        self.settings = settings

    # ---- objects ----
    def insert_object(self, obj: ObjectVersion, content_hash: str) -> None:
        with self.engine.begin() as conn:
            exists = conn.execute(text("SELECT current_version FROM knowledge_objects WHERE id=:i"),
                                  {"i": obj.object_id}).scalar()
            if exists is None:
                conn.execute(knowledge_objects.insert().values(
                    id=obj.object_id, otype=obj.otype.value, current_version=obj.version))
            else:
                conn.execute(text(
                    "UPDATE knowledge_objects SET current_version=MAX(current_version,:v) WHERE id=:i"),
                    {"v": obj.version, "i": obj.object_id})
            conn.execute(object_versions.insert().values(
                object_id=obj.object_id, version=obj.version, otype=obj.otype.value,
                title=obj.title, body=obj.body, image_refs=obj.image_refs,
                applicability=obj.applicability,
                source_refs=[s.model_dump() for s in obj.source_refs],
                access_labels=obj.access_labels, content_hash=content_hash,
                review_state=obj.review_state.value, revision_of=obj.revision_of,
                created_in_task=obj.created_in_task, created_at=utc_now_iso()))

    def get_object(self, object_id: str, version: int) -> ObjectVersion | None:
        with self.engine.connect() as conn:
            row = conn.execute(object_versions.select().where(
                object_versions.c.object_id == object_id,
                object_versions.c.version == version)).mappings().first()
        return self._to_object(row) if row else None

    def get_object_hash(self, object_id: str, version: int) -> str | None:
        with self.engine.connect() as conn:
            return conn.execute(text(
                "SELECT content_hash FROM object_versions WHERE object_id=:o AND version=:v"),
                {"o": object_id, "v": version}).scalar()

    def latest_versions(self, object_ids: list[str]) -> dict[str, ObjectVersion]:
        out = {}
        with self.engine.connect() as conn:
            for oid in object_ids:
                # 用类型化 select：text() 裸查询不经过 JSON 类型反序列化，行值为字符串
                row = conn.execute(object_versions.select().where(
                    object_versions.c.object_id == oid).order_by(
                    object_versions.c.version.desc())).mappings().first()
                if row:
                    out[oid] = self._to_object(row)
        return out

    def list_versions(self, object_id: str) -> list[ObjectVersion]:
        with self.engine.connect() as conn:
            rows = conn.execute(object_versions.select().where(
                object_versions.c.object_id == object_id).order_by(
                object_versions.c.version)).mappings().all()
        return [self._to_object(r) for r in rows]

    def update_review_state(self, object_id: str, version: int, state) -> None:
        with self.engine.begin() as conn:
            conn.execute(text(
                "UPDATE object_versions SET review_state=:s WHERE object_id=:o AND version=:v"),
                {"s": state.value, "o": object_id, "v": version})

    @staticmethod
    def _to_object(row) -> ObjectVersion:
        from ..models.objects import SourceRef

        return ObjectVersion(
            object_id=row["object_id"], version=row["version"], otype=row["otype"],
            title=row["title"], body=row["body"], image_refs=row["image_refs"],
            applicability=row["applicability"],
            source_refs=[SourceRef(**s) for s in row["source_refs"]],
            access_labels=row["access_labels"], review_state=row["review_state"],
            revision_of=row["revision_of"], created_in_task=row["created_in_task"])

    # ---- flow relations ----
    def replace_flow_relations(self, flow_id: str, flow_version: int,
                               steps: list[FlowStepRef]) -> None:
        with self.engine.begin() as conn:
            conn.execute(text("DELETE FROM flow_steps WHERE flow_object_id=:f AND flow_version=:v"),
                         {"f": flow_id, "v": flow_version})
            for s in steps:
                conn.execute(flow_steps.insert().values(
                    flow_object_id=s.flow_object_id, flow_version=s.flow_version,
                    step_object_id=s.step_object_id, step_version=s.step_version,
                    position=s.position, conditions=s.conditions))

    @staticmethod
    def _to_flow_step(row) -> FlowStepRef:
        return FlowStepRef(
            flow_object_id=row["flow_object_id"], flow_version=row["flow_version"],
            step_object_id=row["step_object_id"], step_version=row["step_version"],
            position=row["position"], conditions=row["conditions"])

    def get_flow_relations(self, flow_id: str, flow_version: int) -> list[FlowStepRef]:
        with self.engine.connect() as conn:
            rows = conn.execute(flow_steps.select().where(
                flow_steps.c.flow_object_id == flow_id,
                flow_steps.c.flow_version == flow_version
            ).order_by(flow_steps.c.position)).mappings().all()
        return [self._to_flow_step(r) for r in rows]

    def flows_referencing(self, step_object_id: str, step_version: int) -> list[FlowStepRef]:
        with self.engine.connect() as conn:
            rows = conn.execute(flow_steps.select().where(
                flow_steps.c.step_object_id == step_object_id,
                flow_steps.c.step_version == step_version).order_by(
                flow_steps.c.flow_object_id, flow_steps.c.position)).mappings().all()
        return [self._to_flow_step(r) for r in rows]

    # ---- assets / documents ----
    def insert_asset(self, a: Asset) -> None:
        with self.engine.begin() as conn:
            conn.execute(assets.insert().values(
                id=a.asset_id, kind=a.kind, rel_path=a.rel_path, sha256=a.sha256,
                byte_size=a.byte_size, origin=a.origin.value, source_ref=a.source_ref,
                access_labels=a.access_labels, created_at=utc_now_iso()))

    def get_asset(self, asset_id: str) -> Asset | None:
        from ..models.enums import AssetOrigin

        with self.engine.connect() as conn:
            row = conn.execute(assets.select().where(
                assets.c.id == asset_id)).mappings().first()
        return Asset(asset_id=row["id"], kind=row["kind"], rel_path=row["rel_path"],
                     sha256=row["sha256"], byte_size=row["byte_size"],
                     origin=AssetOrigin(row["origin"]), source_ref=row["source_ref"],
                     access_labels=row["access_labels"]) if row else None

    def asset_hash_map(self, asset_ids: list[str]) -> dict[str, str]:
        if not asset_ids:
            return {}
        with self.engine.connect() as conn:
            rows = conn.execute(
                text("SELECT id, sha256 FROM assets WHERE id IN :ids").bindparams(
                    bindparam("ids", expanding=True)),
                {"ids": list(asset_ids)}).fetchall()
        return dict(rows)

    def insert_document(self, d: ImportedDocument) -> str:
        with self.engine.begin() as conn:
            conn.execute(imported_documents.insert().values(
                id=d.doc_id, filename=d.filename, format=d.format,
                parse_payload=d.parse_payload, payload_sha256=d.payload_sha256,
                simulated=d.simulated, source_label=d.source_label,
                imported_at=utc_now_iso()))
        return d.doc_id

    def get_document(self, doc_id: str) -> ImportedDocument | None:
        with self.engine.connect() as conn:
            row = conn.execute(imported_documents.select().where(
                imported_documents.c.id == doc_id)).mappings().first()
        return ImportedDocument(doc_id=row["id"], filename=row["filename"],
                                format=row["format"], parse_payload=row["parse_payload"],
                                payload_sha256=row["payload_sha256"],
                                simulated=row["simulated"],
                                source_label=row["source_label"]) if row else None

    # ---- vision understandings / adapter calls（T8 适配器层消费）----
    def insert_understanding(self, u: VisionUnderstanding) -> None:
        with self.engine.begin() as conn:
            conn.execute(vision_understandings.insert().values(
                id=u.und_id, asset_id=u.asset_id, task_id=u.task_id,
                source_locator=u.source_locator, context_ref=u.context_ref,
                description=u.description, ocr_text=u.ocr_text,
                conflict_detected=u.conflict_detected, adapter=u.adapter,
                adapter_version=u.adapter_version, created_at=utc_now_iso()))

    def insert_adapter_call(self, c: AdapterCall) -> None:
        with self.engine.begin() as conn:
            conn.execute(adapter_calls.insert().values(
                id=c.call_id, task_id=c.task_id, stage=c.stage,
                checkpoint_item_key=c.checkpoint_item_key, adapter=c.adapter,
                adapter_version=c.adapter_version, model_identifier=c.model_identifier,
                model_id_status=c.model_id_status, prompt_version=c.prompt_version,
                input_fingerprint=c.input_fingerprint, usage=c.usage,
                duration_ms=c.duration_ms, attempts=c.attempts, status=c.status,
                error=c.error, created_at=utc_now_iso()))

    def list_adapter_calls(self, task_id: str) -> list[AdapterCall]:
        with self.engine.connect() as conn:
            # 同秒记录需按插入序稳定返回：utc_now_iso 为秒级精度，call_id 是随机 hex
            # 不能充当插入序依据；rowid（自增）保证同秒先插入者排前（T8 用例依赖 rows[0]）。
            rows = conn.execute(adapter_calls.select().where(
                adapter_calls.c.task_id == task_id).order_by(
                adapter_calls.c.created_at, text("rowid"))).mappings().all()
        return [AdapterCall(call_id=r["id"], task_id=r["task_id"], stage=r["stage"],
                            checkpoint_item_key=r["checkpoint_item_key"],
                            adapter=r["adapter"], adapter_version=r["adapter_version"],
                            model_identifier=r["model_identifier"],
                            model_id_status=r["model_id_status"],
                            prompt_version=r["prompt_version"],
                            input_fingerprint=r["input_fingerprint"], usage=r["usage"],
                            duration_ms=r["duration_ms"], attempts=r["attempts"],
                            status=r["status"], error=r["error"]) for r in rows]

    # ---- tasks：run_token 条件更新（并发保护核心）----
    def create_task(self, t: BuildTask) -> None:
        with self.engine.begin() as conn:
            conn.execute(build_tasks.insert().values(
                id=t.task_id, status=t.status.value, run_token=t.run_token,
                generation=t.generation,
                checkpoint=t.checkpoint.model_dump() if t.checkpoint else None,
                input_fingerprint=t.input_fingerprint, config_snapshot=t.config_snapshot,
                document_ids=t.document_ids, scope=t.scope, created_by=t.created_by,
                created_at=utc_now_iso(), updated_at=utc_now_iso()))

    def get_task(self, task_id: str) -> BuildTask | None:
        with self.engine.connect() as conn:
            row = conn.execute(build_tasks.select().where(
                build_tasks.c.id == task_id)).mappings().first()
        if not row:
            return None
        checkpoint = None
        if row["checkpoint"]:
            data = dict(row["checkpoint"])
            data.setdefault("input_fingerprint", "")
            checkpoint = Checkpoint(**data)
        return BuildTask(
            task_id=row["id"], status=row["status"], run_token=row["run_token"],
            generation=row["generation"], checkpoint=checkpoint,
            input_fingerprint=row["input_fingerprint"],
            config_snapshot=row["config_snapshot"], document_ids=row["document_ids"],
            scope=row["scope"], created_by=row["created_by"])

    def update_task(self, t: BuildTask) -> None:
        with self.engine.begin() as conn:
            conn.execute(build_tasks.update().where(
                build_tasks.c.id == t.task_id).values(
                status=t.status.value, run_token=t.run_token, generation=t.generation,
                checkpoint=t.checkpoint.model_dump() if t.checkpoint else None,
                input_fingerprint=t.input_fingerprint, config_snapshot=t.config_snapshot,
                document_ids=t.document_ids, scope=t.scope, updated_at=utc_now_iso()))

    def try_acquire_task(self, task_id: str, from_statuses: set[str],
                         expect_token: str | None) -> tuple[BuildTask, str] | None:
        """条件 UPDATE 换发新 run_token 并 generation+1；未命中（状态漂移/旧 token）→ None。"""
        new_token = ids.new_token()
        where = "status IN :sts"
        params: dict = {"sts": sorted(from_statuses)}
        if expect_token is not None:
            where += " AND run_token=:tok"
            params["tok"] = expect_token
        stmt = text(
            "UPDATE build_tasks SET status=:first, run_token=:new, generation=generation+1, "
            "updated_at=:now WHERE id=:id AND " + where
        ).bindparams(bindparam("sts", expanding=True))
        # 目标态恒为 processing（全新领取与遗留 processing 接管一致）
        params.update({"id": task_id, "new": new_token, "now": utc_now_iso(),
                       "first": "processing"})
        with self.engine.begin() as conn:
            result = conn.execute(stmt, params)
        if result.rowcount != 1:
            return None
        return self.get_task(task_id), new_token

    def commit_as_executor(self, task_id: str, token: str, expected_status: str,
                           patch: dict) -> bool:
        """仅当 id+run_token+status 全部匹配时写入 patch；rowcount≠1 → False（旧执行者被拒）。"""
        with self.engine.begin() as conn:
            stmt = build_tasks.update().where(
                build_tasks.c.id == task_id,
                build_tasks.c.run_token == token,
                build_tasks.c.status == expected_status,
            ).values(**patch, updated_at=utc_now_iso())
            return conn.execute(stmt).rowcount == 1

    # ---- review ----
    def insert_review(self, r: ReviewRecord) -> bool:
        try:
            with self.engine.begin() as conn:
                conn.execute(review_records.insert().values(
                    review_id=r.review_id, object_id=r.object_id, version=r.version,
                    content_hash=r.content_hash,
                    decision=r.decision.value if hasattr(r.decision, "value") else r.decision,
                    reviewer=r.reviewer, decided_at=r.decided_at, note=r.note))
            return True
        except Exception as exc:
            if "UNIQUE" in str(exc):
                return False
            raise

    def get_review(self, object_id: str, version: int, content_hash: str,
                   decision) -> ReviewRecord | None:
        decision_value = decision.value if hasattr(decision, "value") else decision
        with self.engine.connect() as conn:
            row = conn.execute(review_records.select().where(
                review_records.c.object_id == object_id,
                review_records.c.version == version,
                review_records.c.content_hash == content_hash,
                review_records.c.decision == decision_value)).mappings().first()
        return ReviewRecord(**row) if row else None

    def approvals_for(self, object_ids: list[str]) -> list[ReviewRecord]:
        if not object_ids:
            return []
        with self.engine.connect() as conn:
            rows = conn.execute(review_records.select().where(
                review_records.c.object_id.in_(object_ids),
                review_records.c.decision == "approved")).mappings().all()
        return [ReviewRecord(**r) for r in rows]

    # ---- findings ----
    def insert_finding(self, f: Finding) -> str:
        with self.engine.begin() as conn:
            conn.execute(findings.insert().values(
                id=f.finding_id, task_id=f.task_id, kind=f.kind.value,
                severity=f.severity.value, subject_type=f.subject_type,
                subject_id=f.subject_id, subject_version=f.subject_version,
                evidence=f.evidence, resolution=f.resolution.value,
                created_at=utc_now_iso()))
        return f.finding_id

    def findings_for_task(self, task_id: str) -> list[Finding]:
        with self.engine.connect() as conn:
            rows = conn.execute(findings.select().where(
                findings.c.task_id == task_id).order_by(
                findings.c.created_at, findings.c.id)).mappings().all()
        return [Finding(finding_id=r["id"], task_id=r["task_id"], kind=r["kind"],
                        severity=r["severity"], subject_type=r["subject_type"],
                        subject_id=r["subject_id"], subject_version=r["subject_version"],
                        evidence=r["evidence"], resolution=r["resolution"]) for r in rows]

    def resolve_finding(self, finding_id: str, resolution, actor: str, at: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(text(
                "UPDATE findings SET resolution=:r, resolved_at=:at, resolved_by=:by "
                "WHERE id=:i"),
                {"r": resolution.value if hasattr(resolution, "value") else resolution,
                 "at": at, "by": actor, "i": finding_id})

    # ---- export snapshots / attempts ----
    def insert_snapshot(self, row: dict) -> None:
        with self.engine.begin() as conn:
            conn.execute(export_snapshots.insert().values(**row))

    def get_snapshot(self, snapshot_id: str) -> dict | None:
        with self.engine.connect() as conn:
            row = conn.execute(export_snapshots.select().where(
                export_snapshots.c.id == snapshot_id)).mappings().first()
        return dict(row) if row else None

    def snapshots_for_task(self, task_id: str, kind: str) -> list[dict]:
        with self.engine.connect() as conn:
            rows = conn.execute(export_snapshots.select().where(
                export_snapshots.c.task_id == task_id,
                export_snapshots.c.kind == kind).order_by(
                export_snapshots.c.ts, export_snapshots.c.id)).mappings().all()
        return [dict(r) for r in rows]

    def update_snapshot_status(self, snapshot_id: str, status: str,
                               error: str | None = None) -> None:
        with self.engine.begin() as conn:
            conn.execute(export_snapshots.update().where(
                export_snapshots.c.id == snapshot_id).values(
                artifact_status=status, error=error))

    def insert_attempt(self, task_id: str, ts: str, operator: str, outcome: str,
                       snapshot_id: str | None, error: str | None) -> None:
        with self.engine.begin() as conn:
            conn.execute(export_attempts.insert().values(
                task_id=task_id, ts=ts, operator=operator, outcome=outcome,
                snapshot_id=snapshot_id, error=error))
