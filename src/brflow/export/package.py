"""知识对象包导出（计划 Task 15）：一致性校验、幂等复用、审核边界。

流程（计划 Interfaces 六步 + 评审四硬约束）：
1. 角色=reviewer/admin；任务状态 ∈ {approved, exported}（否则 BlockedByFindingsError）；
2. 组装业务清单 business：范围对象（id/version/hash，哈希取库中 content_hash 列，
   不经 object_content_payload 重算——避开 hashing.py 的 MISSING 哨兵路径）+
   流程关系集哈希（关系范围从各流程对象在导出范围内的版本派生，不读任务 scope
   的陈旧关系记录；范围内流程无关系行即拒绝，R3）+ 资产清单 + 批准记录 +
   权限配置哈希（identities 文件 canonical_hash）+ 模型/提示词/适配器版本
   （任务 config_snapshot）+ 代码版本；
   导出闭包校验（F2 修复，同阶段先于快照落库）：流程版本锁定的每条步骤引用
   必须在导出对象集内且"状态+记录"双查有效批准——引用已驳回/不在包内版本的
   包显式拒绝（指名流程/步骤/原因，提示修订流程引用并批准后重试），不静默
   改写旧流程关系；同对象多版本闭包自动打包受 scope_override 单版本限制，
   属 P1（交付说明 §1.5）；
   business_hash = canonical_hash(business)——剔除 ts/operator/id/prev；
   files（各文件哈希）同样不参与：report.html 含操作者视角，files 入 business
   会破坏"同内容跨操作者可复用"的幂等语义；
3. 一致性校验（先于任何落库，失败无快照无状态变化）：
   - 状态+记录双查（硬约束 1，T12 评审：approve→reject 后同 hash 的 approved
     记录仍在，但对象状态是 rejected——缺一即 ExportInconsistentError）；
   - 阻断性 Finding 无 open；
   - 资产文件存在且 sha256 与 assets 表一致（硬约束 2）——缺/不符指名道姓；
4. 幂等复用自查 ready 快照（硬约束 3，T13 评审：recover 只扫 preparing，ready
   事后被外部改动须在此复核）：同任务 kind=package + business_hash 相同 +
   ready → manifest.json 对照 DB manifest_hash、其余文件逐个对照 manifest.files
   记录哈希 → 全部命中复用（attempt=reused）；任一缺失/不符 →
   ExportInconsistentError（Review Focus #5：不返回损坏内容、不覆盖历史导出物、
   也不静默重写）。复用命中后执行自愈（_heal_reuse，评审修复）：verify 窗口
   崩溃（文件全写、回读已过、事务B 前）后 recover 依 T13 契约只补 ready、
   不重放 on_ready，会留下"任务仍 approved、无导出事件"的缺口且复用永不触发
   推进——故在复用路径补 approved→exported 推进与 export_package 事件（恰一次：
   已 exported 不重复推进/记事件）；recover 本身保持"只补文件状态"职责不变；
5. 审核边界（硬约束 4）：任务 exported 且请求范围（scope_override，缺省任务
   scope）与最近成功快照业务范围不同 → 自动 transition(exported→pending_review)
   （T7 转换表内）+ ExportInconsistentError("…回待审核…")；同范围新批次
   （business_hash 不同，如权限配置/批准元数据变化）→ 新快照 prev_snapshot_id
   关联，状态保持 exported（exported→exported 在转换表内）。
   范围边界判定先于对象级校验：scope_override 可指向尚不存在的修订版本
   （批准后修订的正常场景由修订流程驱动，此处是程序化兜底）；
6. 写出：manifest.json 走文件完成协议（事务A→临时→原子 rename→回读校验→事务B）；
   objects/*.json、relations/*.json、assets/*、report.html（复用 T14 渲染）作为
   extra_files 在事务A后、事务B前写出并统一回读校验——任一失败 → 快照 failed
   且不产生 ready（资产以字节等价复制 + 回读校验替代 copy2，哈希是契约）。
   事务B 内同事务：export_package 审计事件 + 任务状态推进（transition_in_conn，
   白名单 + run_token 条件写）。attempt 在 write_artifact 返回后独立落库。

已知限制（P0 记录）：包内 report.html 沿用任务 scope 视图（T14 语义）；资产按
文件名扁平复制到 assets/ 下（P0 资产登记即扁平目录，无重名场景）。
"""
import json
from pathlib import Path

from sqlalchemy import text

from .. import __version__
from ..audit.service import append_event
from ..auth.service import can_see, load_identities, require_role
from ..errors import (ArtifactError, BlockedByFindingsError, BrflowError,
                      ExportInconsistentError, StateTransitionError)
