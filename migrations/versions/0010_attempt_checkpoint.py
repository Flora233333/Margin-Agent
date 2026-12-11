"""M4 可靠性：attempts 加 checkpoint（JSONB）用于崩溃后断点续跑

Revision ID: 0010
Revises: 0009

- attempts.checkpoint：每完成一步工具调用，worker 在提交 steps / events 的同一个事务里覆盖写入
  最新断点（当前发给模型的对话 messages、工具共享状态 episode_state、停止条件计数器 loop_counters
  等）。如果该 worker 中途崩溃或卡死，接管的新 worker 领取租约后读出这份断点就能从下一步无缝接续，
  不用把前面十几轮重新跑一遍。
- 放在 attempts 而不是 steps：steps 表永久保留每一步历史供前端回放和导出，而断点只保留“最新一步”
  的一份快照；执行进入终态（completed / failed / cancelled）后即清空为 NULL，不长期占空间。
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0010"
down_revision = "0009"


def upgrade() -> None:
    op.add_column("attempts", sa.Column("checkpoint", JSONB, nullable=True))


def downgrade() -> None:
    op.drop_column("attempts", "checkpoint")
