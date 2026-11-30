"""brflow CLI（计划 Task 17/18）：参数解析 + 依赖组装 + 中文结果打印。

边界（plan Task 17/18 / spec §4.4）：
- 业务规则一律在 service 层；本模块只做参数解析、依赖组装（load_settings →
  open_store → actor）与中文结果打印，不做业务判断；
- 错误统一 ``except BrflowError`` → stderr 中文 + 退出码 1；不裸 traceback；
- 所有受控命令 ``--as-user`` 必填，未知身份默认拒绝（UnknownIdentityError → 1）；
- ``publish`` 已接通发布薄入口（2026-10-30，plan/apply/resume/check，实现委托
  ``integration/publish_entry.py``）；真实网络写入需 ``--grant`` 并复述 batch_id，
  凭据仅经 ``--key-file``/环境变量；
- 角色（spec §11.1，T18 对齐收口，方案从简：viewer 可读 / admin 可审）：
  import-docs 与 task create/run/resume 需 admin；task/review 的 list|show 为
  只读 → viewer 即可；audit verify 属审计 → admin；export 已有各自门禁；
  doctor 不要求身份（身份配置损坏本身是诊断对象）；migrate-db --check 为只读
  诊断 → viewer 即可；
- doctor / migrate-db --check 在 open_store 之前分发：它们恰恰要在"库落后/
  未初始化"时给出结构化结论，不能被 open_store 的守卫先拦下。
"""
import argparse
import json
import sys
from pathlib import Path

from .auth.service import can_see, load_identities, require_role
from .bootstrap import _open_validated_engine, init_store, open_store, upgrade_store
from .config import Settings, load_settings
from .diagnostics import (audit_chain_check, doctor_report,
                          full_object_hash_check)
from .diagnostics.migrate_check import migrate_check
from .errors import BrflowError
from .export.package import export_package
from .export.report import export_report
from .models.enums import FindingResolution, Role, TaskStatus
from .models.tasks import BuildTask
from .pipeline.ingest import register_document
from .pipeline.runner import run_task
from .query.service import query_flow, query_step
from .review.revision import edit_draft, revise_flow
from .review.service import approve, reject, resolve
from .storage import ids
from .storage.schema import head_revision


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    args = _build_parser().parse_args(argv)
    try:
        return _dispatch(args)
    except BrflowError as e:
        print(f"错误：{e}", file=sys.stderr)
        return 1


