"""Locust 多角色并发压测脚本（经 Nginx :8080 同源网关发压，M6-3）。

为什么拆成三类角色（而不是只写一个阻塞读完 SSE 的用户类）：
  若每个虚拟用户都读完一条 SSE 流才发下一题，既造不出“单用户连发占满个人 3 槽”的多租户公平隔离压力，
  也测不到“执行中途点击停止取消、0.5 秒断流退牌”的并发回收路径。三类虚拟用户分工：
    1. NormalReaderUser       登录 -> 幂等交题 -> 经 Nginx 逐帧读 SSE（跟随 L3 自动重试）
    2. BurstNoisyNeighborUser 突发大户（可选）：连续异步交多题后用 ?include_steps=false 轮询
    3. MidRunCancelUser       中途取消（可选）：收到首个运行/步骤帧后发起 POST /cancel 并验断流

四项分离上报的客户端指标（避免把毫秒级的排队事件误当成模型首字延迟）：
    - submit_ms                POST /api/runs 受理耗时
    - sse_first_event_ms       连上 SSE 到收到首条持久事件（通常为 attempt_queued）耗时
    - time_to_first_output_ms  从提交受理完成到收到首个思考/正文 delta 或首个 step 的产出耗时
    - e2e_run_completion_ms    从发起 POST /api/runs 到整个执行链收口终态的真实端到端总耗时
"""

from __future__ import annotations

import itertools
import os
import random
import sys
import threading
import time
import uuid
from pathlib import Path

from locust import HttpUser, between, task

# 允许以 locust -f scripts/loadtest/locustfile.py 直接从仓库根目录启动
_REPO_ROOT = Path(__file__).resolve().parents[2]
for _extra in (_REPO_ROOT / "src", _REPO_ROOT / "scripts"):
    if str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

from loadtest import CORPUS_QUESTIONS  # noqa: E402
from loadtest.verify_run_batch import (  # noqa: E402
    is_first_output_frame,
    is_terminal_sse_frame,
    iter_sse_frames,
)

_USER_SEQ = itertools.count(0)
_RECORD_LOCK = threading.Lock()


def _user_pool() -> list[str]:
    raw = os.environ.get("LOADTEST_USERS", "").strip()
    if raw:
        return [u.strip() for u in raw.split(",") if u.strip()]
    count = int(os.environ.get("LOADTEST_USER_COUNT", "16"))
    return [f"lt_user_{i:02d}" for i in range(1, count + 1)]


def _record_run_id(run_id: int) -> None:
    out_file = os.environ.get("LOADTEST_RUNS_FILE", "").strip()
    if not out_file:
        return
    path = Path(out_file)
    with _RECORD_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fp:
            fp.write(f"{run_id}\n")


class _BaseMarginUser(HttpUser):
    abstract = True
    wait_time = between(0.2, 0.8)

    def on_start(self) -> None:
        pool = _user_pool()
        idx = next(_USER_SEQ) % len(pool)
        self.username = pool[idx]
        self.password = os.environ.get("LOADTEST_PASSWORD", "")
        self.origin = os.environ.get("LOADTEST_ORIGIN", self.host.rstrip("/"))
        self.client.headers.update({"Origin": self.origin})
        resp = self.client.post(
            "/api/auth/login",
            json={"username": self.username, "password": self.password},
            name="POST /api/auth/login",
        )
        if resp.status_code != 200:
            raise RuntimeError(
                f"压测账号 {self.username} 登录失败：HTTP {resp.status_code} {resp.text}"
            )

    def _fire_custom(
        self,
        metric_name: str,
        elapsed_ms: float,
        *,
        exc: Exception | None = None,
    ) -> None:
        self.environment.events.request.fire(
            request_type="MARGIN",
            name=metric_name,
            response_time=max(0.0, elapsed_ms),
            response_length=0,
            exception=exc,
        )

    def _submit_question(self, question: str) -> tuple[int, float, float] | None:
        idem_key = f"lt-{self.username}-{uuid.uuid4().hex}"
        submitted_at = time.perf_counter()
        with self.client.post(
            "/api/runs",
            json={"question": question},
            headers={"Idempotency-Key": idem_key},
            name="POST /api/runs",
            catch_response=True,
        ) as resp:
            accepted_at = time.perf_counter()
            submit_ms = (accepted_at - submitted_at) * 1000.0
            if resp.status_code != 202:
                err = RuntimeError(f"POST /api/runs HTTP {resp.status_code}")
                resp.failure(str(err))
                self._fire_custom("submit_ms", submit_ms, exc=err)
                return None
            resp.success()
            run_id = int(resp.json()["run_id"])
        self._fire_custom("submit_ms", submit_ms)
        _record_run_id(run_id)
        return run_id, submitted_at, accepted_at


