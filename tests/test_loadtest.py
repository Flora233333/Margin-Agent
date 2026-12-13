"""M6 假模型网关协议状态机、确定性故障注入与压测四分类核验器的单元测试（不联网、不调真模型）。"""

from __future__ import annotations

import sys
import threading
from pathlib import Path

import httpx
import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import mock_llm_gateway  # noqa: E402
from loadtest.verify_run_batch import (  # noqa: E402
    classify_run_records,
    is_first_output_frame,
    is_terminal_sse_frame,
    iter_sse_frames,
)

from margin.compose import compose  # noqa: E402
from margin.harness import build_registry, run_episode  # noqa: E402
from margin.llm.client import LLMIncompleteStream, OpenAICompatibleClient  # noqa: E402
from margin.understand import understand  # noqa: E402


@pytest.fixture
def mock_gateway():
    """在本机随机空闲端口启动真实 HTTP 假网关线程，测完立即关闭。"""
    server, state = mock_llm_gateway.create_server("127.0.0.1", 0, step_delay_ms=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}", state
    server.shutdown()
    server.server_close()
    thread.join(timeout=2.0)


def test_mock_gateway_drives_real_five_step_harness_understand_and_compose(
    mock_gateway, corpus, retriever
):
    """假网关必须真正跑通 understand -> search_docs -> read_section -> cite（通过校验）
    -> write_note（触发压缩） -> finalize -> compose（含 [1] 且无未核实数字）。"""
    base_url, _ = mock_gateway
    client = OpenAICompatibleClient(f"{base_url}/v1", model="DeepSeek")
    try:
        question = "甲公司2023年营业收入是多少亿元？"
        understood = understand(client, question)
        assert understood.degraded is False
        assert understood.answer_format == "text"
        assert "甲公司" in understood.title

        task = {"question": question, "answer_format": None, "require_citation": True}
        registry = build_registry(task, corpus, retriever)
        deltas: list[tuple[str, str, int]] = []
        trace = run_episode(
            task,
            client,
            registry,
            on_delta=lambda _turn, kind, text, retry=0: deltas.append((kind, text, retry)),
        )

        assert trace.violation is None
        assert trace.final is not None
        assert trace.final["name"] == "finalize"
        assert [s.tool_name for s in trace.steps] == [
            "search_docs",
            "read_section",
            "cite",
            "write_note",
            "finalize",
        ]
        assert trace.steps[2].result["ok"] is True
        assert trace.steps[2].result["data"]["grounded"] is True
        assert any(k == "reasoning" and t for k, t, _r in deltas)

        composed_chunks: list[str] = []
        written = compose(
            client,
            question,
            trace.final,
            trace.steps,
            on_text=composed_chunks.append,
        )
        cited_first_line = trace.steps[2].result["data"]["matched_text"].splitlines()[0]
        assert "error" not in written
        assert written["citations"] == [1]
        assert written["unverified"] == []
        assert cited_first_line in written["text"]
        assert "[1]" in "".join(composed_chunks)
    finally:
        client.close()


