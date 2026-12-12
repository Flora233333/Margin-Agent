"""D5 / AB-2 / AB-3 / AB-5 笔记压缩行为遥测、MTP 解码速度与全历史对照实验脚本（M5-6）。

同时服务三组单变量 A/B 对照：
1. AB-2（C3 vs G4_NoteRL @ rc6c）：
   - 从 `llm_calls` 剥离 `first_token_ms`（Prefill）与 `duration_ms - first_token_ms`（Decode），
     量化线上多并发双副本下 `MTP k=3` 投机解码的真实生成吞吐提速比；
   - 暴露旧 `rc6c` 提示词（交卷前更新提醒 + 无状态行）诱导出的交卷前无效写笔记与重读。
2. AB-3（G4_NoteRL @ rc6c vs G4_NoteRL @ rc6c_v2）：
   - 锁死同一份 `step_0010` 权重与 MTP 配置，量化切换到 `rc6c_v2` 后的交卷前乱写率下降、
     压缩后重读已读 block 率下降以及有效交卷准确率提升。
3. AB-5（10 道多笔记长题：保留全量历史 vs `write_note` 主动压缩）：
   - 在脚本内用独立的“写笔记不清空历史”对照循环重跑 10 道长题（不侵入正式 `loop.py`），
     量化单次压缩 `prompt_tokens` 降幅、整题累计输入 Token 节省比例、峰值上下文与超限风险。
"""

from __future__ import annotations

import argparse
import copy
import json
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from margin.assembly import build_llm, build_retriever
from margin.eval import (
    load_e80_tasks,
    percentile,
    score_answer,
    score_attempt,
    select_eval_attempts,
)
from margin.harness import TOOLS, build_registry
from margin.harness.loop import (
    MAX_FORMAT_RETRIES,
    Step,
    Trace,
    _call_turn_with_retry,
    _canonical_args,
)
from margin.harness.prompt import PROTOCOL_REPAIR_MESSAGE, HarnessVersion, initial_messages
from margin.llm import ChatModel
from margin.settings import get_settings

DEFAULT_E1_PATH = Path("../finetune/eval/sets/h1.1.0-rc/E1.jsonl")
DEFAULT_REFS_PATH = Path(".cache/e80_20261004/scoring_references.jsonl")

EVIDENCE_OR_CALC_TOOLS = {
    "search_docs",
    "search_in_document",
    "read_section",
    "find_in_block",
    "compute",
    "date_calc",
}


def load_replay_bundle(
    replay_dir: Path,
) -> tuple[dict[str, Any], set[str], dict[str, dict[str, Any]]]:
    """读取 eval_replay 目录下的 summary.json、本次实际参评题号集合与对应 runs/*.json。"""
    summary = json.loads((replay_dir / "summary.json").read_text(encoding="utf-8"))
    evaluated_ids = {str(r["task_id"]) for r in (summary.get("per_task") or []) if r.get("task_id")}
    runs_by_task: dict[str, dict[str, Any]] = {}
    for run_file in sorted((replay_dir / "runs").glob("*.json")):
        if not evaluated_ids or run_file.stem in evaluated_ids:
            runs_by_task[run_file.stem] = json.loads(run_file.read_text(encoding="utf-8"))
    return summary, evaluated_ids, runs_by_task


def _dist(values: Sequence[float]) -> dict[str, float | int | None]:
    if not values:
        return {"count": 0, "mean": None, "p50": None, "p95": None, "max": None}
    return {
        "count": len(values),
        "mean": round(sum(values) / len(values), 2),
        "p50": percentile(values, 0.50),
        "p95": percentile(values, 0.95),
        "max": round(max(values), 2),
    }


