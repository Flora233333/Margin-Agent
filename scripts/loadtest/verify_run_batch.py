"""压测批次业务账本核验器与 SSE 帧解析工具（M6-3）。

为什么要把数据库核验独立放在跑完之后，而不是塞进 Locust 协程里：
  1. Locust 基于 gevent 协程，请求循环里混跑同步 SQL 会阻塞发压进程，扭曲客户端延迟；
  2. HTTP 200 / status='completed' 不等于有效交付（例如触发 violation 停止时 status 也是
     completed 但 final 为空；撰写报错时 written.error 非空属于降级交付）。
  跑完一批压测后，用本模块直接核对 PG 业务与账本全表，按四类结果（valid / degraded / invalid /
  cancelled）出账，同时检查断点清空、Outbox 结清与事件连续编号等硬性不变量。
"""

from __future__ import annotations

import argparse
import csv
import json
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from margin.db import get_engine
from margin.models import Attempt, Event, LLMCall, Outbox, Run, Step


@dataclass
class SseFrame:
    """一条完整的 SSE 事件帧（按空行边界切分，避免半包 JSON 解析出错）。"""

    event: str
    data: dict[str, Any]
    event_id: int | None = None


def iter_sse_frames(lines: Iterable[str | bytes]) -> Iterator[SseFrame]:
    """按 SSE 标准空行边界组装完整事件帧（兼容 bytes 与 str 行迭代器）。"""
    event_name = "message"
    event_id: int | None = None
    data_lines: list[str] = []

    def flush() -> SseFrame | None:
        nonlocal event_name, event_id, data_lines
        if not data_lines and event_name == "message" and event_id is None:
            return None
        raw = "\n".join(data_lines).strip()
        payload = json.loads(raw) if raw else {}
        frame = SseFrame(event=event_name, data=payload, event_id=event_id)
        event_name = "message"
        event_id = None
        data_lines = []
        return frame

    for raw_line in lines:
        line = raw_line.decode("utf-8") if isinstance(raw_line, bytes) else raw_line
        line = line.rstrip("\r\n")
        if not line:
            built = flush()
            if built is not None:
                yield built
            continue
        if line.startswith(":"):
            continue
        if line.startswith("id:"):
            val = line.removeprefix("id:").strip()
            event_id = int(val) if val.isdigit() else None
        elif line.startswith("event:"):
            event_name = line.removeprefix("event:").strip()
        elif line.startswith("data:"):
            data_lines.append(line.removeprefix("data:").strip())
    # 按 WHATWG SSE 标准：连接 EOF 时若末尾残帧尚未遇到空行结束符，必须丢弃而非强制 flush


def is_terminal_sse_frame(frame: SseFrame) -> tuple[bool, str | None]:
    """判断一条 SSE 帧是否代表整个执行链真正结束。

    关键细节：L3 整题自动重试时，第一次失败发出的 attempt_failed 会携带 {"will_retry": true}，
    随后同一条流会继续推送新 retry attempt 的 attempt_queued -> attempt_started...
    因此遇到 will_retry=true 绝不能提前断流判死，必须继续读到最终的 finished / failed / cancelled。
    """
    if frame.event == "attempt_finished":
        return True, "completed"
    if frame.event == "attempt_cancelled":
        return True, "cancelled"
    if frame.event == "attempt_failed":
        if frame.data.get("will_retry"):
            return False, None
        return True, "failed"
    return False, None


def is_first_output_frame(frame: SseFrame) -> bool:
    """判断是否为模型/Worker 产出的首个思考、正文或步骤（排除排队期 attempt_queued / waiting）。"""
    if frame.event == "delta":
        kind = frame.data.get("kind")
        return kind in ("reasoning", "answer") and bool(frame.data.get("text"))
    return frame.event in ("step", "answer_written")