# ---------------------------------------------------------------- 参数定义

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="brflow",
                                description="Better Rag flow（BR flow）P0 离线骨架")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("init", help="初始化新库（显式创建；已有库请勿重复 init）")
    sp.add_argument("--identities", type=Path, default=None, help="身份种子文件（复制到配置位置）")
    sp.add_argument("--isolate-corrupted", action="store_true",
                    help="已存在文件损坏/未初始化时，移入隔离名后重建（默认直接失败）")

    sp = sub.add_parser("db")
    dbs = sp.add_subparsers(dest="dbcmd", required=True)
    dbs.add_parser("upgrade", help="显式执行待定 schema 迁移（普通命令不自动升级）")

    sp = sub.add_parser("import-docs", help="注册资料（.json 演示载荷 / .docx 真实解析，资产复制入 assets_dir）")
    sp.add_argument("json", type=Path, nargs="+",
                    help="资料文件：.json 演示载荷（一 JSON 一文档）或 .docx 真实文件")
    sp.add_argument("--fictional", action="store_true",
                    help="声明所导入 DOCX 的内容为虚构/测试资料；原始业务资料请使用 --authorized-real")
    sp.add_argument("--authorized-real", action="store_true",
                    help="已获准的真实 DOCX，仅供本机测试（需 BRFLOW_ALLOW_REAL_LOCAL_TEST=true）")
    sp.add_argument("--as-user", required=True)

    sp = sub.add_parser("task")
    ts = sp.add_subparsers(dest="taskcmd", required=True)
    sp = ts.add_parser("create", help="创建构建任务")
    sp.add_argument("--document", nargs="+", required=True, help="文档 ID（import-docs 输出）")
    sp.add_argument("--as-user", required=True)
    sp = ts.add_parser("list", help="任务清单")
    sp.add_argument("--as-user", required=True)
    sp.add_argument("--format", choices=("text", "json"), default="text")
    sp = ts.add_parser("show", help="任务详情（含检查点与范围对象状态）")
    sp.add_argument("task_id")
    sp.add_argument("--as-user", required=True)
    sp = ts.add_parser("run", help="运行任务（new 领取；failed/processing 接管续跑）")
    sp.add_argument("task_id")
    sp.add_argument("--as-user", required=True)
    sp = ts.add_parser("resume", help="续跑 failed/processing 任务（按检查点续，run 同入口）")
    sp.add_argument("task_id")
    sp.add_argument("--as-user", required=True)

    sp = sub.add_parser("review")
    rs = sp.add_subparsers(dest="reviewcmd", required=True)
    sp = rs.add_parser("list", help="待确认项 + 证据明细")
    sp.add_argument("--task", default=None)
    sp.add_argument("--as-user", required=True)
    sp.add_argument("--format", choices=("text", "json"), default="text")
    sp = rs.add_parser("show", help="单条发现详情")
    sp.add_argument("finding_id")
    sp.add_argument("--as-user", required=True)
    sp = rs.add_parser("approve", help="批准对象版本（绑定 id+version+hash，幂等）")
    sp.add_argument("object_id")
    sp.add_argument("--version", type=int, required=True)
    sp.add_argument("--note", default="")
    sp.add_argument("--as-user", required=True)
    sp = rs.add_parser("reject", help="驳回对象版本")
    sp.add_argument("object_id")
    sp.add_argument("--version", type=int, required=True)
    sp.add_argument("--reason", required=True)
    sp.add_argument("--as-user", required=True)
    sp = rs.add_parser("resolve", help="消解发现（resolve ≠ 批准，不触发任务状态重算）")
    sp.add_argument("finding_id")
    sp.add_argument("--decision", required=True,
                    choices=("keep_both", "reject_draft", "escalate"))
    sp.add_argument("--note", default="")
    sp.add_argument("--as-user", required=True)

    sp = sub.add_parser("draft", help="对象内容修订")
    ds = sp.add_subparsers(dest="draftcmd", required=True)
    sp = ds.add_parser("edit", help="全维度修订，统一生成新草稿版本（待审核）")
    sp.add_argument("object_id")
    sp.add_argument("--base-version", type=int, required=True)
    sp.add_argument("--set-title", default=None)
    sp.add_argument("--set-body-file", type=Path, default=None)
    sp.add_argument("--set-image-refs", nargs="*", default=None,
                    help="替换配图（资产 ID 列表）")
    sp.add_argument("--set-applicability-file", type=Path, default=None, help="适用条件（JSON）")
    sp.add_argument("--set-sources-file", type=Path, default=None, help="来源引用（JSON 数组）")
    sp.add_argument("--reason", required=True)
    sp.add_argument("--as-user", required=True)

    sp = sub.add_parser("flow", help="流程关系修订")
    fs = sp.add_subparsers(dest="flowcmd", required=True)
    sp = fs.add_parser("revise", help="生成新流程版本并重写该版本步骤关系（任务回待审核）")
    sp.add_argument("flow_id")
    sp.add_argument("--base-version", type=int, required=True)
    sp.add_argument("--relations-file", type=Path, required=True,
                    help="关系文件（JSON 数组：step_object_id/step_version/position/conditions）")
    sp.add_argument("--reason", required=True)
    sp.add_argument("--as-user", required=True)

    sp = sub.add_parser("export")
    es = sp.add_subparsers(dest="exportcmd", required=True)
    sp = es.add_parser("report", help="审核报告（HTML/MD/JSON，不推进任务状态）")
    sp.add_argument("task_id")
    sp.add_argument("--format", choices=("html", "md", "json"), default="html")
    sp.add_argument("--as-user", required=True)
    sp = es.add_parser("package", help="知识对象包 + 快照（幂等规则见 spec §9.2）")
    sp.add_argument("task_id")
    sp.add_argument("--as-user", required=True)

    sp = sub.add_parser("query")
    qs = sp.add_subparsers(dest="querycmd", required=True)
    sp = qs.add_parser("flow", help="全流程有序展开 + 缺项检查")
    sp.add_argument("flow_id")
    sp.add_argument("--version", type=int, default=None)
    sp.add_argument("--mode", choices=("preview", "formal"), default="preview")
    sp.add_argument("--format", choices=("text", "json"), default="text")
    sp.add_argument("--as-user", required=True)
    sp = qs.add_parser("step", help="单步 + 配图 + 前置条件（不无条件展开全流程）")
    sp.add_argument("step_id")
    sp.add_argument("--version", type=int, default=None)
    sp.add_argument("--in-flow", default=None)
    sp.add_argument("--flow-version", type=int, default=None)
    sp.add_argument("--mode", choices=("preview", "formal"), default="preview")
    sp.add_argument("--format", choices=("text", "json"), default="text")
    sp.add_argument("--as-user", required=True)

    sp = sub.add_parser("audit")
    as_ = sp.add_subparsers(dest="auditcmd", required=True)
    sp = as_.add_parser("verify", help="审计事件哈希链校验（admin）")
    sp.add_argument("--as-user", required=True)

    sp = sub.add_parser("migrate-db",
                        help="迁移库检查（P0 仅 --check；结构升级用 brflow db upgrade）")
    sp.add_argument("--check", action="store_true",
                    help="检查库结构版本与代码 head 是否一致（SQLite 自测，不代表 MySQL 兼容）")
    sp.add_argument("--full", action="store_true",
                    help="随 --check 做全量逻辑复核：逐对象重算 content_hash 比对"
                         "（大库耗时与对象数线性；不一致时指名对象版本）")
    sp.add_argument("--as-user", required=True)

    sub.add_parser("doctor", help="环境诊断：完整性/迁移版本/审计链/身份配置（逐项输出+总体结论）")
    sp = sub.add_parser("model-probe", help="仅发送固定虚构文字与生成图片，诊断 Qwen 接口")
    sp.add_argument("--output", type=Path, default=None, help="保存已去除密钥的虚构探针结果")

    sp = sub.add_parser("publish", help="发布薄入口（真实环境操作按执行单由 M 受控执行）")
    pubsub = sp.add_subparsers(dest="publish_cmd", required=True)

    pp = pubsub.add_parser("plan", help="编译任务 scope → 生成并展示发布计划（不写网络）")
    pp.add_argument("--task", required=True)
    pp.add_argument("--as-user", required=True)
    pp.add_argument("--base-url", required=True)
    pp.add_argument("--dataset", required=True)
    pp.add_argument("--batches-dir", type=Path, default=None)

    pp = pubsub.add_parser("apply", help="执行已保存计划：需 --grant 且复述 batch_id 确认")
    pp.add_argument("--task", required=True)
    pp.add_argument("--batch-id", required=True)
    pp.add_argument("--as-user", required=True)
    pp.add_argument("--key-file", type=Path, default=None)
    pp.add_argument("--batches-dir", type=Path, default=None)
    pp.add_argument("--grant", action="store_true", help="声明已审阅该批次计划并批准")
    pp.add_argument("--grant-note", default="")
    pp.add_argument("--yes", action="store_true", help="跳过交互复述（仅自动化测试）")

    pp = pubsub.add_parser("resume", help="恢复批次（先对账再续跑）")
    pp.add_argument("--batch-id", required=True)
    pp.add_argument("--as-user", required=True)
    pp.add_argument("--key-file", type=Path, default=None)
    pp.add_argument("--batches-dir", type=Path, default=None)

    pp = pubsub.add_parser("check", help="查看批次记账核对（单文档批次可经 --key-file 启用远端核对）")
    pp.add_argument("--batch-id", required=True)
    pp.add_argument("--batches-dir", type=Path, default=None)
    pp.add_argument("--key-file", type=Path, default=None,
                    help="可选：远端核对凭据（或环境变量 BRFLOW_RAGFLOW_API_KEY）。"
                         "不提供时仅本地记账核对，远端一致性如实未确认。")
    return p


