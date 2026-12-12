"""评测判分与多维统计汇总（M5-4）。

职责分两块：
1. 严格判分（score_answer / score_attempt）：
   对齐训练阶段冻结的 `answer-contract-v3-20260917`（em_score）：
   - 先把参考答案（gold）按题型规范化成标准分量列表；
   - 当题型为 `text` 且参考答案有多个分量时，才按 `[;；\\r\\n]+` 拆分模型交上来的单字符串预测值
     （因为线上 finalize 对自由文本故意保留分号不拆，评测侧需要对齐多问简答题的分量粒度）；
   - 再用同一套 `normalize_answers` 规范化预测值并逐项比对；格式非法或未调用 finalize 均判 False。
2. 批量回放统计（summarize_eval_batch / format_eval_markdown / format_comparison_markdown）：
   - 准确率拆成三套口径（隔离人工补跑的选择偏差）：
     ① 首次执行准确率（attempt_no=1，不含整次自动重试的 Agent 系统表现）；
     ② 标准自动容错准确率（首次 submit 及其直接派生的同模型自动 retry）；
     ③ 人工补跑后准确率（包含后续手动 regenerate 的最新结果，单列展示）。
   - 耗时拆开排队耗时（started_at - created_at）与执行墙钟耗时（finished_at - started_at），
     避免单用户 3 并发上限下的队列等待污染单题速度指标。
"""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .harness.answers import normalize_answers

FORMAT_ORDER = ("multi", "mcq", "tf", "num", "pct", "date", "text", "rank")


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    """按行读取 UTF-8 JSONL 文件（跳过空行）。"""
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def load_e80_tasks(e1_path: Path, references_path: Path) -> list[dict[str, Any]]:
    """加载 E80 评测集的 80 道题目快照与参考答案（保持评分参考文件的题号集合）。

    注意：快照中可能带有 `given_docs`，仅供离线检索消融当裁判，线上回放提交时绝不传给模型。
    """
    references = {
        row["task_id"]: list(row["reference_answers"]) for row in load_jsonl(references_path)
    }
    snapshots: dict[str, dict[str, Any]] = {}
    for row in load_jsonl(e1_path):
        snap = row.get("task_snapshot") or row
        tid = snap.get("task_id")
        if tid in references:
            snapshots[tid] = snap

    tasks: list[dict[str, Any]] = []
    for tid, ref in references.items():
        if tid not in snapshots:
            raise KeyError(f"E1 题集中缺少 task_id={tid}")
        snap = snapshots[tid]
        tasks.append(
            {
                "task_id": tid,
                "question": snap["question"],
                "options": snap.get("options"),
                "answer_format": snap["answer_format"],
                "reference_answers": ref,
                "given_docs": list(snap.get("given_docs") or []),
            }
        )
    return tasks


def _as_string_list(value: Any) -> list[str] | None:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value):
        return list(value)
    return None


def score_answer(
    predicted: str | Sequence[str] | None,
    gold: str | Sequence[str],
    kind: str,
) -> bool:
    """按 answer-contract-v3 的 em_score 规则判断预测答案是否与参考答案严格等价。

    参考答案本身格式非法时抛 ValueError（暴露题集错误）；预测值缺失或格式非法一律返回 False。
    """
    gold_items = [gold] if isinstance(gold, str) else [str(item) for item in gold]
    expected = normalize_answers(gold_items, kind)

    pred_items = _as_string_list(predicted)
    if not pred_items:
        return False
    if kind == "text" and len(expected) > 1 and len(pred_items) == 1:
        parts = re.split(r"[;；\r\n]+", pred_items[0])
        if len(parts) > 1:
            pred_items = [part.strip() for part in parts]
    try:
        actual = normalize_answers(pred_items, kind)
    except (TypeError, ValueError):
        return False
    return actual == expected


def score_attempt(
    attempt: Mapping[str, Any] | None,
    gold: Sequence[str],
    kind: str,
) -> bool:
    """判定单次 Attempt 是否答对：必须正常完成且通过 finalize 提交了等价答案。"""
    if attempt is None or attempt.get("status") != "completed":
        return False
    final = attempt.get("final")
    if not isinstance(final, Mapping) or final.get("name") != "finalize":
        return False
    return score_answer(final.get("submitted"), gold, kind)