@dataclass
class RunAuditRow:
    run_id: int
    owner_id: int
    run_status: str
    attempt_count: int
    terminal_attempt_no: int
    terminal_model: str
    terminal_status: str
    outcome: str  # valid / degraded / invalid / cancelled
    reason: str
    step_count: int
    grounded_cites: int
    llm_call_count: int
    l1_http_retries: int
    l2_turn_retries: int
    l3_retried: bool
    takeover_epochs: int
    invariant_errors: list[str] = field(default_factory=list)


def classify_run_records(
    *,
    run_id: int,
    owner_id: int,
    run_status: str,
    attempts: list[dict[str, Any]],
    steps_by_attempt: dict[int, list[dict[str, Any]]],
    calls_by_attempt: dict[int, list[dict[str, Any]]],
    outbox_by_attempt: dict[int, list[dict[str, Any]]],
    events: list[dict[str, Any]],
    require_grounded_cite: bool = True,
) -> RunAuditRow:
    """纯函数分类器：对单道题的数据库记录执行四分类交付判定与账本不变量检查（方便直接单测）。"""
    inv_errors: list[str] = []
    if not attempts:
        return RunAuditRow(
            run_id=run_id,
            owner_id=owner_id,
            run_status=run_status,
            attempt_count=0,
            terminal_attempt_no=0,
            terminal_model="",
            terminal_status="missing",
            outcome="invalid",
            reason="no_attempts",
            step_count=0,
            grounded_cites=0,
            llm_call_count=0,
            l1_http_retries=0,
            l2_turn_retries=0,
            l3_retried=False,
            takeover_epochs=0,
            invariant_errors=["run 下没有任何 attempt 记录"],
        )

    seqs = [int(ev["seq"]) for ev in events]
    if not events:
        inv_errors.append("events 事件账本为空")
    elif seqs != list(range(1, len(seqs) + 1)):
        inv_errors.append(f"events.seq 不连续：{seqs[:10]}")

    att_nos = [int(a["attempt_no"]) for a in attempts]
    if att_nos != list(range(1, len(attempts) + 1)):
        inv_errors.append(f"attempts.attempt_no 不连续：{att_nos}")
    for prior in attempts[:-1]:
        if str(prior["status"]) not in ("failed", "cancelled", "completed"):
            inv_errors.append(
                f"前序 attempt {prior['id']} 未收口（status={prior['status']}）"
            )

    last = attempts[-1]
    att_id = int(last["id"])
    steps = steps_by_attempt.get(att_id, [])

    # 只统计当前 run 下各 attempt（含 L3 自动重试前的失败轮次）的调用账本，绝不跨 run 串账
    all_calls: list[dict[str, Any]] = []
    for att in attempts:
        aid = int(att["id"])
        all_calls.extend(calls_by_attempt.get(aid, []))
        att_step_nos = [int(st["step_no"]) for st in steps_by_attempt.get(aid, [])]
        if len(att_step_nos) != len(set(att_step_nos)):
            inv_errors.append(f"attempt {aid} steps.step_no 存在重复：{att_step_nos}")

    l1_retries = sum(1 for c in all_calls if int(c.get("http_retry") or 0) > 0)
    l2_retries = sum(
        1
        for c in all_calls
        if int(c.get("turn_retry") or 0) > 0 and int(c.get("http_retry") or 0) == 0
    )
    l3_retried = any(str(a.get("trigger")) == "retry" for a in attempts)
    takeovers = sum(
        1
        for ev in events
        if ev.get("type") == "attempt_started"
        and int((ev.get("payload") or {}).get("epoch") or 0) > 1
    )

    # 已收口终态的 attempt 必须存在 outbox，且不应残留 checkpoint 或未结清的 pending/sent outbox
    for att in attempts:
        aid = int(att["id"])
        st = str(att["status"])
        if st in ("completed", "failed", "cancelled"):
            if att.get("checkpoint") is not None:
                inv_errors.append(f"attempt {aid} 已结束但 checkpoint 未清空")
            obs = outbox_by_attempt.get(aid, [])
            if not obs:
                inv_errors.append(f"attempt {aid} 缺少 outbox 记录")
            lingering = [ob["status"] for ob in obs if ob["status"] in ("pending", "sent")]
            if lingering:
                inv_errors.append(f"attempt {aid} 已结束但 outbox 残留 {lingering}")

    grounded_cites = sum(
        1
        for st in steps
        if st.get("tool_name") == "cite"
        and bool((st.get("result") or {}).get("ok"))
        and bool(((st.get("result") or {}).get("data") or {}).get("grounded"))
    )

    term_status = str(last["status"])
    if run_status in ("completed", "failed", "cancelled") and term_status != run_status:
        inv_errors.append(f"run.status={run_status} 与终轮 attempt.status={term_status} 不一致")
    violation = last.get("violation")
    final = last.get("final")
    expected_terminal_event = {
        "completed": "attempt_finished",
        "failed": "attempt_failed",
        "cancelled": "attempt_cancelled",
    }.get(term_status)
    if expected_terminal_event and events:
        tail_ev = events[-1]
        if tail_ev.get("type") != expected_terminal_event:
            inv_errors.append(f"末尾事件 {tail_ev.get('type')} 与终态 {term_status} 不匹配")
        tail_aid = (tail_ev.get("payload") or {}).get("attempt_id")
        if tail_aid != att_id:
            inv_errors.append(f"末尾事件 payload.attempt_id={tail_aid} 与终轮 {att_id} 不匹配")

    if run_status == "cancelled" and term_status == "cancelled":
        outcome, reason = "cancelled", "user_cancelled"
    elif run_status != "completed" or term_status != "completed":
        err_code = str(last.get("error") or term_status)
        outcome, reason = "invalid", f"status_{err_code}"
    elif violation is not None:
        outcome, reason = "invalid", f"violation_{violation}"
    elif not isinstance(final, dict) or final.get("name") != "finalize":
        fname = final.get("name") if isinstance(final, dict) else "none"
        outcome, reason = "invalid", f"non_finalize_{fname}"
    elif not (final.get("submitted") or []):
        outcome, reason = "invalid", "empty_submitted_answer"
    elif require_grounded_cite and grounded_cites < 1:
        outcome, reason = "invalid", "missing_grounded_citation"
    else:
        has_finalize_step = any(
            st.get("tool_name") == "finalize" and bool((st.get("result") or {}).get("ok", True))
            for st in steps
        )
        if not has_finalize_step:
            inv_errors.append(f"attempt {att_id} 缺少成功的 finalize 步骤")
        has_answer_written = any(
            ev.get("type") == "answer_written"
            and (ev.get("payload") or {}).get("attempt_id") == att_id
            for ev in events
        )
        if not has_answer_written:
            inv_errors.append(f"attempt {att_id} 缺少对应的 answer_written 事件")

        written = final.get("written")
        if isinstance(written, dict) and written.get("error"):
            outcome, reason = "degraded", f"compose_error_{written['error']}"
        elif not isinstance(written, dict) or not str(written.get("text") or "").strip():
            outcome, reason = "invalid", "missing_composed_text"
        else:
            att_calls = calls_by_attempt.get(att_id, [])
            if not any(c.get("status") == "ok" for c in att_calls):
                inv_errors.append(f"attempt {att_id} 正常完成但无成功的 llm_calls 记录")
            outcome, reason = "valid", "ok"

    if inv_errors and outcome in ("valid", "degraded"):
        outcome, reason = "invalid", "ledger_invariant_failed"

    return RunAuditRow(
        run_id=run_id,
        owner_id=owner_id,
        run_status=run_status,
        attempt_count=len(attempts),
        terminal_attempt_no=int(last["attempt_no"]),
        terminal_model=str(last["model"]),
        terminal_status=term_status,
        outcome=outcome,
        reason=reason,
        step_count=len(steps),
        grounded_cites=grounded_cites,
        llm_call_count=len(all_calls),
        l1_http_retries=l1_retries,
        l2_turn_retries=l2_retries,
        l3_retried=l3_retried,
        takeover_epochs=takeovers,
        invariant_errors=inv_errors,
    )


