"""数据库连接：SQLAlchemy Engine。

Engine 是“连接工厂 + 连接池”：程序向它借连接，用完归还，而不是每次都新建 TCP 连接
（新建一次要几毫秒到几十毫秒，还占 PG 的进程资源）。一个进程只建一个 Engine。

注意多进程：Celery worker 是 fork 出来的子进程，连接（socket）不能跨进程共用，
所以 Engine 在第一次用到时才创建（get_engine），每个子进程各建各的。
"""

from __future__ import annotations

from functools import cache

from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import make_url

from .settings import get_settings

# 任何一条 SQL 超过 30 秒由 PG 主动取消（报错），不会无限占着连接和锁
STATEMENT_TIMEOUT_MS = 30_000
# 显式声明连接池常驻大小与峰值溢出上限（总容量 5 + 5 = 10）：
# 监控采集直接复用这两个公开常量算连接池饱和度，不读 SQLAlchemy 内部私有属性。
# 每个 worker 子进程另有最多 4 条存断点的连接（graph/saver.py）：8 个子进程合计 112 条，
# 所以 compose 里把 PostgreSQL 的 max_connections 调到了 200
POOL_SIZE = 5
MAX_OVERFLOW = 5


def pool_capacity(pool_size: int = POOL_SIZE) -> int:
    """单个进程连接池允许同时借出的最大连接数（常驻 pool_size + 临时溢出 MAX_OVERFLOW）。"""
    return pool_size + MAX_OVERFLOW


def make_engine(database_url: str, pool_size: int = POOL_SIZE) -> Engine:
    # 配置里的地址是 postgresql://...（psql、psycopg 都认识）；
    # SQLAlchemy 要在协议名里写明用哪个驱动，这里统一用 psycopg 3
    url = make_url(database_url).set(drivername="postgresql+psycopg")
    return create_engine(
        url,
        pool_size=pool_size,
        max_overflow=MAX_OVERFLOW,
        # 借出连接前先 ping 一下：PG 重启过（例如 WSL 空闲关机后被拉起），池里的旧连接已断，
        # ping 失败就换一条新连接，而不是让业务 SQL 报错
        pool_pre_ping=True,
        # connect_timeout 限制建连握手最多等 5 秒（防止 PG 宕机时卡在 OS TCP 重传几分钟）；
        # options 是 libpq 连接参数，-c 设置会话级 statement_timeout
        connect_args={
            "connect_timeout": 5,
            "options": f"-c statement_timeout={STATEMENT_TIMEOUT_MS}",
        },
    )


@cache
def get_engine() -> Engine:
    return make_engine(get_settings().database_url)