def test_mock_gateway_fault_injection_triggers_429_502_and_l2_midturn_recovery(
    mock_gateway, corpus, retriever
):
    """/__admin/faults 支持按题目标记、模型和剩余次数注入 429 Retry-After、流缺 [DONE] 和 502。"""
    base_url, _ = mock_gateway
    httpx.post(
        f"{base_url}/__admin/faults",
        json={
            "rules": [
                {
                    "rule_id": "once_429",
                    "question_substring": "[FAULT:429]",
                    "purpose": "understand",
                    "action": "http_429",
                    "retry_after": "2",
                    "remaining": 1,
                },
                {
                    "rule_id": "once_incomplete_eof",
                    "question_substring": "[FAULT:L2]",
                    "purpose": "harness",
                    "harness_step": 1,
                    "action": "incomplete_stream_eof",
                    "remaining": 1,
                },
                {
                    "rule_id": "deepseek_502",
                    "question_substring": "[FAULT:L3]",
                    "model": "DeepSeek",
                    "action": "http_502",
                },
            ]
        },
        timeout=5.0,
    ).raise_for_status()

    ds_client = OpenAICompatibleClient(f"{base_url}/v1", model="DeepSeek")
    glm_client = OpenAICompatibleClient(f"{base_url}/v1", model="GLM")
    try:
        # 1. remaining=1 的 429：第 1 次触发 429 + Retry-After: 2，第 2 次自动恢复 200
        with pytest.raises(httpx.HTTPStatusError) as err_429:
            ds_client.complete([{"role": "user", "content": "[FAULT:429] 甲公司营业收入"}], 200)
        assert err_429.value.response.status_code == 429
        assert err_429.value.response.headers["Retry-After"] == "2"
        ok_reply = ds_client.complete(
            [{"role": "user", "content": "[FAULT:429] 甲公司营业收入"}], 200
        )
        assert ok_reply.content is not None

        # 2. L2 流式缺 [DONE]：跑 run_episode 由第 2 层单轮重做无感救回并推 retry:1
        task = {
            "question": "[FAULT:L2] 甲公司2023年营业收入是多少亿元？",
            "answer_format": None,
            "require_citation": True,
        }
        registry = build_registry(task, corpus, retriever)
        retry_signals: list[tuple[str, int]] = []
        trace = run_episode(
            task,
            ds_client,
            registry,
            on_delta=lambda _turn, kind, _text, retry=0: retry_signals.append((kind, retry)),
        )
        assert trace.final is not None and trace.final["name"] == "finalize"
        assert any(retry == 1 for _kind, retry in retry_signals)

        # 3. 模型级隔离：DeepSeek 持续 502，切换到备用模型 GLM 则完全正常
        with pytest.raises(httpx.HTTPStatusError) as err_502:
            ds_client.complete([{"role": "user", "content": "[FAULT:L3] 甲公司营业收入"}], 200)
        assert err_502.value.response.status_code == 502
        glm_ok = glm_client.complete(
            [{"role": "user", "content": "[FAULT:L3] 甲公司营业收入"}], 200
        )
        assert glm_ok.content is not None

        # 额外确认 incomplete_stream_eof 在底层客户端确实对应 LLMIncompleteStream
        httpx.post(
            f"{base_url}/__admin/faults",
            json={
                "rules": [
                    {
                        "rule_id": "raw_eof",
                        "purpose": "compose",
                        "action": "incomplete_stream_eof",
                        "remaining": 1,
                    }
                ]
            },
            timeout=5.0,
        ).raise_for_status()
        with pytest.raises(LLMIncompleteStream):
            glm_client.complete(
                [{"role": "user", "content": "撰写测试"}],
                200,
                on_delta=lambda _k, _t: None,
            )
    finally:
        ds_client.close()
        glm_client.close()


