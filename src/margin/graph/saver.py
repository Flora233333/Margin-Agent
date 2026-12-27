"""把断点存进 PostgreSQL，写之前检查执行权还是不是自己的。

LangGraph 自带的 PostgresSaver 不知道租约的存在。假如旧 Worker 卡住、任务被接管、旧 Worker 又醒来，
它会把自己的旧断点写成“最新的”。这时新 Worker 再崩溃，第三个 Worker 就会从错误的地方接着跑。
FencedSaver 在同一个事务里先检查 epoch 再写断点，旧 Worker 写不进来。
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from functools import cache
from typing import Any

from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from sqlalchemy import Engine, text

from ..db import STATEMENT_TIMEOUT_MS
from ..lease import Lease, LeaseLost

SCHEMA = "langgraph"  # 断点的 4 张表单独放一个 schema，不和业务表混在一起

# autocommit、prepare_threshold、row_factory 是 PostgresSaver 要求的写法。超时和业务连接一样：
# 写断点时锁着 attempts 那一行，卡住不放的话，续租、取消、接管都得等它
CONNECTION = {
    "autocommit": True, "prepare_threshold": 0, "row_factory": dict_row,
    "connect_timeout": 5,
    "options": f"-c search_path={SCHEMA} -c statement_timeout={STATEMENT_TIMEOUT_MS}",
}


def connection_url(engine: Engine) -> str:
    """SQLAlchemy 的连接串换成 psycopg 直接用的写法。"""
    return engine.url.set(drivername="postgresql").render_as_string(hide_password=False)


@cache
def _pool(url: str) -> ConnectionPool:
    # check：借出前先试一下连接还能不能用。数据库重启后，池里的旧连接都断了，不试就会让下一道题失败
    return ConnectionPool(url, kwargs=CONNECTION, min_size=1, max_size=4, open=True,
                          check=ConnectionPool.check_connection)


class FencedSaver(PostgresSaver):
    """一次执行用的断点存取：写断点和检查执行权在同一个事务里。"""

    def __init__(self, engine: Engine, lease: Lease) -> None:
        # 连接池每个进程第一次用到时才建（Celery 的子进程不能共用父进程的连接）
        super().__init__(_pool(connection_url(engine)))
        self.lease = lease

    @contextmanager
    def _guard(self) -> Iterator[PostgresSaver]:
        with self.conn.connection() as conn, conn.transaction():
            # FOR SHARE：检查完到写完之间，别人不能接管（接管要改这一行，得等这里提交）
            mine = conn.execute(
                "SELECT 1 FROM public.attempts WHERE id = %s AND lease_epoch = %s"
                " AND status = 'running' FOR SHARE",
                (self.lease.attempt_id, self.lease.epoch),
            ).fetchone()
            if mine is None:
                raise LeaseLost
            yield PostgresSaver(conn)

    def put(self, config: Any, checkpoint: Any, metadata: Any, new_versions: Any) -> Any:
        with self._guard() as saver:
            return saver.put(config, checkpoint, metadata, new_versions)

    # 参数必须照写：LangGraph 会检查有没有 task_path 这个参数，没有就不传
    def put_writes(self, config: Any, writes: Sequence[tuple[str, Any]], task_id: str,
                   task_path: str = "") -> None:
        with self._guard() as saver:
            saver.put_writes(config, writes, task_id, task_path)


def delete_finished(engine: Engine) -> int:
    """删掉已经结束的执行留下的断点，返回删了几次执行的。

    正常情况下 Worker 写完最终结果就删（worker.py）。这里收拾漏掉的：Worker 在删之前崩溃了，
    或者任务失败、被用户停止。等用户确认的（waiting）还要接着跑，不能删。
    没有对应 attempt 的断点也删（例如整道题被删掉了）。
    """
    with engine.begin() as conn:
        threads = conn.execute(text(
            f"SELECT DISTINCT thread_id FROM {SCHEMA}.checkpoints c WHERE NOT EXISTS ("
            " SELECT 1 FROM attempts a WHERE a.id::text = c.thread_id"
            " AND a.status IN ('pending', 'running', 'waiting'))"
        )).scalars().all()
        # 和 PostgresSaver.delete_thread 按同样的先后删：Worker 可能正在删同一份，顺序相反会互相等
        for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
            conn.execute(text(f"DELETE FROM {SCHEMA}.{table} WHERE thread_id = ANY(:threads)"),
                         {"threads": threads})
    return len(threads)
