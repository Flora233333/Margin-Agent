"""深度调研从头跑到尾（真实 PostgreSQL、按剧本回复的模型）：确认、补查、中途换 Worker、额度用完。"""

import httpx
import pytest
from research_script import (
    CASH,
    DRAFT,
    ITEMS,
    OWNER,
    QUESTION,
    ResearchLLM,
    add_document,
    run_worker,
)
from sqlalchemy import text
from sqlalchemy.orm import Session
from test_graph_pg import kill_worker_after

from margin import lease, runs
from margin.models import Attempt
from margin.semaphore import ModelSemaphore

pytestmark = pytest.mark.integration


def submit(db) -> int:
    add_document(db)
    return runs.create_run(db, OWNER, "r1", QUESTION, None, None, "DeepSeek", kind="research")[0]


def confirm(db, run_id) -> None:
    documents = runs.get_run(db, OWNER, run_id)["checklist"]["documents"]
    runs.confirm_checklist(db, OWNER, run_id, 1, ITEMS, [d["id"] for d in documents])


def ready_to_search(db, live_redis) -> int:
    """清单列好、也确认过了。"""
    run_id = submit(db)
    run_worker(db, live_redis)
    confirm(db, run_id)
    return run_id


def result_of(db, run_id):
    """(这次执行, 每个子 Agent 的步骤号, 事件类型和第几项)"""
    attempt = runs.get_run(db, OWNER, run_id)["attempts"][0]
    events, _ = runs.events_after(db, OWNER, run_id, 0)
    steps = [(s["item_no"], s["step_no"], s["tool_name"]) for s in attempt["steps"]]
    progress = [(e.type, e.payload["item_no"], e.payload["round"]) for e in events
                if e.type in ("item_started", "item_finished")]
    return attempt, steps, progress


SEARCH = ["search_docs", "read_section", "cite", "finalize", "evidence"]
STEPS = [(0, 0, "plan"), (0, 1, "draft"), *[(1, i, name) for i, name in enumerate(SEARCH)],
         *[(2, i, name) for i, name in enumerate(SEARCH * 2)]]  # 第 2 项补查，编号接着排
PROGRESS = [("item_finished", 1, 0), ("item_finished", 2, 0), ("item_finished", 2, 1),
            ("item_started", 1, 0), ("item_started", 2, 0), ("item_started", 2, 1)]


def test_confirmed_checklist_is_searched_topped_up_once_and_written(db, live_redis):
    """列清单 → 用户确认 → 分项查 → 缺的补查一次 → 写初稿；账目要平，写完还能追问。"""
    run_id = submit(db)
    first = run_worker(db, live_redis, semaphore=ModelSemaphore(live_redis, 5))
    run = runs.get_run(db, OWNER, run_id)
    assert (run["status"], run["title"], first.completions) == (
        "waiting", "甲公司调研初稿", ["plan"])
    assert [item["name"] for item in run["checklist"]["proposed"]] == [
        "盈利能力", "偿债能力", "现金流", "有息债务", "对外担保", "诉讼和处罚"]

    confirm(db, run_id)
    second = run_worker(db, live_redis, semaphore=ModelSemaphore(live_redis, 5))
    assert "plan" not in second.completions  # 确认以后不重新列清单
    attempt, steps, progress = result_of(db, run_id)
    assert (attempt["status"], sorted(steps), sorted(progress)) == ("completed", STEPS, PROGRESS)
    assert attempt["final"]["written"]["text"] == DRAFT
    debt, cash = attempt["final"]["items"]
    assert (debt["derived"][0]["result"], debt["derived"][0]["uses"]) == ("1.38", [1])
    # 同一行里的两个数共用一个编号；补查到的接在后面，不改变前面的编号
    assert [(e["value"], e["no"]) for e in debt["evidence"]] == [
        ("32.72%", 1), ("31.34%", 1), ("1.70", 2), ("1.60", 3)]
    assert [(e["value"], e["no"]) for e in cash["evidence"]] == [("-4,552.41", 4), ("4,992.60", 4)]
    assert cash["missing"] == ["2023 年度的经营活动产生的现金流量净额"]
    assert "没有找到：2023 年度的经营活动产生的现金流量净额" in second.inputs[-1]
    # 补查时点名避开上次读错的那一段，否则多半又搜到同一段
    assert f"{CASH} 已经看过，不能用：缺 2024 年度" in second.questions[-1]

    with db.connect() as conn:
        left = conn.scalar(text("SELECT search_tokens_left + write_tokens_left FROM attempts"))
        spent = conn.scalar(text("SELECT sum(reserved_tokens) FROM llm_calls WHERE purpose"
                                 " <> 'plan'"))
    assert left + spent == 2 * runs.SEARCH_TOKENS_PER_ITEM + runs.WRITE_TOKENS
    follow_up, _ = runs.follow_up(db, OWNER, "r2", run_id, "母公司口径呢？")
    with Session(db) as session:
        assert session.get(Attempt, 1).context["rounds"][0][-1]["content"] == DRAFT


