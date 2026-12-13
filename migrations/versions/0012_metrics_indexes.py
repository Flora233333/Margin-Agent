"""M6 监控指标滑窗索引：为 5 分钟窗口聚合查询补充时间列索引

Revision ID: 0012
Revises: 0011

为什么要补这 4 个索引：
  Prometheus 每 5 秒抓取一次 /metrics，API 的快照采集器（最大每 4 秒刷新一次）要聚合“最近 5 分钟”内：
    - 已结束的 attempt（交付结果分布、撰写降级、无引文放行） -> attempts(finished_at) 部分索引
    - 模型调用账本（成功率、P95 耗时/TTFT/等牌、L1/L2 重试） -> llm_calls(created_at)
    - 接管与理解降级事件（attempt_started epoch>1、run_understood degraded） -> events(created_at)
    - 工具超时可修正错误（tool_timeout） -> steps(created_at)
  加上时间 B-Tree 索引后，无论历史跑了几十万步，优化器都能选择时间范围索引扫描而非全表顺序扫描。
"""

import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"


def upgrade() -> None:
    op.create_index(
        "ix_attempts_finished_at",
        "attempts",
        ["finished_at"],
        postgresql_where=sa.text("finished_at IS NOT NULL"),
    )
    op.create_index("ix_steps_created_at", "steps", ["created_at"])
    op.create_index("ix_llm_calls_created_at", "llm_calls", ["created_at"])
    op.create_index("ix_events_created_at", "events", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_events_created_at", table_name="events")
    op.drop_index("ix_llm_calls_created_at", table_name="llm_calls")
    op.drop_index("ix_steps_created_at", table_name="steps")
    op.drop_index(
        "ix_attempts_finished_at",
        table_name="attempts",
        postgresql_where=sa.text("finished_at IS NOT NULL"),
    )
