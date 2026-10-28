"""findings.subject_labels 补列：draft 配对资源映射持久化（P1 PR-2，交付说明 §1.2 F1）。

Revision ID: 0003
Revises: 0002

- 新建库：tables.py metadata 已含 subject_labels，0001 建表自带，本迁移检测
  到既有列后幂等跳过；
- 存量库（0001/0002 建制的旧库）：SQLite ``ALTER TABLE ADD COLUMN``（可空
  JSON，无默认值），轻量 DDL；存量行该列为 NULL → 读取侧按既有 stage_results
  回退解析（``review/findings_acl.py``），不回填、不改写历史记录；
- 原子性与停写窗口：ADD COLUMN 持 SQLite 写锁（毫秒级），失败即回滚、原数据
  不动；升级应在停写窗口执行（与 0002 口径一致）；
- 消解与展示的语义变化：新 finding 依赖持久化映射（stage_results 丢失后仍可
  判定）；畸形映射结构按"主体不可解析"默认拒绝，无放行分支（AGENTS §11.1）。
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    columns = {c["name"] for c in inspect(bind).get_columns("findings")}
    if not columns:
        return  # 无 findings 表（异常库）：交由 doctor 诊断，不在迁移中造表
    if "subject_labels" in columns:
        return  # 新建库已含该列：幂等跳过
    op.add_column("findings", sa.Column("subject_labels", sa.JSON, nullable=True))


def downgrade() -> None:
    raise NotImplementedError("P0 不支持降级")