from ..hashing import canonical_hash, canonical_json, sha256_hex
from ..models.enums import (Decision, FindingResolution, FindingSeverity,
                            ObjectType, ReviewState, Role, TaskStatus)
from ..pipeline.state_machine import transition_in_conn
from ..storage import ids
from ..util import utc_now_iso
from .files import write_artifact
from .report import _collect as collect_report_data
from .report import render_html


def _ready_package_snapshots(store, engine, task_id: str) -> list[dict]:
    """按插入序（rowid）返回该任务 ready 的 package 快照。

    不用 Store.snapshots_for_task：其 (ts, id) 排序在同秒内由随机 id 决定，
    "最近成功快照"必须是确定的插入序（批次链 prev 关联与幂等挑选都依赖它）。
    """
    from ..storage.tables import export_snapshots

    with engine.connect() as conn:
        rows = conn.execute(export_snapshots.select().where(
            export_snapshots.c.task_id == task_id,
            export_snapshots.c.kind == "package",
            export_snapshots.c.artifact_status == "ready",
        ).order_by(text("rowid"))).mappings().all()
    return [dict(r) for r in rows]


def _permission_hash(settings) -> str:
    """权限配置哈希：identities 文件的 canonical_hash（导出时点生效的授权矩阵）。"""
    return load_identities(settings.identities_file).config_hash


def _requested_scope(task, scope_override: dict | None) -> dict[str, int]:
    source = scope_override if scope_override is not None else task.scope.get("object_versions", {})
    return {oid: int(v) for oid, v in source.items()}


def _build_business(store, settings, task, scope_versions: dict[str, int]) -> dict:
    """业务清单（business_hash 的输入）：剔除 ts/operator/id/prev/files。

    关系范围（R3 修复）：每个流程对象的关系从该对象在导出范围内的版本派生
    （get_flow_relations(oid, 该对象版本)），不读 task.scope['relations'] 的运行时
    陈旧记录——保证包内"关系版本 = 对象版本"；范围内流程没有任何关系行 →
    ExportInconsistentError（先于任何落库拒绝）。
    """
    objects = []
    assets_index: dict[str, dict] = {}
    relation_scope: dict[str, int] = {}
    for oid in sorted(scope_versions):
        ver = scope_versions[oid]
        obj = store.get_object(oid, ver)
        content_hash = store.get_object_hash(oid, ver)
        objects.append({"object_id": oid, "version": ver,
                        "otype": obj.otype.value if obj else None,
                        "content_hash": content_hash})
        for aid in (obj.image_refs if obj else []):
            a = store.get_asset(aid)
            if a is not None:
                assets_index[a.asset_id] = {"asset_id": a.asset_id, "sha256": a.sha256,
                                            "rel_path": a.rel_path}
        if obj is not None and obj.otype == ObjectType.PROCESS:
            relation_scope[oid] = ver
    relations = {}
    for fid in sorted(relation_scope):
        rels = store.get_flow_relations(fid, relation_scope[fid])
        if not rels:
            raise ExportInconsistentError(
                f"流程关系缺失：流程 {fid} v{relation_scope[fid]} 在范围内没有任何"
                "步骤关系行，对象与关系无法组成一致闭包，拒绝导出")
        # 导出闭包校验（F2 修复）：流程版本锁定的每条步骤引用都必须在导出对象集
        # 内且通过"状态+记录"双查有效批准——R7 替换 scope 后，流程 v1 仍锁定已
        # 驳回/不在包内的步骤 v1，此类包一律拒绝（先于快照落库，failed attempt
        # 留痕）；不静默改写旧流程关系，修订流程引用并批准后重试。
        for r in rels:
            step = store.get_object(r.step_object_id, r.step_version)
            h = (store.get_object_hash(r.step_object_id, r.step_version)
                 if step is not None else None)
            has_approval = (
                step is not None and h is not None
                and store.get_review(r.step_object_id, r.step_version,
                                     h, Decision.APPROVED) is not None)
            if (scope_versions.get(r.step_object_id) == r.step_version
                    and step is not None
                    and step.review_state == ReviewState.APPROVED
                    and has_approval):
                continue
            if step is None:
                reason = "步骤版本不存在"
            elif scope_versions.get(r.step_object_id) != r.step_version:
                # 引用版本存在但范围不指向它：附该版本当前状态（如 rejected）便于定位
                reason = (f"不在导出对象集内（当前范围指向 "
                          f"v{scope_versions.get(r.step_object_id)}，"
                          f"该版本当前状态 {step.review_state.value}）")
            elif step.review_state != ReviewState.APPROVED:
                reason = f"当前状态 {step.review_state.value}，非有效批准"
            else:
                reason = "缺少与内容哈希一致的批准记录"
            raise ExportInconsistentError(
                f"导出闭包不一致：流程 {fid} v{relation_scope[fid]} 引用步骤 "
                f"{r.step_object_id} v{r.step_version}，{reason}；"
                "请修订流程引用并批准后重试")
        relations[fid] = {"flow_version": relation_scope[fid],
                          "steps_hash": canonical_hash([r.model_dump() for r in rels])}
    approvals = []
    for oid in sorted(scope_versions):
        ver = scope_versions[oid]
        h = store.get_object_hash(oid, ver)
        r = store.get_review(oid, ver, h, Decision.APPROVED) if h is not None else None
        if r is not None:
            approvals.append({"object_id": oid, "version": ver, "content_hash": h,
                              "reviewer": r.reviewer})
    return {
        "task_id": task.task_id,
        "code_version": __version__,
        "config_snapshot": task.config_snapshot,  # 执行时适配器/模型/提示词版本快照
        "permissions_hash": _permission_hash(settings),
        "scope": {"object_versions": scope_versions, "relations": relation_scope},
        "objects": objects,
        "relations": relations,
        "assets": [assets_index[k] for k in sorted(assets_index)],
        "approvals": approvals,
    }