def test_verify_run_batch_strictly_distinguishes_four_outcomes_and_sse_will_retry():
    """压测结果核验：status='completed' 但带 violation 必须判 invalid，written.error 判 degraded；
    SSE 流解析遇到 attempt_failed(will_retry=true) 绝不提前判终态。"""
    raw_sse = [
        "id: 1",
        "event: attempt_queued",
        'data: {"attempt_id": 10, "attempt_no": 1}',
        "",
        "id: 2",
        "event: attempt_failed",
        'data: {"attempt_id": 10, "error": "llm_http_502", "will_retry": true}',
        "",
        "event: delta",
        'data: {"attempt_id": 11, "turn": 0, "kind": "reasoning", "text": "切到备用模型思考"}',
        "",
        "id: 3",
        "event: attempt_finished",
        'data: {"attempt_id": 11}',
        "",
        # 未以空行结尾的截断残帧：按 WHATWG SSE 标准必须丢弃，不得误判为已收口
        "id: 4",
        "event: attempt_finished",
        'data: {"attempt_id": 12}',
    ]
    frames = list(iter_sse_frames(raw_sse))
    assert len(frames) == 4
    assert is_terminal_sse_frame(frames[1]) == (False, None)
    assert is_first_output_frame(frames[0]) is False
    assert is_first_output_frame(frames[2]) is True
    assert is_terminal_sse_frame(frames[3]) == (True, "completed")

    finished_events = [
        {"seq": 1, "type": "attempt_queued", "payload": {"attempt_id": 1}},
        {"seq": 2, "type": "answer_written", "payload": {"attempt_id": 1, "text": "120.5 [1]"}},
        {"seq": 3, "type": "attempt_finished", "payload": {"attempt_id": 1}},
    ]
    valid_steps = {
        1: [
            {
                "step_no": 0,
                "tool_name": "cite",
                "result": {"ok": True, "data": {"grounded": True}},
            },
            {
                "step_no": 1,
                "tool_name": "finalize",
                "result": {"ok": True, "data": {"submitted": ["120.5"]}},
            },
        ]
    }
    # 故意在同批字典塞入另一题（attempt_id=99）的重试账单，验证绝不串账到 attempt_id=1
    batch_calls = {
        1: [{"purpose": "harness", "turn_retry": 0, "http_retry": 0, "status": "ok"}],
        99: [
            {"purpose": "harness", "turn_retry": 0, "http_retry": 1, "status": "llm_http_429"},
            {"purpose": "harness", "turn_retry": 0, "http_retry": 2, "status": "ok"},
        ],
    }

    # 1. violation 非空（即便 status == 'completed'）-> invalid
    violated = classify_run_records(
        run_id=1,
        owner_id=1,
        run_status="completed",
        attempts=[
            {
                "id": 1,
                "attempt_no": 1,
                "trigger": "submit",
                "model": "DeepSeek",
                "status": "completed",
                "checkpoint": None,
                "final": None,
                "violation": "repeated_tool_error",
                "error": None,
            }
        ],
        steps_by_attempt=valid_steps,
        calls_by_attempt=batch_calls,
        outbox_by_attempt={1: [{"status": "claimed"}]},
        events=finished_events,
    )
    assert violated.outcome == "invalid"
    assert violated.reason == "violation_repeated_tool_error"

    # 2. compose 撰写报错（final.written.error 非空）-> degraded
    degraded = classify_run_records(
        run_id=2,
        owner_id=1,
        run_status="completed",
        attempts=[
            {
                "id": 1,
                "attempt_no": 1,
                "trigger": "submit",
                "model": "DeepSeek",
                "status": "completed",
                "checkpoint": None,
                "final": {
                    "name": "finalize",
                    "submitted": ["120.5"],
                    "written": {"error": "llm_http_502"},
                },
                "violation": None,
                "error": None,
            }
        ],
        steps_by_attempt=valid_steps,
        calls_by_attempt=batch_calls,
        outbox_by_attempt={1: [{"status": "claimed"}]},
        events=finished_events,
    )
    assert degraded.outcome == "degraded"

    # 3. 完整有效交付 -> valid，且调用次数严格只计自己的 1 笔、不串入 attempt 99 的 L1 重试
    valid = classify_run_records(
        run_id=3,
        owner_id=1,
        run_status="completed",
        attempts=[
            {
                "id": 1,
                "attempt_no": 1,
                "trigger": "submit",
                "model": "GLM",
                "status": "completed",
                "checkpoint": None,
                "final": {
                    "name": "finalize",
                    "submitted": ["120.5"],
                    "written": {"text": "营收为 120.5 亿元 [1]。", "citations": [1]},
                },
                "violation": None,
                "error": None,
            }
        ],
        steps_by_attempt=valid_steps,
        calls_by_attempt=batch_calls,
        outbox_by_attempt={1: [{"status": "claimed"}]},
        events=finished_events,
    )
    assert valid.outcome == "valid"
    assert valid.llm_call_count == 1
    assert valid.l1_http_retries == 0
    assert valid.invariant_errors == []

    # 4. 用户主动取消 -> cancelled；缺失终态事件 -> 触发账本不变量错误降为 invalid
    cancelled = classify_run_records(
        run_id=4,
        owner_id=1,
        run_status="cancelled",
        attempts=[
            {
                "id": 1,
                "attempt_no": 1,
                "trigger": "submit",
                "model": "DeepSeek",
                "status": "cancelled",
                "checkpoint": None,
                "final": None,
                "violation": None,
                "error": None,
            }
        ],
        steps_by_attempt={},
        calls_by_attempt={},
        outbox_by_attempt={1: [{"status": "cancelled"}]},
        events=[
            {"seq": 1, "type": "attempt_queued", "payload": {"attempt_id": 1}},
            {"seq": 2, "type": "attempt_cancelled", "payload": {"attempt_id": 1}},
        ],
    )
    assert cancelled.outcome == "cancelled"
    assert cancelled.invariant_errors == []

    # 5. 前序 attempt 仍处于 running 或缺少 outbox / 末尾事件 attempt_id 错位 -> 严判 invalid
    dangling_prior = classify_run_records(
        run_id=6,
        owner_id=1,
        run_status="completed",
        attempts=[
            {
                "id": 10,
                "attempt_no": 1,
                "trigger": "submit",
                "model": "DeepSeek",
                "status": "running",
                "checkpoint": None,
                "final": None,
                "violation": None,
                "error": None,
            },
            {
                "id": 11,
                "attempt_no": 2,
                "trigger": "retry",
                "model": "GLM",
                "status": "completed",
                "checkpoint": None,
                "final": {
                    "name": "finalize",
                    "submitted": ["120.5"],
                    "written": {"text": "营收为 120.5 亿元 [1]。", "citations": [1]},
                },
                "violation": None,
                "error": None,
            },
        ],
        steps_by_attempt={
            11: valid_steps[1],
        },
        calls_by_attempt={11: batch_calls[1]},
        outbox_by_attempt={11: [{"status": "claimed"}]},
        events=[
            {"seq": 1, "type": "attempt_queued", "payload": {"attempt_id": 10}},
            {"seq": 2, "type": "answer_written", "payload": {"attempt_id": 11}},
            {"seq": 3, "type": "attempt_finished", "payload": {"attempt_id": 10}},
        ],
    )
    assert dangling_prior.outcome == "invalid"
    assert dangling_prior.reason == "ledger_invariant_failed"
    assert any("前序 attempt 10 未收口" in e for e in dangling_prior.invariant_errors)
    assert any("attempt_id=10 与终轮 11 不匹配" in e for e in dangling_prior.invariant_errors)

    missing_terminal_ev = classify_run_records(
        run_id=5,
        owner_id=1,
        run_status="completed",
        attempts=[
            {
                "id": 1,
                "attempt_no": 1,
                "trigger": "submit",
                "model": "GLM",
                "status": "completed",
                "checkpoint": None,
                "final": {
                    "name": "finalize",
                    "submitted": ["120.5"],
                    "written": {"text": "营收为 120.5 亿元 [1]。", "citations": [1]},
                },
                "violation": None,
                "error": None,
            }
        ],
        steps_by_attempt=valid_steps,
        calls_by_attempt=batch_calls,
        outbox_by_attempt={1: [{"status": "claimed"}]},
        events=[{"seq": 1, "type": "attempt_queued", "payload": {}}],
    )
    assert missing_terminal_ev.outcome == "invalid"
    assert missing_terminal_ev.reason == "ledger_invariant_failed"


