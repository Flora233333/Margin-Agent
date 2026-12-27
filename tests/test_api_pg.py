"""接口测试：通过 HTTP 调 FastAPI，背后连真实 PostgreSQL。

默认不跑；运行：conda run -n margin pytest -m integration
client 是已登录的开发用户（conftest 的 make_client），登录本身的测试在 test_auth_api_pg.py。
"""

import json
import threading
import time

import pytest

from margin import api, lease, live
from margin.api import app, get_redis_url
from margin.harness import Step

pytestmark = pytest.mark.integration

QUESTION = {"question": "甲公司2023年营业收入是多少亿元？", "answer_format": "num"}


def submit(client, key="k1", body=QUESTION):
    return client.post("/runs", json=body, headers={"Idempotency-Key": key})


def test_resubmitting_with_same_key_returns_the_same_run(client):
    """前端超时重试：两次都返回 202 和同一个 run_id，后台只有一次执行在排队。"""
    first, second = submit(client), submit(client)

    assert (first.status_code, second.status_code) == (202, 202)
    assert first.json() == second.json() == {"run_id": 1}
    detail = client.get("/runs/1").json()
    assert detail["status"] == "queued"
    assert [(a["attempt_no"], a["status"]) for a in detail["attempts"]] == [(1, "pending")]


def test_same_key_with_different_question_returns_409(client):
    submit(client)
    response = submit(client, body={**QUESTION, "question": "乙公司的票面利率是多少？"})
    assert response.status_code == 409


@pytest.mark.parametrize(("headers", "body"), [
    ({}, QUESTION),  # 没带幂等键
    ({"Idempotency-Key": "k1"}, {**QUESTION, "answer_format": "essay"}),  # 不认识的答案类型
    ({"Idempotency-Key": "k1"}, {**QUESTION, "question": ""}),  # 空题目
    ({"Idempotency-Key": "k1"}, {**QUESTION, "options": {"E": "多出来的选项"}}),
    ({"Idempotency-Key": "k1"}, {**QUESTION, "question": "甲\x00"}),  # 数据库存不了空字符
    ({"Idempotency-Key": "k1"}, {**QUESTION, "options": {"A": "是\x00"}}),
])
def test_invalid_submission_is_rejected_without_creating_a_run(client, headers, body):
    assert client.post("/runs", json=body, headers=headers).status_code == 422
    assert client.get("/runs/1").status_code == 404


def test_submission_without_answer_format_is_accepted(client):
    """前端不再让用户选答案格式：不带格式也能提交，标题和格式等 worker 理解完再出现。"""
    response = submit(client, body={"question": QUESTION["question"]})

    assert response.status_code == 202
    detail = client.get("/runs/1").json()
    assert (detail["answer_format"], detail["title"]) == (None, None)


def test_other_users_run_returns_404(client, make_client):
    """B 登录后访问 A 的题：详情、事件流、重新生成都是 404，
    和题不存在一样（不暴露“这道题存在”）。"""
    submit(client)
    other = make_client("test_b")
    assert other.get("/runs/1").status_code == 404
    assert other.get("/runs/1/events").status_code == 404
    assert other.post("/runs/1/regenerate").status_code == 404
    assert other.post("/runs/1/cancel").status_code == 404


def test_regenerate_while_attempt_is_pending_returns_409(client):
    submit(client)
    assert client.post("/runs/1/regenerate").status_code == 409


def test_sse_resumes_after_last_event_id_and_closes_when_finished(client, db):
    """断线重连带 Last-Event-ID：只补发之后的事件；执行结束后服务端关闭流。"""
    submit(client)
    held = lease.claim(db, 1, "worker-a")
    step = Step(0, 0, "先检索", "search_docs", '{"query": "甲公司"}', {"ok": True, "data": {}}, 1.0)
    lease.commit_step(db, held, step)
    lease.finish(db, held, {"name": "finalize", "submitted": ["120.50"]}, None)

    response = client.get("/runs/1/events", headers={"Last-Event-ID": "2"})

    assert response.headers["content-type"].startswith("text/event-stream")
    blocks = [b for b in response.text.split("\n\n") if b]
    assert [b.splitlines()[:2] for b in blocks] == [
        ["id: 3", "event: step"], ["id: 4", "event: attempt_finished"]]
    assert '"submitted": ["120.50"]' in blocks[1]