def analyze_batch_compaction_and_speed(
    tasks: Sequence[Mapping[str, Any]],
    runs_by_task: Mapping[str, Mapping[str, Any]],
    *,
    target_model: str,
    label: str = "",
    evaluated_ids: set[str] | None = None,
) -> dict[str, Any]:
    """从单批回放轨迹与 `llm_calls` 账本中提取笔记压缩行为、协议贴合度与解码速度指标。"""
    scoped_tasks = (
        [t for t in tasks if str(t["task_id"]) in evaluated_ids]
        if evaluated_ids
        else list(tasks)
    )
    total_tasks = len(scoped_tasks)
    auto_correct = 0
    valid_submissions = 0
    escalated_tasks = 0
    violated_tasks = 0
    failed_tasks = 0

    tasks_with_note = 0
    long_tasks_ge12 = 0
    long_tasks_with_note = 0

    note_calls_ok = 0
    note_calls_rejected = 0
    note_char_lengths: list[float] = []
    immediate_pre_finalize_notes = 0
    no_new_evidence_after_note = 0

    post_compaction_reads = 0
    post_compaction_rereads = 0

    prompt_befores: list[float] = []
    prompt_afters: list[float] = []
    prompt_drops: list[float] = []
    prompt_drop_ratios: list[float] = []

    harness_duration_ms: list[float] = []
    harness_ttft_ms: list[float] = []
    per_call_ms_per_1k_out: list[float] = []
    per_call_decode_tok_s: list[float] = []

    sum_duration_ms_with_out = 0.0
    sum_completion_tokens = 0
    sum_decode_ms = 0.0
    sum_decode_tokens = 0

    for task in scoped_tasks:
        tid = str(task["task_id"])
        kind = str(task["answer_format"])
        gold = list(task["reference_answers"])
        run = runs_by_task.get(tid)
        if run is None:
            failed_tasks += 1
            continue

        selected = select_eval_attempts(run.get("attempts") or [], target_model)
        att = selected["auto"]
        if att is None:
            failed_tasks += 1
            continue

        if score_attempt(att, gold, kind):
            auto_correct += 1
        if att.get("status") != "completed":
            failed_tasks += 1
        elif att.get("violation"):
            violated_tasks += 1
        elif isinstance(att.get("final"), Mapping):
            if att["final"].get("name") == "finalize":
                valid_submissions += 1
            elif att["final"].get("name") == "escalate":
                escalated_tasks += 1

        steps = sorted(att.get("steps") or [], key=lambda s: int(s.get("step_no", 0)))
        is_long = len(steps) >= 12
        if is_long:
            long_tasks_ge12 += 1

        # 1) 逐步扫描笔记时机与压缩后是否重读已经读过的原文块
        task_ok_notes = 0
        seen_complete_blocks: set[tuple[str, str]] = set()
        seen_read_offsets: set[tuple[str, str, int]] = set()
        compacted_complete: set[tuple[str, str]] = set()
        compacted_offsets: set[tuple[str, str, int]] = set()
        has_compacted = False

        ok_note_step_nos: list[int] = []

        for idx, step in enumerate(steps):
            tname = step.get("tool_name")
            res = step.get("result") or {}
            ok = res.get("ok") is True
            data = res.get("data") if ok and isinstance(res.get("data"), Mapping) else {}

            if tname == "write_note":
                if not ok:
                    note_calls_rejected += 1
                    continue
                task_ok_notes += 1
                note_calls_ok += 1
                ok_note_step_nos.append(int(step.get("step_no", idx)))
                note_text = str(data.get("note") or "")
                note_char_lengths.append(float(len(note_text)))

                # 检查交卷前无效写笔记：下一步直接 finalize/escalate，或后续再无任何取证/计算动作
                if idx + 1 < len(steps) and steps[idx + 1].get("tool_name") in {
                    "finalize",
                    "escalate",
                }:
                    immediate_pre_finalize_notes += 1
                later_has_evidence = any(
                    (s.get("tool_name") in EVIDENCE_OR_CALC_TOOLS)
                    and ((s.get("result") or {}).get("ok") is True)
                    for s in steps[idx + 1 :]
                )
                if not later_has_evidence:
                    no_new_evidence_after_note += 1

                # 更新压缩快照：记录截至本次压缩时已经读过的全部原文块
                compacted_complete = set(seen_complete_blocks)
                compacted_offsets = set(seen_read_offsets)
                has_compacted = True

            elif tname == "read_section" and ok:
                doc_id = str(data.get("doc_id") or "")
                block_id = str(data.get("block_id") or "")
                offset = int(data.get("row_offset") or 0)
                pair = (doc_id, block_id)
                if has_compacted:
                    post_compaction_reads += 1
                    was_read = (
                        pair in compacted_complete
                        or (doc_id, block_id, offset) in compacted_offsets
                    )
                    if was_read:
                        post_compaction_rereads += 1
                seen_read_offsets.add((doc_id, block_id, offset))
                if offset == 0 and data.get("complete") is True:
                    seen_complete_blocks.add(pair)

            elif tname == "find_in_block" and ok and int(data.get("matches_returned") or 0) > 0:
                doc_id = str(data.get("doc_id") or "")
                block_id = str(data.get("block_id") or "")
                seen_read_offsets.add((doc_id, block_id, -1))

        if task_ok_notes > 0:
            tasks_with_note += 1
            if is_long:
                long_tasks_with_note += 1

        # 2) 对照该 Attempt 的 llm_calls 统计每次 write_note 前后的 prompt_tokens 真实降幅
        ok_harness_by_step: dict[int, Mapping[str, Any]] = {}
        for call in att.get("llm_calls") or []:
            if (
                call.get("purpose") == "harness"
                and call.get("status") == "ok"
                and call.get("step_no") is not None
                and call.get("prompt_tokens") is not None
            ):
                ok_harness_by_step[int(call["step_no"])] = call

        sorted_step_nos = sorted(ok_harness_by_step)
        for note_step in ok_note_step_nos:
            before_call = ok_harness_by_step.get(note_step)
            next_steps = [s for s in sorted_step_nos if s > note_step]
            after_call = ok_harness_by_step.get(next_steps[0]) if next_steps else None
            if before_call is not None and after_call is not None:
                p_before = float(before_call["prompt_tokens"])
                p_after = float(after_call["prompt_tokens"])
                if p_before > 0:
                    drop = p_before - p_after
                    prompt_befores.append(p_before)
                    prompt_afters.append(p_after)
                    prompt_drops.append(drop)
                    prompt_drop_ratios.append(drop / p_before)

        # 3) 统计同模型自动容错链中成功 harness 调用的生成速度（剥离 Prefill TTFT 看纯 Decode 吞吐）
        chain = [a for a in selected["auto_chain"] if a.get("model") == target_model] or [att]
        for chain_att in chain:
            for call in chain_att.get("llm_calls") or []:
                if call.get("purpose") != "harness" or call.get("status") != "ok":
                    continue
                dur = call.get("duration_ms")
                ttft = call.get("first_token_ms")
                c_tok = call.get("completion_tokens")
                if isinstance(dur, (int, float)):
                    harness_duration_ms.append(float(dur))
                if isinstance(ttft, (int, float)):
                    harness_ttft_ms.append(float(ttft))
                if isinstance(dur, (int, float)) and isinstance(c_tok, int) and c_tok > 0:
                    sum_duration_ms_with_out += float(dur)
                    sum_completion_tokens += c_tok
                    per_call_ms_per_1k_out.append(float(dur) / (c_tok / 1000.0))
                    # 输出不少于 32 token 且首字之后仍有正耗时时，估算单请求自回归 Decode 速度
                    if isinstance(ttft, (int, float)) and c_tok >= 32 and float(dur) > float(ttft):
                        decode_ms = float(dur) - float(ttft)
                        decode_tokens = c_tok - 1
                        sum_decode_ms += decode_ms
                        sum_decode_tokens += decode_tokens
                        per_call_decode_tok_s.append(decode_tokens / (decode_ms / 1000.0))

    agg_ms_per_1k = (
        round(sum_duration_ms_with_out / (sum_completion_tokens / 1000.0), 1)
        if sum_completion_tokens > 0
        else None
    )
    agg_decode_tok_s = (
        round(sum_decode_tokens / (sum_decode_ms / 1000.0), 2) if sum_decode_ms > 0 else None
    )
    agg_decode_ms_per_1k = (
        round(sum_decode_ms / (sum_decode_tokens / 1000.0), 1) if sum_decode_tokens > 0 else None
    )

    return {
        "label": label or target_model,
        "model": target_model,
        "total_tasks": total_tasks,
        "auto_correct": auto_correct,
        "auto_accuracy": round(auto_correct / total_tasks, 4) if total_tasks else 0.0,
        "valid_submissions": valid_submissions,
        "escalated_tasks": escalated_tasks,
        "violated_tasks": violated_tasks,
        "failed_tasks": failed_tasks,
        "notes": {
            "tasks_with_note": tasks_with_note,
            "task_note_rate": round(tasks_with_note / total_tasks, 4) if total_tasks else 0.0,
            "long_tasks_ge12": long_tasks_ge12,
            "long_tasks_with_note": long_tasks_with_note,
            "long_task_note_rate": (
                round(long_tasks_with_note / long_tasks_ge12, 4) if long_tasks_ge12 else 0.0
            ),
            "note_calls_ok": note_calls_ok,
            "note_calls_rejected": note_calls_rejected,
            "mean_note_chars": (
                round(sum(note_char_lengths) / len(note_char_lengths), 1)
                if note_char_lengths
                else None
            ),
            "immediate_pre_finalize_notes": immediate_pre_finalize_notes,
            "immediate_pre_finalize_rate": (
                round(immediate_pre_finalize_notes / note_calls_ok, 4) if note_calls_ok else 0.0
            ),
            "no_new_evidence_after_note": no_new_evidence_after_note,
            "no_new_evidence_after_note_rate": (
                round(no_new_evidence_after_note / note_calls_ok, 4) if note_calls_ok else 0.0
            ),
            "post_compaction_reads": post_compaction_reads,
            "post_compaction_rereads": post_compaction_rereads,
            "post_compaction_reread_rate": (
                round(post_compaction_rereads / post_compaction_reads, 4)
                if post_compaction_reads
                else 0.0
            ),
        },
        "compaction_token_drop": {
            "events": len(prompt_drops),
            "mean_prompt_before": (
                round(sum(prompt_befores) / len(prompt_befores), 1) if prompt_befores else None
            ),
            "mean_prompt_after": (
                round(sum(prompt_afters) / len(prompt_afters), 1) if prompt_afters else None
            ),
            "mean_prompt_drop": (
                round(sum(prompt_drops) / len(prompt_drops), 1) if prompt_drops else None
            ),
            "mean_drop_ratio": (
                round(sum(prompt_drop_ratios) / len(prompt_drop_ratios), 4)
                if prompt_drop_ratios
                else None
            ),
            "p50_drop_ratio": percentile(prompt_drop_ratios, 0.50),
        },
        "speed": {
            "harness_duration_ms": _dist(harness_duration_ms),
            "harness_ttft_ms": _dist(harness_ttft_ms),
            "aggregate_ms_per_1k_completion_tokens": agg_ms_per_1k,
            "per_call_ms_per_1k_completion_tokens": _dist(per_call_ms_per_1k_out),
            "aggregate_decode_tokens_per_sec": agg_decode_tok_s,
            "aggregate_decode_ms_per_1k_tokens": agg_decode_ms_per_1k,
            "per_call_decode_tokens_per_sec": _dist(per_call_decode_tok_s),
        },
    }


