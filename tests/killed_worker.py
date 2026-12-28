"""会在指定位置突然死掉的 worker，供 test_graph_pg.py 当成单独的进程启动。

为什么要真的起一个进程：在测试进程里抛异常来模拟崩溃，with / finally 里的收尾代码还会执行，
LangGraph 也有机会再写一次库；进程被杀时什么都来不及做。

用法：python killed_worker.py <写库的函数>:<第几次> [ResearchLLM]，例如 commit_step:3 表示第 3 次
commit_step 写完库后立刻死；any:N 表示不管哪个函数，第 N 次写库后死。加上 research_script.py 里
模型的名字（ResearchLLM 或 Reviewed），就按那个剧本执行深度调研。数据库和 Redis 用环境变量里的配置。
"""

import functools
import os
import sys

import research_script
from conftest import BLOCKS, TITLES
from fakes import FakeLLM, call

from margin import lease
from margin.db import get_engine
from margin.graph.saver import FencedSaver
from margin.live import make_redis
from margin.retrieval import Corpus, HybridRetriever
from margin.settings import get_settings
from margin.worker import execute

QUOTE = {"doc_id": "jia_2023", "block_id": "jia_2023_b0001"}
SCRIPT = [
    call("search_docs", query="甲公司 2023 营业收入"),
    call("read_section", **QUOTE),
    call("cite", quote="实现营业收入120.5亿元", **QUOTE),
    call("finalize", answers=["120.5"]),
]
ANSWER = "甲公司2023年营业收入为120.50亿元[1]。"


def die_after(target, name: str, where: str, left: list[int]) -> None:
    """包一层：真的写完库以后数一次，数到 0 就直接结束进程。"""
    original = getattr(target, name)

    @functools.wraps(original)  # LangGraph 会看 put_writes 有哪些参数，签名要保持原样
    def wrapped(*args, **kwargs):
        result = original(*args, **kwargs)
        if where in (name, "any"):
            left[0] -= 1
            if left[0] == 0:
                print(name, flush=True)
                os._exit(9)
        return result

    setattr(target, name, wrapped)


if __name__ == "__main__":
    where, nth = sys.argv[1].split(":")
    left = [int(nth)]
    for target, name in [(FencedSaver, "put"), (FencedSaver, "put_writes"),
                         (lease, "commit_step"), (lease, "finish"),
                         (lease, "propose_checklist"), (lease, "save_progress"),
                         (lease, "wait_for_user")]:
        die_after(target, name, where, left)
    if sys.argv[2:]:
        script = getattr(research_script, sys.argv[2])()
        research_script.run_worker(get_engine(), make_redis(get_settings().redis_url), script)
        sys.exit()
    corpus = Corpus(BLOCKS, TITLES)
    llm = FakeLLM(SCRIPT, compose=ANSWER)
    execute(get_engine(), lambda: (corpus, HybridRetriever.create(corpus)),
            lambda _model: llm, make_redis(get_settings().redis_url), 1, "killed")