def select_eval_attempts(
    attempts: Sequence[Mapping[str, Any]],
    target_model: str,
) -> dict[str, Any]:
    """从一道题的 attempts 列表中选出三套统计口径对应的执行记录（P1-3）。

    - first_attempt：attempt_no=1（首次执行）；
    - auto_chain：首次 submit 及其直接派生的自动 retry（不含任何手动 regenerate）；
      若自动 retry 切换到了非目标模型（例如误开了备用模型 GLM），标记 model_switched=True，
      固定模型口径仍回退看首次执行，绝不把别的模型答对算到当前模型头上；
    - final_attempt：包含手动 regenerate 在内的最新一次执行。
    """
    ordered = sorted(attempts, key=lambda a: int(a.get("attempt_no", 0)))
    if not ordered:
        return {
            "first": None,
            "auto": None,
            "auto_chain": [],
            "final": None,
            "auto_retried": False,
            "model_switched": False,
            "has_regenerate": False,
        }

    first = ordered[0]
    auto_chain = [first]
    auto_retried = False
    model_switched = False
    if len(ordered) >= 2 and ordered[1].get("trigger") == "retry":
        auto_retried = True
        retry_att = ordered[1]
        auto_chain.append(retry_att)
        if retry_att.get("model") != target_model:
            model_switched = True

    auto_effective = auto_chain[-1] if not model_switched else first
    has_regenerate = any(a.get("trigger") == "regenerate" for a in ordered)
    return {
        "first": first,
        "auto": auto_effective,
        "auto_chain": auto_chain,
        "final": ordered[-1],
        "auto_retried": auto_retried,
        "model_switched": model_switched,
        "has_regenerate": has_regenerate,
    }