def select_top_note_tasks(
    tasks: Sequence[Mapping[str, Any]],
    runs_by_task: Mapping[str, Mapping[str, Any]],
    *,
    target_model: str,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """按成功调用 `write_note` 次数与总步数降序，挑出最具代表性的多笔记长程题（默认 10 题）。"""
    scored: list[tuple[int, int, int, dict[str, Any]]] = []
    for task in tasks:
        tid = str(task["task_id"])
        run = runs_by_task.get(tid)
        if run is None:
            continue
        att = select_eval_attempts(run.get("attempts") or [], target_model)["auto"]
        if att is None:
            continue
        steps = list(att.get("steps") or [])
        ok_notes = sum(
            1
            for s in steps
            if s.get("tool_name") == "write_note" and (s.get("result") or {}).get("ok") is True
        )
        if ok_notes == 0 and len(steps) < 12:
            continue
        prompt_sum = sum(
            int(c["prompt_tokens"])
            for c in (att.get("llm_calls") or [])
            if c.get("purpose") == "harness" and c.get("prompt_tokens") is not None
        )
        scored.append((ok_notes, len(steps), prompt_sum, dict(task)))

    scored.sort(key=lambda item: (-item[0], -item[1], -item[2], str(item[3]["task_id"])))
    return [item[3] for item in scored[:limit]]


def run_episode_without_compaction(
    task: dict[str, Any],
    llm: ChatModel,
    registry: Any,
    *,
    harness_version: HarnessVersion = "rc6c",
    max_turns: int = 30,
    max_note_updates: int = 20,
    max_tokens: int = 8192,
) -> tuple[Trace, float]:
    """AB-5 对照实验专用的“不丢弃历史”主循环（保持正式 `loop.py` 零污染）。

    与正式 `run_episode` 唯一的单变量区别：
    模型调用 `write_note` 成功后，不再把 `trace.messages` 重置为 `[system, 题目, 最新笔记]`，
    而是像普通工具一样把 `role="tool"` 结果追加在上下文末尾，保留此前全部思考、检索与原文块；
    单轮流式断流/超时重做 1 次（`_call_turn_with_retry`）与正式主循环完全一致。
    """
    initial = initial_messages(task, harness_version=harness_version)
    trace = Trace(task=task, messages=copy.deepcopy(initial))
    total_limit = max_turns + max_note_updates
    tool_choice = "auto"
    non_note_turns = 0
    no_tool_rounds = 0
    format_errors = 0
    last_key: str | None = None
    same_key_count = 0
    error_counts: Counter[str] = Counter()
    total_llm_seconds = 0.0

    for turn in range(total_limit):
        if non_note_turns >= max_turns:
            trace.violation = "max_turns"
            break

        response, llm_seconds = _call_turn_with_retry(
            llm,
            trace.messages,
            registry.schemas,
            max_tokens,
            tool_choice,
            turn,
            lambda *_: None,
            None,
        )
        total_llm_seconds += llm_seconds
        trace.usage.append(response.usage)

        calls = [
            {
                "id": c.get("id") or f"call_{turn}",
                "type": "function",
                "function": {
                    "name": c["function"]["name"],
                    "arguments": c["function"].get("arguments") or "{}",
                },
            }
            for c in response.tool_calls
        ]
        assistant: dict[str, Any] = {
            "role": "assistant",
            "content": response.content,
            "tool_calls": calls[:1],
        }
        if response.reasoning:
            assistant["reasoning_content"] = response.reasoning
        trace.messages.append(assistant)

        if not calls:
            no_tool_rounds += 1
            if no_tool_rounds >= 2:
                trace.violation = "provider_protocol_retry_exhausted"
                break
            trace.messages.append({"role": "user", "content": PROTOCOL_REPAIR_MESSAGE})
            tool_choice = "required"
            continue
        if len(calls) > 1:
            trace.violation = "multiple_tool_calls"
            break
        tool_choice = "auto"

        call = calls[0]
        name = call["function"]["name"]
        raw_args = call["function"]["arguments"]
        result = registry.execute(name, raw_args)

        if name != "write_note":
            non_note_turns += 1

        # 关键对照点：即使 write_note 成功也不清空历史，保留全量上下文继续累积
        trace.messages.append(
            {
                "role": "tool",
                "tool_call_id": call["id"],
                "name": name,
                "content": json.dumps(result, ensure_ascii=False, separators=(",", ":")),
            }
        )

        if name == "finalize" and result.get("error") in {"answer_format_invalid", "bad_args"}:
            format_errors += 1
            last_key, same_key_count = None, 0
            if format_errors >= MAX_FORMAT_RETRIES:
                trace.violation = "answer_format_retry_exhausted"
        else:
            call_key = name + _canonical_args(raw_args)
            result_key = call_key + json.dumps(result, ensure_ascii=False, sort_keys=True)
            same_key_count = same_key_count + 1 if result_key == last_key else 1
            last_key = result_key
            if same_key_count >= 3:
                trace.violation = "duplicate_no_progress"
            elif not result["ok"]:
                error_counts[result["error"] + call_key] += 1
                if error_counts[result["error"] + call_key] >= 3:
                    trace.violation = "repeated_tool_error"
            elif name in {"finalize", "escalate"}:
                trace.final = {"name": name, **result["data"]}

        trace.steps.append(
            Step(turn, response.reasoning, name, raw_args, result, llm_seconds, response.usage)
        )
        if trace.final is not None or trace.violation is not None:
            break
    else:
        trace.violation = "provider_call_limit"
    return trace, total_llm_seconds


def _extract_compacted_task_metrics(
    task: Mapping[str, Any],
    run: Mapping[str, Any],
    target_model: str,
) -> dict[str, Any]:
    """从已有回放记录提取单题在“开启 write_note 压缩”下的基准指标。"""
    att = select_eval_attempts(run.get("attempts") or [], target_model)["auto"] or {}
    steps = list(att.get("steps") or [])
    harness_calls = [
        c
        for c in (att.get("llm_calls") or [])
        if c.get("purpose") == "harness" and c.get("status") == "ok"
    ]
    prompt_vals = [
        int(c["prompt_tokens"]) for c in harness_calls if c.get("prompt_tokens") is not None
    ]
    comp_vals = [
        int(c["completion_tokens"])
        for c in harness_calls
        if c.get("completion_tokens") is not None
    ]
    llm_secs = sum(float(c.get("duration_ms") or 0) for c in harness_calls) / 1000.0
    note_count = sum(
        1
        for s in steps
        if s.get("tool_name") == "write_note" and (s.get("result") or {}).get("ok") is True
    )
    return {
        "correct": score_attempt(att, task["reference_answers"], str(task["answer_format"])),
        "status": str(att.get("status") or "missing"),
        "violation": att.get("violation"),
        "steps": len(steps),
        "note_count": note_count,
        "sum_prompt_tokens": sum(prompt_vals),
        "sum_completion_tokens": sum(comp_vals),
        "peak_prompt_tokens": max(prompt_vals) if prompt_vals else 0,
        "llm_seconds": round(llm_secs, 2),
    }


def run_no_compaction_comparison(
    selected_tasks: Sequence[Mapping[str, Any]],
    runs_by_task: Mapping[str, Mapping[str, Any]],
    *,
    target_model: str,
    llm: ChatModel,
    corpus: Any,
    retriever: Any,
    harness_version: HarnessVersion = "rc6c",
) -> dict[str, Any]:
    """对选出的多笔记长题逐题重跑“保留全量历史”对照，并汇总输入 Token 节省率与峰值差异。"""
    rows: list[dict[str, Any]] = []
    comp_correct = 0
    full_correct = 0
    full_errors = 0
    paired_count = 0
    comp_prompt_total = 0
    full_prompt_total = 0
    comp_peaks: list[int] = []
    full_peaks: list[int] = []
    comp_secs_total = 0.0
    full_secs_total = 0.0

    for idx, task in enumerate(selected_tasks, 1):
        tid = str(task["task_id"])
        kind = str(task["answer_format"])
        gold = list(task["reference_answers"])
        baseline = _extract_compacted_task_metrics(task, runs_by_task[tid], target_model)

        episode_task = {
            "question": task["question"],
            "options": task.get("options"),
            "answer_format": kind,
            "require_citation": False,
        }
        registry = build_registry(episode_task, corpus, retriever, TOOLS)
        t0 = time.monotonic()
        err_msg: str | None = None
        try:
            trace, llm_elapsed = run_episode_without_compaction(
                episode_task,
                llm,
                registry,
                harness_version=harness_version,
            )
            wall_s = round(time.monotonic() - t0, 2)
            p_vals = [
                int(u["prompt_tokens"]) for u in trace.usage if u.get("prompt_tokens") is not None
            ]
            c_vals = [
                int(u["completion_tokens"])
                for u in trace.usage
                if u.get("completion_tokens") is not None
            ]
            submitted = (
                trace.final.get("submitted")
                if trace.final and trace.final.get("name") == "finalize"
                else None
            )
            is_ok = trace.violation is None and score_answer(submitted, gold, kind)
            no_comp = {
                "correct": is_ok,
                "status": "completed",
                "violation": trace.violation,
                "error": None,
                "steps": len(trace.steps),
                "note_count": sum(
                    1
                    for s in trace.steps
                    if s.tool_name == "write_note" and s.result.get("ok") is True
                ),
                "sum_prompt_tokens": sum(p_vals),
                "sum_completion_tokens": sum(c_vals),
                "peak_prompt_tokens": max(p_vals) if p_vals else 0,
                "llm_seconds": round(llm_elapsed, 2) or wall_s,
            }
        except Exception as exc:
            full_errors += 1
            err_msg = f"{type(exc).__name__}: {exc}"
            no_comp = {
                "correct": False,
                "status": "error",
                "violation": None,
                "error": err_msg,
                "steps": 0,
                "note_count": 0,
                "sum_prompt_tokens": 0,
                "sum_completion_tokens": 0,
                "peak_prompt_tokens": 0,
                "llm_seconds": round(time.monotonic() - t0, 2),
            }

        comp_correct += int(baseline["correct"])
        full_correct += int(no_comp["correct"])
        # 仅在两组均正常无违规跑完的配对题上统计 Token 节省率与峰值，防异常或违规提前终止倒挂
        if (
            baseline["status"] == "completed"
            and no_comp["status"] == "completed"
            and not baseline["violation"]
            and not no_comp["violation"]
        ):
            paired_count += 1
            comp_prompt_total += int(baseline["sum_prompt_tokens"])
            full_prompt_total += int(no_comp["sum_prompt_tokens"])
            comp_peaks.append(int(baseline["peak_prompt_tokens"]))
            full_peaks.append(int(no_comp["peak_prompt_tokens"]))
            comp_secs_total += float(baseline["llm_seconds"])
            full_secs_total += float(no_comp["llm_seconds"])

        print(
            f"[AB-5 全历史对照 {idx}/{len(selected_tasks)}] {tid}:"
            f" 压缩输入={baseline['sum_prompt_tokens']:,} (峰值 {baseline['peak_prompt_tokens']:,})"
            f" vs 全历史输入={no_comp['sum_prompt_tokens']:,}"
            f" (峰值 {no_comp['peak_prompt_tokens']:,})"
            + (f" ERR={err_msg}" if err_msg else ""),
            flush=True,
        )
        rows.append(
            {
                "task_id": tid,
                "answer_format": kind,
                "with_compaction": baseline,
                "without_compaction": no_comp,
            }
        )

    n = len(selected_tasks)
    saved_tokens = full_prompt_total - comp_prompt_total
    saved_ratio = round(saved_tokens / full_prompt_total, 4) if full_prompt_total > 0 else None
    return {
        "model": target_model,
        "harness_version": harness_version,
        "task_count": n,
        "paired_completed_count": paired_count,
        "with_compaction_correct": comp_correct,
        "without_compaction_correct": full_correct,
        "without_compaction_errors": full_errors,
        "with_compaction_prompt_tokens": comp_prompt_total,
        "without_compaction_prompt_tokens": full_prompt_total,
        "saved_prompt_tokens": saved_tokens,
        "saved_prompt_ratio": saved_ratio,
        "with_compaction_mean_peak_prompt": (
            round(sum(comp_peaks) / len(comp_peaks), 1) if comp_peaks else 0.0
        ),
        "without_compaction_mean_peak_prompt": (
            round(sum(full_peaks) / len(full_peaks), 1) if full_peaks else 0.0
        ),
        "with_compaction_max_peak_prompt": max(comp_peaks) if comp_peaks else 0,
        "without_compaction_max_peak_prompt": max(full_peaks) if full_peaks else 0,
        "with_compaction_llm_seconds": round(comp_secs_total, 2),
        "without_compaction_llm_seconds": round(full_secs_total, 2),
        "per_task": rows,
    }


def _pct(val: float | None) -> str:
    return "—" if val is None else f"{val * 100:.1f}%"


def _num(val: Any, suffix: str = "") -> str:
    return "—" if val is None else f"{val}{suffix}"


def _md_row(*cells: str) -> str:
    return "| " + " | ".join(cells) + " |"


def format_compaction_markdown(report: Mapping[str, Any]) -> str:
    """将多批次笔记行为对比、MTP 速度遥测与 10 题全历史对照渲染为 Markdown 报告。"""
    lines = [
        "# D5 / AB-2 / AB-3 / AB-5 笔记压缩遥测、MTP 解码速度与全历史对照报告",
        "",
    ]

    batches = report.get("batches") or []
    if batches:
        lines.extend(
            [
                "## 1. 四批次写笔记行为、协议贴合度与上下文降幅对比（AB-2 / AB-3 / AB-5）",
                "",
                _md_row(
                    "实验批次",
                    "标准准确率",
                    "有效交卷 / 违规",
                    "总体写笔记率",
                    "长题(≥12步)写笔记率",
                    "交卷前直写笔记率",
                    "压缩后重读率",
                    "单次压缩输入降幅",
                ),
                "|---|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for b in batches:
            notes = b["notes"]
            drop = b["compaction_token_drop"]
            n = b["total_tasks"]
            drop_cell = (
                f"`{_pct(drop['mean_drop_ratio'])}` (`-{_num(drop['mean_prompt_drop'])}` tok)"
                if drop["events"]
                else "—"
            )
            long_cell = (
                f"`{notes['long_tasks_with_note']}/{notes['long_tasks_ge12']}`"
                f" ({_pct(notes['long_task_note_rate'])})"
            )
            pre_fin_cell = (
                f"`{notes['immediate_pre_finalize_notes']}/{notes['note_calls_ok']}`"
                f" ({_pct(notes['immediate_pre_finalize_rate'])})"
            )
            reread_cell = (
                f"`{notes['post_compaction_rereads']}/{notes['post_compaction_reads']}`"
                f" ({_pct(notes['post_compaction_reread_rate'])})"
            )
            lines.append(
                _md_row(
                    f"`{b['label']}`",
                    f"`{b['auto_correct']}/{n}` ({_pct(b['auto_accuracy'])})",
                    f"`{b['valid_submissions']}` / `{b['violated_tasks']}`",
                    f"`{notes['tasks_with_note']}/{n}` ({_pct(notes['task_note_rate'])})",
                    long_cell,
                    pre_fin_cell,
                    reread_cell,
                    drop_cell,
                )
            )

        lines.extend(
            [
                "",
                "## 2. `llm_calls` 账本生成速度与 MTP 自回归解码吞吐对比（AB-2）",
                "",
                _md_row(
                    "实验批次",
                    "单调用 HTTP P50 / P95",
                    "首字 TTFT P50 / P95",
                    "总耗时 / 1k 输出 Token",
                    "单请求估算 Decode (`tok/s`)",
                    "单请求估算 Decode / 1k Token",
                ),
                "|---|---:|---:|---:|---:|---:|",
            ]
        )
        for b in batches:
            sp = b["speed"]
            dur = sp["harness_duration_ms"]
            ttft = sp["harness_ttft_ms"]
            lines.append(
                _md_row(
                    f"`{b['label']}`",
                    f"`{_num(dur['p50'], 'ms')}` / `{_num(dur['p95'], 'ms')}`",
                    f"`{_num(ttft['p50'], 'ms')}` / `{_num(ttft['p95'], 'ms')}`",
                    f"`{_num(sp['aggregate_ms_per_1k_completion_tokens'], 'ms')}`",
                    f"`{_num(sp['aggregate_decode_tokens_per_sec'], ' tok/s')}`",
                    f"`{_num(sp['aggregate_decode_ms_per_1k_tokens'], 'ms')}`",
                )
            )

    exp = report.get("no_compaction_experiment")
    if exp:
        n = exp["task_count"]
        paired_n = exp["paired_completed_count"]
        err_n = exp["without_compaction_errors"]
        saved_cell = f"节省 `{exp['saved_prompt_tokens']:,}` (`{_pct(exp['saved_prompt_ratio'])}`)"
        lines.extend(
            [
                "",
                (
                    f"## 3. `{n}` 道代表长程题对照：`write_note 主动压缩` vs"
                    f" `保留全量历史`（模型=`{exp['model']}`，协议=`{exp['harness_version']}`，"
                    f"有效无违规配对=`{paired_n}/{n}`）"
                ),
                "",
                "| 对比维度 | `write_note` 主动压缩 | 保留全量历史（不丢弃上下文） | 差异 / 节省 |",
                "|---|---:|---:|---:|",
                _md_row(
                    f"答对题数（共 `{n}` 题）",
                    f"`{exp['with_compaction_correct']}/{n}`",
                    f"`{exp['without_compaction_correct']}/{n}`（异常/超限 `{err_n}`）",
                    "—",
                ),
                _md_row(
                    "累计输入 `prompt_tokens`",
                    f"`{exp['with_compaction_prompt_tokens']:,}`",
                    f"`{exp['without_compaction_prompt_tokens']:,}`",
                    saved_cell,
                ),
                _md_row(
                    "题均峰值单轮 `prompt_tokens`",
                    f"`{exp['with_compaction_mean_peak_prompt']:,.1f}`",
                    f"`{exp['without_compaction_mean_peak_prompt']:,.1f}`",
                    "—",
                ),
                _md_row(
                    "最大单轮峰值 `prompt_tokens`",
                    f"`{exp['with_compaction_max_peak_prompt']:,}`",
                    f"`{exp['without_compaction_max_peak_prompt']:,}`",
                    "—",
                ),
                _md_row(
                    "累计模型推理耗时",
                    f"`{exp['with_compaction_llm_seconds']}s`",
                    f"`{exp['without_compaction_llm_seconds']}s`",
                    "—",
                ),
            ]
        )

    lines.append("")
    return "\n".join(lines)


def _parse_labeled_dir(spec: str) -> tuple[str, Path]:
    if "=" in spec:
        label, raw = spec.split("=", 1)
        return label.strip(), Path(raw.strip())
    path = Path(spec.strip())
    return path.name, path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="D5 笔记压缩行为、MTP 速度与全历史对照实验")
    parser.add_argument("--e1-path", type=Path, default=DEFAULT_E1_PATH, help="E1.jsonl 路径")
    parser.add_argument(
        "--refs-path", type=Path, default=DEFAULT_REFS_PATH, help="scoring_references.jsonl 路径"
    )
    parser.add_argument(
        "--replay",
        action="append",
        default=[],
        metavar="LABEL=DIR",
        help="要提取压缩与速度遥测的 eval_replay 输出目录（可传多次）",
    )
    parser.add_argument(
        "--run-no-compact",
        type=Path,
        default=None,
        help="可选：基于指定回放目录挑选多笔记长题，现场运行“保留全量历史”对照实验",
    )
    parser.add_argument(
        "--no-compact-limit", type=int, default=10, help="全历史对照抽取的代表长题数（默认 10）"
    )
    parser.add_argument(
        "--no-compact-harness",
        choices=("", "rc6c", "rc6c_v2"),
        default="",
        help="全历史对照协议版本（默认留空，自动继承基准回放 summary.metadata.harness_version）",
    )
    parser.add_argument(
        "--out-json",
        type=Path,
        default=Path("outputs/m5_eval/d5_compaction_ablation.json"),
        help="JSON 输出路径",
    )
    parser.add_argument(
        "--out-md",
        type=Path,
        default=Path("outputs/m5_eval/d5_compaction_ablation.md"),
        help="Markdown 报告输出路径",
    )
    return parser


def main() -> None:
    args = build_parser().parse_args()
    tasks = load_e80_tasks(args.e1_path, args.refs_path)
    report: dict[str, Any] = {}

    batches: list[dict[str, Any]] = []
    for spec in args.replay:
        label, replay_dir = _parse_labeled_dir(spec)
        summary, eval_ids, runs_map = load_replay_bundle(replay_dir)
        batches.append(
            analyze_batch_compaction_and_speed(
                tasks,
                runs_map,
                target_model=str(summary["model"]),
                label=label,
                evaluated_ids=eval_ids,
            )
        )
    if batches:
        report["batches"] = batches

    if args.run_no_compact is not None:
        summary, eval_ids, runs_map = load_replay_bundle(args.run_no_compact)
        model_name = str(summary["model"])
        scoped = [t for t in tasks if not eval_ids or str(t["task_id"]) in eval_ids]
        base_hv_raw = str((summary.get("metadata") or {}).get("harness_version") or "rc6c")
        base_hv: HarnessVersion = "rc6c_v2" if base_hv_raw == "rc6c_v2" else "rc6c"
        chosen_hv: HarnessVersion = (
            ("rc6c_v2" if args.no_compact_harness == "rc6c_v2" else "rc6c")
            if args.no_compact_harness
            else base_hv
        )
        if chosen_hv != base_hv:
            print(
                f"[警告] 显式指定协议 {chosen_hv} 与基准回放记录的 {base_hv} 不一致，"
                "已偏离单变量对照！",
                flush=True,
            )
        selected = select_top_note_tasks(
            scoped,
            runs_map,
            target_model=model_name,
            limit=args.no_compact_limit,
        )
        settings = get_settings()
        corpus, retriever = build_retriever(settings)
        llm = build_llm(settings, model_name)
        report["no_compaction_experiment"] = run_no_compaction_comparison(
            selected,
            runs_map,
            target_model=model_name,
            llm=llm,
            corpus=corpus,
            retriever=retriever,
            harness_version=chosen_hv,
        )

    md = format_compaction_markdown(report)
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_md.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    args.out_md.write_text(md, encoding="utf-8")
    print(f"[D5 完成] 已写入 {args.out_json} 与 {args.out_md}\n")
    print(md)


if __name__ == "__main__":
    main()
