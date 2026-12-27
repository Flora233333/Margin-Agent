"""E80 同链路批量评测回放脚本（M5-4）。

和真实浏览器用户走完全同一套异步队列与治理链路：
    POST /auth/login -> POST /runs (Origin + Cookie + Idempotency-Key + model)
    -> Outbox -> Dispatcher -> RabbitMQ -> Celery Worker -> PostgreSQL

用法示例：
    1. 跑全量 E80（密码读环境变量 MARGIN_EVAL_PASSWORD 或终端交互输入，不走命令行参数防泄露）：
       conda run -n margin --no-capture-output python scripts/eval_replay.py \
           --tag m5_e80 --model DeepSeek --username eval_bot
    2. 中断后续跑同一批次（默认复用终态题、等待在途题；加 --retry-failed 对失败题调 regenerate）：
       conda run -n margin --no-capture-output python scripts/eval_replay.py \
           --tag m5_e80 --model DeepSeek --username eval_bot
    3. 生成双模型对比报告（离线读取两份 summary.json）：
       conda run -n margin --no-capture-output python scripts/eval_replay.py \
           --compare .cache/eval/m5_e80_DeepSeek .cache/eval/m5_e80_C3
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from margin.assembly import LOCAL_SAMPLING, harness_version_of
from margin.eval import (
    format_comparison_markdown,
    format_eval_markdown,
    load_e80_tasks,
    summarize_eval_batch,
)
from margin.settings import get_settings

TERMINAL_STATUSES = {"completed", "failed", "cancelled"}
DEFAULT_E1_PATH = Path("../finetune/eval/sets/h1.1.0-rc/E1.jsonl")
DEFAULT_REFS_PATH = Path(".cache/e80_20261004/scoring_references.jsonl")


def _read_password() -> str:
    env_pwd = os.environ.get("MARGIN_EVAL_PASSWORD")
    if env_pwd:
        return env_pwd
    if sys.stdin.isatty():
        return getpass.getpass("评测账号密码：")
    return sys.stdin.readline().rstrip("\r\n")


def _git_head_short() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], text=True, encoding="utf-8"
        ).strip()
    except Exception:
        return "unknown"


def _post_with_quota_wait(
    client: httpx.Client,
    url: str,
    *,
    deadline: float,
    json_body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    """遇到 429 配额或登录限流且带合理 Retry-After 时自动等待后重试（受整批 --timeout 约束）。"""
    while True:
        if time.monotonic() >= deadline:
            raise TimeoutError(f"提交 {url} 期间等待 429 配额恢复超过整批超时上限")
        resp = client.post(url, json=json_body, headers=headers)
        if resp.status_code != 429:
            resp.raise_for_status()
            return resp
        retry_after = int(resp.headers.get("Retry-After", "5"))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"提交 {url} 期间等待 429 配额恢复超过整批超时上限")
        wait_secs = min(float(max(1, min(retry_after + 1, 300))), remaining)
        print(f"[配额等待] {url} 返回 429，等待 {wait_secs:.1f}s 后继续...", flush=True)
        time.sleep(wait_secs)


def _load_summary_file(target: Path) -> dict[str, Any]:
    path = target / "summary.json" if target.is_dir() else target
    return json.loads(path.read_text(encoding="utf-8"))


def run_compare(left_path: Path, right_path: Path, out_path: Path | None) -> None:
    left = _load_summary_file(left_path)
    right = _load_summary_file(right_path)
    left_ids = {r["task_id"] for r in left.get("per_task") or []}
    right_ids = {r["task_id"] for r in right.get("per_task") or []}
    if left_ids != right_ids:
        msg = f"两份报告题集不一致，拒绝直接对比（左 {len(left_ids)} 题 vs 右 {len(right_ids)} 题）"
        sys.exit(msg)
    md = format_comparison_markdown(left, right)
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(md, encoding="utf-8")
        print(f"[已保存对比报告] {out_path}", flush=True)
    print(md)


def replay_batch(
    args: argparse.Namespace, *, transport: httpx.BaseTransport | None = None
) -> dict[str, Any]:
    tasks = load_e80_tasks(args.e1_path, args.refs_path)
    if args.task_ids:
        wanted = {t.strip() for t in args.task_ids.split(",") if t.strip()}
        tasks = [t for t in tasks if t["task_id"] in wanted]
    if args.limit is not None:
        tasks = tasks[: args.limit]
    if not tasks:
        sys.exit("筛选后没有待评测的题目")

    out_dir: Path = args.out_dir or (Path(".cache/eval") / f"{args.tag}_{args.model}")
    runs_dir = out_dir / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)

    password = _read_password()
    if not password:
        sys.exit("未提供评测账号密码（可设环境变量 MARGIN_EVAL_PASSWORD 或交互输入）")

    settings = get_settings()
    is_local = args.model in settings.local_models
    sampling_desc = LOCAL_SAMPLING if is_local else {"mode": "gateway_default", "max_tokens": 8192}
    host_commit = _git_head_short()

    batch_started = time.monotonic()
    deadline = batch_started + args.timeout
    with httpx.Client(
        base_url=args.base_url,
        headers={"Origin": args.origin},
        timeout=httpx.Timeout(30.0, connect=10.0),
        transport=transport,
    ) as client:
        login_resp = client.post(
            "/auth/login", json={"username": args.username, "password": password}
        )
        login_resp.raise_for_status()
        print(
            f"[已登录] 用户={args.username} · 模型={args.model}"
            f" · 题数={len(tasks)} · 输出={out_dir}",
            flush=True,
        )

        # 1) 按幂等键 eval:<tag>:<model>:<task_id> 提交或恢复题目（绝不传入离线裁判字段 given_docs）
        run_ids: dict[str, int] = {}
        for task in tasks:
            tid = task["task_id"]
            idem_key = f"eval:{args.tag}:{args.model}:{tid}"
            body = {
                "question": task["question"],
                "options": task["options"],
                "answer_format": task["answer_format"],
                "require_citation": False,
                "model": args.model,
            }
            resp = _post_with_quota_wait(
                client,
                "/runs",
                deadline=deadline,
                json_body=body,
                headers={"Idempotency-Key": idem_key},
            )
            run_ids[tid] = int(resp.json()["run_id"])

        # 2) 检查当前各题状态：仅在显式传 --retry-failed 时对已处于 failed 终态的旧题触发 regenerate
        pending_tasks: set[str] = set()
        settled_runs: dict[str, dict[str, Any]] = {}
        for task in tasks:
            tid = task["task_id"]
            rid = run_ids[tid]
            slim_resp = client.get(f"/runs/{rid}", params={"include_steps": "false"})
            slim_resp.raise_for_status()
            slim = slim_resp.json()
            status = slim["status"]
            if status == "failed" and args.retry_failed:
                _post_with_quota_wait(client, f"/runs/{rid}/regenerate", deadline=deadline)
                print(f"[补跑失败题] {tid} (run_id={rid}) -> regenerate", flush=True)
                pending_tasks.add(tid)
            elif status in TERMINAL_STATUSES:
                full_resp = client.get(f"/runs/{rid}")
                full_resp.raise_for_status()
                detail = full_resp.json()
                settled_runs[tid] = detail
                (runs_dir / f"{tid}.json").write_text(
                    json.dumps(detail, ensure_ascii=False, indent=2), encoding="utf-8"
                )
            else:
                pending_tasks.add(tid)

        print(
            f"[入队完成] 已复用终态 {len(settled_runs)} 题，待执行/执行中 {len(pending_tasks)} 题",
            flush=True,
        )

        # 3) 轻量轮询（?include_steps=false），单题一进入终态就拉一次完整详情落盘
        while pending_tasks:
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"等待批量评测完成超过 {args.timeout}s，剩余未完成：{sorted(pending_tasks)}"
                )
            progressed = False
            for tid in list(pending_tasks):
                rid = run_ids[tid]
                slim_resp = client.get(f"/runs/{rid}", params={"include_steps": "false"})
                slim_resp.raise_for_status()
                status = slim_resp.json()["status"]
                if status in TERMINAL_STATUSES:
                    full_resp = client.get(f"/runs/{rid}")
                    full_resp.raise_for_status()
                    detail = full_resp.json()
                    settled_runs[tid] = detail
                    (runs_dir / f"{tid}.json").write_text(
                        json.dumps(detail, ensure_ascii=False, indent=2), encoding="utf-8"
                    )
                    pending_tasks.remove(tid)
                    progressed = True
                    print(
                        f"[{len(settled_runs)}/{len(tasks)}] {tid} (run_id={rid}) -> {status}",
                        flush=True,
                    )
            if pending_tasks and not progressed:
                time.sleep(args.poll_interval)

        replay_elapsed = round(time.monotonic() - batch_started, 2)

        # 4) 整批结束后短暂等待并统一刷新一次账本，兜住失败/取消时后台理解线程迟到写入的 llm_calls
        time.sleep(args.final_refresh_wait)
        for task in tasks:
            tid = task["task_id"]
            rid = run_ids[tid]
            full_resp = client.get(f"/runs/{rid}")
            full_resp.raise_for_status()
            detail = full_resp.json()
            settled_runs[tid] = detail
            (runs_dir / f"{tid}.json").write_text(
                json.dumps(detail, ensure_ascii=False, indent=2), encoding="utf-8"
            )

    observed_at = datetime.now(UTC).isoformat()
    metadata = {
        "host_git_commit": host_commit,
        "worker_git_commit": args.worker_commit or host_commit,
        "harness_version": args.harness_version or harness_version_of(settings, args.model),
        "sampling": json.dumps(sampling_desc, ensure_ascii=False),
        "replay_elapsed_seconds": replay_elapsed,
        "observed_at": observed_at,
    }
    summary = summarize_eval_batch(
        tasks,
        settled_runs,
        target_model=args.model,
        tag=args.tag,
        batch_makespan_seconds=replay_elapsed,
        metadata=metadata,
    )
    report_md = format_eval_markdown(summary)
    (out_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out_dir / "report.md").write_text(report_md, encoding="utf-8")
    print(f"\n[完成] 汇总已写入 {out_dir / 'summary.json'} 与 {out_dir / 'report.md'}\n")
    print(report_md)
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="E80 同链路批量评测回放与双模型对比报告")
    parser.add_argument(
        "--compare",
        nargs=2,
        metavar=("LEFT", "RIGHT"),
        type=Path,
        help="离线读取两个输出目录（或 summary.json）生成双模型对比 Markdown",
    )
    parser.add_argument("--out", type=Path, default=None, help="--compare 报告输出路径")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000", help="FastAPI 服务地址")
    parser.add_argument(
        "--origin", default="http://localhost:5173", help="POST 请求携带的允许 Origin 头"
    )
    parser.add_argument("--username", default="dev", help="专用评测登录账号")
    parser.add_argument(
        "--tag", default="", help="实验批次标签（组成幂等键 eval:<tag>:<model>:<id>）"
    )
    parser.add_argument("--model", default="", help="要评测的白名单模型名（如 DeepSeek 或 C3）")
    parser.add_argument(
        "--e1-path", type=Path, default=DEFAULT_E1_PATH, help="E1.jsonl 题目快照路径"
    )
    parser.add_argument(
        "--refs-path",
        type=Path,
        default=DEFAULT_REFS_PATH,
        help="E80 scoring_references.jsonl 路径",
    )
    parser.add_argument("--limit", type=int, default=None, help="只取前 N 题（冒烟验证用）")
    parser.add_argument("--task-ids", default="", help="只跑指定逗号分隔的 task_id 子集")
    parser.add_argument(
        "--retry-failed",
        action="store_true",
        help="续跑时对已处于 failed 终态的题目调用 regenerate 重新执行（默认保留原失败结果）",
    )
    parser.add_argument("--poll-interval", type=float, default=3.0, help="轮询未完成题目的秒数间隔")
    parser.add_argument(
        "--final-refresh-wait",
        type=float,
        default=0.6,
        help="全部进入终态后统一刷新迟到账本前的等待秒数",
    )
    parser.add_argument("--timeout", type=float, default=14400.0, help="整批最长等待秒数")
    parser.add_argument("--worker-commit", default="", help="容器内实际运行的 Worker Git commit")
    parser.add_argument(
        "--harness-version",
        choices=("", "rc6c", "rc6c_v2", "multi_tool"),
        default="",
        help=(
            "记录容器实际运行的协议版本（rc6c 或 rc6c_v2，仅写元数据；"
            "同模型切协议回放须换用不同 --tag 防幂等键复用旧结果）"
        ),
    )
    parser.add_argument("--out-dir", type=Path, default=None, help="结果输出目录")
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    if args.compare:
        run_compare(args.compare[0], args.compare[1], args.out)
        return
    if not args.tag or not args.model:
        parser.error("在线回放模式必须同时指定 --tag 和 --model")
    replay_batch(args)


if __name__ == "__main__":
    main()
