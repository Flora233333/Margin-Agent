"""深度调研的 token 预算和每日额度（真实 PostgreSQL、假模型）。"""

import threading
from datetime import UTC, datetime

import httpx
import pytest
from fakes import FakeLLM, say
from sqlalchemy import text
from sqlalchemy.orm import Session
from test_research_pg import ITEMS, add_document, submit, until_waiting

from margin import lease, runs
from margin.budget import Budget, OutOfBudget
from margin.llm import LLMCallRecord, LLMResponse, LLMTimeout, llm_call_scope
from margin.models import Attempt
from margin.semaphore import GovernedChatModel, ModelSemaphore

pytestmark = pytest.mark.integration

OWNER = 1


def start(db, search=100_000, write=50_000) -> lease.Lease:
    submit(db)
    held = lease.claim(db, 1, "worker-a")
    with db.begin() as conn:
        conn.execute(text("UPDATE attempts SET search_tokens_left = :s, write_tokens_left = :w"),
                     {"s": search, "w": write})
    return held


def balance_and_ledger(db) -> tuple[int, int, int]:
    """(查找剩余, 写作剩余, 账本合计)"""
    with db.connect() as conn:
        left = conn.execute(text("SELECT search_tokens_left, write_tokens_left FROM attempts"
                                 " WHERE id = 1")).one()
        return *left, conn.scalar(text("SELECT coalesce(sum(reserved_tokens), 0) FROM llm_calls"))


def answer(prompt: int, completion: int) -> LLMResponse:
    return LLMResponse(content="好", reasoning=None, tool_calls=[], usage={
        "prompt_tokens": prompt, "completion_tokens": completion})


def governed(db, held, live_redis, script, monkeypatch) -> tuple[GovernedChatModel, FakeLLM]:
    monkeypatch.setattr("margin.semaphore.RETRY_BASE_SECONDS", 0.01)
    monkeypatch.setattr("margin.semaphore.RETRY_JITTER_SECONDS", 0.01)
    llm = FakeLLM(script)
    model = GovernedChatModel(llm, "budget-test", ModelSemaphore(live_redis, 1),
                              budget=Budget(db, held))
    return model, llm


def ask(model, max_tokens=8000):
    with llm_call_scope("harness", item_no=2):
        return model.chat([{"role": "user", "content": "问题"}], [], max_tokens, "auto")