def _check_consistency(store, task, business: dict) -> None:
    """一致性校验：状态+记录双查、阻断 Finding、资产存在与哈希。缺项指名道姓。"""
    problems: list[str] = []
    for entry in business["objects"]:
        oid, ver = entry["object_id"], entry["version"]
        obj = store.get_object(oid, ver)
        if obj is None:
            problems.append(f"对象不存在：{oid} v{ver}")
            continue
        if obj.review_state != ReviewState.APPROVED:
            # 状态+记录双查（硬约束 1）：approve→reject 后 approved 记录仍在，
            # 但对象状态 rejected——不得计入可导出范围
            problems.append(
                f"对象未批准：{oid} v{ver} 当前状态 {obj.review_state.value}")
            continue
        if store.get_review(oid, ver, entry["content_hash"], Decision.APPROVED) is None:
            problems.append(
                f"对象缺少与当前内容哈希一致的批准记录：{oid} v{ver} hash={entry['content_hash']}")
    for f in store.findings_for_task(task.task_id):
        if f.severity == FindingSeverity.BLOCKING and f.resolution == FindingResolution.OPEN:
            problems.append(
                f"阻断性 Finding 未消解：{f.finding_id}（{f.kind.value}）"
                f"{f.subject_type}:{f.subject_id}")
    for a in business["assets"]:
        p = Path(a["rel_path"])
        if not p.exists():
            problems.append(f"资产文件缺失：{a['asset_id']} {p}")
        elif sha256_hex(p.read_bytes()) != a["sha256"]:
            problems.append(f"资产哈希不一致：{a['asset_id']} {p}")
    if problems:
        raise ExportInconsistentError("导出一致性校验失败（" + "；".join(problems) + "）")


def _verify_package_files(snapshot: dict, exports_dir: Path) -> None:
    """复用前逐文件哈希复核（硬约束 3 / Review Focus #5）。

    manifest.json 对照 DB manifest_hash；其余文件对照 manifest.files 记录的哈希。
    任一缺失/不符 → ExportInconsistentError：不返回损坏内容、不覆盖历史导出物、
    也不静默重写（人工核查后处理）。
    """
    sid = snapshot["id"]
    root = exports_dir / snapshot["artifact_root"]
    main = root / "manifest.json"
    if not main.exists() or sha256_hex(main.read_bytes()) != snapshot["manifest_hash"]:
        raise ExportInconsistentError(
            f"已导出包校验失败（manifest.json 缺失或哈希不一致）：{sid}——"
            "导出物可能被外部改动，请人工核查；不返回损坏内容，也不覆盖历史导出物")
    files = json.loads(main.read_text(encoding="utf-8")).get("files", {})
    for rel, want in files.items():
        p = root / rel
        if not p.exists() or sha256_hex(p.read_bytes()) != want:
            raise ExportInconsistentError(
                f"已导出包文件哈希校验失败：{sid}/{rel}——导出物可能被外部改动或删除，"
                "请人工核查；不返回损坏内容，也不覆盖/重写历史导出物")


def _back_to_pending_review(store, engine, task_id: str, actor) -> None:
    """导出后范围变化联动：换发 token 后经状态机 exported→pending_review。"""
    got = store.try_acquire_task(task_id, {"exported"}, None, to_status="exported")
    if got is None:
        raise StateTransitionError(f"任务 {task_id} 不再处于 exported，回待审核联动未执行")
    _, token = got
    from ..pipeline.state_machine import transition

    transition(store, engine, task_id, token, "exported", "pending_review",
               actor=actor.user_id, note="导出范围/内容变化，自动回待审核")


