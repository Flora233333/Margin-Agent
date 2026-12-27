"""steps 加 item_no、turn：一轮模型调用可以有多个工具，深度调研还要分“第几项”

Revision ID: 0014
Revises: 0013

原来 step_no 就是模型的轮次，一轮调用两个工具就会撞号。现在分开记：
  item_no  第几项，0 是主流程（深度调研每一项由一个子 Agent 查，各自从 0 开始编步骤号）
  step_no  这一项里的第几次工具调用
  turn     来自第几轮模型调用，和 llm_calls.step_no 对应（那一列记的一直是轮次，列名不改）

item_no 不能为空：唯一约束把两个空值当成不同的值，用空值表示“主流程”就挡不住重复的步骤。

回退：有了深度调研的数据以后，同一个 step_no 会出现在不同的项里，旧约束加不回去。
"""

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"


def upgrade() -> None:
    op.add_column("steps", sa.Column("item_no", sa.Integer, nullable=False, server_default="0"))
    op.add_column("steps", sa.Column("turn", sa.Integer))
    op.execute("UPDATE steps SET turn = step_no")
    op.alter_column("steps", "turn", nullable=False)
    op.drop_constraint("steps_attempt_id_step_no_key", "steps")
    op.create_unique_constraint("uq_steps_item_step", "steps", ["attempt_id", "item_no", "step_no"])


def downgrade() -> None:
    op.drop_constraint("uq_steps_item_step", "steps")
    op.create_unique_constraint("steps_attempt_id_step_no_key", "steps", ["attempt_id", "step_no"])
    op.drop_column("steps", "turn")
    op.drop_column("steps", "item_no")
