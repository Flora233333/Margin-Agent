"""深度调研从头跑到尾（真实 PostgreSQL、按剧本回复的模型）：确认、审核、中途换 Worker、额度用完。"""

import json

import httpx
import pytest
from research_script import (
    DOC,
    DRAFT,
    ITEMS,
    OWNER,
    PLAN,
    QUESTION,
    ResearchLLM,
    Reviewed,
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


SEARCH = ["search_in_document", "read_section", "save_evidence", "finish"]
DEBT = [*SEARCH[:3], "save_calculation", "finish"]  # 存证据和计算在同一轮里
STEPS = [(0, 0, "plan"), (0, 1, "draft"), (0, 2, "review"),
         *[(1, i, name) for i, name in enumerate(DEBT)],
         *[(2, i, name) for i, name in enumerate(SEARCH)]]
PROGRESS = [("item_finished", 1, 0), ("item_finished", 2, 0),
            ("item_started", 1, 0), ("item_started", 2, 0)]


def test_confirmed_checklist_is_searched_once_and_written(db, live_redis):
    """列清单 → 用户确认 → 每项查一次 → 写初稿，没找到的如实告诉它；账目要平，写完还能追问。"""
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
    # 写初稿接在列清单的对话后面；审核另开一个。主模型只被调用这两次
    assert [[m["role"] for m in d] for d in second.dialogues] == [
        ["system", "user", "assistant", "user"], ["system", "user"]]
    attempt, steps, progress = result_of(db, run_id)
    assert (attempt["status"], sorted(steps), sorted(progress)) == ("completed", STEPS, PROGRESS)
    assert attempt["final"]["written"]["text"] == DRAFT
    debt, cash = attempt["final"]["items"]
    assert (debt["derived"][0]["result"], debt["derived"][0]["uses"]) == ("1.38", [1])
    # 同一行里的两个数共用一个编号
    assert [(e["value"], e["no"]) for e in debt["evidence"]] == [
        ("32.72%", 1), ("31.34%", 1), ("1.70", 2), ("1.60", 3)]
    assert [(e["value"], e["no"]) for e in cash["evidence"]] == [("-4,552.41", 4)]
    assert cash["missing"] == [f"{year} 年度的经营活动产生的现金流量净额" for year in (2024, 2023)]
    reason = "（现金流量表里只有两期）"
    assert f"\n没有找到：{'；'.join(m + reason for m in cash['missing'])}" in second.inputs[-2]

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
    [item] = result_of(db, run_id)[0]["final"]["items"]
    assert ([e["value"] for e in item["evidence"]], item["missing"]) == (["32.72%"], [])
    assert set(llm.questions) == {
        "公司：甲公司\n这一项：负债率\n要找的内容：\n1. 2025 年 6 月末的资产负债率"
        f"\n\n能查的文件：\n- {DOC}：甲公司募集说明书"}


LEFT_TO_ASK = {"commit_step:10": ["review"], "commit_step:11": []}  # 接管以后还要问主模型什么


@pytest.mark.parametrize("kill_at", [
    "commit_step:4",  # 一个子 Agent 的步骤写进了库，断点还没存
    "save_progress:3",  # 有一项查完了，另一项还在查
    "put:20",  # 两项都查到一半
    "commit_step:10",  # 初稿写进了库，图还没走完
    "commit_step:11",  # 审核结果写进了库
])
def test_killed_worker_is_taken_over_without_losing_or_repeating_items(db, live_redis, kill_at):
    run_id = ready_to_search(db, live_redis)
    kill_worker_after(db, kill_at, "ResearchLLM")

    second = run_worker(db, live_redis, worker="worker-b")
    attempt, steps, progress = result_of(db, run_id)
    assert (attempt["status"], attempt["final"]["written"]["text"]) == ("completed", DRAFT)
    assert (sorted(steps), sorted(progress)) == (STEPS, PROGRESS)
    # 存下的证据、算出来的数、为什么没找到，都不能在换 Worker 时丢掉
    debt, cash = attempt["final"]["items"]
    assert [(e["id"], e["no"]) for e in debt["evidence"]] == [
        ("E1", 1), ("E2", 1), ("E3", 2), ("E4", 3)]
    assert [(d["result"], d["uses"]) for d in debt["derived"]] == [("1.38", [1])]
    assert [n["reason"] for n in cash["not_found"]] == ["现金流量表里只有两期"] * 2
    # 已经存下来的模型回复不再请求。从头重跑的话，查找要问 8 次
    assert len(second.requests) < 8
    if kill_at in LEFT_TO_ASK:
        assert (second.requests, second.completions) == ([], LEFT_TO_ASK[kill_at])


FIXED = ("甲公司 2025 年 6 月末合并资产负债率 32.72%[1]。上年末为 31.34%[1]。\n\n"
         "## 偿债能力\n流动比率 1.70 倍[2]。\n\n## 现金流\n2024 年度为 4,992.60 万元[4]。")


def test_reviewed_draft_is_fixed_searched_again_and_disputes_go_to_the_user(db, live_redis):
    """改写、补查、反驳各一条；反驳的理由要给审核模型看；打回两次还没谈拢就停下，交给用户。"""
    run_id = ready_to_search(db, live_redis)
    llm = run_worker(db, live_redis, Reviewed())
    attempt, _, progress = result_of(db, run_id)

    written = attempt["final"]["written"]
    assert written["text"] == FIXED
    assert written["review"] == {"rounds": 3, "changed": 2, "failed": False}
    [dispute] = written["to_confirm"]
    assert (dispute["kind"], dispute["text"], dispute["answer"]) == (
        "dispute", "流动比率 1.70 倍[2]。", "[2] 就是 1.70")
    assert [p for p in progress if p[2] == 2] == [("item_started", 2, 2), ("item_finished", 2, 2)]
    # 审核要求的补查只多带来证据：缺项仍是第一次的结果，所以要标明补查过
    cash = attempt["final"]["items"][1]
    assert (len(cash["missing"]), cash["searched_again"]) == (2, True)
    main = [(s["step_no"], s["tool_name"]) for s in attempt["steps"] if s["item_no"] == 0]
    assert main == list(enumerate(
        ["plan", "draft", "review", "reply", "reply", "review", "reply", "review"]))

    def asked(step: str) -> list[list[dict]]:
        return [d for name, d in zip(llm.completions, llm.dialogues, strict=True) if name == step]

    # 处理意见接在写初稿的对话后面，几轮审核也是一个对话。新查到的数只给一次：
    # 它和半年的数在同一行，引用编号还是 [4]，不能看编号判断是不是新的
    new = "[4] 甲公司｜经营活动产生的现金流量净额｜2024年度｜合并口径｜4,992.60 万元"
    assert [len(d) for d in asked("answer")] == [6, 8, 10]
    assert [new in d[-1]["content"] for d in asked("answer")] == [False, True, False]
    assert [len(d) for d in asked("review")] == [2, 4, 6]
    first, second, third = (d[-1]["content"] for d in asked("review"))
    assert "要审核的初稿" in first
    # 补查前后的两次处理都要给它看；没动过的内容和上一轮看过的改动不再给
    assert "第 1 句改成" in second and "第 3 句改成" in second and new in second
    assert "不同意的理由：[2] 就是 1.70" in second and "速动比率" not in second
    assert "第 2 句的意见不同意" in third and "第 1 句" not in third and new not in third
    # 处理意见时，旧的证据和整份初稿都不再给
    assert not any("速动比率" in d[-1]["content"] or "## 偿债能力" in d[-1]["content"]
                   for d in asked("answer"))
    with Session(db) as session:  # 追问“刚才那句为什么改了”要答得上来
        [messages] = session.get(Attempt, 1).context["rounds"]
    assert "意见：没写口径" in messages[2]["content"]


@pytest.mark.parametrize(("kill_at", "reviews_left", "answers_left"), [
    ("commit_step:11", 2, 3),  # 第一轮审核的结果写进了库，断点还没存
    ("commit_step:12", 2, 2),  # 第一次处理意见
    ("commit_step:17", 2, 1),  # 补查回来，处理完剩下的那条
    ("commit_step:18", 1, 1),  # 第二轮审核
])
def test_review_goes_on_with_the_same_dialogue_after_a_worker_dies(
    db, live_redis, kill_at, reviews_left, answers_left
):
    """接管的 Worker 从步骤表里拿到上一轮的结果，不重新问；拼出来的对话要和没换过 Worker 时一样。"""
    run_id = ready_to_search(db, live_redis)
    kill_worker_after(db, kill_at, "Reviewed")
    llm = run_worker(db, live_redis, Reviewed(), worker="worker-b")
    written = result_of(db, run_id)[0]["final"]["written"]
    assert (written["text"], written["review"]) == (
        FIXED, {"rounds": 3, "changed": 2, "failed": False})
    reviews = [d for step, d in zip(llm.completions, llm.dialogues, strict=True)
               if step == "review"]
    assert (len(reviews), llm.completions.count("answer")) == (reviews_left, answers_left)
    assert [m["role"] for m in reviews[-1]] == ["system", *["user", "assistant"] * 2, "user"]
    assert "第 1 句改成" in reviews[-1][3]["content"] and "第 3 句改成" in reviews[-1][3]["content"]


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
    assert all("公司：甲公司" in question for question in llm.questions)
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


class ReviewerBreaksLater(Reviewed):
    """第一轮审核正常，以后都连不上。"""

    def reply(self, step, content):
        if step == "review" and self.completions.count(step) > 1:
            raise httpx.ConnectError("连不上")
        return super().reply(step, content)


def test_rebuttal_nobody_judged_is_left_to_the_user(db, live_redis):
    """主模型不同意一条意见，之后审核再也没成功过：不能当成谈拢了，两边的说法都要给用户看。"""
    run_id = ready_to_search(db, live_redis)
    run_worker(db, live_redis, ReviewerBreaksLater())
    written = result_of(db, run_id)[0]["final"]["written"]
    assert (written["text"], written["review"]["failed"]) == (FIXED, True)
    [dispute] = written["to_confirm"]
    assert (dispute["problem"], dispute["answer"]) == ("应为 1.60 倍", "[2] 就是 1.70")


class SecondReviewFails(Reviewed):
    """第二轮审核连不上；第三轮恢复，认可了主模型的反驳。"""

    def reply(self, step, content):
        n = self.completions.count(step)
        if step == "review" and n == 2:
            raise httpx.ConnectError("连不上")
        if step == "review" and n == 3:
            return json.dumps({"issues": []})
        return super().reply(step, content)


def test_reviewer_catches_up_after_a_failed_round(db, live_redis):
    """中间一轮没审成：下一轮要把没看过的改动、反驳和新证据一起给它，认可了的反驳不能又冒出来。

    已经反驳过的意见不退给主模型：两个模型常是同一个服务，那样写好的初稿可能交付不了。
    """
    run_id = ready_to_search(db, live_redis)
    llm = run_worker(db, live_redis, SecondReviewFails())
    written = result_of(db, run_id)[0]["final"]["written"]
    assert (written["text"], written["to_confirm"]) == (FIXED, [])
    assert written["review"] == {"rounds": 3, "changed": 2, "failed": False}
    assert llm.completions.count("answer") == 2  # 补查前后各一次
    last = llm.dialogues[-1]
    assert [m["role"] for m in last] == ["system", "user", "assistant", "user"]
    assert all(words in last[-1]["content"] for words in (
        "第 1 句改成", "第 3 句改成", "不同意的理由：[2] 就是 1.70",
        "2024年度｜合并口径｜4,992.60"))


class FirstReviewFails(ResearchLLM):
    """初稿里有一个错的数；第一轮审核给不出结果，改完以后第二轮正常。"""

    def reply(self, step, content):
        if step == "write":
            return DRAFT.replace("流动比率 1.70", "流动比率 1.90")
        if step == "review" and self.completions.count("answer") == 0:
            return "我觉得没问题"
        if step == "answer":
            return json.dumps({"replies": [{"issue": 1, "action": "rewrite", "reason": "抄错了",
                                            "text": "流动比率 1.70 倍[2]。"}]})
        return super().reply(step, content)


def test_reviewer_reads_the_whole_draft_when_it_has_not_seen_it_yet(db, live_redis):
    """第一轮没审成，第二轮不能只给改动：它连初稿都没看过。"""
    run_id = ready_to_search(db, live_redis)
    llm = run_worker(db, live_redis, FirstReviewFails())
    written = result_of(db, run_id)[0]["final"]["written"]
    assert (written["text"], written["review"]["failed"]) == (DRAFT, False)
    last = llm.dialogues[-1]
    assert len(last) == 2 and "第 2 句：流动比率 1.70 倍[2]。" in last[1]["content"]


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
    kill_worker_after(db, "propose_checklist:1", "ResearchLLM")
    run_worker(db, live_redis)
    assert runs.get_run(db, OWNER, run_id)["status"] == "waiting"
    confirm(db, run_id)
    run_worker(db, live_redis)
    assert result_of(db, run_id)[0]["status"] == "completed"


class Unreachable(ResearchLLM):
    def chat(self, *_args, **_kwargs):
        raise httpx.ConnectError("连不上")


def test_sub_agents_fall_back_to_the_main_model(db, live_redis):
    """辅助模型的服务没开：改用主模型查完。"""
    run_id = ready_to_search(db, live_redis)
    run_worker(db, live_redis, sub=Unreachable())
    attempt, steps, _ = result_of(db, run_id)
    assert (attempt["status"], sorted(steps)) == ("completed", STEPS)


class DownWhileWriting(ResearchLLM):
    def complete(self, messages, *args, **kwargs):
        if len(messages) == 4:  # 写初稿
            request = httpx.Request("POST", "http://x")
            raise httpx.HTTPStatusError("502", request=request,
                                        response=httpx.Response(502, request=request))
        return super().complete(messages, *args, **kwargs)


def test_main_model_outage_hands_over_instead_of_starting_again(db, live_redis):
    """主模型临时不通：不判失败、不从头重来（要多花一整份预算），交给下一个 Worker 从断点接着做。"""
    run_id = ready_to_search(db, live_redis)
    run_worker(db, live_redis, DownWhileWriting())
    with Session(db) as session:
        attempt = session.get(Attempt, 1)
        assert (attempt.status, attempt.error) == ("running", None)
    assert lease.requeue_expired_leases(db) == ([1], [])

    second = run_worker(db, live_redis, worker="worker-b")
    detail = runs.get_run(db, OWNER, run_id)
    assert [a["status"] for a in detail["attempts"]] == ["completed"]
    assert second.requests == []  # 查找已经做完，只重新写初稿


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
    assert attempt["final"] is None and (0, 1, "draft") not in steps


def test_running_out_of_search_budget_still_delivers_what_was_found(db, live_redis):
    """查找的额度用完：停止查找，用已经找到的写初稿，并写明哪一项没查完。"""
    run_id = ready_to_search(db, live_redis)
    with db.begin() as conn:
        conn.execute(text("UPDATE attempts SET search_tokens_left = 0"))
    llm = run_worker(db, live_redis, semaphore=ModelSemaphore(live_redis, 5))
    attempt, _, _ = result_of(db, run_id)
    assert (attempt["status"], llm.requests) == ("completed", [])
    assert [item["finished"] for item in attempt["final"]["items"]] == [False, False]
    assert "（这一项没查完，还不知道有没有：" in llm.inputs[llm.completions.index("write")]