def _heal_reuse(store, engine, task_id: str, actor, snap: dict) -> None:
    """复用路径自愈（T15 评审修复）：crash_after="verify" 窗口（全部文件已写、
    回读校验已过、事务B 前）崩溃后，recover_pending 依 T13 契约只补文件状态为
    ready、不重放 on_ready——留下"快照 ready、任务仍 approved、无导出事件"的
    缺口；此后每次导出都命中幂等复用，缺口不会自愈。此处在复用命中时补齐
    approved→exported 推进与 export_package 审计事件（同事务，语义与正常路径
    一致）；任务已 exported（或不在 approved）则不推进、不记事件——恰一次。
    recover 本身不改：保持"只补文件状态"的职责边界，自愈由复用路径承担。"""
    task = store.get_task(task_id)
    if task is None or task.status != TaskStatus.APPROVED:
        return
    got = store.try_acquire_task(task_id, {"approved"}, None, to_status="approved")
    if got is None:
        return  # 并发下已由其他路径处理：以库内现状为准，不重复推进
    _, token = got
    manifest = snap["manifest"]
    with engine.begin() as conn:
        append_event(conn, actor=actor.user_id, action="export_package",
                     entity_type="snapshot", entity_id=snap["id"], task_id=task_id,
                     details={"path": f"{snap['id']}/manifest.json",
                              "objects": len(manifest.get("objects", [])),
                              "assets": len(manifest.get("assets", [])),
                              "healed_replay": True})
        transition_in_conn(conn, task_id, token, "approved", "exported",
                           actor=actor.user_id,
                           note="export package 成功（崩溃恢复后复用路径补记）")


def export_package(store, engine, settings, actor, task_id: str,
                   scope_override: dict | None = None) -> dict:
    """导出知识对象包，返回 {"snapshot_id", "dir", "reused"}。

    六步顺序见模块 docstring；一致性/幂等/边界失败均记 failed attempt 后原样抛出。
    """
    require_role(actor, Role.REVIEWER, Role.ADMIN)  # 先查角色后查数据
    task = store.get_task(task_id)
    if task is None:
        raise BrflowError(f"任务不存在：{task_id}")
    try:
        return _export(store, engine, settings, actor, task_id, task, scope_override)
    except (ExportInconsistentError, BlockedByFindingsError, ArtifactError,
            StateTransitionError) as exc:
        # 失败尝试留痕（AGENTS.md §5 调用记录）；快照/状态变化（如有）已在对应路径落库
        store.insert_attempt(task_id, utc_now_iso(), actor.user_id, "failed", None, str(exc))
        raise