def test_sse_pushes_new_events_on_notify_without_waiting_for_fallback(client, db):
    """执行中有新步骤提交：SSE 被 PG 通知叫醒立刻推出去，不用等 10 秒一次的兜底查询；结束后关闭。"""
    submit(client)
    held = lease.claim(db, 1, "worker-a")
    step = Step(0, 0, "先检索", "search_docs", '{"query": "甲公司"}', {"ok": True, "data": {}}, 1.0)

    def worker_progress():  # 模拟 worker：连接建立后 0.5 秒提交一步，再过 0.5 秒结束
        time.sleep(0.5)
        lease.commit_step(db, held, step)
        time.sleep(0.5)
        lease.finish(db, held, {"name": "finalize", "submitted": ["120.50"]}, None)

    threading.Thread(target=worker_progress).start()
    start = time.monotonic()
    response = client.get("/runs/1/events")

    assert time.monotonic() - start < 3  # 靠兜底的话至少要 10 秒
    types = [b.splitlines()[1] for b in response.text.split("\n\n") if b.startswith("id:")]
    assert types == ["event: attempt_queued", "event: attempt_started", "event: step",
                     "event: attempt_finished"]


def test_sse_marks_end_of_backlog_then_forwards_live_thinking(client, db, live_redis):
    """执行中打开页面：先补发历史事件，再发 caught_up 标记，之后才是实时的思考片段和新事件。
    前端靠这个标记区分回放和实时（回放出来的来源卡片不画连线）。
    caught_up 和思考片段（event: delta）都不带 id：断线重连的 Last-Event-ID 只跟持久事件走，
    否则浏览器会拿它们的位置去补发，跳过或重复持久事件。"""
    submit(client)
    held = lease.claim(db, 1, "worker-a")
    delta = {"attempt_id": 1, "epoch": held.epoch, "turn": 0, "kind": "reasoning", "text": "先找"}

    def worker_progress():
        time.sleep(0.5)
        live_redis.publish(live.channel(1), json.dumps(delta, ensure_ascii=False))
        time.sleep(0.3)
        lease.finish(db, held, {"name": "finalize", "submitted": ["120.50"]}, None)

    threading.Thread(target=worker_progress).start()
    blocks = [b for b in client.get("/runs/1/events").text.split("\n\n")
              if not b.startswith("event: ping")]

    assert [b.splitlines()[0] for b in blocks if b] == [
        "id: 1", "id: 2", "event: caught_up", "event: delta", "id: 3"]
    delta_block = next(b for b in blocks if b.startswith("event: delta"))
    assert json.loads(delta_block.splitlines()[1].removeprefix("data: ")) == delta


def test_idle_sse_sends_heartbeat_event_without_id(client, db, monkeypatch):
    """一段时间没有任何事件（模型在想）时发心跳 event: ping：前端靠它判断连接还活着，
    长时间收不到就重连。心跳不带 id，否则会改掉浏览器记的 Last-Event-ID，重连时跳过持久事件。"""
    monkeypatch.setattr(api, "SSE_FALLBACK_SECONDS", 0.2)
    submit(client)
    held = lease.claim(db, 1, "worker-a")

    def worker_progress():
        time.sleep(0.7)
        lease.finish(db, held, {"name": "finalize", "submitted": ["120.50"]}, None)

    threading.Thread(target=worker_progress).start()
    blocks = [b for b in client.get("/runs/1/events").text.split("\n\n") if b]

    assert "event: ping\ndata: {}" in blocks
    assert [b.splitlines()[0] for b in blocks if b.startswith("id:")] == ["id: 1", "id: 2", "id: 3"]