class NormalReaderUser(_BaseMarginUser):
    """主力闭环用户：完整消费 Nginx 转发的 SSE 事件流，遇到 L3 will_retry=true 自动跟随至真终态。"""

    weight = 6

    @task
    def ask_and_read_stream(self) -> None:
        question = random.choice(CORPUS_QUESTIONS)
        sub = self._submit_question(question)
        if sub is None:
            return
        run_id, submitted_at, accepted_at = sub

        last_seq = 0
        first_event_recorded = False
        first_output_recorded = False
        deadline = time.perf_counter() + 180.0

        # 允许最多 3 次重连兜底（覆盖网关瞬断或 L3 切换期间连接断开）
        for _ in range(3):
            if time.perf_counter() >= deadline:
                break
            t_open = time.perf_counter()
            settled_status: str | None = None
            t_settled: float | None = None
            with self.client.get(
                f"/api/runs/{run_id}/events?after={last_seq}",
                stream=True,
                timeout=(5, 70),
                name="GET /api/runs/{id}/events",
                catch_response=True,
            ) as resp:
                try:
                    if resp.status_code != 200:
                        resp.failure(f"SSE HTTP {resp.status_code}")
                        time.sleep(0.5)
                        continue
                    for frame in iter_sse_frames(resp.iter_lines()):
                        now = time.perf_counter()
                        if now >= deadline:
                            raise TimeoutError(f"run {run_id} 读流超过 180s 总预算")
                        if frame.event_id is not None:
                            last_seq = max(last_seq, frame.event_id)
                        if not first_event_recorded and frame.event_id is not None:
                            first_event_recorded = True
                            self._fire_custom("sse_first_event_ms", (now - t_open) * 1000.0)
                        if not first_output_recorded and is_first_output_frame(frame):
                            first_output_recorded = True
                            self._fire_custom(
                                "time_to_first_output_ms", (now - accepted_at) * 1000.0
                            )
                        done, status = is_terminal_sse_frame(frame)
                        if done:
                            settled_status = status
                            t_settled = now
                            break
                    if settled_status is not None:
                        # 收到终态帧后后端已收尾，读尽尾部 EOF 让连接归还 Keep-Alive 池复用
                        for _ in resp.iter_lines():
                            pass
                        resp.success()
                    else:
                        resp.failure("SSE closed before terminal event")
                        time.sleep(0.3)
                        continue
                except Exception as exc:
                    resp.failure(f"SSE stream interrupted: {type(exc).__name__}")
                    time.sleep(0.5)
                    continue
                finally:
                    # Locust 的 __exit__ 不会自动调 close()，显式兜底防连接泄漏
                    resp.close()

            if settled_status is not None and t_settled is not None:
                e2e_ms = (t_settled - submitted_at) * 1000.0
                # 详情瘦身拉取一次，贴合前端 RunPage 真实终态行为
                self.client.get(
                    f"/api/runs/{run_id}?include_steps=false",
                    name="GET /api/runs/{id}?include_steps=false",
                )
                err = None if settled_status == "completed" else RuntimeError(settled_status)
                self._fire_custom("e2e_run_completion_ms", e2e_ms, exc=err)
                return

        self._fire_custom(
            "e2e_run_completion_ms",
            (time.perf_counter() - submitted_at) * 1000.0,
            exc=TimeoutError(f"run {run_id} 未在预算内收口"),
        )