def test_login_client_tolerates_transient_gateway_502_and_closes_cleanly():
    """api 热重建后的 Nginx DNS 窗口可能短暂返 502，且 httpx 0.28+ 客户端需由 closing 安全关闭。"""
    from contextlib import closing

    from loadtest.run_suite import _login_client

    login_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal login_calls
        if request.url.path == "/api/auth/login":
            login_calls += 1
            if login_calls == 1:
                return httpx.Response(502, text="Bad Gateway")
            return httpx.Response(200, json={"username": "lt_user_01"})
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)
    with closing(
        _login_client("http://localhost:8080", "lt_user_01", "temp-pass", transport=transport)
    ) as client:
        resp = client.get("/api/health")
        assert resp.status_code == 200
    assert login_calls == 2
    assert client.is_closed is True


def test_mock_gateway_quote_ambiguous_retry_reads_detail_raw_quote_and_picks_alternate():
    """cite 工具返回 quote_ambiguous 时，错误字段位于 detail.raw_quote，假网关重试必须换另一句。"""
    import json

    text = (
        "第一行重复短句用于测试引文消歧。\n"
        "第二行唯一财务指标披露营业收入120.5亿元。"
    )
    first_quote = mock_llm_gateway._pick_unique_quote(text)
    messages = [
        {"role": "user", "content": "甲公司情况？"},
        {
            "role": "tool",
            "name": "read_section",
            "content": json.dumps(
                {
                    "ok": True,
                    "data": {
                        "doc_id": "jia_2023",
                        "block_id": "jia_2023_b0001",
                        "text": text,
                    },
                },
                ensure_ascii=False,
            ),
        },
        {
            "role": "tool",
            "name": "cite",
            "content": json.dumps(
                {
                    "ok": False,
                    "error": "quote_ambiguous",
                    "detail": {
                        "raw_quote": first_quote,
                        "suggested_quote": None,
                    },
                },
                ensure_ascii=False,
            ),
        },
    ]
    _, tool_name, args = mock_llm_gateway._plan_harness_action(messages)
    assert tool_name == "cite"
    assert args["quote"] != first_quote
    assert args["quote"] == "第二行唯一财务指标披露营业收入120.5亿元。"