# ---------------------------------------------------------------- 分发

def _dispatch(args) -> int:
    settings = load_settings()
    if args.cmd == "publish":
        from .integration.publish_entry import (
            cmd_publish_apply, cmd_publish_check, cmd_publish_plan, cmd_publish_resume)
        store, registry = open_store(settings)
        handlers = {"plan": cmd_publish_plan, "apply": cmd_publish_apply,
                    "resume": cmd_publish_resume, "check": cmd_publish_check}
        return handlers[args.publish_cmd](store, settings, registry, args)
    if args.cmd == "model-probe":
        from .diagnostics.qwen_probe import probe
        return probe(settings, output=args.output)
    if args.cmd == "init":
        return init_store(settings, identities=args.identities,
                          isolate_corrupted=args.isolate_corrupted)
    if args.cmd == "db":
        return upgrade_store(settings)
    if args.cmd == "doctor":
        return _cmd_doctor(settings)
    if args.cmd == "migrate-db":
        return _cmd_migrate_db(args, settings)

    store, registry = open_store(settings)
    actor = registry.actor(args.as_user)  # 未知身份 → UnknownIdentityError → 退出码 1
    _require_command_role(args, actor)
    if args.cmd == "audit":
        return _audit_verify(store)
    handler = _HANDLERS[args.cmd]
    return handler(args, settings, store, actor)


