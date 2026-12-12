"""M5 调用账本：新增 llm_calls 表记录每次模型 HTTP 请求的耗时、TTFT、Token 与多层重试序号

Revision ID: 0011
Revises: 0010

- 为什么单独建 llm_calls 表而不复用 steps 表：
  steps 只记录“成功执行完一次工具调用的 Agent 轮次”，但一次 attempt 里实际发出的模型请求远不止这些：
  后台并行的理解题目（understand）、最后的撰写回答（compose）、未调工具的协议修复轮、
  第 1 层 HTTP 429/502/503 退避重试、单轮流式超时/断流原地重做、以及旧 worker 被接管前已发出的请求。
  把每次真实发出的 HTTP 调用按追加方式单独记账，才能准确还原单题成本、TTFT 与各层重试开销。
- started_at + turn_retry + http_retry：
  后台 understand 线程与主循环并行执行，落库自增 id 未必等于发起顺序，因此单列 started_at 用于排序；
  turn_retry（0/1）与 http_retry（0..3）区分同一轮里的两层重试。
- prompt_tokens / completion_tokens / first_token_ms 均可空：
  非流式或未出首字即报错时 first_token_ms 为 NULL；断流缺 usage 时 Token 存 NULL，不填 0 污染均值。
"""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"

TIMESTAMP = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "llm_calls",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("attempt_id", sa.Integer, sa.ForeignKey("attempts.id"), nullable=False),
        sa.Column("lease_epoch", sa.Integer, nullable=False),
        sa.Column("purpose", sa.Text, nullable=False),
        sa.Column("step_no", sa.Integer, nullable=True),
        sa.Column("turn_retry", sa.Integer, server_default="0", nullable=False),
        sa.Column("http_retry", sa.Integer, server_default="0", nullable=False),
        sa.Column("model", sa.Text, nullable=False),
        sa.Column("started_at", TIMESTAMP, nullable=False),
        sa.Column("wait_ms", sa.Integer, nullable=False),
        sa.Column("first_token_ms", sa.Integer, nullable=True),
        sa.Column("duration_ms", sa.Integer, nullable=False),
        sa.Column("prompt_tokens", sa.Integer, nullable=True),
        sa.Column("completion_tokens", sa.Integer, nullable=True),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("created_at", TIMESTAMP, server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_llm_calls_attempt_id", "llm_calls", ["attempt_id"])


def downgrade() -> None:
    op.drop_index("ix_llm_calls_attempt_id", table_name="llm_calls")
    op.drop_table("llm_calls")
