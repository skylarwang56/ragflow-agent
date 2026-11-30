"""仓储层唯一 SQLAlchemy 实现（接口 Protocol 见 brflow.repositories.base）。

每个公开方法在独立的连接/事务内完成并返回 Pydantic 模型；状态推进类方法
（try_acquire_task / commit_as_executor）以条件 UPDATE + rowcount 判定结果，
保证 run_token 不匹配或状态漂移时拒绝写入。
"""
from sqlalchemy import bindparam, text
from sqlalchemy.engine import Engine

from ..errors import ArtifactError, StateTransitionError
from ..models.assets import Asset, VisionUnderstanding
from ..models.documents import ImportedDocument
from ..models.objects import ObjectVersion
from ..models.relations import FlowStepRef
from ..models.review import Finding, ReviewRecord
from ..models.tasks import AdapterCall, BuildTask, Checkpoint
from ..util import utc_now_iso
from . import ids
from .tables import (adapter_calls, assets, audit_events, build_tasks,
                     export_attempts, export_snapshots, findings, flow_steps,
                     imported_documents, knowledge_objects, object_versions,
                     review_records, vision_understandings)


class Store:
    def __init__(self, engine: Engine, settings):
        self.engine = engine
        self.settings = settings

    # ---- objects ----
    def insert_object(self, obj: ObjectVersion, content_hash: str) -> None:
        with self.engine.begin() as conn:
            self.insert_object_in_conn(conn, obj, content_hash)

    def insert_object_in_conn(self, conn, obj: ObjectVersion, content_hash: str) -> None:
        """在调用方事务的 conn 上落知识对象 + 首版本（Task 11 checks 阶段同事务纪律）。"""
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

    def update_object_hash_in_conn(self, conn, object_id: str, version: int,
                                   content_hash: str) -> None:
        """流程对象补入 relation_snapshot 后在同一事务内重定 content_hash。"""
        conn.execute(text(
            "UPDATE object_versions SET content_hash=:h WHERE object_id=:o AND version=:v"),
            {"h": content_hash, "o": object_id, "v": version})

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

    def promote_drafts_to_pending_review(self, entries: dict[str, int]) -> int:
        """范围内 draft → pending_review；单事务、幂等（仅 draft 行受影响，
        needs_context/rejected 等状态保留）。返回实际推进行数。"""
        if not entries:
            return 0
        with self.engine.begin() as conn:
            promoted = 0
            for oid, ver in entries.items():
                stmt = object_versions.update().where(
                    object_versions.c.object_id == oid,
                    object_versions.c.version == ver,
                    object_versions.c.review_state == "draft",
                ).values(review_state="pending_review")
                promoted += conn.execute(stmt).rowcount
            return promoted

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
            self.replace_flow_relations_in_conn(conn, flow_id, flow_version, steps)

    def replace_flow_relations_in_conn(self, conn, flow_id: str, flow_version: int,
                                       steps: list[FlowStepRef]) -> None:
        """在调用方事务的 conn 上重写流程步骤关系（Task 11 checks 阶段同事务纪律）。"""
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

    def get_flow_relations_in_insertion_order(self, flow_id: str,
                                              flow_version: int) -> list[FlowStepRef]:
        """按持久化插入序（flow_steps.id 自增）读取关系行。

        OBS-M-017 剩余 P2 存量兼容（M 2026-11-05）：runner 旧口径按 draft 数组
        序计算 content_hash，插入序即当时的数组序，可从持久化数据确定性恢复。
        本读取仅用于与已保存哈希的原样核对（workbench 共用完整性校验的回退
        判据），不是常规读取口径；常规读取一律 get_flow_relations（position 序）。
        """
        with self.engine.connect() as conn:
            rows = conn.execute(flow_steps.select().where(
                flow_steps.c.flow_object_id == flow_id,
                flow_steps.c.flow_version == flow_version
            ).order_by(flow_steps.c.id)).mappings().all()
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

    def insert_asset_in_conn(self, conn, a: Asset) -> bool:
        """事务内资产登记（工作台新图保存的原子性前提：资产行与对象版本同事务）。

        同 ID 已存在：内容哈希一致 → 幂等跳过（返回 False，登记归属既有行）；
        哈希不一致 → ArtifactError（内容寻址被破坏，拒绝写入）。否则插入（True）。
        并发同内容上传在写事务串行化下由本幂等检查收敛，不产生重复行。
        """
        row = conn.execute(assets.select().where(
            assets.c.id == a.asset_id)).mappings().first()
        if row is not None:
            if row["sha256"] != a.sha256:
                raise ArtifactError(f"资产 ID 冲突且内容不一致：{a.asset_id}")
            return False
        conn.execute(assets.insert().values(
            id=a.asset_id, kind=a.kind, rel_path=a.rel_path, sha256=a.sha256,
            byte_size=a.byte_size, origin=a.origin.value, source_ref=a.source_ref,
            access_labels=a.access_labels, created_at=utc_now_iso()))
        return True


    def get_asset(self, asset_id: str) -> Asset | None:
        from ..models.enums import AssetOrigin

        with self.engine.connect() as conn:
            row = conn.execute(assets.select().where(
                assets.c.id == asset_id)).mappings().first()
        return Asset(asset_id=row["id"], kind=row["kind"], rel_path=row["rel_path"],
                     sha256=row["sha256"], byte_size=row["byte_size"],
                     origin=AssetOrigin(row["origin"]), source_ref=row["source_ref"],
                     access_labels=row["access_labels"]) if row else None

    def list_assets(self) -> list[Asset]:
        """全部已注册资产（Task 11 引用校验据其派生真实资产引用集）。"""
        from ..models.enums import AssetOrigin

        with self.engine.connect() as conn:
            rows = conn.execute(assets.select().order_by(assets.c.id)).mappings().all()
        return [Asset(asset_id=r["id"], kind=r["kind"], rel_path=r["rel_path"],
                      sha256=r["sha256"], byte_size=r["byte_size"],
                      origin=AssetOrigin(r["origin"]), source_ref=r["source_ref"],
                      access_labels=r["access_labels"]) for r in rows]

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

    def list_documents(self) -> list[ImportedDocument]:
        """全部已导入文档（导入时间序；同秒按 rowid 稳定，见 understandings 约定）。"""
        with self.engine.connect() as conn:
            rows = conn.execute(imported_documents.select().order_by(
                imported_documents.c.imported_at, text("rowid"))).mappings().all()
        return [ImportedDocument(doc_id=r["id"], filename=r["filename"],
                                 format=r["format"], parse_payload=r["parse_payload"],
                                 payload_sha256=r["payload_sha256"],
                                 simulated=r["simulated"],
                                 source_label=r["source_label"]) for r in rows]

    # ---- vision understandings / adapter calls（T8 适配器层消费）----
    def insert_understanding(self, u: VisionUnderstanding) -> None:
        with self.engine.begin() as conn:
            conn.execute(vision_understandings.insert().values(
                id=u.und_id, asset_id=u.asset_id, task_id=u.task_id,
                source_locator=u.source_locator, context_ref=u.context_ref,
                description=u.description, ocr_text=u.ocr_text,
                conflict_detected=u.conflict_detected, adapter=u.adapter,
                adapter_version=u.adapter_version, created_at=utc_now_iso()))

    def understandings_for_task(self, task_id: str) -> list[VisionUnderstanding]:
        """任务全部理解记录（resume 时恢复已完成 vision 项的结果）。"""
        with self.engine.connect() as conn:
            # 同秒多条按插入序稳定返回（同 list_adapter_calls 的 rowid 约定）
            rows = conn.execute(vision_understandings.select().where(
                vision_understandings.c.task_id == task_id).order_by(
                vision_understandings.c.created_at, text("rowid"))).mappings().all()
        return [VisionUnderstanding(und_id=r["id"], asset_id=r["asset_id"],
                                    task_id=r["task_id"], source_locator=r["source_locator"],
                                    context_ref=r["context_ref"], description=r["description"],
                                    ocr_text=r["ocr_text"], conflict_detected=r["conflict_detected"],
                                    adapter=r["adapter"], adapter_version=r["adapter_version"])
                for r in rows]

    def commit_vision_item(self, task_id: str, token: str, u: VisionUnderstanding,
                           checkpoint: dict) -> None:
        """单事务：understanding 行 + run_token 条件写 checkpoint。

        任一环节失败（含执行者被接管）整体回滚——保证"理解记录存在 ⇔ 检查点已标
        done"，resume 不会对同一图片重复产出理解记录（AGENTS.md §5 重复执行保护）。
        """
        with self.engine.begin() as conn:
            conn.execute(vision_understandings.insert().values(
                id=u.und_id, asset_id=u.asset_id, task_id=u.task_id,
                source_locator=u.source_locator, context_ref=u.context_ref,
                description=u.description, ocr_text=u.ocr_text,
                conflict_detected=u.conflict_detected, adapter=u.adapter,
                adapter_version=u.adapter_version, created_at=utc_now_iso()))
            stmt = build_tasks.update().where(
                build_tasks.c.id == task_id,
                build_tasks.c.run_token == token,
                build_tasks.c.status == "processing",
            ).values(checkpoint=checkpoint, updated_at=utc_now_iso())
            if conn.execute(stmt).rowcount != 1:
                # 必须在事务内抛出以触发回滚（含已插入的 understanding 行）
                raise StateTransitionError("执行者已失效（任务被接管），understanding 写入已回滚")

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
                stage_results=t.stage_results,
                input_fingerprint=t.input_fingerprint, config_snapshot=t.config_snapshot,
                document_ids=t.document_ids, scope=t.scope, created_by=t.created_by,
                created_at=utc_now_iso(), updated_at=utc_now_iso()))

    def get_task(self, task_id: str) -> BuildTask | None:
        with self.engine.connect() as conn:
            row = conn.execute(build_tasks.select().where(
                build_tasks.c.id == task_id)).mappings().first()
        return self._to_task(row) if row else None

    def list_tasks(self) -> list[BuildTask]:
        """全部任务（CLI task list / review list 用；同秒按插入序 rowid 稳定返回）。"""
        with self.engine.connect() as conn:
            rows = conn.execute(build_tasks.select().order_by(
                build_tasks.c.created_at, text("rowid"))).mappings().all()
        return [self._to_task(r) for r in rows]

    @staticmethod
    def _to_task(row) -> BuildTask:
        checkpoint = None
        if row["checkpoint"]:
            data = dict(row["checkpoint"])
            data.setdefault("input_fingerprint", "")
            checkpoint = Checkpoint(**data)
        return BuildTask(
            task_id=row["id"], status=row["status"], run_token=row["run_token"],
            generation=row["generation"], checkpoint=checkpoint,
            stage_results=row["stage_results"] or {},
            input_fingerprint=row["input_fingerprint"],
            config_snapshot=row["config_snapshot"], document_ids=row["document_ids"],
            scope=row["scope"], created_by=row["created_by"])

    def stage_result(self, task_id: str, key: str) -> dict | None:
        """读取阶段结果（键=checkpoint item key）；无任务或无该键 → None。"""
        t = self.get_task(task_id)
        if t is None:
            return None
        return t.stage_results.get(key)

    def update_task_in_conn(self, conn, task_id: str, token: str, expected_status: str,
                            patch: dict) -> None:
        """在调用方事务内按 run_token 条件更新任务（Task 11 checks 阶段：
        业务写入与 checkpoint/scope 推进同事务提交）。

        未命中（状态漂移/执行者被接管）→ 在调用方事务内抛 StateTransitionError，
        触发整体回滚——业务行、finding 行、审计事件均不落库。
        """
        stmt = build_tasks.update().where(
            build_tasks.c.id == task_id,
            build_tasks.c.run_token == token,
            build_tasks.c.status == expected_status,
        ).values(**patch, updated_at=utc_now_iso())
        if conn.execute(stmt).rowcount != 1:
            raise StateTransitionError("执行者已失效（任务被接管），本次事务全部回滚")

    def try_acquire_task(self, task_id: str, from_statuses: set[str],
                         expect_token: str | None,
                         to_status: str = "processing") -> tuple[BuildTask, str] | None:
        """条件 UPDATE 换发新 run_token 并 generation+1；未命中（状态漂移/旧 token）→ None。

        to_status 默认 processing（runner 领取/接管，T11 语义不变）；审核批准路径传
        "pending_review"（同态换发 token 获得条件写凭据，随后由 transition 推进）。
        """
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
        params.update({"id": task_id, "new": new_token, "now": utc_now_iso(),
                       "first": to_status})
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

    def replace_scope_entry_in_conn(self, conn, task_id: str, object_id: str,
                                    from_version: int, to_version: int) -> bool:
        """R7：任务 scope 条目受控替换（CAS）——获批修订版本替代同对象更旧版本。

        守卫 = 任务仍 pending_review 且 scope 恰含 (object_id → from_version)；
        未命中（并发已替换/状态漂移/scope 已变化）→ False，调用方幂等跳过。
        scope 为 JSON 整体等值比较（同一序列化器写读一致，键序经 json 往返保持）；
        relations 条目若含该流程旧版本则同步更新（元数据一致——导出侧关系自
        WP1/R3 起从 DB 派生，本键已无导出消费方）。历史版本与 flow_steps 关系
        锁定不回改（评审语义：保留历史版本和关系锁定）。
        """
        row = conn.execute(build_tasks.select().where(
            build_tasks.c.id == task_id)).mappings().first()
        if row is None or row["status"] != "pending_review":
            return False
        scope = dict(row["scope"] or {})
        versions = dict(scope.get("object_versions") or {})
        if versions.get(object_id) != from_version:
            return False
        new_scope = {**scope, "object_versions": {**versions, object_id: to_version}}
        relations = dict(scope.get("relations") or {})
        if relations.get(object_id) == from_version:
            new_scope["relations"] = {**relations, object_id: to_version}
        stmt = build_tasks.update().where(
            build_tasks.c.id == task_id,
            build_tasks.c.status == "pending_review",
            build_tasks.c.scope == scope,
        ).values(scope=new_scope, updated_at=utc_now_iso())
        return conn.execute(stmt).rowcount == 1

    def update_scope_in_conn(self, conn, task_id: str, *, old_scope: dict,
                             new_scope: dict, allowed_statuses: set[str]) -> bool:
        """工作台检查编辑通道的 scope 原子替换（CAS，W2）。

        与 R7 replace_scope_entry_in_conn 的差异：支持多对象增删与流程关系条目
        替换，状态门槛为集合（pending_review/approved/exported——检查编辑不要求
        批准，但处理未完成/失败的任务不构成"当前有效结果"）。守卫 = 任务状态在
        允许集合内 且 scope 仍等于读取时的 old_scope；未命中（并发已替换/状态
        漂移）→ False，调用方在事务内触发回滚后有界重试。JSON 整体等值比较，
        与 R7 同一序列化器写读一致。
        """
        stmt = build_tasks.update().where(
            build_tasks.c.id == task_id,
            build_tasks.c.status.in_(sorted(allowed_statuses)),
            build_tasks.c.scope == old_scope,
        ).values(scope=new_scope, updated_at=utc_now_iso())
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
            self.insert_finding_in_conn(conn, f)
        return f.finding_id

    def insert_finding_in_conn(self, conn, f: Finding) -> str:
        """在调用方事务的 conn 上落 finding（Task 11 checks 阶段同事务纪律）。"""
        conn.execute(findings.insert().values(
            id=f.finding_id, task_id=f.task_id, kind=f.kind.value,
            severity=f.severity.value, subject_type=f.subject_type,
            subject_id=f.subject_id, subject_version=f.subject_version,
            subject_labels=f.subject_labels,
            evidence=f.evidence, resolution=f.resolution.value,
            created_at=utc_now_iso()))
        return f.finding_id

    def events_for_task(self, task_id: str, action: str | None = None,
                        limit: int = 20) -> list[dict]:
        """任务的审计事件（seq 倒序；web 层展示失败原因/操作记录消费）。"""
        stmt = audit_events.select().where(audit_events.c.task_id == task_id)
        if action is not None:
            stmt = stmt.where(audit_events.c.action == action)
        with self.engine.connect() as conn:
            rows = conn.execute(stmt.order_by(audit_events.c.seq.desc()).limit(limit)).mappings().all()
        return [dict(r) for r in rows]

    def findings_for_task(self, task_id: str) -> list[Finding]:
        with self.engine.connect() as conn:
            rows = conn.execute(findings.select().where(
                findings.c.task_id == task_id).order_by(
                findings.c.created_at, findings.c.id)).mappings().all()
        return [self._to_finding(r) for r in rows]

    def get_finding(self, finding_id: str) -> Finding | None:
        with self.engine.connect() as conn:
            row = conn.execute(findings.select().where(
                findings.c.id == finding_id)).mappings().first()
        return self._to_finding(row) if row else None

    @staticmethod
    def _to_finding(row) -> Finding:
        return Finding(finding_id=row["id"], task_id=row["task_id"], kind=row["kind"],
                       severity=row["severity"], subject_type=row["subject_type"],
                       subject_id=row["subject_id"], subject_version=row["subject_version"],
                       subject_labels=row["subject_labels"],
                       evidence=row["evidence"], resolution=row["resolution"])

    def resolve_finding(self, finding_id: str, resolution, actor: str, at: str) -> None:
        with self.engine.begin() as conn:
            self.resolve_finding_in_conn(conn, finding_id, resolution, actor, at)

    def resolve_finding_in_conn(self, conn, finding_id: str, resolution,
                                actor: str, at: str) -> None:
        """在调用方事务的 conn 上更新 finding 决议（flow revise 同事务纪律）。"""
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

    def update_snapshot_status_in_conn(self, conn, snapshot_id: str, status: str,
                                       error: str | None = None) -> None:
        """在调用方事务的 conn 上推进快照状态（文件协议事务B：ready+事件同事务）。"""
        conn.execute(export_snapshots.update().where(
            export_snapshots.c.id == snapshot_id).values(
            artifact_status=status, error=error))

    def update_snapshot_expected(self, snapshot_id: str, expected_sha256: str,
                                 artifact_root: str) -> None:
        """文件协议事务A 后半：登记预期哈希与相对 exports_dir 的唯一子目录。"""
        with self.engine.begin() as conn:
            conn.execute(export_snapshots.update().where(
                export_snapshots.c.id == snapshot_id).values(
                expected_sha256=expected_sha256, artifact_root=artifact_root))

    def pending_preparing_snapshots(self) -> list[dict]:
        """全部 artifact_status='preparing' 的快照（recover_pending 恢复入口）。"""
        with self.engine.connect() as conn:
            rows = conn.execute(export_snapshots.select().where(
                export_snapshots.c.artifact_status == "preparing").order_by(
                export_snapshots.c.ts, export_snapshots.c.id)).mappings().all()
        return [dict(r) for r in rows]

    def insert_attempt(self, task_id: str, ts: str, operator: str, outcome: str,
                       snapshot_id: str | None, error: str | None) -> None:
        with self.engine.begin() as conn:
            conn.execute(export_attempts.insert().values(
                task_id=task_id, ts=ts, operator=operator, outcome=outcome,
                snapshot_id=snapshot_id, error=error))
