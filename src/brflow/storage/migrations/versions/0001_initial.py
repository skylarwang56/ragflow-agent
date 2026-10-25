"""P0 初始 schema（SQLite；MySQL 迁移属 P2+ 独立工作）

Revision ID: 0001
Revises:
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
