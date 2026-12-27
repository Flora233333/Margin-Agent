"""执行层：用 LangGraph 决定“下一步做什么、断了从哪接着跑”。

LangGraph 是什么：把流程画成一张图，节点是函数，边决定下一个执行谁。它每走一步就把状态存成断点，
进程死了以后，用同一个编号（thread_id = attempt 的编号）再运行，就从最新的断点接着跑。
它不管“现在谁有权执行”，那是租约的事（lease.py），所以写断点前要检查归属（saver.py）。

    state.py   图的状态：断点里存哪些东西
    nodes.py   节点：调一次模型、执行一个工具、写回答
    build.py   把节点连成普通问答的图，以及离线运行一道题的入口 run_episode
    saver.py   把断点存进 PostgreSQL
    setup.py   部署时建断点用的表
"""

from .build import Trace, run_episode

__all__ = ["Trace", "run_episode"]