def test_sse_still_streams_persistent_events_when_redis_is_down(client, db):
    """Redis 挂了：拿不到实时片段，但持久事件照常推送，页面不会白屏或报错。"""
    app.dependency_overrides[get_redis_url] = lambda: "redis://127.0.0.1:1/0"
    submit(client)
    held = lease.claim(db, 1, "worker-a")
    lease.finish(db, held, {"name": "finalize", "submitted": ["120.50"]}, None)

    response = client.get("/runs/1/events")

    assert response.status_code == 200
    assert [b.splitlines()[1] for b in response.text.split("\n\n") if b] == [
        "event: attempt_queued", "event: attempt_started", "event: attempt_finished"]


def test_new_event_source_resumes_with_after_param(client, db):
    """点“重新生成”后前端新开 EventSource（设置不了 Last-Event-ID 头）：用 ?after= 只拿之后的事件；
    浏览器自动重连时头里的 Last-Event-ID 更新、地址里的 after 还是旧值，以大的为准，不会重复推。"""
    submit(client)
    held = lease.claim(db, 1, "worker-a")
    lease.finish(db, held, {"name": "finalize", "submitted": ["120.50"]}, None)

    def ids(response):
        return [b.splitlines()[0] for b in response.text.split("\n\n") if b]

    assert ids(client.get("/runs/1/events?after=1")) == ["id: 2", "id: 3"]
    assert ids(client.get("/runs/1/events?after=1", headers={"Last-Event-ID": "2"})) == ["id: 3"]


def test_run_list_shows_only_my_runs_newest_first(client, make_client):
    """左侧历史列表：最新的在前；别人的题不出现。"""
    submit(client, key="k1")
    submit(client, key="k2", body={**QUESTION, "question": "乙公司的票面利率是多少？"})
    assert make_client("test_b").get("/runs").json() == []

    listed = client.get("/runs").json()
    assert [(r["id"], r["question"], r["status"]) for r in listed] == [
        (2, "乙公司的票面利率是多少？", "queued"), (1, QUESTION["question"], "queued")]


def test_cancel_endpoint_closes_sse_protects_newer_regenerate_and_cancels_spawned_retry(
    client, db
):
    """M4-5 HTTP 取消接口：
    1. 支持无请求体或带 attempt_no，取消后 SSE 推完 attempt_cancelled 正常关闭，配额不退还；
    2. 传入旧标签页的 attempt_no=1 时：若已是新一轮手动 regenerate(2) 则幂等跳过不误杀；
       若刚派生出同次提交的自动重试 retry(2) 则一并取消。"""
    submit(client, key="k-cancel-api")
    assert client.get("/auth/me").json()["quota_used"] == 1

    res = client.post("/runs/1/cancel")
    assert res.status_code == 200
    assert res.json() == {"status": "cancelled", "cancelled": True}
    # 重复取消已结束的题：幂等返回 200 且不再重复写事件；已扣的 1 次配额不退还
    assert client.post("/runs/1/cancel").json() == {"status": "cancelled", "cancelled": False}
    assert client.get("/auth/me").json()["quota_used"] == 1

    sse = client.get("/runs/1/events")
    blocks = [b for b in sse.text.split("\n\n") if b]
    assert [b.splitlines()[:2] for b in blocks] == [
        ["id: 1", "event: attempt_queued"],
        ["id: 2", "event: attempt_cancelled"],
    ]

    # 取消后手动点重新生成（attempt_no=2）：旧标签页迟到的 attempt_no=1 取消不误杀新执行
    regen = client.post("/runs/1/regenerate")
    assert (regen.status_code, regen.json()) == (202, {"attempt_no": 2})
    stale = client.post("/runs/1/cancel", json={"attempt_no": 1})
    assert stale.json() == {"status": "queued", "cancelled": False}
    assert client.get("/runs/1").json()["attempts"][1]["status"] == "pending"

    # 若第 2 次执行遇临时网关故障自动派生了第 3 次（attempt_no=3, trigger='retry'），
    # 看着第 2 次执行点停止的用户传 attempt_no=2 仍会把派生的自动重试一并取消
    held2 = lease.claim(db, 2, "worker-a")
    assert held2 is not None
    assert lease.fail(db, held2, "llm_http_502", retry_model="GLM") is True
    cascade = client.post("/runs/1/cancel", json={"attempt_no": 2})
    assert cascade.json() == {"status": "cancelled", "cancelled": True}
    assert client.get("/runs/1").json()["attempts"][2]["status"] == "cancelled"