# spec §11.1（T18 对齐收口，方案从简：viewer 可读 / admin 可审）：
# - import-docs 与任务生命周期（create/run/resume）为 admin 门禁；
# - audit verify 属审计 → admin；task/review 的 list|show 为只读 → viewer 即可；
# - export 已有各自门禁（report=viewer+，package=reviewer+，T14/T15 语义）；
# - doctor 不要求身份；migrate-db --check 在自身入口做 viewer+ 门禁。
_TASK_ADMIN_CMDS = ("create", "run", "resume")
_TASK_READ_CMDS = ("list", "show")


def _require_command_role(args, actor) -> None:
    if args.cmd == "import-docs" or (args.cmd == "task" and args.taskcmd in _TASK_ADMIN_CMDS):
        require_role(actor, Role.ADMIN)  # 不足 → PermissionDeniedError（角色不足）→ 退出码 1
        return
    if args.cmd == "audit":
        require_role(actor, Role.ADMIN)
        return
    if args.cmd == "task" and args.taskcmd in _TASK_READ_CMDS:
        require_role(actor, Role.VIEWER, Role.REVIEWER, Role.ADMIN)


def _audit_verify(store) -> int:
    ok, detail = audit_chain_check(store.engine)
    if not ok:
        print("审计链校验发现问题：", file=sys.stderr)
        print(f"  - {detail}", file=sys.stderr)
        return 1
    print(f"审计链{detail}（prev_hash 链接与逐条 hash 重算全部通过）")
    return 0


def _cmd_doctor(settings) -> int:
    items = doctor_report(settings)
    print("环境诊断（逐项）：")
    for it in items:
        mark = "通过" if it["ok"] else "失败"
        print(f"- [{mark}] {it['item']}：{it['detail']}")
    ok = all(it["ok"] for it in items)
    print(f"总体：{'正常' if ok else '存在失败项（见上）'}")
    return 0 if ok else 1


