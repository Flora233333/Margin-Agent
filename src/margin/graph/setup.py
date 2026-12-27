"""部署时建断点用的表：python -m margin.graph.setup。compose 的 migrate 服务在 Alembic 之后运行它。

表结构由 LangGraph 自己管，升级这个库时它会按自己的迁移记录补上改动，所以不写进 Alembic。
重复运行没有影响。
"""

from __future__ import annotations

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from sqlalchemy import Engine

from ..db import get_engine
from .saver import CONNECTION, SCHEMA, connection_url


def setup(engine: Engine) -> None:
    # 要用自动提交的连接：setup() 会并发建索引（CREATE INDEX CONCURRENTLY），不能放在事务里
    with psycopg.connect(connection_url(engine), **CONNECTION) as conn:
        conn.execute(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}")
        PostgresSaver(conn).setup()


if __name__ == "__main__":
    setup(get_engine())
    print("断点表已就绪")
