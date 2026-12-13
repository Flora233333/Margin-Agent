"""M6 并发压测与多租户治理实验编排器（种子账号、单进程预热、L1a/L1b/L2/L3b 自动化采集与清理）。

注意密钥与账号卫生（AGENTS.md & STATUS.md）：
  - 压测临时账号密码只在运行时由环境变量 LOADTEST_PASSWORD 传入，绝不写死在代码或报表里；
  - 跑完实验支持 cleanup 子命令一键清除全部 lt_* 压测账号及其关联业务与账本数据。
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import text

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _extra in (_REPO_ROOT / "src", _REPO_ROOT / "scripts"):
    if str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

from loadtest import CORPUS_QUESTIONS  # noqa: E402
from loadtest.verify_run_batch import verify_runs_in_db, write_audit_outputs  # noqa: E402
from margin.auth import set_password  # noqa: E402
from margin.db import get_engine  # noqa: E402

DEFAULT_GATEWAY = "http://localhost:8080"
DEFAULT_PROMETHEUS = "http://127.0.0.1:9090"
DEFAULT_MOCK_ADMIN = "http://127.0.0.1:18090"
ALL_LT_USERS = [
    *[f"lt_user_{i:02d}" for i in range(1, 17)],
    "lt_burst",
    "lt_newcomer",
    "lt_quota",
    "lt_fault",
]


def seed_users(password: str, usernames: list[str] | None = None) -> list[str]:
    """幂等创建压测专用账号并设置临时密码。"""
    engine = get_engine()
    targets = usernames or ALL_LT_USERS
    for uname in targets:
        set_password(engine, uname, password)
    return targets


def cleanup_loadtest_data(prefix: str = "lt_") -> dict[str, int]:
    """清理字面量前缀 lt_ 开头的压测账号及业务数据（用 starts_with 防 LIKE '_' 通配误删）。"""
    engine = get_engine()
    with engine.begin() as conn:
        user_ids = [
            int(r[0])
            for r in conn.execute(
                text("SELECT id FROM users WHERE starts_with(username, :prefix)"),
                {"prefix": prefix},
            ).all()
        ]
        if not user_ids:
            return {"deleted_users": 0, "deleted_runs": 0}
        run_ids = [
            int(r[0])
            for r in conn.execute(
                text("SELECT id FROM runs WHERE owner_id = ANY(:uids)"),
                {"uids": user_ids},
            ).all()
        ]
        attempt_ids = (
            [
                int(r[0])
                for r in conn.execute(
                    text("SELECT id FROM attempts WHERE run_id = ANY(:rids)"),
                    {"rids": run_ids},
                ).all()
            ]
            if run_ids
            else []
        )
        if attempt_ids:
            conn.execute(
                text("DELETE FROM outbox WHERE attempt_id = ANY(:aids)"), {"aids": attempt_ids}
            )
            conn.execute(
                text("DELETE FROM llm_calls WHERE attempt_id = ANY(:aids)"), {"aids": attempt_ids}
            )
            conn.execute(
                text("DELETE FROM steps WHERE attempt_id = ANY(:aids)"), {"aids": attempt_ids}
            )
            conn.execute(
                text("DELETE FROM attempts WHERE id = ANY(:aids)"), {"aids": attempt_ids}
            )
        if run_ids:
            conn.execute(text("DELETE FROM events WHERE run_id = ANY(:rids)"), {"rids": run_ids})
            conn.execute(text("DELETE FROM runs WHERE id = ANY(:rids)"), {"rids": run_ids})
        conn.execute(
            text("DELETE FROM user_dispatch WHERE owner_id = ANY(:uids)"), {"uids": user_ids}
        )
        conn.execute(text("DELETE FROM sessions WHERE user_id = ANY(:uids)"), {"uids": user_ids})
        conn.execute(text("DELETE FROM users WHERE id = ANY(:uids)"), {"uids": user_ids})
    return {"deleted_users": len(user_ids), "deleted_runs": len(run_ids)}


def _login_client(
    gateway: str,
    username: str,
    password: str,
    *,
    transport: httpx.BaseTransport | None = None,
) -> httpx.Client:
    """建立已登录的会话客户端。

    注意两点真实运行细节：
      1. api 容器刚被 compose 重建换 IP 后的 <= 10s 内，Nginx DNS 缓存（valid=10s）可能短暂返 502，
         这里对 502 / 503 / 504 与连接异常设置 12 秒重试窗口；
      2. httpx 0.28+ 在首次发送请求后已将客户端置为 OPENED 状态，调用方搭配 contextlib.closing()
         确保退出时关闭连接池，避免二次调用 Client.__enter__ 报错。
    """
    origin = gateway.rstrip("/")
    client = httpx.Client(
        base_url=origin,
        headers={"Origin": origin},
        timeout=30.0,
        transport=transport,
    )
    deadline = time.monotonic() + 12.0
    last_err = ""
    while True:
        try:
            resp = client.post(
                "/api/auth/login", json={"username": username, "password": password}
            )
            if resp.status_code == 200:
                return client
            last_err = f"HTTP {resp.status_code} {resp.text}"
            if resp.status_code not in (502, 503, 504) or time.monotonic() >= deadline:
                break
        except httpx.TransportError as exc:
            last_err = repr(exc)
            if time.monotonic() >= deadline:
                break
        time.sleep(0.5)
    client.close()
    raise RuntimeError(f"{username} 登录失败：{last_err}")


def _wait_runs_settled(
    client: httpx.Client,
    run_ids: list[int],
    *,
    timeout_sec: float = 240.0,
) -> dict[int, str]:
    pending = set(run_ids)
    settled: dict[int, str] = {}
    deadline = time.monotonic() + timeout_sec
    while pending and time.monotonic() < deadline:
        for rid in list(pending):
            resp = client.get(f"/api/runs/{rid}?include_steps=false")
            if resp.status_code == 200:
                st = str(resp.json().get("status"))
                if st in ("completed", "failed", "cancelled"):
                    settled[rid] = st
                    pending.remove(rid)
        if pending:
            time.sleep(0.5)
    return settled


def run_warmup(gateway: str, password: str) -> dict[str, Any]:
    """压测前单题预热：确认 BM25 索引缓存、embedding 服务与 Worker 池全部热身就绪。"""
    seed_users(password, ["lt_user_01"])
    t0 = time.perf_counter()
    with closing(_login_client(gateway, "lt_user_01", password)) as client:
        resp = client.post(
            "/api/runs",
            json={"question": CORPUS_QUESTIONS[0]},
            headers={"Idempotency-Key": f"warmup-{uuid.uuid4().hex}"},
        )
        resp.raise_for_status()
        rid = int(resp.json()["run_id"])
        settled = _wait_runs_settled(client, [rid], timeout_sec=180.0)
    audit = verify_runs_in_db(get_engine(), [rid])
    return {
        "warmup_run_id": rid,
        "status": settled.get(rid),
        "elapsed_sec": round(time.perf_counter() - t0, 2),
        "outcome": audit["rows"][0]["outcome"] if audit["rows"] else "missing",
    }


def _query_prom(prom_url: str, expr: str) -> float | None:
    try:
        resp = httpx.get(
            f"{prom_url.rstrip('/')}/api/v1/query", params={"query": expr}, timeout=3.0
        )
        if resp.status_code != 200:
            return None
        result = (resp.json().get("data") or {}).get("result") or []
        if not result:
            return 0.0
        return float(result[0]["value"][1])
    except Exception:
        return None


def _parse_locust_stats_csv(stats_csv: Path) -> list[dict[str, Any]]:
    if not stats_csv.exists():
        return []
    with stats_csv.open("r", encoding="utf-8") as fp:
        return list(csv.DictReader(fp))


def run_locust_experiment(
    *,
    tag: str,
    gateway: str,
    prom_url: str,
    password: str,
    out_dir: Path,
    users: int = 16,
    spawn_rate: int = 4,
    duration_sec: int = 45,
    enable_burst: bool = False,
    enable_cancel: bool = False,
) -> dict[str, Any]:
    """运行无头 Locust 并发压测，后台每 2s 采样 Prometheus 队列/信号量水位，结束后全表对账。"""
    seed_users(password, [f"lt_user_{i:02d}" for i in range(1, max(16, users) + 1)])
    out_dir.mkdir(parents=True, exist_ok=True)
    runs_file = out_dir / f"{tag}_run_ids.txt"
    runs_file.unlink(missing_ok=True)
    csv_prefix = out_dir / f"{tag}_locust"

    stop_sampling = threading.Event()
    samples: list[dict[str, Any]] = []

    def sampler() -> None:
        while not stop_sampling.is_set():
            samples.append(
                {
                    "ts": round(time.time(), 2),
                    "mq_ready": _query_prom(prom_url, "max(margin_rabbitmq_messages_ready)"),
                    "redeliveries": _query_prom(prom_url, "max(margin_outbox_redeliveries_total)"),
                    "outbox_pending": _query_prom(prom_url, "max(margin_outbox_pending_rows)"),
                    "sse_active": _query_prom(prom_url, "max(margin_sse_active_connections)"),
                    "slots_used": _query_prom(prom_url, "sum(margin_model_slots_in_use)"),
                }
            )
            stop_sampling.wait(2.0)

    sample_thread = threading.Thread(target=sampler, daemon=True)
    sample_thread.start()

    env = {
        **os.environ,
        "LOADTEST_PASSWORD": password,
        "LOADTEST_ORIGIN": gateway.rstrip("/"),
        "LOADTEST_USER_COUNT": str(max(16, users)),
        "LOADTEST_RUNS_FILE": str(runs_file),
        "LOADTEST_ENABLE_BURST": "1" if enable_burst else "0",
        "LOADTEST_ENABLE_CANCEL": "1" if enable_cancel else "0",
    }
    cmd = [
        sys.executable,
        "-m",
        "locust",
        "-f",
        str(_REPO_ROOT / "scripts" / "loadtest" / "locustfile.py"),
        "--headless",
        "--host",
        gateway,
        "-u",
        str(users),
        "-r",
        str(spawn_rate),
        "-t",
        f"{duration_sec}s",
        "--stop-timeout",
        "90",
        "--csv",
        str(csv_prefix),
    ]
    t0 = time.perf_counter()
    proc = subprocess.run(cmd, cwd=_REPO_ROOT, env=env, capture_output=True, text=True)
    elapsed = round(time.perf_counter() - t0, 2)
    stop_sampling.set()
    sample_thread.join(timeout=3.0)

    run_ids = (
        [int(x) for x in runs_file.read_text(encoding="utf-8").splitlines() if x.strip()]
        if runs_file.exists()
        else []
    )
    if not run_ids:
        raise RuntimeError(
            f"Locust 压测 {tag} 未成功提交任何任务（returncode={proc.returncode}）：\n"
            f"{proc.stderr[-1500:]}"
        )
    # Locust 停止瞬间可能还有少量刚交进队列的在途任务，等它们跑完再统一核对数据库账本
    engine = get_engine()
    deadline = time.monotonic() + 180.0
    while run_ids and time.monotonic() < deadline:
        with engine.connect() as conn:
            unfinished = int(
                conn.execute(
                    text(
                        "SELECT count(*) FROM runs "
                        "WHERE id = ANY(:rids) AND status IN ('queued', 'running')"
                    ),
                    {"rids": run_ids},
                ).scalar_one()
            )
        if unfinished == 0:
            break
        time.sleep(1.0)

    audit = verify_runs_in_db(engine, run_ids)
    write_audit_outputs(audit, out_dir / f"{tag}_audit")

    ready_vals = [s["mq_ready"] for s in samples if s["mq_ready"] is not None]
    redeliv_vals = [s["redeliveries"] for s in samples if s["redeliveries"] is not None]
    redeliv_delta = (
        (redeliv_vals[-1] - redeliv_vals[0]) if len(redeliv_vals) >= 2 else 0.0
    )

    summary = {
        "experiment": tag,
        "locust_returncode": proc.returncode,
        "duration_sec": elapsed,
        "users": users,
        "total_runs_recorded": len(set(run_ids)),
        "mq_ready_max": max(ready_vals) if ready_vals else None,
        "mq_ready_end": ready_vals[-1] if ready_vals else None,
        "redeliveries_delta": redeliv_delta,
        "locust_stats": _parse_locust_stats_csv(Path(f"{csv_prefix}_stats.csv")),
        "prometheus_samples": samples,
        "audit_summary": {k: v for k, v in audit.items() if k != "rows"},
    }
    (out_dir / f"{tag}_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return summary


def run_l1b_fairness(gateway: str, password: str, out_dir: Path) -> dict[str, Any]:
    """L1b 双用户对照：大户连交 15 题占满单人 3 槽排队，无派发历史的新用户交 1 题优先插队派发。"""
    seed_users(password, ["lt_burst", "lt_newcomer"])
    engine = get_engine()
    with engine.begin() as conn:
        newcomer_id = int(
            conn.execute(
                text("SELECT id FROM users WHERE username = 'lt_newcomer'")
            ).scalar_one()
        )
        burst_id = int(
            conn.execute(text("SELECT id FROM users WHERE username = 'lt_burst'")).scalar_one()
        )
        # 确保新用户没有任何历史派发记录（user_dispatch 为空 -> NULLS FIRST 最优先）
        conn.execute(
            text("DELETE FROM user_dispatch WHERE owner_id = :uid"), {"uid": newcomer_id}
        )

    burst_runs: list[int] = []
    with (
        closing(_login_client(gateway, "lt_burst", password)) as c_burst,
        closing(_login_client(gateway, "lt_newcomer", password)) as c_new,
    ):
        # 先让大户交 1 题留下 user_dispatch.last_sent_at，随后一口气连交 14 题（共 15 题）
        for i in range(15):
            r = c_burst.post(
                "/api/runs",
                json={"question": CORPUS_QUESTIONS[i % len(CORPUS_QUESTIONS)]},
                headers={"Idempotency-Key": f"l1b-burst-{uuid.uuid4().hex}"},
            )
            r.raise_for_status()
            burst_runs.append(int(r.json()["run_id"]))
            if i == 2:
                # 等前 3 道派发占满大户的 3 个个人并发名额
                time.sleep(0.6)

        # 大户后 12 道正在 outbox 排队时，新用户提交第 1 道题
        r_new = c_new.post(
            "/api/runs",
            json={"question": CORPUS_QUESTIONS[0]},
            headers={"Idempotency-Key": f"l1b-new-{uuid.uuid4().hex}"},
        )
        r_new.raise_for_status()
        newcomer_run = int(r_new.json()["run_id"])

        all_ids = [*burst_runs, newcomer_run]
        max_burst_active_observed = 0
        deadline = time.monotonic() + 240.0
        while time.monotonic() < deadline:
            with engine.connect() as conn:
                # 统计大户此刻“有效 running 或已 sent 待认领”的在途总数，严格验证 <= 3
                active_cnt = int(
                    conn.execute(
                        text(
                            "SELECT count(DISTINCT a.id) "
                            "FROM attempts a "
                            "JOIN runs r ON r.id = a.run_id "
                            "LEFT JOIN outbox o ON o.attempt_id = a.id "
                            "WHERE r.owner_id = :uid "
                            "  AND a.id = ANY("
                            "    SELECT id FROM attempts WHERE run_id = ANY(:rids)"
                            "  ) "
                            "  AND ("
                            "    (a.status = 'running' AND a.lease_until >= now()) "
                            "    OR (o.status = 'sent' AND a.status = 'pending')"
                            "  )"
                        ),
                        {"uid": burst_id, "rids": burst_runs},
                    ).scalar_one()
                )
                max_burst_active_observed = max(max_burst_active_observed, active_cnt)

                unfinished = int(
                    conn.execute(
                        text(
                            "SELECT count(*) FROM runs "
                            "WHERE id = ANY(:rids) AND status IN ('queued', 'running')"
                        ),
                        {"rids": all_ids},
                    ).scalar_one()
                )
            if unfinished == 0:
                break
            time.sleep(0.15)

    with engine.connect() as conn:
        sent_rows = conn.execute(
            text(
                "SELECT r.id, u.username, o.sent_at "
                "FROM runs r "
                "JOIN users u ON u.id = r.owner_id "
                "JOIN attempts a ON a.run_id = r.id "
                "JOIN outbox o ON o.attempt_id = a.id "
                "WHERE r.id = ANY(:rids) "
                "ORDER BY o.sent_at ASC, o.id ASC"
            ),
            {"rids": [*burst_runs, newcomer_run]},
        ).all()

    dispatch_order = [
        {"order": idx + 1, "run_id": int(r[0]), "username": str(r[1]), "sent_at": str(r[2])}
        for idx, r in enumerate(sent_rows)
    ]
    newcomer_pos = next(
        (item["order"] for item in dispatch_order if item["run_id"] == newcomer_run), -1
    )
    burst_overtaken = sum(
        1
        for item in dispatch_order
        if item["username"] == "lt_burst" and item["order"] > newcomer_pos
    )
    audit = verify_runs_in_db(engine, [*burst_runs, newcomer_run])
    write_audit_outputs(audit, out_dir / "l1b_audit")
    result = {
        "experiment": "l1b_fairness",
        "burst_total_submitted": len(burst_runs),
        "max_burst_active_observed": max_burst_active_observed,
        "newcomer_run_id": newcomer_run,
        "newcomer_dispatch_position": newcomer_pos,
        "burst_queued_runs_overtaken_by_newcomer": burst_overtaken,
        "dispatch_order": dispatch_order,
        "audit_summary": {k: v for k, v in audit.items() if k != "rows"},
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "l1b_summary.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return result


def run_l2_quota_atomicity(gateway: str, password: str, out_dir: Path) -> dict[str, Any]:
    """L2 配额行锁原子性：剩 10 次额度时 20 会话栅栏同步异键提交 + 满额幂等重放/冲突校验。"""
    seed_users(password, ["lt_quota"])
    engine = get_engine()
    with engine.begin() as conn:
        uid = int(
            conn.execute(text("SELECT id FROM users WHERE username = 'lt_quota'")).scalar_one()
        )
        rids = [
            int(r[0])
            for r in conn.execute(
                text("SELECT id FROM runs WHERE owner_id = :uid"), {"uid": uid}
            ).all()
        ]
        if rids:
            aids = [
                int(r[0])
                for r in conn.execute(
                    text("SELECT id FROM attempts WHERE run_id = ANY(:rids)"), {"rids": rids}
                ).all()
            ]
            if aids:
                conn.execute(text("DELETE FROM outbox WHERE attempt_id = ANY(:a)"), {"a": aids})
                conn.execute(text("DELETE FROM llm_calls WHERE attempt_id = ANY(:a)"), {"a": aids})
                conn.execute(text("DELETE FROM steps WHERE attempt_id = ANY(:a)"), {"a": aids})
                conn.execute(text("DELETE FROM attempts WHERE id = ANY(:a)"), {"a": aids})
            conn.execute(text("DELETE FROM events WHERE run_id = ANY(:r)"), {"r": rids})
            conn.execute(text("DELETE FROM runs WHERE id = ANY(:r)"), {"r": rids})

    # 查询 hourly_submission_limit：若上限 > 10，先预填并立即取消（不退配额、不占后台槽位）
    prefilled_run_ids: list[int] = []
    accepted_run_ids: list[int] = []
    try:
        with closing(_login_client(gateway, "lt_quota", password)) as probe_client:
            me = probe_client.get("/api/auth/me").json()
            quota_limit = int(me["quota_limit"])
            target_remaining = min(10, quota_limit)
            prefill_count = max(0, quota_limit - target_remaining)
            for i in range(prefill_count):
                pr = probe_client.post(
                    "/api/runs",
                    json={"question": f"预填配额基准题 #{i + 1}：{CORPUS_QUESTIONS[0]}"},
                    headers={"Idempotency-Key": f"l2-prefill-{i}-{uuid.uuid4().hex}"},
                )
                assert pr.status_code == 202, pr.text
                pr_id = int(pr.json()["run_id"])
                prefilled_run_ids.append(pr_id)
                probe_client.post(f"/api/runs/{pr_id}/cancel", json={})

        clients = [_login_client(gateway, "lt_quota", password) for _ in range(20)]
        barrier = threading.Barrier(20)
        outcomes: list[dict[str, Any]] = []
        outcomes_lock = threading.Lock()

        def fire_one(idx: int) -> None:
            c = clients[idx]
            key = f"l2-race-{idx:02d}-{uuid.uuid4().hex}"
            q = f"配额并发压测 #{idx:02d}：{CORPUS_QUESTIONS[idx % len(CORPUS_QUESTIONS)]}"
            barrier.wait(timeout=15.0)
            t0 = time.perf_counter()
            resp = c.post("/api/runs", json={"question": q}, headers={"Idempotency-Key": key})
            ms = round((time.perf_counter() - t0) * 1000.0, 2)
            item = {
                "idx": idx,
                "status_code": resp.status_code,
                "latency_ms": ms,
                "idempotency_key": key,
                "question": q,
                "retry_after": resp.headers.get("Retry-After"),
                "body": resp.json(),
            }
            with outcomes_lock:
                outcomes.append(item)

        try:
            with ThreadPoolExecutor(max_workers=20) as pool:
                futs = [pool.submit(fire_one, i) for i in range(20)]
                for f in futs:
                    f.result()

            accepted = [o for o in outcomes if o["status_code"] == 202]
            accepted_run_ids = [int(o["body"]["run_id"]) for o in accepted]
            rejected_429 = [o for o in outcomes if o["status_code"] == 429]
            other_codes = [o for o in outcomes if o["status_code"] not in (202, 429)]

            # 满额后校验：1) 同幂等键同题干仍返回 202 和原 run_id；2) 同幂等键不同题干返回 409
            sample_ok = accepted[0]
            replay_same = clients[0].post(
                "/api/runs",
                json={"question": sample_ok["question"]},
                headers={"Idempotency-Key": sample_ok["idempotency_key"]},
            )
            replay_conflict = clients[0].post(
                "/api/runs",
                json={"question": "篡改后的不同问题文本"},
                headers={"Idempotency-Key": sample_ok["idempotency_key"]},
            )
        finally:
            for c in clients:
                c.close()
    finally:
        # 无论成功或异常退出，一律取消全部预填与并发阶段建出的任务，绝不遗留排队污染后续实验
        to_cancel = [*prefilled_run_ids, *accepted_run_ids]
        if to_cancel:
            with closing(_login_client(gateway, "lt_quota", password)) as cleaner:
                for rid in to_cancel:
                    cleaner.post(f"/api/runs/{rid}/cancel", json={})

    result = {
        "experiment": "l2_quota_atomicity",
        "quota_limit": quota_limit,
        "prefilled": prefill_count,
        "remaining_before_race": target_remaining,
        "concurrent_requests": 20,
        "accepted_202_count": len(accepted),
        "rejected_429_count": len(rejected_429),
        "unexpected_status_count": len(other_codes),
        "all_429_have_positive_retry_after": all(
            int(o["retry_after"] or 0) > 0 for o in rejected_429
        ),
        "idempotent_replay_when_full": {
            "status_code": replay_same.status_code,
            "same_run_id": replay_same.json().get("run_id") == sample_ok["body"]["run_id"],
        },
        "idempotent_conflict_when_full": {
            "status_code": replay_conflict.status_code,
        },
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "l2_summary.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Margin M6 压测与治理实验编排器")
    parser.add_argument(
        "action",
        choices=["seed", "warmup", "l1a", "l1b", "l2", "l3b", "cleanup"],
    )
    parser.add_argument("--gateway", default=DEFAULT_GATEWAY)
    parser.add_argument("--prometheus", default=DEFAULT_PROMETHEUS)
    parser.add_argument("--mock-admin", default=DEFAULT_MOCK_ADMIN)
    parser.add_argument("--out-dir", type=Path, default=_REPO_ROOT / "outputs" / "m6_delivery")
    parser.add_argument("--users", type=int, default=16)
    parser.add_argument("--duration", type=int, default=45)
    args = parser.parse_args()

    password = os.environ.get("LOADTEST_PASSWORD", "")
    if args.action != "cleanup" and not password:
        raise SystemExit("请通过环境变量 LOADTEST_PASSWORD 传入压测临时密码")

    if args.action == "seed":
        created = seed_users(password)
        print(json.dumps({"seeded_users": len(created)}, ensure_ascii=False))
    elif args.action == "cleanup":
        print(json.dumps(cleanup_loadtest_data(), ensure_ascii=False))
    elif args.action == "warmup":
        print(json.dumps(run_warmup(args.gateway, password), ensure_ascii=False, indent=2))
    elif args.action == "l1a":
        httpx.post(f"{args.mock_admin}/__admin/reset", timeout=5.0).raise_for_status()
        res = run_locust_experiment(
            tag="l1a",
            gateway=args.gateway,
            prom_url=args.prometheus,
            password=password,
            out_dir=args.out_dir,
            users=args.users,
            duration_sec=args.duration,
        )
        print(json.dumps(res["audit_summary"], ensure_ascii=False, indent=2))
    elif args.action == "l1b":
        httpx.post(f"{args.mock_admin}/__admin/reset", timeout=5.0).raise_for_status()
        res = run_l1b_fairness(args.gateway, password, args.out_dir)
        print(
            json.dumps(
                {k: v for k, v in res.items() if k != "dispatch_order"},
                ensure_ascii=False,
                indent=2,
            )
        )
    elif args.action == "l2":
        res = run_l2_quota_atomicity(args.gateway, password, args.out_dir)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.action == "l3b":
        # L3b 混压：按比例同时注入首包前 429 (L1)、流缺 [DONE] (L2) 与 compose 502 (L5)
        httpx.post(
            f"{args.mock_admin}/__admin/faults",
            json={
                "rules": [
                    {
                        "rule_id": "chaos_l1_429",
                        "purpose": "harness",
                        "action": "http_429",
                        "retry_after": "1",
                        "probability": 0.08,
                    },
                    {
                        "rule_id": "chaos_l2_eof",
                        "purpose": "harness",
                        "action": "incomplete_stream_eof",
                        "probability": 0.06,
                    },
                    {
                        "rule_id": "chaos_l5_compose",
                        "purpose": "compose",
                        "action": "http_502",
                        "probability": 0.08,
                    },
                ]
            },
            timeout=5.0,
        ).raise_for_status()
        try:
            res = run_locust_experiment(
                tag="l3b",
                gateway=args.gateway,
                prom_url=args.prometheus,
                password=password,
                out_dir=args.out_dir,
                users=min(args.users, 12),
                duration_sec=args.duration,
                enable_burst=True,
                enable_cancel=True,
            )
        finally:
            httpx.post(f"{args.mock_admin}/__admin/reset", timeout=5.0)
        print(json.dumps(res["audit_summary"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
