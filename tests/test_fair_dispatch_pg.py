"""单用户同时运行上限（3 道）与多用户公平轮转投递的集成测试（真实 PostgreSQL）。

默认不跑；运行：conda run -n margin pytest -m integration
"""

from __future__ import annotations

import threading
import time

import pytest
from conftest import PASSWORD
from kombu.exceptions import OperationalError as BrokerError
from sqlalchemy import text

from margin import auth, lease, runs
from margin.dispatcher import (
    TICK_SECONDS,
    QueueState,
    dispatch_once,
    resend_lost,
    seconds_until_due,
)

pytestmark = pytest.mark.integration

QUESTION = "甲公司2023年营业收入是多少亿元？"


def create_users(db, *names: str) -> list[int]:
    return [auth.set_password(db, name, PASSWORD)[0] for name in names]


def submit(db, owner_id: int, key: str) -> int:
    run_id, _ = runs.create_run(
        db, owner_id, key, QUESTION, None, "num", "DeepSeek", hourly_limit=100
    )
    return run_id


def finish(db, attempt_id: int) -> None:
    held = lease.claim(db, attempt_id, "worker-a")
    assert held is not None
    lease.finish(db, held, {"name": "finalize", "submitted": ["120.50"]}, None)


def test_single_user_capped_at_three_and_dispatcher_sleeps_without_busy_spin(db):
    """单用户连交 10 道题、全局有 4 个空位：
    只派发前 3 道（留出第 4 个空位给别人），且 seconds_until_due 返回 TICK_SECONDS 安静休眠，
    绝不因为“全局有空位 + 库里有 pending”而返回 0 陷入 100% CPU 空转。"""
    (alice,) = create_users(db, "alice")
    for i in range(1, 11):
        submit(db, alice, f"a_{i}")

    published: list[int] = []
    assert dispatch_once(db, published.append, capacity=4) == 3
    assert published == [1, 2, 3]
    assert dispatch_once(db, published.append, capacity=4) == 0
    assert seconds_until_due(db, capacity=4) == TICK_SECONDS

    # 前 3 道里跑完 1 道，第 4 道自动升进前 3 名被发出，之后再次安静休眠
    finish(db, 1)
    assert dispatch_once(db, published.append, capacity=4) == 1
    assert published == [1, 2, 3, 4]
    assert seconds_until_due(db, capacity=4) == TICK_SECONDS


def test_fourth_attempt_never_leapfrogs_third_in_backoff_or_redelivery(db):
    """第 3 道投递失败进入退避、或被 resend_lost 退回 pending 时：
    第 4 道仍然排在用户内第 4 名，绝不会越过第 3 道提前发出（防第 3 道恢复后冲上 4 道），
    且退避期间 seconds_until_due 按第 3 道的退避时间睡，不被第 4 道归零。"""
    (alice,) = create_users(db, "alice")
    for i in range(1, 5):
        submit(db, alice, f"a_{i}")

    published: list[int] = []

    def fail_on_third(attempt_id: int) -> None:
        if attempt_id == 3:
            raise BrokerError("confirm timeout")
        published.append(attempt_id)

    assert dispatch_once(db, fail_on_third, capacity=4) == 2
    assert published == [1, 2]

    # 立刻再扫：第 3 道还在 2 秒退避期内，第 4 道绝不能越位替补发出
    assert dispatch_once(db, published.append, capacity=4) == 0
    assert published == [1, 2]
    due = seconds_until_due(db, capacity=4)
    assert 0.5 < due <= 2.5

    # 把第 3 道拨到期后发出，接着模拟它在 MQ 丢失满 1 分钟被 resend_lost 退回 pending
    with db.begin() as conn:
        conn.execute(
            text("UPDATE outbox SET next_attempt_at = now() - interval '1 second' "
                 "WHERE attempt_id = 3")
        )
    assert dispatch_once(db, published.append, capacity=4) == 1
    assert published == [1, 2, 3]

    assert lease.claim(db, 1, "worker-a") is not None
    assert lease.claim(db, 2, "worker-b") is not None
    with db.begin() as conn:
        conn.execute(
            text("UPDATE outbox SET sent_at = now() - interval '2 minutes' WHERE attempt_id = 3")
        )
    assert resend_lost(db, QueueState(ready=0, consumers=1)) == ([3], [])
    assert dispatch_once(db, published.append, capacity=4) == 1
    assert published == [1, 2, 3, 3]  # 重发的是 3，4 仍老实排队