def verify_runs_in_db(
    engine: Engine,
    run_ids: list[int],
    *,
    require_grounded_cite: bool = True,
) -> dict[str, Any]:
    """批量从 PostgreSQL 拉取指定 run_ids 的全表账本并汇总四分类交付报表。"""
    unique_ids = sorted(set(run_ids))
    if not unique_ids:
        return {"total_runs": 0, "counts": {}, "invariant_violations": 0, "rows": []}

    with Session(engine) as session:
        run_rows = {
            r.id: r
            for r in session.scalars(select(Run).where(Run.id.in_(unique_ids))).all()
        }
        attempt_rows = session.scalars(
            select(Attempt)
            .where(Attempt.run_id.in_(unique_ids))
            .order_by(Attempt.run_id.asc(), Attempt.attempt_no.asc())
        ).all()
        attempt_ids = [a.id for a in attempt_rows]

        step_rows = (
            session.scalars(
                select(Step)
                .where(Step.attempt_id.in_(attempt_ids))
                .order_by(Step.attempt_id.asc(), Step.step_no.asc())
            ).all()
            if attempt_ids
            else []
        )
        call_rows = (
            session.scalars(
                select(LLMCall)
                .where(LLMCall.attempt_id.in_(attempt_ids))
                .order_by(LLMCall.started_at.asc(), LLMCall.id.asc())
            ).all()
            if attempt_ids
            else []
        )
        outbox_rows = (
            session.scalars(select(Outbox).where(Outbox.attempt_id.in_(attempt_ids))).all()
            if attempt_ids
            else []
        )
        event_rows = session.scalars(
            select(Event)
            .where(Event.run_id.in_(unique_ids))
            .order_by(Event.run_id.asc(), Event.seq.asc())
        ).all()

    attempts_by_run: dict[int, list[dict[str, Any]]] = {rid: [] for rid in unique_ids}
    for a in attempt_rows:
        attempts_by_run[a.run_id].append(
            {
                "id": a.id,
                "attempt_no": a.attempt_no,
                "trigger": a.trigger,
                "model": a.model,
                "status": a.status,
                "checkpoint": a.checkpoint,
                "final": a.final,
                "violation": a.violation,
                "error": a.error,
            }
        )

    steps_by_att: dict[int, list[dict[str, Any]]] = {}
    for st in step_rows:
        steps_by_att.setdefault(st.attempt_id, []).append(
            {"step_no": st.step_no, "tool_name": st.tool_name, "result": st.result}
        )

    calls_by_att: dict[int, list[dict[str, Any]]] = {}
    for c in call_rows:
        calls_by_att.setdefault(c.attempt_id, []).append(
            {
                "lease_epoch": c.lease_epoch,
                "purpose": c.purpose,
                "step_no": c.step_no,
                "turn_retry": c.turn_retry,
                "http_retry": c.http_retry,
                "model": c.model,
                "status": c.status,
            }
        )

    outbox_by_att: dict[int, list[dict[str, Any]]] = {}
    for ob in outbox_rows:
        outbox_by_att.setdefault(ob.attempt_id, []).append({"status": ob.status})

    events_by_run: dict[int, list[dict[str, Any]]] = {rid: [] for rid in unique_ids}
    for ev in event_rows:
        events_by_run[ev.run_id].append(
            {"seq": ev.seq, "type": ev.type, "payload": ev.payload}
        )

    audited: list[RunAuditRow] = []
    for rid in unique_ids:
        r = run_rows.get(rid)
        if r is None:
            audited.append(
                RunAuditRow(
                    run_id=rid,
                    owner_id=0,
                    run_status="missing",
                    attempt_count=0,
                    terminal_attempt_no=0,
                    terminal_model="",
                    terminal_status="missing",
                    outcome="invalid",
                    reason="run_not_found",
                    step_count=0,
                    grounded_cites=0,
                    llm_call_count=0,
                    l1_http_retries=0,
                    l2_turn_retries=0,
                    l3_retried=False,
                    takeover_epochs=0,
                    invariant_errors=[f"run {rid} 不在数据库中"],
                )
            )
            continue
        audited.append(
            classify_run_records(
                run_id=r.id,
                owner_id=r.owner_id,
                run_status=r.status,
                attempts=attempts_by_run[rid],
                steps_by_attempt=steps_by_att,
                calls_by_attempt=calls_by_att,
                outbox_by_attempt=outbox_by_att,
                events=events_by_run[rid],
                require_grounded_cite=require_grounded_cite,
            )
        )

    counts = {"valid": 0, "degraded": 0, "invalid": 0, "cancelled": 0}
    for row in audited:
        counts[row.outcome] = counts.get(row.outcome, 0) + 1
    non_cancelled = max(1, len(audited) - counts["cancelled"])
    inv_violations = sum(1 for row in audited if row.invariant_errors)

    l3_traces: dict[str, list[dict[str, Any]]] = {}
    for row in audited:
        if row.l3_retried:
            trace_items: list[dict[str, Any]] = []
            for att in attempts_by_run.get(row.run_id, []):
                for c in calls_by_att.get(int(att["id"]), []):
                    trace_items.append(
                        {
                            "attempt_no": att["attempt_no"],
                            "attempt_status": att["status"],
                            "attempt_error": att["error"],
                            **c,
                        }
                    )
            l3_traces[str(row.run_id)] = trace_items

    return {
        "total_runs": len(audited),
        "counts": counts,
        "valid_delivery_rate": round(counts["valid"] / non_cancelled, 4),
        "effective_or_degraded_rate": round(
            (counts["valid"] + counts["degraded"]) / non_cancelled, 4
        ),
        "invariant_violations": inv_violations,
        "defense_totals": {
            "l1_http_retries": sum(r.l1_http_retries for r in audited),
            "l2_turn_retries": sum(r.l2_turn_retries for r in audited),
            "l3_retried_runs": sum(1 for r in audited if r.l3_retried),
            "l4_takeover_epochs": sum(r.takeover_epochs for r in audited),
        },
        "l3_call_traces": l3_traces,
        "rows": [asdict(r) for r in audited],
    }


