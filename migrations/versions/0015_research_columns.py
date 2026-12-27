"""深度调研和多轮问答要用的列

Revision ID: 0015
Revises: 0014

runs      kind（普通问答 / 深度调研）、document_ids（只查这些文档）、checklist（调研清单）、
          conversation_id + turn_no（多轮问答：属于哪个对话、第几轮）
attempts  deadline_at（截止时间）、takeovers（接管过几次）、两份 token 预算的余额、
          context（跑完时的完整上下文，下一轮追问接着用）
llm_calls item_no（第几项）、reserved_tokens（预扣了多少）；duration_ms 可以为空，
          因为深度调研的调用在发请求之前就先记一行
documents name（给人看的名字，确认调研范围时用；title 要参与搜索，不能为了好看去改）

为什么把“接管几次”单独记一列：以前用 lease_epoch 推算（epoch - 1）。深度调研等用户确认之后
要重新领取一次，epoch 也会加 1，这不是接管，不能占掉“最多接管 3 次”里的一次。

回退：有了深度调研的数据以后不要回退，status = 'waiting' 的执行旧代码不认识。
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision = "0015"
down_revision = "0014"


def upgrade() -> None:
    op.add_column("runs", sa.Column("kind", sa.Text, nullable=False, server_default="qa"))
    op.create_check_constraint("ck_runs_kind", "runs", "kind IN ('qa', 'research')")
    op.add_column("runs", sa.Column("document_ids", ARRAY(sa.BigInteger)))
    op.add_column("runs", sa.Column("checklist", JSONB))
    op.add_column("runs", sa.Column("conversation_id", sa.Integer,
                                    sa.ForeignKey("runs.id", ondelete="CASCADE")))
    op.add_column("runs", sa.Column("turn_no", sa.Integer, nullable=False, server_default="1"))
    # 两个标签页同时追问时，只有一个能写成这一轮
    op.create_index("ux_runs_conversation_turn", "runs", ["conversation_id", "turn_no"],
                    unique=True, postgresql_where=sa.text("conversation_id IS NOT NULL"))

    op.add_column("attempts", sa.Column("deadline_at", sa.DateTime(timezone=True)))
    op.add_column("attempts", sa.Column("takeovers", sa.Integer, nullable=False,
                                        server_default="0"))
    op.add_column("attempts", sa.Column("search_tokens_left", sa.Integer))
    op.add_column("attempts", sa.Column("write_tokens_left", sa.Integer))
    op.add_column("attempts", sa.Column("context", JSONB))
    op.create_index("ix_attempts_waiting_deadline", "attempts", ["deadline_at"],
                    postgresql_where=sa.text("status = 'waiting'"))
    # 旧数据：每次领取都发过一条 attempt_started，第一次之外的都是接管
    op.execute(
        "UPDATE attempts a SET takeovers = e.times - 1 FROM ("
        "  SELECT (payload->>'attempt_id')::int AS attempt_id, count(*) AS times"
        "  FROM events WHERE type = 'attempt_started' GROUP BY 1) e"
        " WHERE a.id = e.attempt_id AND e.times > 1")
    op.execute("UPDATE attempts SET deadline_at = started_at + interval '20 minutes'"
               " WHERE status = 'running'")

    op.add_column("llm_calls", sa.Column("item_no", sa.Integer, nullable=False,
                                         server_default="0"))
    op.add_column("llm_calls", sa.Column("reserved_tokens", sa.Integer))
    op.alter_column("llm_calls", "duration_ms", nullable=True)

    op.add_column("documents", sa.Column("name", sa.Text))


def downgrade() -> None:
    op.drop_column("documents", "name")
    op.alter_column("llm_calls", "duration_ms", nullable=False)
    op.drop_column("llm_calls", "reserved_tokens")
    op.drop_column("llm_calls", "item_no")
    op.drop_index("ix_attempts_waiting_deadline", "attempts")
    for column in ("context", "write_tokens_left", "search_tokens_left", "takeovers",
                   "deadline_at"):
        op.drop_column("attempts", column)
    op.drop_index("ux_runs_conversation_turn", "runs")
    op.drop_constraint("ck_runs_kind", "runs")
    for column in ("turn_no", "conversation_id", "checklist", "document_ids", "kind"):
        op.drop_column("runs", column)