def _cmd_migrate_db(args, settings) -> int:
    if not args.check:
        print("migrate-db 目前仅提供 --check（--full 需与 --check 同用）；"
              "结构升级请使用 brflow db upgrade。")
        return 2
    # 先查身份后查数据；只读诊断 viewer 即可（spec §11.1 收口）
    registry = load_identities(settings.identities_file)
    require_role(registry.actor(args.as_user), Role.VIEWER, Role.REVIEWER, Role.ADMIN)
    print("迁移库检查（SQLite 自测，不代表 MySQL 兼容）：")
    try:
        print(f"- head：{head_revision()}")
    except Exception as exc:  # PR-5 设防：与 doctor 同一边界，坏安装不得裸崩
        print(f"- head：读取失败（{exc}）")
    try:
        engine, _ = _open_validated_engine(settings)  # 组合根内部复用（同包私有约定）
    except BrflowError as exc:
        print("- current：—")
        print(f"- 结果：不一致（{exc}）", file=sys.stderr)
        return 1
    try:
        r = migrate_check(engine)
        # 全量复核仅在快检一致时有意义（落后库的内容复核无从比对基线）
        fr = (full_object_hash_check(engine)
              if r["ok"] and args.full else None)
    finally:
        engine.dispose()
    print(f"- current：{r['current'] or '—'}")
    if r["ok"]:
        print(f"- 结果：一致（current={r['current']}，head={r['head']}）")
        if fr is not None:
            if fr["ok"]:
                print(f"- 全量复核：一致（{fr['checked']} 个对象）")
                return 0
            print(f"- 全量复核：不一致（{len(fr['mismatches'])} 个对象内容哈希不符，"
                  "只读报告，不自动修复）：", file=sys.stderr)
            for m in fr["mismatches"]:
                print(f"  - {m['object_id']} v{m['version']} 内容哈希不一致",
                      file=sys.stderr)
            return 1
        return 0
    print(f"- 结果：不一致（{r['mismatch_reason']}）", file=sys.stderr)
    return 1


# ---------------------------------------------------------------- 各命令

def _cmd_import_docs(args, settings, store, actor) -> int:
    for path in args.json:
        doc_id = register_document(store, settings, path, fictional=args.fictional,
                                   authorized_real=args.authorized_real)
        print(f"doc_id={doc_id}")
    return 0


def _cmd_task(args, settings, store, actor) -> int:
    if args.taskcmd == "create":
        for doc_id in args.document:
            if store.get_document(doc_id) is None:
                raise BrflowError(f"文档不存在：{doc_id}（请先 brflow import-docs）")
        task_id = ids.new_task_id()
        store.create_task(BuildTask(task_id=task_id, status=TaskStatus.NEW,
                                    created_by=actor.user_id,
                                    document_ids=list(args.document)))
        print(f"task_id={task_id}")
        return 0
    if args.taskcmd == "list":
        return _task_list(args, store, actor)
    if args.taskcmd == "show":
        return _task_show(args, store, actor)
    # run / resume 同一入口：runner 按状态领取（new）或接管（failed/processing）续跑
    task = run_task(store, store.engine, args.task_id, actor)
    n_objects = len(task.scope.get("object_versions", {}))
    print(f"任务完成：task_id={task.task_id} 状态={task.status.value} 对象数={n_objects}")
    return 0


def _task_list(args, store, actor) -> int:
    tasks = store.list_tasks()
    if args.format == "json":
        _print_json({"tasks": [{"task_id": t.task_id, "status": t.status.value,
                                "generation": t.generation,
                                "documents": t.document_ids,
                                "created_by": t.created_by} for t in tasks]})
        return 0
    if not tasks:
        print("暂无任务")
    for t in tasks:
        print(f"{t.task_id}\t{t.status.value}\tgeneration={t.generation}"
              f"\tdocs={len(t.document_ids)}\tcreated_by={t.created_by}")
    return 0


def _task_show(args, store, actor) -> int:
    t = store.get_task(args.task_id)
    if t is None:
        raise BrflowError(f"任务不存在：{args.task_id}")
    lines = [f"task_id={t.task_id}", f"status={t.status.value}",
             f"generation={t.generation}",
             f"documents={','.join(t.document_ids) or '—'}",
             f"checkpoint_stage={t.checkpoint.stage if t.checkpoint else '—'}"]
    scope = t.scope.get("object_versions", {})
    lines.append(f"对象数={len(scope)}")
    for oid, ver in sorted(scope.items()):
        obj = store.get_object(oid, ver)
        if obj is None or not can_see(actor, obj.access_labels):
            lines.append("  - 无权限（已过滤）")  # 默认拒绝：不泄漏 ID/标题/版本
            continue
        lines.append(f"  - {oid} v{ver} {obj.review_state.value} {obj.title}")
    print("\n".join(lines))
    return 0


