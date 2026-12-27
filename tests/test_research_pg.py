"""深度调研的任务状态（真实 PostgreSQL）：等确认、确认、过期、取消、名额。不涉及模型和图。"""

import threading

import pytest
from conftest import PASSWORD
from sqlalchemy import insert, select, text
from sqlalchemy.orm import Session

from margin import auth, lease, runs
from margin.dispatcher import TICK_SECONDS, dispatch_once, seconds_until_due
from margin.models import Attempt, Document

pytestmark = pytest.mark.integration

OWNER = 1
ITEMS = [{"name": "盈利能力"}, {"name": "对外担保"}]


def add_document(db, **values) -> int:
    defaults = {"doc_key": "text06", "title": "募集说明书", "scope": "public", "status": "ready",
                "is_active": True}
    with db.begin() as conn:
        return conn.scalar(insert(Document).values({**defaults, **values}).returning(Document.id))


def submit(db, key="r1", owner=OWNER, kind="research") -> int:
    return runs.create_run(db, owner, key, "写一份鼎捷数智的调研初稿", None, None, "DeepSeek",
                           kind=kind)[0]


def until_waiting(db, attempt_id=1) -> None:
    """列好清单，停下来等用户确认。"""
    held = lease.claim(db, attempt_id, "worker-a")
    with db.begin() as conn:
        conn.execute(text("UPDATE runs SET checklist = '{\"proposed\": []}' WHERE id = :id"),
                     {"id": held.run_id})
    lease.wait_for_user(db, held)


def attempt(db, attempt_id=1) -> Attempt:
    with Session(db) as session:
        return session.get(Attempt, attempt_id)


def test_waiting_task_frees_the_worker_and_confirming_is_not_a_takeover(db):
    """等用户确认时不占 Worker；确认后重新排队、重新计时，而且不算接管——
    否则每个深度调研一开始就少了一次接管机会，详情页也会显示“接管过 1 次”。"""
    document = add_document(db)
    run_id = submit(db)
    sent = []
    assert dispatch_once(db, sent.append, capacity=1) == 1
    until_waiting(db)
    submit(db, "q1", kind="qa")
    assert dispatch_once(db, sent.append, capacity=1) == 1  # 唯一的位子空出来了

    runs.confirm_checklist(db, OWNER, run_id, 1, ITEMS, [document])

    assert dispatch_once(db, sent.append, capacity=2) == 1
    assert sent == [1, 2, 1]
    held = lease.claim(db, 1, "worker-b")
    assert (held.epoch, attempt(db).takeovers) == (2, 0)
    assert held.remaining_seconds > 39 * 60
    detail = runs.get_run(db, OWNER, run_id)
    assert (detail["checklist"]["confirmed"], detail["document_ids"]) == (ITEMS, [document])
    assert detail["attempts"][0]["takeover_count"] == 0


def test_confirming_twice_is_harmless_but_stale_or_different_confirmations_are_rejected(db):
    """双击确认、旧标签页、确认完又改主意：只认第一次，后面内容不同的一律 409。"""
    document = add_document(db)
    run_id = submit(db)
    with pytest.raises(runs.ChecklistConflict):  # 清单还没列好
        runs.confirm_checklist(db, OWNER, run_id, 1, ITEMS, [document])
    until_waiting(db)
    with pytest.raises(runs.ChecklistConflict):  # 旧标签页看到的是另一次执行
        runs.confirm_checklist(db, OWNER, run_id, 2, ITEMS, [document])

    for _ in range(2):
        runs.confirm_checklist(db, OWNER, run_id, 1, ITEMS, [document])
    with pytest.raises(runs.ChecklistConflict):
        runs.confirm_checklist(db, OWNER, run_id, 1, ITEMS[:1], [document])
    assert submit(db) == run_id  # 提交请求迟到的重试：文档范围虽然被确认改了，仍是同一次提交

    events, _ = runs.events_after(db, OWNER, run_id, 0)
    assert [e.type for e in events].count("checklist_confirmed") == 1


