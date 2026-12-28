"""深度调研从头跑到尾（真实 PostgreSQL、按剧本回复的模型）：确认、补查、中途换 Worker、额度用完。"""

import json

import httpx
import pytest
from research_script import (
    CASH,
    DRAFT,
    ITEMS,
    OWNER,
    PLAN,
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
STEPS = [(0, 0, "plan"), (0, 1, "draft"), (0, 2, "review"),
         *[(1, i, name) for i, name in enumerate(SEARCH)],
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
    assert run["checklist"]["proposed"] == [  # 模型选了几项就是几项，不补成固定的六项
        {"name": "盈利能力"}, {"name": "现金流"}, *PLAN["own"]]

    confirm(db, run_id)
    second = run_worker(db, live_redis, semaphore=ModelSemaphore(live_redis, 5))
    assert "plan" not in second.completions  # 确认以后不重新列清单，也不再问一遍公司和报告期
    # 写初稿接在列清单的对话后面；整理证据和审核各开各的
    assert [[m["role"] for m in d] for step, d in
            zip(second.completions, second.dialogues, strict=True) if step != "evidence"] == [
        ["system", "user", "assistant", "user"], ["system", "user"]]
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
    assert "没有找到：2023 年度的经营活动产生的现金流量净额" in second.inputs[-2]  # 写初稿时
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


def test_item_written_by_the_model_is_searched_by_its_metrics(db, live_redis):
    """确认时页面只传名字，要查什么从当时列的清单里取：取不到的话，子 Agent 只会拿名字去查。"""
    run_id = submit(db)
    run_worker(db, live_redis)
    [document] = runs.get_run(db, OWNER, run_id)["checklist"]["documents"]
    runs.confirm_checklist(db, OWNER, run_id, 1, [{"name": "负债率"}], [document["id"]])
    llm = run_worker(db, live_redis)
    assert result_of(db, run_id)[0]["status"] == "completed"
    assert llm.questions[0] == ("根据甲公司的募集说明书，找出下面的内容，并引用原文："
                                "2025 年 6 月末的资产负债率")


@pytest.mark.parametrize("kill_at", [
    "commit_step:4",  # 一个子 Agent 的步骤写进了库，断点还没存
    "save_progress:3",  # 有一项查完了，另一项还在查
    "put:30",
    "commit_step:16",  # 初稿写进了库，图还没走完
    "commit_step:17",  # 审核结果写进了库
])
def test_killed_worker_is_taken_over_without_losing_or_repeating_items(db, live_redis, kill_at):
    run_id = ready_to_search(db, live_redis)
    kill_worker_after(db, kill_at, "research")

    second = run_worker(db, live_redis, worker="worker-b")
    attempt, steps, progress = result_of(db, run_id)
    assert (attempt["status"], attempt["final"]["written"]["text"]) == ("completed", DRAFT)
    assert (sorted(steps), sorted(progress)) == (STEPS, PROGRESS)
    assert len(second.requests) < 12  # 已经存下来的模型回复不再请求


class Reviewed(ResearchLLM):
    """审核提三条意见：第 1 句改写成两句，第 2 句不同意，第 3 句要补查；第 2 句两轮都没谈拢。"""

    def reply(self, step, content):
        n = self.completions.count(step)
        if step == "review":
            problems = {1: "没写口径", 2: "应为 1.60 倍", 3: "只有半年的数"} if n == 1 else {
                3: "应为 1.60 倍"}  # 第 1 句变成两句，后面的编号都加了 1
            return json.dumps({"issues": [
                {"sentence": no, "problem": problem} for no, problem in problems.items()]})
        if step == "answer" and n == 1:
            return json.dumps({"replies": [
                {"issue": 1, "action": "rewrite", "reason": "补上口径",
                 "text": "甲公司 2025 年 6 月末合并资产负债率 32.72%[1]。\n上年末为 31.34%[1]。"},
                {"issue": 2, "action": "rebut", "reason": "[2] 就是 1.70"},
                {"issue": 3, "action": "search", "question": "2024 年度的经营现金流", "reason": ""},
            ]})
        if step == "answer" and n == 2:  # 补查回来，只剩那一条
            return json.dumps({"replies": [{"issue": 1, "action": "rewrite", "reason": "查到了",
                                            "text": "2024 年度为 4,992.60 万元[4]。"}]})
        if step == "answer":
            return json.dumps({"replies": [
                {"issue": 1, "action": "rebut", "reason": "[2] 就是 1.70"}]})
        return super().reply(step, content)


def test_reviewed_draft_is_fixed_searched_again_and_disputes_go_to_the_user(db, live_redis):
    """改写、补查、反驳各一条；反驳的理由要给审核模型看；打回两次还没谈拢就停下，交给用户。"""
    run_id = ready_to_search(db, live_redis)
    llm = run_worker(db, live_redis, Reviewed())
    attempt, _, progress = result_of(db, run_id)

    written = attempt["final"]["written"]
    assert written["text"] == (
        "甲公司 2025 年 6 月末合并资产负债率 32.72%[1]。上年末为 31.34%[1]。\n\n"
        "## 偿债能力\n流动比率 1.70 倍[2]。\n\n## 现金流\n2024 年度为 4,992.60 万元[4]。")
    assert written["review"] == {"rounds": 3, "changed": 2, "failed": False}
    [dispute] = written["to_confirm"]
    assert (dispute["kind"], dispute["text"], dispute["answer"]) == (
        "dispute", "流动比率 1.70 倍[2]。", "[2] 就是 1.70")
    assert [p for p in progress if p[2] == 2] == [("item_started", 2, 2), ("item_finished", 2, 2)]
    # 审核要求的补查只多带来证据，不改变清单上还缺什么
    assert attempt["final"]["items"][1]["missing"] == ["2023 年度的经营活动产生的现金流量净额"]
    main = [(s["step_no"], s["tool_name"]) for s in attempt["steps"] if s["item_no"] == 0]
    assert main == list(enumerate(
        ["plan", "draft", "review", "reply", "reply", "review", "reply", "review"]))
    # 处理意见接在写初稿的对话后面；补查带来新证据的那次，要把证据重新给一遍
    answers = [d for step, d in zip(llm.completions, llm.dialogues, strict=True)
               if step == "answer"]
    assert [len(d) for d in answers] == [6, 8, 10]
    assert [d[4]["content"] for d in answers] == [DRAFT] * 3
    unchanged = ["没有变，就是前面给过的那些" in d[-1]["content"] for d in answers]
    assert unchanged == [True, False, True]
    second_review = [content for content in llm.inputs if "要审核的初稿" in content][1]
    assert "不同意的理由：[2] 就是 1.70" in second_review
    with Session(db) as session:  # 追问“刚才那句为什么改了”要答得上来
        [messages] = session.get(Attempt, 1).context["rounds"]
    assert "意见：没写口径" in messages[2]["content"]


def test_changed_documents_are_recognised_again(db, live_redis):
    """列清单时认的是模型选的那份文档。用户确认时换了一份，还用原来的公司和报告期，每一项都会查错。"""
    run_id = submit(db)
    run_worker(db, live_redis)
    with db.begin() as conn:  # 当时选的是另一份
        conn.execute(text("""UPDATE runs SET checklist = checklist || '{"documents": [{"id": 999}],
            "subject": {"company": "乙公司", "doc_type": "年报", "period": "2023 年度",
                        "period_end": "2023 年末", "last_year": 2022}}'"""))
    document = runs.get_run(db, OWNER, run_id)["checklist"]["candidates"][0]["id"]
    runs.confirm_checklist(db, OWNER, run_id, 1, ITEMS, [document])

    llm = run_worker(db, live_redis)
    assert llm.completions[0] == "plan"
    assert all("根据甲公司" in question for question in llm.questions)
    assert result_of(db, run_id)[0]["final"]["company"] == "甲公司"
    [writing] = [d for step, d in zip(llm.completions, llm.dialogues, strict=True)
                 if step == "write"]
    assert "乙公司" not in str(writing)


class Forgetful(ResearchLLM):
    """审核只在第一轮提了一条意见，主模型一直不处理。"""

    def reply(self, step, content):
        if step == "review" and self.completions.count(step) == 1:
            return json.dumps({"issues": [{"sentence": 1, "problem": "没写口径"}]})
        return json.dumps({"replies": []}) if step == "answer" else super().reply(step, content)


def test_unhandled_review_comment_does_not_disappear(db, live_redis):
    """主模型漏掉了一条意见、审核也没再提：不能算通过，最后要让用户看到。"""
    run_id = ready_to_search(db, live_redis)
    run_worker(db, live_redis, Forgetful())
    written = result_of(db, run_id)[0]["final"]["written"]
    assert written["review"] == {"rounds": 3, "changed": 0, "failed": False}
    assert [(c["kind"], c["problem"]) for c in written["to_confirm"]] == [("dispute", "没写口径")]


class NonsenseReviewer(ResearchLLM):
    def reply(self, step, content):
        return "我觉得没问题" if step == "review" else super().reply(step, content)


class UnreachableReviewer(ResearchLLM):
    def reply(self, step, content):
        if step == "review":
            raise httpx.ConnectError("连不上")
        return super().reply(step, content)


@pytest.mark.parametrize("reviewer", [NonsenseReviewer, UnreachableReviewer])
def test_draft_is_still_delivered_when_the_reviewer_is_broken(db, live_redis, reviewer):
    """审核模型出问题不能让整份调研失败，但要告诉用户这份没审过。"""
    run_id = ready_to_search(db, live_redis)
    run_worker(db, live_redis, reviewer())
    written = result_of(db, run_id)[0]["final"]["written"]
    assert (written["text"], written["review"]["failed"]) == (DRAFT, True)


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