def _cmd_review(args, settings, store, actor) -> int:
    if args.reviewcmd == "list":
        return _review_list(args, store, actor)
    if args.reviewcmd == "show":
        require_role(actor, Role.VIEWER, Role.REVIEWER, Role.ADMIN)
        f = store.get_finding(args.finding_id)
        if f is None:
            raise BrflowError(f"发现不存在：{args.finding_id}")
        _print_json({"finding_id": f.finding_id, "task_id": f.task_id,
                     "kind": f.kind.value, "severity": f.severity.value,
                     "subject_type": f.subject_type, "subject_id": f.subject_id,
                     "subject_version": f.subject_version, "evidence": f.evidence,
                     "resolution": f.resolution.value})
        return 0
    if args.reviewcmd == "approve":
        record = approve(store, store.engine, actor, args.object_id, args.version,
                         note=args.note)
        print(f"已批准：{args.object_id} v{args.version}（review_id={record.review_id}，"
              "绑定 content_hash，重复批准幂等）")
        return 0
    if args.reviewcmd == "reject":
        record = reject(store, store.engine, actor, args.object_id, args.version,
                        args.reason)
        print(f"已驳回：{args.object_id} v{args.version}（review_id={record.review_id}）")
        return 0
    # resolve
    resolution = FindingResolution(args.decision)
    resolve(store, store.engine, actor, args.finding_id, resolution, note=args.note)
    print(f"已消解发现：{args.finding_id} → {resolution.value}"
          "（resolve 不是批准，不触发任务状态重算）")
    return 0


def _review_list(args, store, actor) -> int:
    # 先查角色后查数据（同 T14 报告纪律）；对象按 can_see 过滤，不可见只留占位
    require_role(actor, Role.VIEWER, Role.REVIEWER, Role.ADMIN)
    if args.task is not None:
        t = store.get_task(args.task)
        if t is None:
            raise BrflowError(f"任务不存在：{args.task}")
        tasks = [t]
    else:
        tasks = store.list_tasks()
    findings, objects = [], []
    for t in tasks:
        for f in store.findings_for_task(t.task_id):
            findings.append({"finding_id": f.finding_id, "task_id": t.task_id,
                             "kind": f.kind.value, "severity": f.severity.value,
                             "subject_type": f.subject_type, "subject_id": f.subject_id,
                             "resolution": f.resolution.value})
        for oid, ver in sorted(t.scope.get("object_versions", {}).items()):
            obj = store.get_object(oid, ver)
            if obj is None or not can_see(actor, obj.access_labels):
                objects.append({"object_id": None, "note": "无权限（已过滤）",
                                "task_id": t.task_id})
                continue
            objects.append({"object_id": oid, "version": ver, "title": obj.title,
                            "review_state": obj.review_state.value,
                            "task_id": t.task_id})
    if args.format == "json":
        _print_json({"findings": findings, "objects": objects})
        return 0
    print(f"发现（{len(findings)} 条）：")
    for f in findings:
        print(f"  - {f['finding_id']} [{f['severity']}/{f['kind']}] "
              f"{f['subject_type']}:{f['subject_id']} 状态={f['resolution']}")
    print(f"对象（{len(objects)} 个）：")
    for o in objects:
        if o.get("object_id") is None:
            print(f"  - {o['note']}")
        else:
            print(f"  - {o['object_id']} v{o['version']} {o['review_state']} {o['title']}")
    return 0


def _cmd_draft(args, settings, store, actor) -> int:
    changes: dict = {}
    if args.set_title is not None:
        changes["title"] = args.set_title
    if args.set_body_file is not None:
        changes["body"] = _read_text(args.set_body_file)
    if args.set_image_refs is not None:
        changes["image_refs"] = list(args.set_image_refs)
    if args.set_applicability_file is not None:
        changes["applicability"] = _read_applicability(args.set_applicability_file)
    if args.set_sources_file is not None:
        changes["sources"] = _read_sources(args.set_sources_file)
    if not changes:
        raise BrflowError("draft edit 需要至少一个 --set-* 修订项")
    v = edit_draft(store, store.engine, actor, args.object_id, args.base_version,
                   reason=args.reason, **changes)
    print(f"已生成修订版本：object_id={v.object_id} version={v.version}"
          f"（{v.review_state.value}，历史批准保留但不授权新内容）")
    return 0