def test_three_sub_agents_reserving_at_once_never_overdraw(db):
    """3 个子 Agent 抢最后一点额度：只有够的那几次能成，余额不会变成负数，
    而且随时都有：余额 + 账本 = 总额度。"""
    held = start(db, search=100_000)
    budget = Budget(db, held)
    outcomes = []

    def sub_agent() -> None:
        for _ in range(3):
            try:
                with llm_call_scope("harness"):
                    outcomes.append(budget.reserve("DeepSeek", 30_000, 0, 0))
            except OutOfBudget:
                outcomes.append(None)

    threads = [threading.Thread(target=sub_agent) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(o is not None for o in outcomes) == 3
    assert balance_and_ledger(db) == (10_000, 50_000, 90_000)  # 写作那份没被动用


def test_unused_tokens_are_returned_and_refused_requests_cost_nothing(
    db, live_redis, monkeypatch
):
    """第一次被接口拒绝（429），重试成功：只算成功那次实际用的，两次各记一行。"""
    held = start(db)
    request = httpx.Request("POST", "http://x")
    refused = httpx.HTTPStatusError("429", request=request,
                                    response=httpx.Response(429, request=request))
    model, _ = governed(db, held, live_redis, [refused, answer(1200, 300)], monkeypatch)
    ask(model)

    assert balance_and_ledger(db) == (100_000 - 1500, 50_000, 1500)
    calls = runs.get_run(db, OWNER, 1)["attempts"][0]["llm_calls"]
    assert [(c["status"], c["item_no"], c["http_retry"]) for c in calls] == [
        ("llm_http_429", 2, 0), ("ok", 2, 1)]


def test_broken_or_unfinished_calls_count_as_fully_spent(db, live_redis, monkeypatch):
    """中途断开、或者预扣后进程就死了：不知道接口收了多少，按预扣的算花掉，不能退。"""
    held = start(db)
    model, _ = governed(db, held, live_redis, [LLMTimeout("断了")], monkeypatch)
    with pytest.raises(LLMTimeout):
        ask(model)
    with llm_call_scope("evidence"):
        Budget(db, held).reserve("DeepSeek", 20_000, 0, 0)  # 之后进程死了，没有结算

    search, write, ledger = balance_and_ledger(db)
    assert search < 100_000 - 8000 and write == 30_000
    assert search + write + ledger == 150_000


def test_request_is_not_sent_when_budget_is_short_or_lease_is_lost(db, live_redis, monkeypatch):
    """额度不够、或任务已经归别人：请求不能发出去，拿到的模型名额要还回去。"""
    held = start(db, search=5000)
    model, llm = governed(db, held, live_redis, [say("不该用到")] * 2, monkeypatch)
    with pytest.raises(OutOfBudget):
        ask(model)
    with db.begin() as conn:
        conn.execute(text("UPDATE attempts SET lease_epoch = 9, search_tokens_left = 100000"))
    with pytest.raises(lease.LeaseLost):  # 名额只有 1 个，上面没还的话这里会一直等
        ask(model)
    assert (llm.requests, balance_and_ledger(db)[2]) == ([], 0)


def test_confirming_needs_enough_quota_left_today(db):
    """今天剩下的不够整份预算就不让开始，免得做到一半停下；够的话两份余额一起写好。"""
    document = add_document(db)
    run_id = submit(db)
    until_waiting(db)
    with pytest.raises(runs.BudgetTooLarge, match="少选几项"):
        runs.confirm_checklist(db, OWNER, run_id, 1, ITEMS, [document], daily_limit=1_000_000)

    # 列清单没用完的不再占额度：剩 110 万，刚好够这份
    runs.confirm_checklist(db, OWNER, run_id, 1, ITEMS, [document], daily_limit=1_100_000)
    assert balance_and_ledger(db)[:2] == (800_000, 300_000)
    assert runs.tokens_today(db, OWNER) == 1_100_000  # 还没花，但已经许出去了

    # 重新生成沿用确认过的清单，不再问一次：同样要给足预算、检查额度
    runs.cancel_run(db, OWNER, run_id)
    assert runs.tokens_today(db, OWNER) == 0
    with pytest.raises(runs.BudgetTooLarge):
        runs.regenerate(db, OWNER, run_id, daily_limit=1_000_000)
    runs.regenerate(db, OWNER, run_id)
    with Session(db) as session:
        assert session.get(Attempt, 2).search_tokens_left == 800_000


def test_late_planning_call_does_not_add_to_the_confirmed_budget(db):
    """列清单的 Worker 卡住被接管，用户都确认了它才来结算：多扣的不能退进正式预算。"""
    document = add_document(db)
    run_id = submit(db)
    stuck = Budget(db, lease.claim(db, 1, "worker-a"))
    with llm_call_scope("plan"):
        call_id = stuck.reserve("DeepSeek", 10_000, 0, 0)
    with db.begin() as conn:
        conn.execute(text("UPDATE attempts SET lease_until = now() - interval '1 second'"))
        conn.execute(text("UPDATE runs SET checklist = '{}'"))
    lease.wait_for_user(db, lease.claim(db, 1, "worker-b"))
    runs.confirm_checklist(db, OWNER, run_id, 1, ITEMS, [document])

    stuck.settle(call_id, LLMCallRecord(
        purpose="plan", step_no=None, turn_retry=0, http_retry=0, model="DeepSeek",
        started_at=datetime.now(UTC), wait_ms=0, first_token_ms=1, duration_ms=1,
        prompt_tokens=2000, completion_tokens=1000, status="ok"), billed=True)
    assert balance_and_ledger(db) == (800_000, 300_000, 3000)


def test_two_tabs_confirming_different_checklists_only_one_wins(db):
    """两个标签页同时确认，选的项数不同：只能成一个，预算也只给一份。"""
    document = add_document(db)
    run_id = submit(db)
    until_waiting(db)
    results = []

    def confirm(items) -> None:
        try:
            runs.confirm_checklist(db, OWNER, run_id, 1, items, [document])
            results.append(len(items))
        except runs.ChecklistConflict:
            pass

    threads = [threading.Thread(target=confirm, args=(items,)) for items in (ITEMS, ITEMS[:1])]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(results) == 1
    assert balance_and_ledger(db)[0] == 400_000 * results[0]


def test_new_questions_are_refused_after_the_daily_limit(client, db, monkeypatch):
    """今天的额度用完：不能再提新题，提示明天恢复；昨天用的不算在今天。"""
    submit(db, kind="qa")
    lease.claim(db, 1, "w")
    with db.begin() as conn:
        for created, tokens in (("now()", 9_999_000), ("now() - interval '1 day'", 5_000_000)):
            conn.execute(text(
                "INSERT INTO llm_calls (attempt_id, lease_epoch, purpose, model, started_at,"
                " wait_ms, prompt_tokens, completion_tokens, status, created_at)"
                f" VALUES (1, 1, 'harness', 'm', :now, 0, :tokens, 0, 'ok', {created})"),
                {"now": datetime.now(UTC), "tokens": tokens})
    assert client.get("/auth/me").json()["tokens_today"] == 9_999_000
    submit(db, "q2", kind="qa")  # 还差一点到上限：可以提，让它跑完
    with db.begin() as conn:
        conn.execute(text("UPDATE llm_calls SET completion_tokens = 1000"))
    response = client.post("/runs", headers={"Idempotency-Key": "q3"}, json={"question": "再问"})
    assert (response.status_code, response.json()["detail"]) == (
        429, "今天的 token 额度用完了，明天 0 点恢复")