class BurstNoisyNeighborUser(_BaseMarginUser):
    """突发大户（LOADTEST_ENABLE_BURST=1 时激活）：连交 4 题制造单人 3 槽排队，验证跨租户背压。"""

    weight = 1 if os.environ.get("LOADTEST_ENABLE_BURST") == "1" else 0

    @task
    def submit_burst_and_poll(self) -> None:
        burst_size = int(os.environ.get("LOADTEST_BURST_SIZE", "4"))
        submitted: list[tuple[int, float]] = []
        for _ in range(burst_size):
            sub = self._submit_question(random.choice(CORPUS_QUESTIONS))
            if sub is not None:
                rid, submitted_at, _ = sub
                submitted.append((rid, submitted_at))

        pending = dict(submitted)
        deadline = time.perf_counter() + 240.0
        while pending and time.perf_counter() < deadline:
            time.sleep(0.8)
            for rid in list(pending):
                resp = self.client.get(
                    f"/api/runs/{rid}?include_steps=false",
                    name="GET /api/runs/{id}?include_steps=false",
                )
                if resp.status_code == 200:
                    st = resp.json().get("status")
                    if st in ("completed", "failed", "cancelled"):
                        t0 = pending.pop(rid)
                        err = None if st == "completed" else RuntimeError(str(st))
                        self._fire_custom(
                            "e2e_run_completion_ms", (time.perf_counter() - t0) * 1000.0, exc=err
                        )
        # 轮询预算耗尽仍未收口的长尾任务逐个记为超时失败，不静默丢弃
        for rid, t0 in pending.items():
            self._fire_custom(
                "e2e_run_completion_ms",
                (time.perf_counter() - t0) * 1000.0,
                exc=TimeoutError(f"burst run {rid} 超过 240s 未收口"),
            )


class MidRunCancelUser(_BaseMarginUser):
    """中途取消角色（LOADTEST_ENABLE_CANCEL=1）：收到有效输出后点停止，验证取消闭环。"""

    weight = 1 if os.environ.get("LOADTEST_ENABLE_CANCEL") == "1" else 0

    @task
    def ask_then_cancel_midstream(self) -> None:
        sub = self._submit_question(random.choice(CORPUS_QUESTIONS))
        if sub is None:
            return
        run_id, _, _ = sub
        cancelled_ok = False
        terminal_status: str | None = None
        deadline = time.perf_counter() + 60.0
        with self.client.get(
            f"/api/runs/{run_id}/events?after=0",
            stream=True,
            timeout=(5, 45),
            name="GET /api/runs/{id}/events",
            catch_response=True,
        ) as resp:
            try:
                if resp.status_code != 200:
                    resp.failure(f"SSE HTTP {resp.status_code}")
                    return
                for frame in iter_sse_frames(resp.iter_lines()):
                    if time.perf_counter() >= deadline:
                        resp.failure(f"cancel run {run_id} 超过 60s 未收口")
                        return
                    if not cancelled_ok and is_first_output_frame(frame):
                        t_cancel = time.perf_counter()
                        c_resp = self.client.post(
                            f"/api/runs/{run_id}/cancel",
                            json={},
                            name="POST /api/runs/{id}/cancel",
                        )
                        # 记录 POST /cancel 接口事务落库并发出停止广播的取消受理延迟
                        cancel_ms = (time.perf_counter() - t_cancel) * 1000.0
                        cancelled_ok = c_resp.status_code == 200 and bool(
                            c_resp.json().get("cancelled")
                        )
                        c_err = None if cancelled_ok else RuntimeError("cancel returned false")
                        self._fire_custom("cancel_ms", cancel_ms, exc=c_err)
                    done, status = is_terminal_sse_frame(frame)
                    if done:
                        terminal_status = status
                        break
                if cancelled_ok and terminal_status == "cancelled":
                    for _ in resp.iter_lines():
                        pass
                    resp.success()
                else:
                    resp.failure(
                        f"中途取消未命中预期终态：ok={cancelled_ok}, terminal={terminal_status}"
                    )
            finally:
                resp.close()