def _cmd_flow(args, settings, store, actor) -> int:
    steps = _read_relations(args.relations_file)
    v = revise_flow(store, store.engine, actor, args.flow_id, args.base_version,
                    steps, reason=args.reason)
    print(f"已生成流程修订：flow_id={v.object_id} flow_version={v.version}"
          f"（{v.review_state.value}，任务回待审核）")
    return 0


def _cmd_export(args, settings, store, actor) -> int:
    if args.exportcmd == "report":
        path = export_report(store, store.engine, settings, actor, args.task_id,
                             fmt=args.format)
        print(f"已生成报告：{path}（SIMULATED，不推进任务状态）")
        return 0
    result = export_package(store, store.engine, settings, actor, args.task_id)
    manifest = _read_json(Path(result["dir"]) / "manifest.json")
    print(f"快照：{result['snapshot_id']}")
    print(f"目录：{result['dir']}")
    print(f"复用：{'是' if result['reused'] else '否'}")
    # 发布边界（AGENTS.md §6）：发布前展示目标 dataset 与对象版本清单；
    # P0 未接入发布通道，目标为 SIMULATED 声明，真实发布需另行批准。
    print("目标 dataset：SIMULATED（P0 未接入发布通道，本次仅导出离线对象包；发布属 P2+）")
    objects = manifest.get("objects", [])
    print(f"对象版本清单（{len(objects)} 个）：")
    for o in objects:
        print(f"  - {o['object_id']} v{o['version']} hash={o['content_hash'][:12]}…")
    return 0


def _cmd_query(args, settings, store, actor) -> int:
    if args.querycmd == "flow":
        result = query_flow(store, actor, args.flow_id, version=args.version,
                            mode=args.mode)
    else:
        result = query_step(store, actor, args.step_id, version=args.version,
                            in_flow=args.in_flow, flow_version=args.flow_version,
                            mode=args.mode)
    if args.format == "json":
        _print_json(result)
        return 0
    print(_render_query(result))
    return 0


def _render_query(result: dict) -> str:
    if result.get("results") == [] and "reason" in result:  # formal 空集/过滤
        # _formal_object_view() 不含 mode 键（query/service.py），文本渲染按 formal 呈现
        head = "模式：formal\n结果：空集"
        if "filtered_count" in result:  # 过滤形态：只给计数，不渲染对象内容
            head += f"（{result['filtered_count']} 项因权限已过滤）"
        return f"{head}\n原因：{result['reason']}"
    if result.get("results"):  # formal 非空：载荷按 JSON 行完整呈现（不丢字段）
        lines = ["模式：formal", f"结果：{len(result['results'])} 项"]
        lines += [json.dumps(p, ensure_ascii=False, sort_keys=True)
                  for p in result["results"]]
        return "\n".join(lines)
    lines: list[str] = []
    if "flow" in result:  # flow 展开
        flow = result["flow"]
        lines += [f"模式：{result['mode']}",
                  f"流程：{flow['object_id']} v{flow['version']} {flow['title']}"]
        for key, payload in result["objects"].items():
            lines.append(f"  - {key} {payload['title']}（{payload['otype']}）"
                         f"配图 {len(payload['images'])} 张")
        for entry in result["order"]:
            if entry.get("placeholder"):
                lines.append(f"  - {entry['note']}")
        lines.append(f"完整：{'是' if result['complete'] else '否'}")
        for m in result.get("missing", []):
            if m.get("step_object_id") is None:
                lines.append("  缺项：存在无权限步骤（已过滤，不泄漏）")
            else:
                lines.append(f"  缺项：步骤 {m['step_object_id']} v{m.get('version')} "
                             f"（{m['reason']}）")
    else:  # 单步
        obj = result["object"]
        lines += [f"模式：{result['mode']}",
                  f"对象：{obj['object_id']} v{obj['version']} {obj['title']}"
                  f"（{obj['otype']}）",
                  f"正文：{obj['body']}"]
        for a in obj["images"]:
            lines.append(f"  配图：{a['asset_id']}（{a['origin']}）")
        if obj.get("images_note"):
            lines.append(f"  {obj['images_note']}")
        for ref in result.get("in_flow") or []:
            lines.append(f"  前置：流程 {ref['flow_id']} v{ref['flow_version']} "
                         f"位置 {ref['position']} 条件 {ref['conditions']}")
        for rf in result.get("related_flows", []):
            lines.append(f"  相关流程：{rf['flow_id']} v{rf['flow_version']} "
                         f"位置 {rf['position']}")
    if result.get("note"):
        lines.append(result["note"])
    return "\n".join(lines)