def test_latecomer_gets_next_free_slot_ahead_of_heavy_users_backlog(db):
    """实验 B5 的两组场景：
    1. 全局 4 个空位：A 连交 10 道只占走 3 个，后来的 B 交 1 道立刻拿走第 4 个空位；
    2. 全局仅 3 个空位已被 A 占满：B 后交 1 道入队，A1 跑完腾出唯一空位时，先发 B1 而不是 A4。"""
    alice, bob = create_users(db, "alice", "bob")
    for i in range(1, 11):
        submit(db, alice, f"a_{i}")  # attempt 1..10

    published: list[int] = []
    # 全局仅 3 个位子：A1..A3 先占满
    assert dispatch_once(db, published.append, capacity=3) == 3
    assert published == [1, 2, 3]

    # B 提交 B1（attempt 11）：此刻没空位，暂留 outbox
    submit(db, bob, "b_1")
    assert dispatch_once(db, published.append, capacity=3) == 0

    # A1 跑完腾出唯一空位 -> B 从未派发过（NULLS FIRST），优先于 A4 发出！
    finish(db, 1)
    assert dispatch_once(db, published.append, capacity=3) == 1
    assert published == [1, 2, 3, 11]

    # 若全局扩成 4 个空位（此刻在途是 A2, A3, B1 共 3 道），多出的空位发 A4（A 在途回到 3 道）
    assert dispatch_once(db, published.append, capacity=4) == 1
    assert published == [1, 2, 3, 11, 4]


def test_slow_task_user_rotates_fairly_and_publish_does_not_lock_users_row(db):
    """跨轮公平与行锁隔离：
    1. 全局 2 个槽位，B1 是长跑慢任务一直占着槽 1，槽 2 依次跑完快任务 A1 -> C1 -> D1；
       之后 A2、C2、D2、B2 都在排队（B 只有 1 道在跑、未满 3 道），槽 2 空出时按 last_sent_at
       最早轮到 B2，B 不会因为手上有 1 道慢任务就被快任务一直插队饿死；
    2. dispatcher 卡在 publish 等 RabbitMQ 确认期间，不持有 users 行锁，该用户仍能正常提交新题。"""
    alice, bob, carol, dave = create_users(db, "alice", "bob", "carol", "dave")
    published: list[int] = []

    submit(db, bob, "b_1")    # attempt 1（慢任务）
    submit(db, alice, "a_1")  # attempt 2
    assert dispatch_once(db, published.append, capacity=2) == 2
    assert published == [1, 2]
    held_b1 = lease.claim(db, 1, "worker-1")
    assert held_b1 is not None  # B1 一直 running 不结束

    finish(db, 2)  # A1 结束
    submit(db, carol, "c_1")  # attempt 3
    assert dispatch_once(db, published.append, capacity=2) == 1
    finish(db, 3)  # C1 结束

    submit(db, dave, "d_1")   # attempt 4
    assert dispatch_once(db, published.append, capacity=2) == 1

    # 此刻四个用户的 last_sent_at 顺序是：B < A < C < D；四个人各再排一道新题
    submit(db, alice, "a_2")  # attempt 5
    submit(db, carol, "c_2")  # attempt 6
    submit(db, dave, "d_2")   # attempt 7
    submit(db, bob, "b_2")    # attempt 8（B 最后交，但 B 最久没被派过单！）

    finish(db, 4)  # D1 结束，空出槽 2 -> 应该轮到最久没派过的 B2（attempt 8）！
    in_publish = threading.Event()
    release_publish = threading.Event()

    def slow_publish(attempt_id: int) -> None:
        published.append(attempt_id)
        in_publish.set()
        assert release_publish.wait(timeout=3.0)

    disp_thread = threading.Thread(
        target=dispatch_once, args=(db, slow_publish, 2), daemon=True
    )
    disp_thread.start()
    assert in_publish.wait(timeout=2.0)
    assert published[-1] == 8  # 确实选中了 B2

    # 趁 dispatcher 事务还卡在 slow_publish 里等网络确认，B 提交新题 b_3：不被阻塞，立刻成功
    t0 = time.monotonic()
    submit(db, bob, "b_3")
    assert time.monotonic() - t0 < 1.0

    # 再验证首次写入 user_dispatch 外键（KEY SHARE）也不会阻塞同一用户交题：
    # 新用户 erin（无游标行）与 alice 同批派发，erin 插入游标后卡在 alice 的确认上
    release_publish.set()
    disp_thread.join(timeout=3.0)
    assert not disp_thread.is_alive()

    lease.finish(db, held_b1, {"name": "finalize", "submitted": ["120.50"]}, None)
    finish(db, 8)
    (erin,) = create_users(db, "erin")
    submit(db, erin, "e_1")  # 新用户第一道题：排序 NULLS FIRST 排本批第 1 条
    in_second = threading.Event()
    release_second = threading.Event()
    batch_seen = 0

    def pause_on_second(attempt_id: int) -> None:
        nonlocal batch_seen
        batch_seen += 1
        published.append(attempt_id)
        if batch_seen == 2:
            in_second.set()
            assert release_second.wait(timeout=3.0)

    disp2 = threading.Thread(target=dispatch_once, args=(db, pause_on_second, 2), daemon=True)
    disp2.start()
    assert in_second.wait(timeout=2.0)  # erin 已完成首次插入游标，事务停在第 2 条确认上

    t1 = time.monotonic()
    submit(db, erin, "e_2")  # FOR NO KEY UPDATE 与外键 KEY SHARE 兼容，不被阻塞
    assert time.monotonic() - t1 < 1.0

    release_second.set()
    disp2.join(timeout=3.0)
    assert not disp2.is_alive()