def test_query_prom_returns_none_on_empty_vector_and_gate_rejects_missing_samples(monkeypatch):
    """Prometheus 空集必须返回 None（防失联假绿 0 积压），且实验门禁对缺失样本与违例返回错误。"""
    from loadtest import run_suite

    def fake_get(_url: str, **_kwargs):
        return httpx.Response(200, json={"status": "success", "data": {"result": []}})

    monkeypatch.setattr(httpx, "get", fake_get)
    prom_val = run_suite._query_prom("http://127.0.0.1:9090", "max(margin_rabbitmq_messages_ready)")
    assert prom_val is None

    bad_l1a = {
        "locust_returncode": 0,
        "locust_failures": 0,
        "mq_ready_valid_samples": 0,
        "redeliveries_delta": None,
        "audit_summary": {"counts": {"valid": 10, "invalid": 0}, "invariant_violations": 0},
    }
    errs = run_suite.validate_experiment("l1a", bad_l1a)
    assert any("有效 MQ 采样数不足" in e for e in errs)
    assert any("补发计数采样不足" in e for e in errs)

    good_l3b = {
        "locust_returncode": 0,
        "locust_failures": 0,
        "mq_ready_valid_samples": 10,
        "mq_ready_max": 0.0,
        "redeliveries_delta": 0.0,
        "mock_gateway_state": {
            "fault_hits": {"chaos_l1_429": 4, "chaos_l2_eof": 2, "chaos_l5_compose": 1}
        },
        "audit_summary": {
            "counts": {"valid": 10, "degraded": 0, "invalid": 0},
            "invariant_violations": 0,
            "defense_totals": {"l1_http_retries": 5, "l2_turn_retries": 2},
        },
    }
    assert run_suite.validate_experiment("l3b", good_l3b) == []

    # 任一混沌规则未命中、重试账本与网关命中不自洽、或出现预期外 degraded / MQ 积压超标均须拦截
    missing_rule = {
        **good_l3b,
        "mock_gateway_state": {
            "fault_hits": {"chaos_l1_429": 5, "chaos_l2_eof": 2, "chaos_l5_compose": 0}
        },
    }
    missing_errs = run_suite.validate_experiment("l3b", missing_rule)
    assert any("chaos_l5_compose 未命中" in e for e in missing_errs)

    mismatch_ledger = {
        **good_l3b,
        "audit_summary": {
            **good_l3b["audit_summary"],
            "defense_totals": {"l1_http_retries": 9, "l2_turn_retries": 0},
        },
    }
    mismatch_errs = run_suite.validate_experiment("l3b", mismatch_ledger)
    assert any("L1 重试账本" in e for e in mismatch_errs)
    assert any("L2 重做账本" in e for e in mismatch_errs)

    degraded_or_backlog_l1a = {
        **good_l3b,
        "mq_ready_max": 5.0,
        "audit_summary": {
            "counts": {"valid": 9, "degraded": 1, "invalid": 0},
            "invariant_violations": 0,
        },
    }
    l1a_errs = run_suite.validate_experiment("l1a", degraded_or_backlog_l1a)
    assert any("预期外 degraded" in e for e in l1a_errs)
    assert any("RabbitMQ ready 队列积压超标" in e for e in l1a_errs)
