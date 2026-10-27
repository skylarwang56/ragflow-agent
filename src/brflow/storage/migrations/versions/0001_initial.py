"""P0 初始 schema（SQLite；MySQL 迁移属 P2+ 独立工作）

Revision ID: 0001
Revises:

Schema 变更记录（同文件修订先例：T11 stage_results 列）：
- R4（2026-10）：audit_events.prev_hash 唯一约束（定义见 storage/tables.py，
  本迁移经 metadata.create_all 生效）——合法链中每个 hash 只能作为 prev 出现
  一次，并发第二个追加必然 IntegrityError，由 append_event 同事务重读链头重试；
  跨连接/跨进程断链不可再发生。新建库由此获得保护；已应用本迁移的旧库不会
  重跑（无唯一约束），由后续迁移 0002 补建索引（历史数据损坏显式拒绝升级）。
"""
from alembic import op

from brflow.storage.tables import metadata

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    metadata.create_all(op.get_bind())
    bind = op.get_bind()
    bind.exec_driver_sql(
        "CREATE TRIGGER IF NOT EXISTS audit_events_no_update BEFORE UPDATE ON audit_events "
        "BEGIN SELECT RAISE(ABORT, 'audit_events 为追加-only：禁止 UPDATE'); END;"
    )
    bind.exec_driver_sql(
        "CREATE TRIGGER IF NOT EXISTS audit_events_no_delete BEFORE DELETE ON audit_events "
        "BEGIN SELECT RAISE(ABORT, 'audit_events 为追加-only：禁止 DELETE'); END;"
    )


def downgrade() -> None:
    raise NotImplementedError("P0 不支持降级")
