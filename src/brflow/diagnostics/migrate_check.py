"""迁移库检查（计划 Task 18）。

偏离注明：计划原文为"全表 JSON 导出 + 计数与逐对象 hash 复核"（spec §5.2 的
migrate-db 语义）。本任务简报将 P0 ``--check`` 的核心语义收敛为**迁移版本三态
检查**（未初始化 / 落后 / 一致）；全量导出复核不在本轮实现（遗留项记录于交付
说明）。"SQLite 自测，不代表 MySQL 兼容"的声明由 CLI 呈现层附加。
"""
from sqlalchemy.exc import OperationalError

from ..storage.schema import current_revision, head_revision

_UNINITIALIZED_TABLE = "库未初始化（缺少迁移版本表）：请先运行 brflow init"
_UNINITIALIZED_ROW = "库未初始化（无迁移版本记录）：请先运行 brflow init"


def migrate_check(engine) -> dict:
    """三态检查，返回 ``{ok, current, head, mismatch_reason}``：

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
