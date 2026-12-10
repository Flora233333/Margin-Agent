"""M3b 治理：attempts 按创建时间建索引（每小时提交配额），新表 user_dispatch（按用户公平轮转游标）

Revision ID: 0009
Revises: 0008

- ix_attempts_created_at：每次提交和重新生成都要数“这个用户最近 1 小时新建了几条 attempt”
  （runs.py）。有了创建时间上的 B+ 树索引，不管历史上攒了多少万条旧记录，PG 直接跳到索引末尾
  “最近 1 小时”那一小段，不用扫旧数据。
- user_dispatch：记录每个用户“最近一次被 dispatcher 派发任务的时间”（M3b-5 公平调度用）。
  单独拆成一张两列小表、而不往 users 表加一列：dispatcher 派单事务里要等 RabbitMQ 网络确认，
  如果去 UPDATE users 表，会锁住该用户在 users 表的行，反过来卡住用户此时点“提交”
  （提交也要锁 users 行算配额）。拆开后两者井水不犯河水。
"""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"

TIMESTAMP = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_index("ix_attempts_created_at", "attempts", ["created_at"])
    op.create_table(
        "user_dispatch",
        sa.Column(
            "owner_id",
            sa.Integer,
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("last_sent_at", TIMESTAMP, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("user_dispatch")
    op.drop_index("ix_attempts_created_at", table_name="attempts")
