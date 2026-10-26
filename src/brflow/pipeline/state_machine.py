"""任务状态机：显式转换表 + run_token 并发保护。

状态推进由程序负责（AGENTS.md §5）：所有合法转换先经 TRANSITIONS 白名单校验，
再以 commit_as_executor 条件写（WHERE id+run_token+status）落库——旧执行者在
被接管后提交必然 rowcount=0 被拒。成功后同批追加 task_transition 审计事件。

并发注意（T4 评审结论）：try_acquire_task 返回的 BuildTask 快照在极端竞态下
可能反映后继接管者；一律以返回元组中的 token 为权威，并发判断依赖
commit_as_executor 的条件写，不信任快照字段。
"""

from ..audit.service import append_event
from ..errors import StateTransitionError
from ..models.tasks import BuildTask
from ..storage.repo import Store
from ..storage.tables import build_tasks
from ..util import utc_now_iso

# 键=(from, to)，值=触发说明。publishing/published 为 P2+ 预留，不进转换表。
TRANSITIONS: dict[tuple[str, str], str] = {
    ("new", "processing"): "task run",
    ("processing", "pending_review"): "草稿+检查完成",
    ("processing", "failed"): "异常/中断",
    ("failed", "processing"): "task resume",
    ("processing", "processing"): "task resume 接管遗留任务",
    ("pending_review", "approved"): "范围内全部有效批准且阻断 Finding 已消解",
    ("approved", "pending_review"): "批准后修订",
    ("exported", "pending_review"): "导出后修订/新批次范围变化",
    ("pending_review", "failed"): "异常",
    ("approved", "exported"): "export package 成功",
    ("exported", "exported"): "显式新批次（同一有效批准范围）",
}


def assert_can_transition(from_status: str, to_status: str) -> None:
    """(from, to) 不在转换表内 → StateTransitionError。"""
    if (from_status, to_status) not in TRANSITIONS:
        raise StateTransitionError(f"状态转换不允许：{from_status} → {to_status}")


def acquire(store: Store, task_id: str, from_statuses: set[str],
            expect_token: str | None) -> tuple[BuildTask, str]:
    """封装 try_acquire_task；未命中（状态漂移/已被接管）→ StateTransitionError。

    返回元组中的 token 是唯一权威凭据；快照字段不做并发判断依据。
    """
    got = store.try_acquire_task(task_id, from_statuses, expect_token)
    if got is None:
        raise StateTransitionError("任务状态不允许该操作，或已被其他执行者接管")
    return got


def transition(store: Store, engine, task_id: str, token: str,
               from_status: str, to_status: str, actor: str, note: str = "") -> BuildTask:
    """校验转换 → run_token 条件写推进状态 → 追加审计事件。

    注意：状态提交与审计事件分属两个事务（P0 已知崩溃窗口，见交付说明 §1.6(b)）；
    同事务版本见 transition_in_conn（供修订/导出等需要在业务事务内推进的调用方）。
    失败（含旧执行者）抛 StateTransitionError，不产生任何写入。

    commit_as_executor 只 patch {"status": ...}（不含 checkpoint，无完整性问题）。
    返回提交后的最新任务快照。提交被拒（含旧执行者）→ StateTransitionError。
    """
    assert_can_transition(from_status, to_status)
    ok = store.commit_as_executor(task_id, token, from_status, {"status": to_status})
    if not ok:
        raise StateTransitionError(
            f"提交被拒：任务 {task_id} 不再处于 {from_status}，或执行者已失效（被新执行者接管）")
    with engine.begin() as conn:
        append_event(conn, actor=actor, action="task_transition",
                     entity_type="task", entity_id=task_id,
                     details={"from": from_status, "to": to_status, "note": note,
                              "at": utc_now_iso()})
    return store.get_task(task_id)


def transition_in_conn(conn, task_id: str, token: str, from_status: str,
                       to_status: str, actor: str, note: str = "") -> None:
    """在**调用方事务的 conn** 上校验白名单并条件推进状态 + 追加事件。

    与 transition 的差异：不另开事务——状态推进、审计事件与调用方业务写入
    （对象包导出场景为快照 ready）同事务提交，满足"业务变更 + 状态推进 +
    审计事件 = 同一事务"纪律。条件写未命中 → StateTransitionError，
    调用方事务整体回滚（快照保持 preparing，可恢复）。
    """
    assert_can_transition(from_status, to_status)
    stmt = build_tasks.update().where(
        build_tasks.c.id == task_id,
        build_tasks.c.run_token == token,
        build_tasks.c.status == from_status,
    ).values(status=to_status, updated_at=utc_now_iso())
    if conn.execute(stmt).rowcount != 1:
        raise StateTransitionError(
            f"提交被拒：任务 {task_id} 不再处于 {from_status}，或执行者已失效（被新执行者接管）")
    append_event(conn, actor=actor, action="task_transition",
                 entity_type="task", entity_id=task_id,
                 details={"from": from_status, "to": to_status, "note": note,
                          "at": utc_now_iso()})