def write_audit_outputs(report: dict[str, Any], out_prefix: Path) -> None:
    out_prefix.parent.mkdir(parents=True, exist_ok=True)
    out_prefix.with_suffix(".json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    rows = report.get("rows") or []
    csv_path = out_prefix.with_suffix(".csv")
    fieldnames = [
        "run_id",
        "owner_id",
        "run_status",
        "attempt_count",
        "terminal_attempt_no",
        "terminal_model",
        "terminal_status",
        "outcome",
        "reason",
        "step_count",
        "grounded_cites",
        "llm_call_count",
        "l1_http_retries",
        "l2_turn_retries",
        "l3_retried",
        "takeover_epochs",
        "invariant_errors",
    ]
    with csv_path.open("w", encoding="utf-8", newline="") as fp:
        writer = csv.DictWriter(fp, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {
                    **row,
                    "invariant_errors": "; ".join(row.get("invariant_errors") or []),
                }
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="核验一批压测 run_id 的 PG 账本与四分类交付结果")
    parser.add_argument(
        "--runs-file", type=Path, required=True, help="每行一个 run_id 的文本或 JSON"
    )
    parser.add_argument("--out-prefix", type=Path, required=True, help="输出报表路径前缀")
    args = parser.parse_args()

    raw = args.runs_file.read_text(encoding="utf-8").strip()
    if raw.startswith("["):
        run_ids = [int(x) for x in json.loads(raw)]
    else:
        run_ids = [int(line.strip()) for line in raw.splitlines() if line.strip()]

    report = verify_runs_in_db(get_engine(), run_ids)
    write_audit_outputs(report, args.out_prefix)
    print(
        json.dumps(
            {k: v for k, v in report.items() if k != "rows"},
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