@pytest.mark.parametrize("kill_at", [
    "commit_step:4",  # 一个子 Agent 的步骤写进了库，断点还没存
    "save_progress:3",  # 有一项查完了，另一项还在查
    "put:30",
    "commit_step:16",  # 初稿写进了库，图还没走完
])
def test_killed_worker_is_taken_over_without_losing_or_repeating_items(db, live_redis, kill_at):
    run_id = ready_to_search(db, live_redis)
    kill_worker_after(db, kill_at, "research")

    second = run_worker(db, live_redis, worker="worker-b")
    attempt, steps, progress = result_of(db, run_id)
    assert (attempt["status"], attempt["final"]["written"]["text"]) == ("completed", DRAFT)
    assert (sorted(steps), sorted(progress)) == (STEPS, PROGRESS)
    assert len(second.requests) < 12  # 已经存下来的模型回复不再请求


def test_waiting_for_confirmation_survives_a_worker_dying_right_before_it(db, live_redis):
    """清单列好、断点停在“等确认”，还没把状态改成等待就死了：接管的 Worker 接着等，不重新列一遍。"""
    run_id = submit(db)
    kill_worker_after(db, "propose_checklist:1", "research")
    run_worker(db, live_redis)
    assert runs.get_run(db, OWNER, run_id)["status"] == "waiting"
    confirm(db, run_id)
    run_worker(db, live_redis)
    assert result_of(db, run_id)[0]["status"] == "completed"


class Unreachable(ResearchLLM):
    def chat(self, *_args, **_kwargs):
        raise httpx.ConnectError("连不上")


class ManyCalls(ResearchLLM):
    """通用模型爱一轮调几个工具。"""

    def chat(self, *args, **kwargs):
        response = super().chat(*args, **kwargs)
        response.tool_calls = response.tool_calls * 2
        return response


def test_sub_agents_fall_back_to_the_main_model_and_keep_one_tool_per_turn(db, live_redis):
    """自训模型的服务没开：改用主模型查完，一轮仍然只执行一个工具。"""
    run_id = ready_to_search(db, live_redis)
    run_worker(db, live_redis, ManyCalls(), sub=Unreachable())
    attempt, steps, _ = result_of(db, run_id)
    assert (attempt["status"], sorted(steps)) == ("completed", STEPS)


class DownWhileExtracting(ResearchLLM):
    def complete(self, messages, *args, **kwargs):
        if "清单里的这一项：现金流" in messages[1]["content"]:
            request = httpx.Request("POST", "http://x")
            raise httpx.HTTPStatusError("502", request=request,
                                        response=httpx.Response(502, request=request))
        return super().complete(messages, *args, **kwargs)


def test_main_model_outage_hands_over_instead_of_starting_again(db, live_redis):
    """主模型临时不通：不判失败、不从头重来（要多花一整份预算），交给下一个 Worker 从断点接着做。"""
    run_id = ready_to_search(db, live_redis)
    run_worker(db, live_redis, DownWhileExtracting())
    with Session(db) as session:
        attempt = session.get(Attempt, 1)
        assert (attempt.status, attempt.error) == ("running", None)
    assert lease.requeue_expired_leases(db) == ([1], [])

    second = run_worker(db, live_redis, worker="worker-b")
    detail = runs.get_run(db, OWNER, run_id)
    assert [a["status"] for a in detail["attempts"]] == ["completed"]
    assert second.requests.count(("现金流", 0)) == 1  # 第一次查找已经做完，只有补查那一次


class KeyRejected(ResearchLLM):
    """查现金流时接口说密钥不对：重试没有用。"""

    def chat(self, messages, *args, **kwargs):
        if "现金流量" in messages[1]["content"]:
            request = httpx.Request("POST", "http://x")
            raise httpx.HTTPStatusError("401", request=request,
                                        response=httpx.Response(401, request=request))
        return super().chat(messages, *args, **kwargs)


def test_fatal_error_in_one_sub_agent_stops_the_others_and_is_reported(db, live_redis):
    """一个子 Agent 出了没法重试的错：别的也停下，不继续花钱；报的是真正的原因，不是“被叫停”。"""
    run_id = ready_to_search(db, live_redis)
    run_worker(db, live_redis, KeyRejected())
    attempt, steps, _ = result_of(db, run_id)
    assert (attempt["status"], attempt["error"]) == ("failed", "llm_http_401")
    assert (1, 4, "evidence") not in steps


def test_running_out_of_search_budget_still_delivers_what_was_found(db, live_redis):
    """查找的额度用完：停止查找，用已经找到的写初稿，并写明哪一项没查完。"""
    run_id = ready_to_search(db, live_redis)
    with db.begin() as conn:
        conn.execute(text("UPDATE attempts SET search_tokens_left = 0"))
    llm = run_worker(db, live_redis, semaphore=ModelSemaphore(live_redis, 5))
    attempt, _, progress = result_of(db, run_id)
    assert (attempt["status"], llm.requests) == ("completed", [])
    assert [item["finished"] for item in attempt["final"]["items"]] == [False, False]
    assert ("item_started", 1, 1) not in progress  # 没有额度就不再补查
    assert "（这一项没查完）" in llm.inputs[-1]

