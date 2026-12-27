"""断点续跑的集成测试（真实 PostgreSQL）：进程被杀、旧 Worker 醒来、文档换版、断点清理。"""

import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fakes import FakeLLM, call
from killed_worker import ANSWER, QUOTE, SCRIPT
from sqlalchemy import text, update
from sqlalchemy.orm import Session

from margin import lease, runs
from margin.graph.saver import FencedSaver, connection_url, delete_finished
from margin.models import Attempt
from margin.retrieval import Corpus
from margin.worker import execute

pytestmark = pytest.mark.integration

OWNER = 1
CONFIG = {"configurable": {"thread_id": "1"}}


def submit(db, key="k1") -> int:
    return runs.create_run(db, OWNER, key, "甲公司2023年营业收入是多少亿元？", None, "num",
                           "DeepSeek")[0]


def expire(db, attempt_id=1) -> None:
    """让租约过期，相当于失联的 Worker 过了 90 秒。"""
    with Session(db) as session, session.begin():
        session.execute(update(Attempt).where(Attempt.id == attempt_id)
                        .values(lease_until=datetime.now(UTC) - timedelta(seconds=5)))


def kill_worker_after(db, kill_at: str, *script: str) -> None:
    """起一个真的 worker 进程，在 kill_at（见 killed_worker.py）那次写库之后死掉。"""
    # 连接串里有密码：用环境变量传，不放在命令行参数里
    env = {**os.environ, "MARGIN_DATABASE_URL": connection_url(db)}
    done = subprocess.run(
        [sys.executable, str(Path(__file__).parent / "killed_worker.py"), kill_at, *script],
        env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert done.returncode == 9, done.stderr
    expire(db)


# put 的次数：开头存 2 次（题目、起点），之后每个节点存 1 次
@pytest.mark.parametrize(("kill_at", "model_calls_left"), [
    ("put:5", 2),  # 第 2 轮的模型回复已经存进断点，工具还没执行：不用再调一次模型
    ("commit_step:3", 1),  # 引用这一步写进了库，断点还没存：只重做这一个工具，不多出一步
    ("put:11", 0),  # 图已经跑完，最终结果还没写库：一次模型都不用调
])
def test_killed_worker_is_taken_over_without_repeating_saved_work(
    db, corpus, retriever, live_redis, kill_at, model_calls_left
):
    run_id = submit(db)
    kill_worker_after(db, kill_at)

    llm = FakeLLM(SCRIPT[len(SCRIPT) - model_calls_left:],
                  compose=ANSWER if model_calls_left else None)
    execute(db, lambda: (corpus, retriever), lambda _m: llm, live_redis, 1, "worker-b")

    assert len(llm.requests) == model_calls_left
    attempt = runs.get_run(db, OWNER, run_id)["attempts"][0]
    assert (attempt["status"], attempt["final"]["written"]["citations"]) == ("completed", [1])
    events, _ = runs.events_after(db, OWNER, run_id, 0)
    assert [(e.payload["step_no"], e.payload["tool_name"], e.payload["citation_no"])
            for e in events if e.type == "step"] == [
        (0, "search_docs", None), (1, "read_section", None), (2, "cite", 1), (3, "finalize", None)]


def test_stale_worker_waking_up_cannot_overwrite_newer_checkpoints(db, corpus, retriever,
                                                                   live_redis):
    """旧 Worker 卡住、任务被接管、旧 Worker 又醒来：它不能把自己的旧断点写成最新的，
    否则新 Worker 再崩溃时，第三个 Worker 会从错误的地方接着跑。"""
    submit(db)
    newest = []

    def newest_checkpoint():
        with db.connect() as conn:
            return conn.scalar(text("SELECT max(checkpoint_id) FROM langgraph.checkpoints"))

    def stuck_then_taken_over(_on_delta):
        expire(db)
        newer = FakeLLM([call("read_section", **QUOTE), RuntimeError("新 Worker 也崩溃了")])
        with pytest.MonkeyPatch.context() as patch:
            # 新 Worker 在下一轮出错时不判失败，留在“执行中”，模拟它也突然死掉
            patch.setattr(lease, "fail", lambda *_a, **_k: False)
            execute(db, lambda: (corpus, retriever), lambda _m: newer, live_redis, 1, "worker-b")
        newest.append(newest_checkpoint())
        return call("search_docs", query="旧 Worker 醒来后才返回的回复")

    old = FakeLLM([call("search_docs", query="甲公司"), stuck_then_taken_over])
    execute(db, lambda: (corpus, retriever), lambda _m: old, live_redis, 1, "worker-a")

    assert newest_checkpoint() == newest[0]
    with db.connect() as conn:
        assert conn.execute(text("SELECT tool_name FROM steps ORDER BY step_no")).scalars().all() \
            == ["search_docs", "read_section"]


def test_takeover_after_documents_were_replaced_fails_instead_of_mixing_versions(
    db, corpus, retriever, live_redis
):
    """执行到一半时语料换成新版：同一个段落编号可能已经是别的内容，不能接着跑。"""
    run_id = submit(db)
    kill_worker_after(db, "put:5")

    llm = FakeLLM([])
    newer = Corpus(corpus.blocks, corpus.titles, fingerprint="第 2 版")
    retriever_v2 = type(retriever).create(newer)
    execute(db, lambda: (newer, retriever_v2), lambda _m: llm, live_redis, 1, "worker-b")

    assert llm.requests == []
    attempt = runs.get_run(db, OWNER, run_id)["attempts"][0]
    assert (attempt["status"], attempt["error"]) == ("failed", "documents_updated")


def test_redone_step_with_a_different_result_replaces_the_old_one(db):
    """接管后重做一步，结果和上次不同（上次搜索超时、这次成功）：步骤只留新的，并再发一条事件；
    结果相同则什么都不发，页面不会多出一步。"""
    run_id = submit(db)
    held = lease.claim(db, 1, "worker-a")

    def search(result):
        return lease.Step(0, 0, None, "search_docs", "{}", result)

    timeout = {"ok": False, "error": "tool_timeout"}
    for result in (timeout, timeout, {"ok": True, "data": {"found": 3}}):
        lease.commit_step(db, held, search(result))

    detail = runs.get_run(db, OWNER, run_id)
    assert [s["result"]["ok"] for s in detail["attempts"][0]["steps"]] == [True]
    events, _ = runs.events_after(db, OWNER, run_id, 0)
    assert [e.payload["result"]["ok"] for e in events if e.type == "step"] == [False, True]


def test_cleanup_removes_checkpoints_of_finished_attempts_only(db):
    """Worker 在删断点之前崩溃，或任务失败、被停止：定时清理要删掉；还在跑的不能删，否则接不上。"""
    submit(db, "finished")
    submit(db, "running")
    checkpoint = {"v": 4, "id": "1", "ts": "2026-12-28", "channel_values": {},
                  "channel_versions": {}, "versions_seen": {}}
    for attempt_id in (1, 2):
        saver = FencedSaver(db, lease.claim(db, attempt_id, "worker-a"))
        saver.put({"configurable": {"thread_id": str(attempt_id), "checkpoint_ns": ""}},
                  checkpoint, {}, {})
        if attempt_id == 1:
            runs.cancel_run(db, OWNER, 1, live_redis=None)

    # 第 2 次在等用户确认清单：可能要等一天，断点删了就接不上了
    with db.begin() as conn:
        conn.execute(text("UPDATE attempts SET status = 'waiting' WHERE id = 2"))
    assert delete_finished(db) == 1
    with db.connect() as conn:
        assert conn.execute(text("SELECT thread_id FROM langgraph.checkpoints")).scalars().all() \
            == ["2"]