# ---------------------------------------------------------------- 输入/输出小工具

def _print_json(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True))


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BrflowError(f"文件无法读取：{path}（{exc}）") from exc


def _read_json(path: Path):
    try:
        return json.loads(_read_text(path))
    except json.JSONDecodeError as exc:
        raise BrflowError(f"JSON 文件无法解析：{path}（{exc}）") from exc


def _read_relations(path: Path) -> list[dict]:
    """关系文件 → 修订条目（flow_object_id/flow_version 由修订服务以新版本补全）。

    类型/形状错误一律 BrflowError（中文、指名条目序号与字段），不裸 traceback。
    """
    data = _read_json(path)
    if not isinstance(data, list) or not data:
        raise BrflowError(f"关系文件应为非空 JSON 数组：{path}")
    entries = []
    for idx, e in enumerate(data, start=1):
        if (not isinstance(e, dict) or "step_object_id" not in e
                or "step_version" not in e or "position" not in e):
            raise BrflowError(
                f"关系文件第 {idx} 条缺少 step_object_id/step_version/position：{path}")
        try:
            entries.append({"step_object_id": str(e["step_object_id"]),
                            "step_version": int(e["step_version"]),
                            "position": int(e["position"]),
                            "conditions": e.get("conditions", {})})
        except (TypeError, ValueError) as exc:
            raise BrflowError(
                f"关系文件第 {idx} 条的 step_version/position 必须是整数，"
                f"文件：{path}（{exc}）") from exc
    return entries


def _read_applicability(path: Path) -> dict:
    """适用条件文件必须为 JSON 对象（dict() 对列表/标量的 TypeError 在此收口）。"""
    data = _read_json(path)
    if not isinstance(data, dict):
        raise BrflowError(f"适用条件文件应为 JSON 对象（键值结构）：{path}")
    return data


_SOURCE_FIELDS = ("document_id", "locator", "excerpt_hash")


def _read_sources(path: Path) -> list[dict]:
    """来源引用文件必须为 JSON 数组，每条恰含 SourceRef 三字段且类型正确
    （SourceRef(**s) 的 ValidationError 在此收口）。"""
    data = _read_json(path)
    if not isinstance(data, list):
        raise BrflowError(f"来源引用文件应为 JSON 数组：{path}")
    for idx, s in enumerate(data, start=1):
        if not isinstance(s, dict):
            raise BrflowError(f"来源引用文件第 {idx} 条应为 JSON 对象：{path}")
        if not set(s).issubset(_SOURCE_FIELDS):
            extra = sorted(set(s) - set(_SOURCE_FIELDS))
            raise BrflowError(
                f"来源引用文件第 {idx} 条含未知字段 {extra}（仅允许 "
                f"{list(_SOURCE_FIELDS)}）：{path}")
        missing = [k for k in _SOURCE_FIELDS if k not in s]
        if missing:
            raise BrflowError(f"来源引用文件第 {idx} 条缺少字段 {missing}：{path}")
        if not isinstance(s["document_id"], str) or not isinstance(s["locator"], dict) \
                or not isinstance(s["excerpt_hash"], str):
            raise BrflowError(
                f"来源引用文件第 {idx} 条类型错误：document_id/excerpt_hash 须为字符串、"
                f"locator 须为对象：{path}")
    return data


_HANDLERS = {
    "import-docs": _cmd_import_docs,
    "task": _cmd_task,
    "review": _cmd_review,
    "draft": _cmd_draft,
    "flow": _cmd_flow,
    "export": _cmd_export,
    "query": _cmd_query,
}
