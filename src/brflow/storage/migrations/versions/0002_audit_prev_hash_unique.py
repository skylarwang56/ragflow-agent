"""R4 并发保护补齐：为旧 0001 库补 audit_events.prev_hash 唯一约束（F3）。

Revision ID: 0002
Revises: 0001

- 新建库：0001 经 metadata.create_all 已含 prev_hash 内联唯一约束，本迁移
  检测到既有保护后幂等跳过；
- 旧 0001 库（复核 F3）：已应用 0001 不会重跑，prev_hash 无唯一约束、并发
  追加仍可断链——本迁移补齐保护，使升级后的旧库与新建库逐字段一致；
- 实现方式：SQLite 不支持 ``ALTER TABLE ADD CONSTRAINT``，``CREATE UNIQUE
  INDEX`` 在 SQLAlchemy 反射中也不会归并进 get_unique_constraints（与新建库
  的内联约束不一致，诊断/校验工具难以统一判断）——故按 SQLite 标准流程以
  当前 metadata 重建表（staging 建表 → 复制数据 → 换名 → 重建追加-only
  触发器）；
- 原子性（按 pysqlite 实测订正，复审）：staging 建表属 DDL，pysqlite 驱动下
  autocommit 逃逸、**不随 alembic 事务回滚**——失败仅可能残留**空**
  ``audit_events_new``（建表前 ``DROP TABLE IF EXISTS`` 先清理历史残留，
  重试升级自愈）；自数据复制起的后续步骤在同一事务内，失败整体回滚——
  旧表、数据与追加-only 触发器在任何失败路径下均完好无损；
- 历史数据已存在重复 prev_hash（链已损坏/曾并发断链）→ 建表前预检即显式
  拒绝升级并保留原数据：版本停在 0001，由人工隔离处理该库，不得静默删除
  事件或清空任务。
"""
from alembic import op
from sqlalchemy import MetaData, inspect

from brflow.storage.tables import audit_events

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

_REJECT_MSG = ("历史审计数据存在重复 prev_hash，审计链已损坏，拒绝升级；"
               "原数据未改动，请隔离处理该库（brflow doctor / 人工核查），"
               "不得在无并发保护状态下继续使用")

_NO_UPDATE_TRIGGER = (
    "CREATE TRIGGER audit_events_no_update BEFORE UPDATE ON audit_events "
    "BEGIN SELECT RAISE(ABORT, 'audit_events 为追加-only：禁止 UPDATE'); END;")
_NO_DELETE_TRIGGER = (
    "CREATE TRIGGER audit_events_no_delete BEFORE DELETE ON audit_events "
    "BEGIN SELECT RAISE(ABORT, 'audit_events 为追加-only：禁止 DELETE'); END;")


def _prev_hash_protected(bind) -> bool:
    """prev_hash 唯一保护是否已存在（内联约束或唯一索引任一）。"""
    insp = inspect(bind)
    for c in insp.get_unique_constraints("audit_events"):
        if list(c["column_names"]) == ["prev_hash"]:
            return True
    for ix in insp.get_indexes("audit_events"):
        if ix.get("unique") and list(ix["column_names"]) == ["prev_hash"]:
            return True
    return False


def upgrade() -> None:
    bind = op.get_bind()
    if not inspect(bind).has_table("audit_events"):
        return  # 空库无审计表，无需保护
    if _prev_hash_protected(bind):
        return  # 新建库（0001 已含内联约束）：幂等跳过
    duplicates = bind.exec_driver_sql(
        "SELECT COUNT(*) FROM (SELECT prev_hash FROM audit_events "
        "GROUP BY prev_hash HAVING COUNT(*) > 1)").scalar()
    if duplicates:
        raise RuntimeError(
            f"{_REJECT_MSG}（重复组数：{duplicates}）")
    # pysqlite 下 DDL autocommit：staging 建表不随事务回滚，上次失败尝试可能
    # 残留空 audit_events_new——建表前先清理，保证重试自愈、无残留依赖
    bind.exec_driver_sql("DROP TABLE IF EXISTS audit_events_new")
    # 预检通过 → 重建表（staging 与当前定义完全一致，含内联 UNIQUE(prev_hash)）
    staging_meta = MetaData()
    staging = audit_events.to_metadata(staging_meta, name="audit_events_new")
    staging_meta.create_all(bind)
    cols = ", ".join(c.name for c in audit_events.columns)
    bind.exec_driver_sql(
        f"INSERT INTO audit_events_new ({cols}) SELECT {cols} FROM audit_events")
    # DROP TABLE 连带删除旧表上的追加-only 触发器，换名后按 0001 原文重建
    bind.exec_driver_sql("DROP TABLE audit_events")
    bind.exec_driver_sql("ALTER TABLE audit_events_new RENAME TO audit_events")
    bind.exec_driver_sql(_NO_UPDATE_TRIGGER)
    bind.exec_driver_sql(_NO_DELETE_TRIGGER)


def downgrade() -> None:
    raise NotImplementedError("P0 不支持降级")