def parse_timestamp(value: str | datetime | None) -> datetime | None:
    """把 API 返回的 ISO 时间字符串（或 datetime）统一转成 UTC 时区的 datetime。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    return dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def percentile(values: Sequence[float], q: float) -> float | None:
    """线性插值分位数（q 取 0..1，如 0.5 为 P50、0.95 为 P95）；空列表返回 None。"""
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    pos = (len(ordered) - 1) * q
    low = math.floor(pos)
    high = math.ceil(pos)
    if low == high:
        return round(ordered[low], 2)
    weight = pos - low
    return round(ordered[low] * (1.0 - weight) + ordered[high] * weight, 2)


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


def summarize_eval_batch(
    tasks: Sequence[Mapping[str, Any]],
    runs_by_task: Mapping[str, Mapping[str, Any]],
    *,
    target_model: str,
    tag: str = "",
    batch_makespan_seconds: float | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """汇总整批评测结果：三套准确率、分题型得分、耗时拆解、Token 覆盖率与多层容错计数。"""
    total = len(tasks)
    first_correct = 0
    auto_correct = 0
    final_correct = 0

    status_counts: dict[str, int] = defaultdict(int)
    unstarted_attempts = 0
    escalated_count = 0
    violated_count = 0
    auto_retried_tasks = 0
    model_switched_tasks = 0
    manual_regenerate_tasks = 0

    by_format_raw: dict[str, dict[str, int]] = defaultdict(
        lambda: {"total": 0, "first_correct": 0, "auto_correct": 0, "final_correct": 0}
    )

    queue_secs: list[float] = []
    exec_wall_secs: list[float] = []
    e2e_secs: list[float] = []
    step_counts: list[float] = []
    batch_created_dts: list[datetime] = []
    batch_finished_dts: list[datetime] = []

    wait_ms_list: list[float] = []
    http_ms_list: list[float] = []
    ttft_ms_list: list[float] = []

    harness_calls_total = 0
    harness_calls_with_usage = 0
    harness_prompt_tokens = 0
    harness_completion_tokens = 0

    all_calls_total = 0
    all_calls_with_usage = 0
    all_prompt_tokens = 0
    all_completion_tokens = 0

    http_retries = 0
    turn_retries = 0
    worker_takeovers = 0
    failed_llm_calls = 0

    per_task_rows: list[dict[str, Any]] = []

    for task in tasks:
        tid = str(task["task_id"])
        kind = str(task["answer_format"])
        gold = list(task["reference_answers"])
        by_format_raw[kind]["total"] += 1

        run = runs_by_task.get(tid)
        if run is None:
            status_counts["missing"] += 1
            per_task_rows.append(
                {
                    "task_id": tid,
                    "answer_format": kind,
                    "run_id": None,
                    "status": "missing",
                    "first_correct": False,
                    "auto_correct": False,
                    "final_correct": False,
                }
            )
            continue

        selected = select_eval_attempts(run.get("attempts") or [], target_model)
        first_att = selected["first"]
        auto_att = selected["auto"]
        final_att = selected["final"]

        if selected["auto_retried"]:
            auto_retried_tasks += 1
        if selected["model_switched"]:
            model_switched_tasks += 1
        if selected["has_regenerate"]:
            manual_regenerate_tasks += 1

        c_first = score_attempt(first_att, gold, kind)
        c_auto = score_attempt(auto_att, gold, kind)
        c_final = score_attempt(final_att, gold, kind)
        first_correct += int(c_first)
        auto_correct += int(c_auto)
        final_correct += int(c_final)
        by_format_raw[kind]["first_correct"] += int(c_first)
        by_format_raw[kind]["auto_correct"] += int(c_auto)
        by_format_raw[kind]["final_correct"] += int(c_final)

        if auto_att is None:
            status_counts["missing"] += 1
        else:
            att_status = str(auto_att.get("status") or "unknown")
            status_counts[att_status] += 1
            final_obj = auto_att.get("final")
            if isinstance(final_obj, Mapping) and final_obj.get("name") == "escalate":
                escalated_count += 1
            if auto_att.get("violation"):
                violated_count += 1

            created_dt = parse_timestamp(auto_att.get("created_at") or run.get("created_at"))
            run_created_dt = parse_timestamp(run.get("created_at")) or created_dt
            started_dt = parse_timestamp(auto_att.get("started_at"))
            finished_dt = parse_timestamp(auto_att.get("finished_at"))

            if started_dt is None:
                unstarted_attempts += 1
            elif created_dt is not None:
                queue_secs.append(max(0.0, (started_dt - created_dt).total_seconds()))
            if started_dt is not None and finished_dt is not None:
                exec_wall_secs.append(max(0.0, (finished_dt - started_dt).total_seconds()))
            if run_created_dt is not None:
                batch_created_dts.append(run_created_dt)
            if finished_dt is not None:
                batch_finished_dts.append(finished_dt)
            if run_created_dt is not None and finished_dt is not None:
                e2e_secs.append(max(0.0, (finished_dt - run_created_dt).total_seconds()))

            steps = auto_att.get("steps")
            if isinstance(steps, Sequence):
                step_counts.append(float(len(steps)))

        # 统计标准自动容错链（首次 submit + 同模型自动 retry）产生的全部真实调用与接管开销
        chain = [
            a for a in selected["auto_chain"] if a.get("model") == target_model
        ] or ([first_att] if first_att is not None else [])
        for att in chain:
            worker_takeovers += int(att.get("takeover_count") or 0)
            # 同一次单轮重做（turn_retry=1）内若再遇 HTTP 重试会有多条账单，按轮次去重计 1 次
            seen_turn_retries: set[tuple[Any, Any, int]] = set()
            for call in att.get("llm_calls") or []:
                all_calls_total += 1
                p_tok = call.get("prompt_tokens")
                c_tok = call.get("completion_tokens")
                has_usage = p_tok is not None and c_tok is not None
                if has_usage:
                    all_calls_with_usage += 1
                    all_prompt_tokens += int(p_tok)
                    all_completion_tokens += int(c_tok)

                if call.get("purpose") == "harness":
                    harness_calls_total += 1
                    if has_usage:
                        harness_calls_with_usage += 1
                        harness_prompt_tokens += int(p_tok)
                        harness_completion_tokens += int(c_tok)

                if isinstance(call.get("wait_ms"), (int, float)):
                    wait_ms_list.append(float(call["wait_ms"]))
                if isinstance(call.get("duration_ms"), (int, float)):
                    http_ms_list.append(float(call["duration_ms"]))
                if call.get("first_token_ms") is not None:
                    ttft_ms_list.append(float(call["first_token_ms"]))

                if int(call.get("http_retry") or 0) > 0:
                    http_retries += 1
                t_retry = int(call.get("turn_retry") or 0)
                if t_retry > 0:
                    seen_turn_retries.add((call.get("lease_epoch"), call.get("step_no"), t_retry))
                if call.get("status") != "ok":
                    failed_llm_calls += 1
            turn_retries += len(seen_turn_retries)

        submitted_ans = None
        if auto_att and isinstance(auto_att.get("final"), Mapping):
            submitted_ans = auto_att["final"].get("submitted")
        per_task_rows.append(
            {
                "task_id": tid,
                "answer_format": kind,
                "run_id": run.get("id"),
                "status": auto_att.get("status") if auto_att else "missing",
                "submitted": submitted_ans,
                "reference_answers": gold,
                "first_correct": c_first,
                "auto_correct": c_auto,
                "final_correct": c_final,
                "auto_retried": selected["auto_retried"],
                "model_switched": selected["model_switched"],
                "has_regenerate": selected["has_regenerate"],
            }
        )

    ordered_formats = [f for f in FORMAT_ORDER if f in by_format_raw] + [
        f for f in sorted(by_format_raw) if f not in FORMAT_ORDER
    ]
    by_format = {f: dict(by_format_raw[f]) for f in ordered_formats}
    evaluated_tasks = max(1, len(runs_by_task))

    # 优先取最早提交到最晚自动容错完成的数据库时间跨度做整批 Makespan，防中断续跑时被复读耗时覆盖
    derived_makespan: float | None = None
    if batch_created_dts and batch_finished_dts:
        derived_makespan = max(
            0.0, (max(batch_finished_dts) - min(batch_created_dts)).total_seconds()
        )
    effective_makespan = (
        derived_makespan if derived_makespan is not None else batch_makespan_seconds
    )

    def _acc(correct_count: int) -> dict[str, Any]:
        return {
            "correct": correct_count,
            "total": total,
            "rate": round(correct_count / total, 4) if total else 0.0,
        }

    return {
        "tag": tag,
        "model": target_model,
        "metadata": dict(metadata or {}),
        "total_tasks": total,
        "submitted_tasks": len(runs_by_task),
        "status_counts": dict(status_counts),
        "unstarted_attempts": unstarted_attempts,
        "escalated_count": escalated_count,
        "violated_count": violated_count,
        "accuracy": {
            "first_attempt": _acc(first_correct),
            "standard_auto": _acc(auto_correct),
            "after_manual_regenerate": _acc(final_correct),
        },
        "by_format": by_format,
        "latency": {
            "queue_seconds": _dist(queue_secs),
            "execution_wall_seconds": _dist(exec_wall_secs),
            "end_to_end_seconds": _dist(e2e_secs),
            "batch_makespan_seconds": (
                round(effective_makespan, 2) if effective_makespan is not None else None
            ),
            "model_wait_ms": _dist(wait_ms_list),
            "model_http_ms": _dist(http_ms_list),
            "ttft_ms": _dist(ttft_ms_list),
        },
        "steps": _dist(step_counts),
        "tokens": {
            "harness": {
                "recorded_calls": harness_calls_total,
                "calls_with_usage": harness_calls_with_usage,
                "coverage": (
                    round(harness_calls_with_usage / harness_calls_total, 4)
                    if harness_calls_total
                    else None
                ),
                "prompt_tokens": harness_prompt_tokens,
                "completion_tokens": harness_completion_tokens,
                "total_tokens": harness_prompt_tokens + harness_completion_tokens,
                "mean_total_per_submitted_task": (
                    round((harness_prompt_tokens + harness_completion_tokens) / evaluated_tasks, 1)
                    if runs_by_task
                    else None
                ),
            },
            "all_stages": {
                "recorded_calls": all_calls_total,
                "calls_with_usage": all_calls_with_usage,
                "coverage": (
                    round(all_calls_with_usage / all_calls_total, 4)
                    if all_calls_total
                    else None
                ),
                "prompt_tokens": all_prompt_tokens,
                "completion_tokens": all_completion_tokens,
                "total_tokens": all_prompt_tokens + all_completion_tokens,
                "mean_total_per_submitted_task": (
                    round((all_prompt_tokens + all_completion_tokens) / evaluated_tasks, 1)
                    if runs_by_task
                    else None
                ),
            },
        },
        "retries": {
            "http_retries": http_retries,
            "turn_retries": turn_retries,
            "attempt_auto_retries": auto_retried_tasks,
            "auto_retry_model_switched_tasks": model_switched_tasks,
            "manual_regenerate_tasks": manual_regenerate_tasks,
            "worker_takeovers": worker_takeovers,
            "failed_llm_calls": failed_llm_calls,
        },
        "per_task": per_task_rows,
    }


def _fmt_num(val: Any, suffix: str = "") -> str:
    if val is None:
        return "—"
    return f"{val}{suffix}"


def _fmt_pct(rate: float | None) -> str:
    if rate is None:
        return "—"
    return f"{rate * 100:.1f}%"


def _md_row(*cells: str) -> str:
    return "| " + " | ".join(cells) + " |"


def _dist_cells(label: str, d: Mapping[str, Any], unit: str) -> str:
    return _md_row(
        label,
        f"`{d['count']}`",
        f"`{_fmt_num(d['mean'], unit)}`",
        f"`{_fmt_num(d['p50'], unit)}`",
        f"`{_fmt_num(d['p95'], unit)}`",
        f"`{_fmt_num(d['max'], unit)}`",
    )


def format_eval_markdown(summary: Mapping[str, Any]) -> str:
    """把单模型评测汇总字典渲染成结构清晰的中文 Markdown 报告。"""
    acc = summary["accuracy"]
    first = acc["first_attempt"]
    auto = acc["standard_auto"]
    regen = acc["after_manual_regenerate"]
    retries = summary["retries"]
    lat = summary["latency"]
    tok_h = summary["tokens"]["harness"]
    tok_a = summary["tokens"]["all_stages"]
    meta = summary.get("metadata") or {}

    lines = [
        f"# Margin 批量评测报告 · `{summary['model']}`（tag=`{summary['tag']}`）",
        "",
        (
            f"- **总题数（固定分母）**：`{summary['total_tasks']}`"
            f"（已提交 `{summary['submitted_tasks']}`，状态分布 `{summary['status_counts']}`）"
        ),
    ]
    if meta:
        meta_parts = [f"{k}=`{v}`" for k, v in meta.items() if v is not None and v != ""]
        if meta_parts:
            lines.append(f"- **实验元数据**：{' · '.join(meta_parts)}")
    if retries["auto_retry_model_switched_tasks"] > 0:
        switched_n = retries["auto_retry_model_switched_tasks"]
        lines.append(
            f"- ⚠️ **跨模型自动重试提示**：有 `{switched_n}` 道题在自动重试时切换了备用模型，"
            "固定模型口径已剔除跨模型代答成绩。"
        )
    if summary["status_counts"].get("cancelled", 0) > 0:
        cancelled_n = summary["status_counts"]["cancelled"]
        lines.append(
            f"- ⚠️ **人为取消提示**：包含 `{cancelled_n}` 道已取消（cancelled）题目，"
            "仅作过程记录，不宜直接充当正式基线。"
        )

    lines.extend(
        [
            "",
            "## 1. 短答案准确率（answer-contract-v3）",
            "",
            _md_row("统计口径", "正确 / 总题数", "准确率", "口径说明"),
            "|---|---:|---:|---|",
            _md_row(
                "首次执行（Attempt #1）",
                f"`{first['correct']} / {first['total']}`",
                f"`{_fmt_pct(first['rate'])}`",
                "不含整次自动重试的 Agent 系统表现",
            ),
            _md_row(
                "标准自动容错（同模型）",
                f"`{auto['correct']} / {auto['total']}`",
                f"`{_fmt_pct(auto['rate'])}`",
                f"首次提交 + 同模型自动重试（触发 `{retries['attempt_auto_retries']}` 题）",
            ),
        ]
    )
    if retries["manual_regenerate_tasks"] > 0:
        regen_n = retries["manual_regenerate_tasks"]
        lines.append(
            _md_row(
                "人工补跑后（含 `--retry-failed`）",
                f"`{regen['correct']} / {regen['total']}`",
                f"`{_fmt_pct(regen['rate'])}`",
                f"含 `{regen_n}` 题手动重新生成（单列防选择偏差）",
            )
        )

    lines.extend(
        [
            "",
            "## 2. 分题型成绩（正确数 / 题数）",
            "",
            _md_row("题型 (`answer_format`)", "首次执行", "标准自动容错"),
            "|---|---:|---:|",
        ]
    )
    for fmt, row in summary["by_format"].items():
        lines.append(
            _md_row(
                f"`{fmt}`",
                f"`{row['first_correct']} / {row['total']}`",
                f"`{row['auto_correct']} / {row['total']}`",
            )
        )

    makespan_str = _fmt_num(lat["batch_makespan_seconds"], "s")
    steps = summary["steps"]
    h_cov = f"{tok_h['calls_with_usage']}/{tok_h['recorded_calls']}"
    a_cov = f"{tok_a['calls_with_usage']}/{tok_a['recorded_calls']}"
    lines.extend(
        [
            "",
            "## 3. 耗时拆解（隔离单用户并发排队等待）",
            "",
            (
                f"- **整批总墙钟耗时（Makespan）**：`{makespan_str}`"
                f"（未启动执行数：`{summary['unstarted_attempts']}`）"
            ),
            "",
            _md_row("耗时维度", "样本数", "均值", "P50", "P95", "最大值"),
            "|---|---:|---:|---:|---:|---:|",
            _dist_cells("队列排队耗时 (`started_at - created_at`)", lat["queue_seconds"], "s"),
            _dist_cells(
                "**Attempt 执行墙钟耗时** (`finished_at - started_at`)",
                lat["execution_wall_seconds"],
                "s",
            ),
            _dist_cells("提交至完成端到端耗时", lat["end_to_end_seconds"], "s"),
            _dist_cells("单次调用 Redis 等牌 (`wait_ms`)", lat["model_wait_ms"], "ms"),
            _dist_cells("单次模型 HTTP 耗时 (`duration_ms`)", lat["model_http_ms"], "ms"),
            _dist_cells("流式首字延迟 TTFT (`first_token_ms`)", lat["ttft_ms"], "ms"),
            "",
            "## 4. 工具步数、Token 账本与多层容错计数",
            "",
            (
                f"- **每题工具步数**：均值 `{_fmt_num(steps['mean'])}`"
                f" · P50 `{_fmt_num(steps['p50'])}` · P95 `{_fmt_num(steps['p95'])}`"
            ),
            (
                f"- **Harness 主循环 Token**：输入 `{tok_h['prompt_tokens']:,}`"
                f" + 输出 `{tok_h['completion_tokens']:,}` = `{tok_h['total_tokens']:,}`"
                f"（题均 `{_fmt_num(tok_h['mean_total_per_submitted_task'])}`，"
                f"已记录调用 Token 覆盖率 `{h_cov}` = `{_fmt_pct(tok_h['coverage'])}`）"
            ),
            (
                f"- **全链路 Token（理解 + 主循环 + 撰写 + 同模型重试）**："
                f"输入 `{tok_a['prompt_tokens']:,}` + 输出 `{tok_a['completion_tokens']:,}`"
                f" = `{tok_a['total_tokens']:,}`"
                f"（题均 `{_fmt_num(tok_a['mean_total_per_submitted_task'])}`，"
                f"已记录调用 Token 覆盖率 `{a_cov}` = `{_fmt_pct(tok_a['coverage'])}`）"
            ),
            (
                f"- **各层容错与异常计数**：HTTP 退避重试 `{retries['http_retries']}` 次"
                f" · 单轮断流/超时重做 `{retries['turn_retries']}` 次"
                f" · Attempt 自动重试 `{retries['attempt_auto_retries']}` 题"
                f" · Worker 崩溃接管 `{retries['worker_takeovers']}` 次"
                f" · 失败模型调用 `{retries['failed_llm_calls']}` 笔"
                f" · 触发停止条件 `{summary['violated_count']}` 题"
                f" · 放弃作答 `{summary['escalated_count']}` 题"
            ),
            "",
        ]
    )
    return "\n".join(lines)


def _acc_cell(item: Mapping[str, Any]) -> str:
    return f"`{item['correct']} / {item['total']}` ({_fmt_pct(item['rate'])})"


def _p50_p95_cell(dist: Mapping[str, Any], unit: str) -> str:
    return f"`{_fmt_num(dist['p50'], unit)}` / `{_fmt_num(dist['p95'], unit)}`"


def _tok_cell(tok: Mapping[str, Any]) -> str:
    return f"`{_fmt_num(tok['mean_total_per_submitted_task'])}` ({_fmt_pct(tok['coverage'])})"


def _retry_cell(r: Mapping[str, Any]) -> str:
    return f"`{r['http_retries']}` / `{r['turn_retries']}` / `{r['attempt_auto_retries']}`"


def format_comparison_markdown(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
) -> str:
    """生成双模型或同模型双协议同链路评测对比 Markdown 表。"""
    m_l, m_r = str(left["model"]), str(right["model"])
    if m_l == m_r:
        tag_l = str(left.get("tag") or "left")
        tag_r = str(right.get("tag") or "right")
        if tag_l != tag_r:
            m_l = f"{m_l} ({tag_l})"
            m_r = f"{m_r} ({tag_r})"
    a_l, a_r = left["accuracy"], right["accuracy"]
    l_l, l_r = left["latency"], right["latency"]
    t_l, t_r = left["tokens"], right["tokens"]
    r_l, r_r = left["retries"], right["retries"]
    s_l, s_r = left["steps"], right["steps"]

    lines = [
        f"# 双模型同链路评测对比：`{m_l}` vs `{m_r}`",
        "",
        (
            "> 注：Token 用量与部署承载方式分开列出（商用/校园网关按 Token 配额计费"
            " vs 实验室本地显卡自托管推理，不强行折算虚拟金额）。"
        ),
        "",
        _md_row("指标维度", f"`{m_l}`", f"`{m_r}`"),
        "|---|---:|---:|",
        _md_row(
            "首次执行准确率（Attempt #1）",
            _acc_cell(a_l["first_attempt"]),
            _acc_cell(a_r["first_attempt"]),
        ),
        _md_row(
            "标准自动容错准确率（同模型）",
            _acc_cell(a_l["standard_auto"]),
            _acc_cell(a_r["standard_auto"]),
        ),
        _md_row(
            "Attempt 执行墙钟耗时 P50 / P95",
            _p50_p95_cell(l_l["execution_wall_seconds"], "s"),
            _p50_p95_cell(l_r["execution_wall_seconds"], "s"),
        ),
        _md_row(
            "流式首字延迟 TTFT P50 / P95",
            _p50_p95_cell(l_l["ttft_ms"], "ms"),
            _p50_p95_cell(l_r["ttft_ms"], "ms"),
        ),
        _md_row(
            "单次模型 HTTP 耗时 P50 / P95",
            _p50_p95_cell(l_l["model_http_ms"], "ms"),
            _p50_p95_cell(l_r["model_http_ms"], "ms"),
        ),
        _md_row(
            "整批总墙钟耗时（Makespan）",
            f"`{_fmt_num(l_l['batch_makespan_seconds'], 's')}`",
            f"`{_fmt_num(l_r['batch_makespan_seconds'], 's')}`",
        ),
        _md_row(
            "每题工具步数（均值 / P50）",
            f"`{_fmt_num(s_l['mean'])}` / `{_fmt_num(s_l['p50'])}`",
            f"`{_fmt_num(s_r['mean'])}` / `{_fmt_num(s_r['p50'])}`",
        ),
        _md_row(
            "Harness 题均总 Token（覆盖率）",
            _tok_cell(t_l["harness"]),
            _tok_cell(t_r["harness"]),
        ),
        _md_row(
            "全链路题均总 Token（覆盖率）",
            _tok_cell(t_l["all_stages"]),
            _tok_cell(t_r["all_stages"]),
        ),
        _md_row("HTTP 重试 / 单轮重做 / Attempt 重试", _retry_cell(r_l), _retry_cell(r_r)),
        "",
        "### 分题型对比（标准自动容错：正确数 / 题数）",
        "",
        _md_row("题型", f"`{m_l}`", f"`{m_r}`"),
        "|---|---:|---:|",
    ]
    all_fmts = list(dict.fromkeys([*left["by_format"].keys(), *right["by_format"].keys()]))
    for fmt in all_fmts:
        fl = left["by_format"].get(fmt, {"auto_correct": 0, "total": 0})
        fr = right["by_format"].get(fmt, {"auto_correct": 0, "total": 0})
        lines.append(
            _md_row(
                f"`{fmt}`",
                f"`{fl['auto_correct']} / {fl['total']}`",
                f"`{fr['auto_correct']} / {fr['total']}`",
            )
        )
    lines.append("")
    return "\n".join(lines)