def test_only_usable_documents_can_be_chosen(db):
    """选了别人上传的、旧版本的、不存在的文档：不能通过，否则会查到别人的内容或者什么都查不到。"""
    other = auth.set_password(db, "other", PASSWORD)[0]
    good = add_document(db)
    mine = add_document(db, owner_id=OWNER, scope="library", is_active=False, status="embedding")
    bad = [add_document(db, version=2, is_active=False),
           add_document(db, owner_id=other, scope="library", is_active=False),
           add_document(db, owner_id=OWNER, scope="library", is_active=False, status="parsing"),
           9999]
    run_id = submit(db)
    until_waiting(db)
    for document_id in bad:
        with pytest.raises(runs.DocumentsUnavailable):
            runs.confirm_checklist(db, OWNER, run_id, 1, ITEMS, [good, document_id])
    runs.confirm_checklist(db, OWNER, run_id, 1, ITEMS, [good, mine])


def test_confirm_wins_when_it_lands_just_before_expiry_cleanup(db):
    """24 小时到期的清理和用户的确认撞在一起：确认先提交了，清理不能再把它取消。"""
    document = add_document(db)
    run_id = submit(db)
    until_waiting(db)
    with db.begin() as conn:
        conn.execute(text("UPDATE attempts SET deadline_at = now() - interval '1 second'"))

    cancelled = []
    with Session(db) as session, session.begin():
        # 占住这一行，让清理先查到它、再停在等锁；确认改完后才放开
        row = session.execute(select(Attempt).with_for_update()).scalar_one()
        cleaner = threading.Thread(target=lambda: cancelled.extend(lease.cancel_unconfirmed(db)))
        cleaner.start()
        cleaner.join(timeout=0.3)
        assert cleaner.is_alive()
        row.status = "pending"
    cleaner.join(timeout=5)
    assert (cancelled, attempt(db).status) == ([], "pending")

    # 没人确认的，照常取消；取消之后不能再确认
    with db.begin() as conn:
        conn.execute(text("UPDATE attempts SET status = 'waiting'"))
    assert lease.cancel_unconfirmed(db) == [1]
    with pytest.raises(runs.ChecklistConflict):
        runs.confirm_checklist(db, OWNER, run_id, 1, ITEMS, [document])


def test_one_research_per_user_and_waiting_one_can_be_cancelled(db):
    """等确认的也算没结束：不能再开一个，也不能重新生成；停止之后就可以了。"""
    run_id = submit(db)
    for key in ("q1", "q2", "q3"):  # 普通问答不受影响，照样能同时做 3 道
        submit(db, key, kind="qa")
    assert dispatch_once(db, lambda _id: None, capacity=4) == 4
    until_waiting(db)
    with pytest.raises(runs.ResearchBusy):
        submit(db, "r2")
    with pytest.raises(runs.RunBusy):
        runs.regenerate(db, OWNER, run_id)

    assert runs.cancel_run(db, OWNER, run_id) == ("cancelled", True)
    submit(db, "r2")


def test_research_takes_at_most_two_workers(db):
    """3 个人同时做深度调研：只发 2 个，剩下的位子留给普通问答；第 3 个等着时不能空转。"""
    owners = [auth.set_password(db, f"u{i}", PASSWORD)[0] for i in range(3)]
    for i, owner in enumerate(owners):
        submit(db, f"r{i}", owner)
    sent = []
    assert dispatch_once(db, sent.append, capacity=4) == 2
    assert seconds_until_due(db, capacity=4) == TICK_SECONDS
    submit(db, "q1", owners[2], kind="qa")
    assert dispatch_once(db, sent.append, capacity=4) == 1
    assert sent == [1, 2, 4]

    # 其中一个的 Worker 崩溃了：它本来就占着名额，接管消息照发，不会被自己挡住
    for attempt_id in (1, 2):
        lease.claim(db, attempt_id, "worker-a")
    with db.begin() as conn:
        conn.execute(text("UPDATE attempts SET lease_until = now() - interval '1 second'"
                          " WHERE id = 1"))
    lease.requeue_expired_leases(db)
    assert dispatch_once(db, sent.append, capacity=4) == 1
    assert sent[-1] == 1


def test_same_idempotency_key_for_another_kind_is_a_conflict(db):
    """同一个幂等键先问普通问题、再点深度调研：不能当成同一次提交返回旧的。"""
    submit(db, "k", kind="qa")
    with pytest.raises(runs.IdempotencyConflict):
        submit(db, "k", kind="research")