def test_post_runs_validates_model_allowlist_and_get_run_supports_include_steps_false(
    client, db, monkeypatch
):
    """M5-3 HTTP 模型白名单与详情瘦身：
    1. 未传 model 用默认模型；传白名单内模型（如自训 C3、备用 GLM）写进 run 和 attempt；
    2. 传未配置的未知模型返回 422 且不建 run；同幂等键换模型返回 409；
    3. ?include_steps=false 省去 steps，保留 created_at、takeover_count 和 llm_calls。"""
    from datetime import UTC, datetime

    from margin.llm import LLMCallRecord
    from margin.settings import get_settings

    base = get_settings()
    custom = base.model_copy(
        update={
            "llm_model": "DeepSeek",
            "local_models": {"C3": ["http://127.0.0.1:18080/v1"],
                             "GLM": ["http://127.0.0.1:18081/v1"]},
        }
    )
    monkeypatch.setattr(api, "get_settings", lambda: custom)

    bad = submit(client, key="k-bad-model", body={**QUESTION, "model": "Unknown-70B"})
    assert bad.status_code == 422
    assert client.get("/runs/1").status_code == 404

    ok = submit(client, key="k-c3", body={**QUESTION, "model": "C3"})
    assert (ok.status_code, ok.json()) == (202, {"run_id": 1})
    assert submit(client, key="k-c3", body={**QUESTION, "model": "C3"}).status_code == 202
    assert submit(client, key="k-c3", body={**QUESTION, "model": "GLM"}).status_code == 409

    held = lease.claim(db, 1, "worker-c3")
    assert held is not None and held.model == "C3"
    step = Step(0, 0, "检索", "search_docs", '{"query": "甲公司"}', {"ok": True, "data": {}}, 0.8)
    lease.commit_step(db, held, step)
    lease.record_llm_call(
        db,
        held,
        LLMCallRecord(
            purpose="harness",
            step_no=0,
            turn_retry=0,
            http_retry=0,
            model="C3",
            started_at=datetime(2026, 12, 12, 14, 0, tzinfo=UTC),
            wait_ms=4,
            first_token_ms=28,
            duration_ms=310,
            prompt_tokens=512,
            completion_tokens=44,
            status="ok",
        ),
    )

    slim = client.get("/runs/1?include_steps=false").json()
    assert slim["model"] == "C3"
    att_slim = slim["attempts"][0]
    assert att_slim["model"] == "C3"
    assert att_slim["steps"] == []
    assert att_slim["created_at"] is not None
    assert att_slim["takeover_count"] == 0
    assert len(att_slim["llm_calls"]) == 1
    assert att_slim["llm_calls"][0]["prompt_tokens"] == 512

    full = client.get("/runs/1").json()
    assert len(full["attempts"][0]["steps"]) == 1
    assert len(full["attempts"][0]["llm_calls"]) == 1

    default_res = submit(client, key="k-default-model")
    assert default_res.status_code == 202
    assert client.get(f"/runs/{default_res.json()['run_id']}").json()["model"] == "DeepSeek"