def test_expired_running_slot_frees_immediately_without_deadlock_or_fourth_run_leapfrog(db):
    """满槽崩溃接管不死锁 + 单人第 4 道不越位（M4-2）：
    1. 全局仅 1 个槽位（capacity=1）：worker 崩溃导致租约过期后，已过期的 running 不再占槽，
       巡检补投后 dispatch_once 立刻能把接管消息发出去，绝不卡死在 free_slots=0；
    2. 单用户交 4 道题、全局 4 个槽位：前 3 道里第 3 道过期等接管期间，第 4 道仍排第 4 名不越位；
       若巡检刚置回 pending、原 worker 按规则 3a 恢复续租，dispatch_once 不多发且安静休眠。"""
    (alice,) = create_users(db, "alice")
    submit(db, alice, "solo_1")

    published: list[int] = []
    assert dispatch_once(db, published.append, capacity=1) == 1
    held_1 = lease.claim(db, 1, "worker-1")
    assert held_1 is not None
    assert seconds_until_due(db, capacity=1) == TICK_SECONDS

    # 唯一槽位上的 worker 崩溃、租约过期：空位立即恢复为 1，接管唤醒顺利派出
    with db.begin() as conn:
        conn.execute(
            text("UPDATE attempts SET lease_until = now() - interval '10 seconds' WHERE id = 1")
        )
    assert lease.requeue_expired_leases(db) == ([1], [])
    assert dispatch_once(db, published.append, capacity=1) == 1
    assert published == [1, 1]
    # 接管消息已在途（outbox=sent），在新 worker 认领前占住这 1 个空位，不会超发第 2 条
    assert dispatch_once(db, published.append, capacity=1) == 0

    held_1_b = lease.claim(db, 1, "worker-2")
    assert held_1_b is not None and held_1_b.epoch == 2
    lease.finish(db, held_1_b, {"name": "finalize", "submitted": ["120.50"]}, None)

    # 接着交 4 道（attempt 2..5），全局 capacity=4：先派 2, 3, 4
    for i in range(2, 6):
        submit(db, alice, f"batch_{i}")
    published.clear()
    assert dispatch_once(db, published.append, capacity=4) == 3
    assert published == [2, 3, 4]
    assert lease.claim(db, 2, "w1") is not None
    assert lease.claim(db, 3, "w2") is not None
    held_4 = lease.claim(db, 4, "w3")
    assert held_4 is not None

    # attempt 4 过期并被置回 pending（全局 2 个空位：第 4 个空位 + attempt 4 腾出的死槽）：
    # dispatch_once 只能发出 attempt 4 的接管唤醒，第 4 道（attempt 5）绝不趁机越位发出！
    with db.begin() as conn:
        conn.execute(
            text("UPDATE attempts SET lease_until = now() - interval '10 seconds' WHERE id = 4")
        )
    assert lease.requeue_expired_leases(db) == ([4], [])
    assert dispatch_once(db, published.append, capacity=4) == 1
    assert published == [2, 3, 4, 4]

    # 再测规则 3a：attempt 3 过期置回 pending，但在派发前原 worker 恢复续租 -> 不多发
    with db.begin() as conn:
        conn.execute(
            text("UPDATE attempts SET lease_until = now() - interval '10 seconds' WHERE id = 3")
        )
    assert lease.requeue_expired_leases(db) == ([3], [])
    with db.begin() as conn:
        conn.execute(
            text("UPDATE attempts SET lease_until = now() + interval '90 seconds' WHERE id = 3")
        )
    assert dispatch_once(db, published.append, capacity=4) == 0
    assert seconds_until_due(db, capacity=4) == TICK_SECONDS


def test_slow_broker_confirm_on_second_message_does_not_block_worker_claiming_first(db):
    """同批派发多条消息时，第 1 条确认后立刻提交释放 Outbox 行锁：
    即使第 2 条卡在 RabbitMQ 慢确认上，收到第 1 条的 worker 调 lease.claim 也能毫秒级成功。"""
    alice, bob = create_users(db, "alice", "bob")
    submit(db, alice, "a_fast")  # attempt 1
    submit(db, bob, "b_stalled")  # attempt 2

    second_entered = threading.Event()
    release_second = threading.Event()

    def stall_on_second(attempt_id: int) -> None:
        if attempt_id == 2:
            second_entered.set()
            assert release_second.wait(timeout=3.0)

    disp = threading.Thread(target=dispatch_once, args=(db, stall_on_second, 2), daemon=True)
    disp.start()
    assert second_entered.wait(timeout=2.0)

    t0 = time.monotonic()
    claimed_first = lease.claim(db, 1, "worker-fast")
    assert claimed_first is not None and claimed_first.epoch == 1
    assert time.monotonic() - t0 < 0.5

    release_second.set()
    disp.join(timeout=2.0)
    assert not disp.is_alive()
