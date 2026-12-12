"""M5-4 评测判分（answer-contract-v3）与多维统计口径的单元测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from margin.eval import (
    format_comparison_markdown,
    format_eval_markdown,
    load_e80_tasks,
    score_answer,
    summarize_eval_batch,
)


def test_score_answer_covers_all_eight_formats_and_text_gold_aware_splitting():
    """v3 判分契约：
    1. 覆盖全部 8 种格式规范化（千分位、四舍五入、多选乱序去重、是非题别名、日期格式、排序空格）；
    2. text 题型：参考答案为多分量时按分号或换行拆分单字符串预测值；单分量带分号则原样保留；
    3. 预测值缺失、类型错误、格式有歧义一律返回 False，而参考答案本身非法则抛 ValueError。"""
    assert score_answer(["1,234.5"], ["1234.50"], "num") is True
    assert score_answer(["12.345%"], ["12.35%"], "pct") is True
    assert score_answer(["对"], ["A"], "tf") is True
    assert score_answer(["c"], ["C"], "mcq") is True
    assert score_answer(["C、A;D"], ["ACD"], "multi") is True
    assert score_answer(["2024-03-05"], ["2024年3月5日"], "date") is True
    assert score_answer(["甲 > 乙 > 丙"], ["甲>乙>丙"], "rank") is True

    # 多分量 text 参考答案：线上 finalize 提交 ["宁德时代>美的集团;19.75"] 应按 [;；\r\n]+ 拆开匹配
    assert (
        score_answer(["宁德时代>美的集团；19.75"], ["宁德时代>美的集团", "19.75"], "text")
        is True
    )
    # 单分量 text 参考答案本身包含分号：预测值不拆成两段
    assert score_answer(["上半年增长；下半年回落"], ["上半年增长;下半年回落"], "text") is True

    assert score_answer(None, ["120.50"], "num") is False
    assert score_answer(["约120.5亿元"], ["120.50"], "num") is False
    assert score_answer([], ["A"], "mcq") is False

    with pytest.raises(ValueError):
        score_answer(["120.50"], ["不是数字的非法参考答案"], "num")


def test_score_answer_matches_all_240_historical_e80_verdicts_when_local_cache_exists():
    """本地存在 .cache/e80_20261004 与冻结的独立 v3 判分基准时，逐题回归核对 3 个模型共 240 份结果
    （DeepSeek 66/80、GLM 57/80、C2 59/80，100% 逐题一致）；CI 无本地缓存时自动跳过。"""
    cache_root = Path(".cache/e80_20261004")
    e1_path = Path("../finetune/eval/sets/h1.1.0-rc/E1.jsonl")
    verdicts_path = cache_root / "em_score_v3_verdicts.json"
    refs_path = cache_root / "scoring_references.jsonl"
    if not (verdicts_path.exists() and refs_path.exists() and e1_path.exists()):
        pytest.skip("本地未放置历史 E80 缓存或训练题集快照，跳过 240 题历史回归")

    tasks = {t["task_id"]: t for t in load_e80_tasks(e1_path, refs_path)}
    expected_verdicts = json.loads(verdicts_path.read_text(encoding="utf-8"))
    assert len(tasks) == 80

    totals: dict[str, int] = {}
    for model in ("DeepSeek", "GLM", "C2"):
        correct = 0
        for tid, task in tasks.items():
            run_file = cache_root / model / f"{tid}.json"
            data = json.loads(run_file.read_text(encoding="utf-8"))
            submitted = (data.get("final") or {}).get("submitted")
            got = score_answer(submitted, task["reference_answers"], task["answer_format"])
            assert got is expected_verdicts[model][tid], f"{model}/{tid} 判分与原版 v3 不一致"
            correct += int(got)
        totals[model] = correct

    assert totals == {"DeepSeek": 66, "GLM": 57, "C2": 59}


def test_summarize_eval_batch_separates_three_accuracy_tiers_latencies_and_null_token_coverage():
    """M5-4 统计口径隔离：
    1. 隔离首次执行（Attempt #1）、同模型自动重试（submit+retry）、以及人工补跑（regenerate）：
       - 题 1：首次超时失败，同模型自动 retry 答对 -> 计入标准自动容错，不计入首次执行；
       - 题 2：首次失败，自动 retry 误切到 GLM 答对 -> 标 model_switched，不冒充 DeepSeek；
         随后人工 regenerate 用 DeepSeek 答对 -> 仅计入人工补跑后准确率；
       - 题 3：排队期取消（started_at=None）-> 保留在分母 3 中，且不填 0 秒污染耗时 P50；
    2. 排队耗时（started_at - created_at）与执行墙钟耗时（finished_at - started_at）严格分开；
    3. 失败调用的 NULL Token 不填 0，准确计算已记录调用的 Token 覆盖率。"""
    tasks = [
        {"task_id": "t1", "answer_format": "num", "reference_answers": ["120.50"]},
        {"task_id": "t2", "answer_format": "mcq", "reference_answers": ["B"]},
        {"task_id": "t3", "answer_format": "tf", "reference_answers": ["A"]},
    ]
    runs_by_task = {
        "t1": {
            "id": 101,
            "created_at": "2026-12-12T10:00:00Z",
            "attempts": [
                {
                    "attempt_no": 1,
                    "trigger": "submit",
                    "model": "DeepSeek",
                    "status": "failed",
                    "error": "LLMTimeout",
                    "final": None,
                    "violation": None,
                    "created_at": "2026-12-12T10:00:00Z",
                    "started_at": "2026-12-12T10:05:00Z",
                    "finished_at": "2026-12-12T10:08:00Z",
                    "takeover_count": 1,
                    "steps": [],
                    "llm_calls": [
                        {
                            "purpose": "harness",
                            "step_no": 0,
                            "turn_retry": 0,
                            "http_retry": 0,
                            "model": "DeepSeek",
                            "wait_ms": 20,
                            "first_token_ms": None,
                            "duration_ms": 180000,
                            "prompt_tokens": None,
                            "completion_tokens": None,
                            "status": "LLMTimeout",
                        }
                    ],
                },
                {
                    "attempt_no": 2,
                    "trigger": "retry",
                    "model": "DeepSeek",
                    "status": "completed",
                    "error": None,
                    "final": {"name": "finalize", "submitted": ["120.5"]},
                    "violation": None,
                    "created_at": "2026-12-12T10:08:00Z",
                    "started_at": "2026-12-12T10:10:00Z",  # 排队 120s
                    "finished_at": "2026-12-12T10:10:30Z",  # 实际执行 30s；端到端 630s
                    "takeover_count": 0,
                    "steps": [{"step_no": 0}, {"step_no": 1}],
                    "llm_calls": [
                        {
                            "purpose": "understand",
                            "step_no": None,
                            "turn_retry": 0,
                            "http_retry": 0,
                            "model": "DeepSeek",
                            "wait_ms": 0,
                            "first_token_ms": None,
                            "duration_ms": 500,
                            "prompt_tokens": 50,
                            "completion_tokens": 10,
                            "status": "ok",
                        },
                        {
                            "lease_epoch": 1,
                            "purpose": "harness",
                            "step_no": 0,
                            "turn_retry": 1,
                            "http_retry": 0,
                            "model": "DeepSeek",
                            "wait_ms": 5,
                            "first_token_ms": None,
                            "duration_ms": 200,
                            "prompt_tokens": None,
                            "completion_tokens": None,
                            "status": "llm_http_502",
                        },
                        {
                            "lease_epoch": 1,
                            "purpose": "harness",
                            "step_no": 0,
                            "turn_retry": 1,
                            "http_retry": 1,
                            "model": "DeepSeek",
                            "wait_ms": 10,
                            "first_token_ms": 120,
                            "duration_ms": 1500,
                            "prompt_tokens": 300,
                            "completion_tokens": 40,
                            "status": "ok",
                        },
                    ],
                },
            ],
        },
        "t2": {
            "id": 102,
            "created_at": "2026-12-12T10:00:00Z",
            "attempts": [
                {
                    "attempt_no": 1,
                    "trigger": "submit",
                    "model": "DeepSeek",
                    "status": "failed",
                    "error": "llm_http_502",
                    "final": None,
                    "violation": None,
                    "created_at": "2026-12-12T10:00:00Z",
                    "started_at": "2026-12-12T10:01:00Z",  # 排队 60s
                    "finished_at": "2026-12-12T10:01:10Z",  # 执行 10s
                    "takeover_count": 0,
                    "steps": [],
                    "llm_calls": [],
                },
                {
                    "attempt_no": 2,
                    "trigger": "retry",
                    "model": "GLM",  # 跨模型备用重试：不能算进 DeepSeek 标准自动容错分
                    "status": "completed",
                    "error": None,
                    "final": {"name": "finalize", "submitted": ["B"]},
                    "violation": None,
                    "created_at": "2026-12-12T10:01:10Z",
                    "started_at": "2026-12-12T10:01:20Z",
                    "finished_at": "2026-12-12T10:01:40Z",
                    "takeover_count": 0,
                    "steps": [{"step_no": 0}],
                    "llm_calls": [],
                },
                {
                    "attempt_no": 3,
                    "trigger": "regenerate",
                    "model": "DeepSeek",
                    "status": "completed",
                    "error": None,
                    "final": {"name": "finalize", "submitted": ["B"]},
                    "violation": None,
                    "created_at": "2026-12-12T10:20:00Z",
                    "started_at": "2026-12-12T10:20:05Z",
                    "finished_at": "2026-12-12T10:20:25Z",
                    "takeover_count": 0,
                    "steps": [{"step_no": 0}],
                    "llm_calls": [],
                },
            ],
        },
        "t3": {
            "id": 103,
            "created_at": "2026-12-12T10:00:00Z",
            "attempts": [
                {
                    "attempt_no": 1,
                    "trigger": "submit",
                    "model": "DeepSeek",
                    "status": "cancelled",
                    "error": None,
                    "final": None,
                    "violation": None,
                    "created_at": "2026-12-12T10:00:00Z",
                    "started_at": None,
                    "finished_at": "2026-12-12T10:00:05Z",
                    "takeover_count": 0,
                    "steps": [],
                    "llm_calls": [],
                }
            ],
        },
    }

    summary = summarize_eval_batch(
        tasks, runs_by_task, target_model="DeepSeek", tag="unit", batch_makespan_seconds=900.0
    )

    assert summary["accuracy"]["first_attempt"] == {"correct": 0, "total": 3, "rate": 0.0}
    assert summary["accuracy"]["standard_auto"] == {"correct": 1, "total": 3, "rate": 0.3333}
    assert summary["accuracy"]["after_manual_regenerate"] == {
        "correct": 2, "total": 3, "rate": 0.6667,
    }
    assert summary["unstarted_attempts"] == 1

    # 排队耗时只统计已启动的 t1(#2: 120s) 与 t2(#1: 60s)，不被 t3(未启动) 填 0 拉低
    assert summary["latency"]["queue_seconds"]["count"] == 2
    assert summary["latency"]["queue_seconds"]["p50"] == 90.0
    # 实际执行墙钟耗时：t1(#2: 30s) 与 t2(#1: 10s) -> P50 = 20s，远小于端到端耗时
    assert summary["latency"]["execution_wall_seconds"]["p50"] == 20.0
    assert summary["latency"]["ttft_ms"] == {
        "count": 1, "mean": 120.0, "p50": 120.0, "p95": 120.0, "max": 120.0,
    }

    # 整批 Makespan 从最早提交 10:00:00 到自动容错结束 10:10:30 = 630s（防续跑覆盖）
    assert summary["latency"]["batch_makespan_seconds"] == 630.0

    # Token 覆盖率：Harness 共 3 笔已记录调用（#1 超时 + #2 重做先 502 再成功），1 笔带 usage（340）
    assert summary["tokens"]["harness"]["recorded_calls"] == 3
    assert summary["tokens"]["harness"]["calls_with_usage"] == 1
    assert summary["tokens"]["harness"]["coverage"] == 0.3333
    assert summary["tokens"]["harness"]["total_tokens"] == 340
    assert summary["tokens"]["all_stages"]["total_tokens"] == 400

    # 同一次单轮重做（turn_retry=1）内虽发了 2 次 HTTP（502 -> ok），单轮重做计数仍去重为 1 次
    assert summary["retries"] == {
        "http_retries": 1,
        "turn_retries": 1,
        "attempt_auto_retries": 2,
        "auto_retry_model_switched_tasks": 1,
        "manual_regenerate_tasks": 1,
        "worker_takeovers": 1,
        "failed_llm_calls": 2,
    }

    md = format_eval_markdown(summary)
    assert "Attempt 执行墙钟耗时" in md
    assert "人工补跑后" in md
    cmp_md = format_comparison_markdown(summary, {**summary, "model": "C3"})
    assert "`DeepSeek` vs `C3`" in cmp_md


def test_eval_replay_script_handles_idempotency_slim_polling_retry_failed_and_late_refresh(
    tmp_path, monkeypatch
):
    """验证 scripts/eval_replay.py 的端到端 HTTP 编排：
    1. 带 Origin 头登录，按 Idempotency-Key=eval:<tag>:<model>:<id> 提交且绝不透传 given_docs；
    2. 遇到 429 Retry-After 自动退避后重提；
    3. 轮询期只调 ?include_steps=false，终态拉全量，整批结束再统一刷新一次兜住迟到账单；
    4. 续跑时默认保留 failed 终态，传 --retry-failed 时对 failed 题调 /regenerate。"""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "eval_replay_mod", Path(__file__).parents[1] / "scripts" / "eval_replay.py"
    )
    assert spec is not None and spec.loader is not None
    replay_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(replay_mod)

    e1_file = tmp_path / "e1.jsonl"
    refs_file = tmp_path / "refs.jsonl"
    e1_rows = [
        {
            "task_snapshot": {
                "task_id": "fin_001",
                "question": "甲公司营收？",
                "options": None,
                "answer_format": "num",
                "given_docs": ["secret_doc_never_sent"],
            }
        },
        {
            "task_snapshot": {
                "task_id": "fin_002",
                "question": "乙公司判断？",
                "options": None,
                "answer_format": "tf",
                "given_docs": [],
            }
        },
    ]
    refs_rows = [
        {"task_id": "fin_001", "reference_answers": ["120.50"]},
        {"task_id": "fin_002", "reference_answers": ["A"]},
    ]
    e1_file.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in e1_rows), encoding="utf-8"
    )
    refs_file.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in refs_rows), encoding="utf-8"
    )

    monkeypatch.setenv("MARGIN_EVAL_PASSWORD", "test-pass")
    monkeypatch.setattr(replay_mod.time, "sleep", lambda _s: None)

    submitted_bodies: list[dict] = []
    idem_keys: list[str] = []
    slim_queries = 0
    full_queries = 0
    regen_calls = 0
    quota_429_sent = False
    poll_ticks = 0

    run_state = {
        1: {"status": "running", "regen": False},
        2: {"status": "failed", "regen": False},
    }

    def mock_api(req: httpx.Request) -> httpx.Response:
        nonlocal slim_queries, full_queries, regen_calls, quota_429_sent, poll_ticks
        if req.method == "POST":
            assert req.headers.get("Origin") == "http://localhost:5173"
        if req.url.path == "/auth/login":
            return httpx.Response(200, json={"username": "eval_bot"})
        if req.url.path == "/runs" and req.method == "POST":
            if not quota_429_sent:
                quota_429_sent = True
                return httpx.Response(429, headers={"Retry-After": "1"})
            body = json.loads(req.content)
            submitted_bodies.append(body)
            idem_keys.append(req.headers["Idempotency-Key"])
            rid = 1 if "fin_001" in req.headers["Idempotency-Key"] else 2
            return httpx.Response(202, json={"run_id": rid})
        if req.url.path == "/runs/2/regenerate":
            regen_calls += 1
            run_state[2] = {"status": "completed", "regen": True}
            return httpx.Response(202, json={"attempt_no": 2})
        if req.url.path.startswith("/runs/"):
            rid = int(req.url.path.rsplit("/", 1)[1])
            include_steps = req.url.params.get("include_steps", "true") != "false"
            if not include_steps:
                slim_queries += 1
                if rid == 1 and run_state[1]["status"] == "running":
                    poll_ticks += 1
                    if poll_ticks >= 2:
                        run_state[1]["status"] = "completed"
            else:
                full_queries += 1
            st = run_state[rid]["status"]
            attempts = [
                {
                    "attempt_no": 1,
                    "trigger": "submit",
                    "model": "C3",
                    "status": "completed" if (rid == 1 and st == "completed") else "failed",
                    "final": (
                        {"name": "finalize", "submitted": ["120.50"]}
                        if rid == 1 and st == "completed"
                        else None
                    ),
                    "violation": None,
                    "error": None if rid == 1 else "LLMTimeout",
                    "created_at": "2026-12-12T10:00:00Z",
                    "started_at": "2026-12-12T10:00:02Z",
                    "finished_at": "2026-12-12T10:00:10Z",
                    "takeover_count": 0,
                    "steps": [{"step_no": 0}] if include_steps else [],
                    "llm_calls": [],
                }
            ]
            if rid == 2 and run_state[2]["regen"]:
                attempts.append(
                    {
                        "attempt_no": 2,
                        "trigger": "regenerate",
                        "model": "C3",
                        "status": "completed",
                        "final": {"name": "finalize", "submitted": ["A"]},
                        "violation": None,
                        "error": None,
                        "created_at": "2026-12-12T10:01:00Z",
                        "started_at": "2026-12-12T10:01:01Z",
                        "finished_at": "2026-12-12T10:01:05Z",
                        "takeover_count": 0,
                        "steps": [{"step_no": 0}] if include_steps else [],
                        "llm_calls": [],
                    }
                )
            return httpx.Response(
                200,
                json={
                    "id": rid,
                    "model": "C3",
                    "status": st,
                    "created_at": "2026-12-12T10:00:00Z",
                    "attempts": attempts,
                },
            )
        raise AssertionError(f"unexpected request: {req.method} {req.url}")

    import httpx

    transport = httpx.MockTransport(mock_api)
    parser = replay_mod.build_parser()

    # 第 1 次运行（不带 --retry-failed）：fin_002 保留 failed，不调 regenerate
    out_dir = tmp_path / "out_c3"
    args1 = parser.parse_args(
        [
            "--tag", "m5test",
            "--model", "C3",
            "--username", "eval_bot",
            "--e1-path", str(e1_file),
            "--refs-path", str(refs_file),
            "--out-dir", str(out_dir),
            "--poll-interval", "0.01",
            "--final-refresh-wait", "0.0",
        ]
    )
    summary1 = replay_mod.replay_batch(args1, transport=transport)
    assert idem_keys == ["eval:m5test:C3:fin_001", "eval:m5test:C3:fin_002"]
    assert all("given_docs" not in b and b["require_citation"] is False for b in submitted_bodies)
    assert regen_calls == 0
    assert slim_queries == 3 and full_queries == 4
    assert summary1["accuracy"]["standard_auto"]["correct"] == 1

    # 第 2 次续跑（加 --retry-failed）：对 failed 的 fin_002 调 regenerate，标准容错分不被污染
    args2 = parser.parse_args(
        [
            "--tag", "m5test",
            "--model", "C3",
            "--username", "eval_bot",
            "--e1-path", str(e1_file),
            "--refs-path", str(refs_file),
            "--out-dir", str(out_dir),
            "--retry-failed",
            "--final-refresh-wait", "0.0",
        ]
    )
    summary2 = replay_mod.replay_batch(args2, transport=transport)
    assert regen_calls == 1
    assert summary2["accuracy"]["standard_auto"]["correct"] == 1
    assert summary2["accuracy"]["after_manual_regenerate"]["correct"] == 2


def _load_script_module(module_name: str, filename: str):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        module_name, Path(__file__).parents[1] / "scripts" / filename
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_format_comparison_markdown_disambiguates_same_model_across_ab_tags():
    """同模型双协议 A/B 对照（如 G4_NoteRL 在 m5_rc6c vs m5_rc6c_v2 下）在表头自动附带 tag 区分。"""
    tasks = [{"task_id": "t1", "answer_format": "num", "reference_answers": ["10"]}]
    base_run = {
        "t1": {
            "id": 1,
            "created_at": "2026-12-13T00:00:00Z",
            "attempts": [
                {
                    "attempt_no": 1,
                    "trigger": "submit",
                    "model": "G4_NoteRL",
                    "status": "completed",
                    "final": {"name": "finalize", "submitted": ["10.00"]},
                    "created_at": "2026-12-13T00:00:00Z",
                    "started_at": "2026-12-13T00:00:01Z",
                    "finished_at": "2026-12-13T00:00:05Z",
                    "steps": [],
                    "llm_calls": [],
                }
            ],
        }
    }
    s1 = summarize_eval_batch(tasks, base_run, target_model="G4_NoteRL", tag="m5_rc6c")
    s2 = summarize_eval_batch(tasks, base_run, target_model="G4_NoteRL", tag="m5_rc6c_v2")
    md = format_comparison_markdown(s1, s2)
    assert "`G4_NoteRL (m5_rc6c)` vs `G4_NoteRL (m5_rc6c_v2)`" in md


def test_retrieval_ablation_scores_four_modes_and_multi_turn_search_jump():
    """M5-6a D4：验证四路检索消融（BM25 / Dense / 两路 / 三路 RRF）与多轮搜索找齐率跃迁统计。"""
    ret_mod = _load_script_module("eval_retrieval_ablation_mod", "eval_retrieval_ablation.py")

    class StubAliases:
        def search(self, query: str):
            return [{"doc_id": "doc_b", "score": 1.0}] if "乙公司" in query else []

    class StubRetriever:
        dense = object()
        aliases = StubAliases()

        def _bm25_route(self, _query: str):
            return [{"doc_id": "doc_a", "score": 8.0, "best_block_id": "doc_a_b1"}]

        def _dense_route(self, _query: str):
            return [{"doc_id": "doc_c", "score": 0.9, "best_block_id": "doc_c_b1"}]

    tasks = [
        {
            "task_id": "t_multi_hop",
            "question": "比较甲公司与乙公司2024年营收",
            "answer_format": "num",
            "reference_answers": ["10"],
            "given_docs": ["doc_a", "doc_b"],
        },
        {
            "task_id": "t_no_given",
            "question": "无离线真值文档的题不应计入检索分母",
            "answer_format": "tf",
            "reference_answers": ["A"],
            "given_docs": [],
        },
    ]

    offline = ret_mod.evaluate_four_way_retrieval(tasks, StubRetriever(), top_k=8)
    assert offline["task_count"] == 1
    assert offline["modes"]["R1_bm25"]["macro_recall"] == 0.5
    assert offline["modes"]["R1_bm25"]["all_hit_rate"] == 0.0
    assert offline["modes"]["R2_dense"]["macro_recall"] == 0.0
    assert offline["modes"]["R3_bm25_dense"]["macro_recall"] == 0.5
    # 加入实体别名路后，doc_a（BM25）与 doc_b（Alias）同时命中，全找齐率升至 100%
    assert offline["modes"]["R4_bm25_dense_alias"]["macro_recall"] == 1.0
    assert offline["modes"]["R4_bm25_dense_alias"]["all_hit_rate"] == 1.0

    runs_by_task = {
        "t_multi_hop": {
            "attempts": [
                {
                    "attempt_no": 1,
                    "trigger": "submit",
                    "model": "G4_NoteRL",
                    "status": "completed",
                    "steps": [
                        {
                            "step_no": 0,
                            "tool_name": "search_docs",
                            "result": {
                                "ok": True,
                                "data": {
                                    "query": "甲公司 2024 营收",
                                    "results": [{"doc_id": "doc_a"}],
                                },
                            },
                        },
                        {
                            "step_no": 1,
                            "tool_name": "read_section",
                            "result": {"ok": True, "data": {"doc_id": "doc_a"}},
                        },
                        {
                            "step_no": 2,
                            "tool_name": "search_docs",
                            "result": {
                                "ok": True,
                                "data": {
                                    "query": "乙公司 2024 营收",
                                    "results": [{"doc_id": "doc_b"}],
                                },
                            },
                        },
                        {
                            "step_no": 3,
                            "tool_name": "find_in_block",
                            "result": {
                                "ok": True,
                                "data": {"doc_id": "doc_b", "matches_returned": 0},
                            },
                        },
                        {
                            "step_no": 4,
                            "tool_name": "read_section",
                            "result": {"ok": True, "data": {"doc_id": "doc_b"}},
                        },
                    ],
                }
            ]
        }
    }
    extra_unrun_task = {
        "task_id": "t_not_in_partial_replay",
        "question": "部分回放未跑到的题不应拉低分母",
        "answer_format": "num",
        "reference_answers": ["1"],
        "given_docs": ["doc_z"],
    }
    jump = ret_mod.analyze_trajectory_search_jump(
        [*tasks, extra_unrun_task],
        runs_by_task,
        target_model="G4_NoteRL",
        label="G4_v2",
        evaluated_ids={"t_multi_hop"},
    )
    assert jump["task_count"] == 1
    assert jump["first_search_macro_recall"] == 0.5
    assert jump["first_search_all_hit_rate"] == 0.0
    assert jump["multi_turn_macro_recall"] == 1.0
    assert jump["multi_turn_all_hit_rate"] == 1.0
    assert jump["all_hit_rate_gain"] == 1.0
    assert jump["read_all_hit_rate"] == 1.0


def test_compaction_ablation_metrics_and_full_history_control_loop(make_registry):
    """M5-6a D5：
    1. 准确区分压缩后合法续读（同一长块的新 row_offset）与冗余重读（已读完整块或重复 offset），
       准确统计交卷前直写笔记率、单次压缩 prompt_tokens 降幅以及剥离 TTFT 的纯 Decode tok/s；
    2. 验证独立对照循环 run_episode_without_compaction 在 write_note 后保留全量上下文消息。"""
    from fakes import FakeLLM, call

    comp_mod = _load_script_module("eval_compaction_ablation_mod", "eval_compaction_ablation.py")
    tasks = [{"task_id": "t1", "answer_format": "num", "reference_answers": ["120.50"]}]
    runs_by_task = {
        "t1": {
            "attempts": [
                {
                    "attempt_no": 1,
                    "trigger": "submit",
                    "model": "G4_NoteRL",
                    "status": "completed",
                    "final": {"name": "finalize", "submitted": ["120.50"]},
                    "violation": None,
                    "steps": [
                        {
                            "step_no": 0,
                            "tool_name": "read_section",
                            "result": {
                                "ok": True,
                                "data": {
                                    "doc_id": "d1",
                                    "block_id": "b_full",
                                    "row_offset": 0,
                                    "complete": True,
                                },
                            },
                        },
                        {
                            "step_no": 1,
                            "tool_name": "read_section",
                            "result": {
                                "ok": True,
                                "data": {
                                    "doc_id": "d1",
                                    "block_id": "b_long",
                                    "row_offset": 0,
                                    "complete": False,
                                },
                            },
                        },
                        {
                            "step_no": 2,
                            "tool_name": "write_note",
                            "result": {"ok": True, "data": {"revision": 1, "note": "阶段笔记"}},
                        },
                        {
                            # 合法翻页续读 row_offset=50，不算重读
                            "step_no": 3,
                            "tool_name": "read_section",
                            "result": {
                                "ok": True,
                                "data": {
                                    "doc_id": "d1",
                                    "block_id": "b_long",
                                    "row_offset": 50,
                                    "complete": True,
                                },
                            },
                        },
                        {
                            # 重读压缩前已完整读过的 b_full，计入重读
                            "step_no": 4,
                            "tool_name": "read_section",
                            "result": {
                                "ok": True,
                                "data": {
                                    "doc_id": "d1",
                                    "block_id": "b_full",
                                    "row_offset": 0,
                                    "complete": True,
                                },
                            },
                        },
                        {
                            # 紧挨着 finalize 前写笔记，计入交卷前直写笔记
                            "step_no": 5,
                            "tool_name": "write_note",
                            "result": {"ok": True, "data": {"revision": 2, "note": "交卷前多写"}},
                        },
                        {
                            "step_no": 6,
                            "tool_name": "finalize",
                            "result": {"ok": True, "data": {"submitted": ["120.50"]}},
                        },
                    ],
                    "llm_calls": [
                        {
                            "purpose": "harness",
                            "step_no": 2,
                            "status": "ok",
                            "first_token_ms": 200,
                            "duration_ms": 1200,
                            "prompt_tokens": 10000,
                            "completion_tokens": 100,
                        },
                        {
                            "purpose": "harness",
                            "step_no": 3,
                            "status": "ok",
                            "first_token_ms": 100,
                            "duration_ms": 600,
                            "prompt_tokens": 2500,
                            "completion_tokens": 100,
                        },
                    ],
                }
            ]
        }
    }

    stats = comp_mod.analyze_batch_compaction_and_speed(
        tasks, runs_by_task, target_model="G4_NoteRL", label="G4_rc6c"
    )
    assert stats["notes"]["note_calls_ok"] == 2
    assert stats["notes"]["immediate_pre_finalize_notes"] == 1
    assert stats["notes"]["immediate_pre_finalize_rate"] == 0.5
    assert stats["notes"]["post_compaction_reads"] == 2
    assert stats["notes"]["post_compaction_rereads"] == 1
    assert stats["notes"]["post_compaction_reread_rate"] == 0.5
    assert stats["compaction_token_drop"]["mean_prompt_drop"] == 7500.0
    assert stats["compaction_token_drop"]["mean_drop_ratio"] == 0.75
    # (100-1) + (100-1) = 198 tokens / ((1000ms + 500ms) / 1000) = 132.0 tok/s
    assert stats["speed"]["aggregate_decode_tokens_per_sec"] == 132.0

    # 验证 escalate 不计有效交卷、部分回放按参评题号计分母、后半段读完再读开头不算重读
    t2_runs = {
        "t2": {
            "attempts": [
                {
                    "attempt_no": 1,
                    "trigger": "submit",
                    "model": "G4_NoteRL",
                    "status": "completed",
                    "final": {"name": "escalate", "reason_code": "no_evidence"},
                    "violation": None,
                    "steps": [
                        {
                            "step_no": 0,
                            "tool_name": "read_section",
                            "result": {
                                "ok": True,
                                "data": {
                                    "doc_id": "d2",
                                    "block_id": "b_tail",
                                    "row_offset": 50,
                                    "complete": True,
                                },
                            },
                        },
                        {
                            "step_no": 1,
                            "tool_name": "write_note",
                            "result": {"ok": True, "data": {"revision": 1, "note": "只读了尾部"}},
                        },
                        {
                            "step_no": 2,
                            "tool_name": "read_section",
                            "result": {
                                "ok": True,
                                "data": {
                                    "doc_id": "d2",
                                    "block_id": "b_tail",
                                    "row_offset": 0,
                                    "complete": False,
                                },
                            },
                        },
                    ],
                    "llm_calls": [],
                }
            ]
        }
    }
    s2 = comp_mod.analyze_batch_compaction_and_speed(
        [
            {"task_id": "t2", "answer_format": "text", "reference_answers": ["无"]},
            {"task_id": "t_skipped", "answer_format": "text", "reference_answers": ["无"]},
        ],
        t2_runs,
        target_model="G4_NoteRL",
        evaluated_ids={"t2"},
    )
    assert s2["total_tasks"] == 1
    assert s2["valid_submissions"] == 0
    assert s2["escalated_tasks"] == 1
    assert s2["notes"]["post_compaction_rereads"] == 0

    # 验证不压缩对照循环保留全部上下文消息、复用单轮断流重做机制，且超限/违规题不污染配对节省率
    from margin.llm import LLMIncompleteStream

    task_obj = {"question": "甲公司2023年营业收入是多少亿元？", "answer_format": "num"}
    llm = FakeLLM([
        LLMIncompleteStream("模拟偶发半截断流"),
        call("search_docs", query="甲公司 2023 营业收入"),
        call("read_section", doc_id="jia_2023", block_id="jia_2023_b0001"),
        call("write_note", note="阶段记录"),
        call("finalize", answers=["120.5"]),
    ])
    trace, _ = comp_mod.run_episode_without_compaction(task_obj, llm, make_registry(task_obj))
    assert trace.final["submitted"] == ["120.50"]
    # 第 0 轮断流重做 1 次 + 4 步 = 5 次请求；最后一次请求仍包含前 3 步全部消息（2 + 6 = 8 条）
    assert len(llm.requests) == 5
    assert len(llm.requests[4]["messages"]) == 8

    # 模拟 3 题：第 1 题成功配对（10k vs 20k -> 省 50%），第 2 题超限抛错，第 3 题违规提前终止
    from fakes import say

    ok_call = call("search_docs", query="甲公司 2023 营业收入")
    ok_call.usage = {"prompt_tokens": 8000, "completion_tokens": 50}
    fin_call = call("finalize", answers=["120.5"])
    fin_call.usage = {"prompt_tokens": 12000, "completion_tokens": 30}
    viol_call = say("连续两次不调工具提前违规结束")
    viol_call.usage = {"prompt_tokens": 2000, "completion_tokens": 10}
    paired_llm = FakeLLM(
        [ok_call, fin_call, RuntimeError("context_length_exceeded"), viol_call, viol_call]
    )
    reg_dummy = make_registry(task_obj)
    pair_tasks = [
        {
            "task_id": tid,
            "question": task_obj["question"],
            "answer_format": "num",
            "reference_answers": ["120.50"],
        }
        for tid in ("p_ok", "p_oom", "p_viol")
    ]
    pair_runs = {
        tid: {
            "attempts": [
                {
                    "attempt_no": 1,
                    "trigger": "submit",
                    "model": "G4_NoteRL",
                    "status": "completed",
                    "final": {"name": "finalize", "submitted": ["120.50"]},
                    "violation": None,
                    "steps": [],
                    "llm_calls": [
                        {"purpose": "harness", "status": "ok", "prompt_tokens": p_tok},
                    ],
                }
            ]
        }
        for tid, p_tok in (("p_ok", 10000), ("p_oom", 15000), ("p_viol", 25000))
    }
    cmp_res = comp_mod.run_no_compaction_comparison(
        pair_tasks,
        pair_runs,
        target_model="G4_NoteRL",
        llm=paired_llm,
        corpus=reg_dummy.ctx.corpus,
        retriever=reg_dummy.ctx.retriever,
        harness_version="rc6c_v2",
    )
    assert cmp_res["task_count"] == 3
    assert cmp_res["paired_completed_count"] == 1
    assert cmp_res["without_compaction_errors"] == 1
    assert cmp_res["saved_prompt_tokens"] == 10000
    assert cmp_res["saved_prompt_ratio"] == 0.5