def _export(store, engine, settings, actor, task_id: str, task, scope_override) -> dict:
    # 1. 状态门槛：仅 approved / exported 可导出
    if task.status not in (TaskStatus.APPROVED, TaskStatus.EXPORTED):
        raise BlockedByFindingsError(
            f"任务未完成批准（当前状态 {task.status.value}）："
            "范围内批准不齐或阻断性 Finding 未消解，禁止导出对象包")
    ready_snaps = _ready_package_snapshots(store, engine, task_id)
    latest = ready_snaps[-1] if ready_snaps else None
    requested_scope = _requested_scope(task, scope_override)

    # 1.5 资源级 ACL（P1 PR-3，交付说明 §1.7a，2026-10-28 用户确认口径）：
    # 范围内对象逐一可见性判定，任一不可见 → 阻断导出并指名——不静默剔除，
    # 闭包完整性优先（与 F2 一致）。对象不存在交由一致性校验指名，此处不重复。
    invisible = []
    for oid in sorted(requested_scope):
        obj = store.get_object(oid, requested_scope[oid])
        if obj is not None and not can_see(actor, obj.access_labels):
            invisible.append(f"{oid} v{requested_scope[oid]}"
                             f"（标签 {obj.access_labels}）")
    if invisible:
        raise ExportInconsistentError(
            "导出范围含调用者不可见的对象，权限默认拒绝（不静默剔除，闭包完整性优先）："
            + "；".join(invisible))

    # 5（前置判定）. 审核边界：exported 且请求范围 ≠ 最近成功快照业务范围 → 回待审核
    if task.status == TaskStatus.EXPORTED and latest is not None:
        exported_scope = {oid: int(v) for oid, v in latest["manifest"]
                          .get("scope", {}).get("object_versions", {}).items()}
        if exported_scope != requested_scope:
            _back_to_pending_review(store, engine, task_id, actor)
            raise ExportInconsistentError(
                "范围/内容已变化，任务回待审核，重审后再导出"
                f"（请求范围与最近导出批次不一致：{exported_scope} → {requested_scope}）")

    # 2. 业务清单组装 + business_hash（幂等比较键）
    business = _build_business(store, settings, task, requested_scope)
    business_hash = canonical_hash(business)

    # 3. 一致性校验（先于任何落库）
    _check_consistency(store, task, business)

    # 4. 幂等复用：自查 ready 快照 + 逐文件哈希复核（新→旧，取首个通过的业务匹配）
    for snap in reversed(ready_snaps):
        if snap["business_hash"] != business_hash:
            continue
        _verify_package_files(snap, settings.exports_dir)
        _heal_reuse(store, engine, task_id, actor, snap)
        store.insert_attempt(task_id, utc_now_iso(), actor.user_id, "reused", snap["id"], None)
        return {"snapshot_id": snap["id"],
                "dir": settings.exports_dir / snap["artifact_root"],
                "reused": True}

    # 5（新批次）. 同范围、业务清单其余部分变化（权限/批准元数据/代码版本）
    # → 显式新批次：新快照 prev_snapshot_id 关联，状态保持 exported
    prev_id = latest["id"] if latest is not None else None
    from_status = "approved" if task.status == TaskStatus.APPROVED else "exported"

    # 6. 组装包文件（资产已在一致性校验验证源文件；字节读入内存随协议落盘）
    files: dict[str, bytes] = {}
    for entry in business["objects"]:
        obj = store.get_object(entry["object_id"], entry["version"])
        files[f"objects/{entry['object_id']}.json"] = canonical_json({
            "object_id": obj.object_id, "version": obj.version, "otype": obj.otype.value,
            "title": obj.title, "body": obj.body, "image_refs": obj.image_refs,
            "applicability": obj.applicability,
            "source_refs": [s.model_dump() for s in obj.source_refs],
            "access_labels": obj.access_labels, "revision_of": obj.revision_of,
            "created_in_task": obj.created_in_task,
            "content_hash": entry["content_hash"]})
    for fid, info in business["relations"].items():
        rels = store.get_flow_relations(fid, info["flow_version"])
        files[f"relations/{fid}.json"] = canonical_json({
            "flow_object_id": fid, "flow_version": info["flow_version"],
            "steps": [r.model_dump() for r in rels]})
    for a in business["assets"]:
        files[f"assets/{Path(a['rel_path']).name}"] = Path(a["rel_path"]).read_bytes()
    files["report.html"] = render_html(collect_report_data(store, task_id, actor))

    sid = ids.new_snapshot_id()
    ts = utc_now_iso()
    manifest = {**business,
                "kind": "package", "snapshot_id": sid, "ts": ts,
                "operator": actor.user_id, "prev_snapshot_id": prev_id,
                "files": {rel: sha256_hex(data) for rel, data in sorted(files.items())}}
    manifest_bytes = canonical_json(manifest)
    store.insert_snapshot({"id": sid, "kind": "package", "ts": ts,
                           "operator": actor.user_id, "task_id": task_id,
                           "manifest": manifest, "manifest_hash": canonical_hash(manifest),
                           "business_hash": business_hash, "prev_snapshot_id": prev_id})

    # 导出前置取 token（同态换发，maybe_approve_task 同模式）；ready 同事务推进状态
    got = store.try_acquire_task(task_id, {from_status}, None, to_status=from_status)
    if got is None:
        raise StateTransitionError(f"任务 {task_id} 状态已变化，本次导出未执行（快照保持 preparing，可恢复）")
    _, token = got

    def _on_ready(conn) -> None:
        append_event(conn, actor=actor.user_id, action="export_package",
                     entity_type="snapshot", entity_id=sid, task_id=task_id,
                     details={"path": f"{sid}/manifest.json",
                              "objects": len(business["objects"]),
                              "assets": len(business["assets"]),
                              "prev_snapshot_id": prev_id})
        transition_in_conn(conn, task_id, token, from_status, "exported",
                           actor=actor.user_id,
                           note=("export package 成功" if from_status == "approved"
                                 else "显式新批次（同一有效批准范围）"))

    write_artifact(store, engine, sid, settings.exports_dir, manifest_bytes,
                   filename="manifest.json", extra_files=files, on_ready=_on_ready)
    store.insert_attempt(task_id, utc_now_iso(), actor.user_id, "created", sid, None)
    return {"snapshot_id": sid, "dir": settings.exports_dir / sid, "reused": False}
