# 代码导读 · M3b：多用户资源治理

方案见 [docs/PLAN.md](../../docs/PLAN.md) §5.10（M3b 部分），[docs/DECISIONS.md](../../docs/DECISIONS.md) D30。运行方式见 `../01_运行链路.md`。

一句话：M3a 区分了“当前是谁”，M3b 防止多个人（或单个人连交几十道题）把下游模型网关和上游工作队列打垮——下游按模型限制全局同时调用数（Redis + Lua 信号量，默认 3）并做首片段前退避重试，上游限制每人每小时最多提交 20 次、每人最多同时运行 3 道、调度器按用户轮流公平派单。

前半部分是总览（M3b-8 收尾补齐），下方“逐步记录”按提交顺序记录每一步改了什么、为什么、具体例子、验证与 review 重点。

## 总览

**对应提交**：`2b62c63`（M3b-1）… M3b-8（共 8 个）。实验 B1～B5 全部符合预期，未发现需要修改业务代码的问题。
阶段报告（为什么做、上下游两道闸门怎么走、实验详情、分阶段 Codex 审查汇报、待确认的取舍）：[../M3b_阶段报告.html](../M3b_阶段报告.html)。

**改动的文件**（不含文档）：

| 位置 | 文件 | 做什么 |
|---|---|---|
| 数据库 | [migrations/versions/0009_quota_and_dispatch_cursor.py](../../migrations/versions/0009_quota_and_dispatch_cursor.py)（新）、[models.py](../../src/margin/models.py) | `attempts` 加 `ix_attempts_created_at` 索引；新建 `user_dispatch(owner_id, last_sent_at)` 公平派单游标表 |
| 后端 · 下游模型治理 | [semaphore.py](../../src/margin/semaphore.py)（新） | `ModelSemaphore`（Redis 有序集合 + Lua 原子借牌、210 秒逐令牌过期、`ZREM` 归还）与 `GovernedChatModel`（轮询等牌、2 秒 `waiting` 周期推送、租约复核、第 1 层退牌退避重试） |
| 后端 · 模型客户端 | [llm/client.py](../../src/margin/llm/client.py)、[llm/__init__.py](../../src/margin/llm/__init__.py) | `_DeadlineBackend` / `_DeadlineStream` 底层 180 秒绝对截止时间；`iter_bytes` 增量 SSE 切行；`[DONE]` 结尾校验（`LLMIncompleteStream`）与响应头前可重试判定 `is_retryable_before_output` |
| 后端 · Worker 接入 | [worker.py](../../src/margin/worker.py)、[lease.py](../../src/margin/lease.py)、[understand.py](../../src/margin/understand.py)、[compose.py](../../src/margin/compose.py) | `execute` 一处套上 `GovernedChatModel` 统一管住主循环、理解题目、撰写回答；`LeaseKeeper.lost` 与 `stop_waiting` 唤醒排队线程；降级分支放行租约失效与治理异常 |
| 后端 · 上游配额与公平调度 | [runs.py](../../src/margin/runs.py)、[api.py](../../src/margin/api.py)、[dispatcher.py](../../src/margin/dispatcher.py) | `FOR NO KEY UPDATE` 用户行锁 + 1 小时 20 次滑动窗口配额（幂等回放与 `404`/`409` 优先不扣）；`/auth/me` 与 `/auth/login` 返回 `quota_used / quota_limit`；每人未结束执行排前 3 名的到期记录才有资格派发，按 `(pending_rn, last_sent_at NULLS FIRST, outbox.id)` 公平轮转投递 |
| 配置与部署 | [settings.py](../../src/margin/settings.py)、[.env.example](../../.env.example)、[compose.yaml](../../compose.yaml) | `model_max_concurrency`、`model_concurrency_overrides`、`hourly_submission_limit`、`user_max_active_runs`；`redis` 开启 `--appendonly yes` 并挂 `redisdata` 卷 |
| 前端 | [api.ts](../../web/app/src/api.ts)、[App.tsx](../../web/app/src/App.tsx)、[Sidebar.tsx](../../web/app/src/components/Sidebar.tsx)、[Composer.tsx](../../web/app/src/components/Composer.tsx)、[LoginPage.tsx](../../web/app/src/pages/LoginPage.tsx)、[RunPage.tsx](../../web/app/src/pages/RunPage.tsx)、[timeline.ts](../../web/app/src/timeline.ts)、[useRunStream.ts](../../web/app/src/useRunStream.ts)、[Work.tsx](../../web/app/src/components/Work.tsx)、[clean.css](../../web/app/src/styles/clean.css)、[login.css](../../web/app/src/styles/login.css) | 侧栏底部 `本小时已用 X / Y 次` 与满额朱批红进度条；登录直取初始配额，页面初始化、提交、重新生成与 `429` 调 `/auth/me` 刷新；`kind="waiting"` 驱动“排队等模型…”过程标题与 `caught_up` 断线复位 |
| 测试 | `tests/` 4 个新文件 + `test_llm_client.py`、`test_worker_pg.py`、`test_auth_api_pg.py`、`test_ratelimit_pg.py`；`web/app/src/timeline.test.ts`；`web/app/e2e/mock-api.mjs`、`governance.spec.ts` | 新增 30 个自动化测试（后端单元 +9、集成 +17、前端单元 +2、端到端 +2），见下方测试地图 |

**阅读顺序**（从下游保护到上游调度，再到前端）：

1. [semaphore.py](../../src/margin/semaphore.py)：先读文件头注释（为什么不用 `INCR/DECR`）与 12 行 `ACQUIRE_SLOT` Lua 脚本，再看 `GovernedChatModel._acquire_slot` → `_call_once` → `_call_with_retry` 三层分工。
2. [llm/client.py](../../src/margin/llm/client.py)：看 `call_deadline` 上下文怎么穿过 `_DeadlineBackend` / `_DeadlineStream` 裁剪每次底层 socket 超时，以及 `_chat_stream` 的 `saw_done` 和 `is_retryable_before_output`。
3. [worker.py](../../src/margin/worker.py)：看 `execute` 如何用一层 `GovernedChatModel` 同时包住主循环、`understand` 和 `compose`，并用 `keeper.lost` 与 `stop_waiting` 协调主副线程。
4. [runs.py](../../src/margin/runs.py) 与 [dispatcher.py](../../src/margin/dispatcher.py)：看 `create_run` / `regenerate` 的锁与分支先后顺序，以及 `_eligible_pending_outbox` + `user_dispatch` 如何实现“每人封顶 3 道 + 跨轮严格轮流”。
5. 前端 [timeline.ts](../../web/app/src/timeline.ts)（`waiting` 状态与 `workLabel`）、[App.tsx](../../web/app/src/App.tsx)（`refreshQuota`）与 [Sidebar.tsx](../../web/app/src/components/Sidebar.tsx)（侧栏配额条）。

**两道治理闸门的数据流**：

```text
【上游：提交配额 + 按用户公平派单】
浏览器 POST /api/runs（带 Idempotency-Key）
  ──▶ api / runs.create_run（同一 PG 事务）：
        ① SELECT id FROM users WHERE id=:uid FOR NO KEY UPDATE（只串行该用户自己的并发提交）
        ② 查 (owner_id, idempotency_key) 已存在？──是──▶ 同请求体返回 202 原 run_id，参数不同返 409（均不扣配额）
        ③ 查 ix_attempts_created_at 近 1 小时 attempts >= 20？──是──▶ 429 + Retry-After +“请 N 分钟后再试”
        ④ 写入 runs + attempts(pending) + outbox(pending) + event，NOTIFY outbox ──▶ 202
  ──▶ dispatcher.dispatch_once（有全局 worker 空位才取）：
        ① _eligible_pending_outbox：每个用户全部未结束执行（running + pending）按 attempt.id 排号 <= 3 才有资格
        ② 合格待发记录按 (用户内轮次 pending_rn ASC, user_dispatch.last_sent_at ASC NULLS FIRST, outbox.id ASC) 排序
        ③ 发往 RabbitMQ 等发送确认 → 标 outbox.sent + UPSERT user_dispatch.last_sent_at

【下游：模型并发信号量 + 180s 硬截止 + 第 1 层退牌重试】
worker 子进程 execute()：主循环 chat / 后台 understand / 收尾 compose 共用同一个 GovernedChatModel
  ──▶ _call_with_retry（最多重试 3 次）：
        ┌─ _call_once：
        │   ① Lua 抢 Redis model_slots:<模型>（先清 <= now 过期死牌，未满写入 token，分数 = now + 210s）
        │      抢不到：每 0.2～0.5s 抖动等待；满 2s（并每 2s 刷新）发 Redis run:<id>:live kind="waiting" → 前端“排队等模型…”
        │   ② 拿到牌后调 lease.renew 复核 PG 租约有效，并锚定从借牌起算的 180s call_deadline
        │   ③ 发 HTTP 请求（_DeadlineStream 每次 socket 读写前重算剩余时间；流式必见 data: [DONE]）
        │   ④ finally：立刻 ZREM 归还自己那张 token
        └─ 若在收到 200 正文前遇 429 / 502 / 503 或建连失败（且令牌已归还）：
             不占名额可中断地睡 Retry-After（<=60s）或 1/2/4s+抖动 ──▶ 下一轮重新排队抢牌
```

**测试地图**（M3b 新增 30 项，一个测试对应一个会出事故的场景）：

| 场景 | 测试 |
|---|---|
| 网关迟迟不回响应头，到总截止时间准时掐断 | `test_llm_client.py` · `test_slow_headers_abort_at_total_timeout` |
| 网关持续滴水无换行字节不卡死，掐断后连接池自愈（含跨包 CRLF/裸 CR） | `test_llm_client.py` · `test_newline_free_body_trickle_aborts_at_deadline_and_pool_recovers` |
| 慢 DNS 解析与多候选地址试连共享同一个总截止时间 | `test_llm_client.py` · `test_slow_dns_and_multi_address_connect_share_total_deadline` |
| 单步读超时早于总截止时仍保留 `httpx.ReadTimeout`；代理连接池同样受控 | `test_llm_client.py` · `test_step_read_timeout_before_total_deadline_keeps_httpx_exception`、`test_proxy_mounts_also_receive_deadline_backend` |
| 20 线程并发争抢与多轮交替借还，同时持牌数从不超过上限 | `test_semaphore_pg.py` · `test_concurrent_callers_never_exceed_model_limit` |
| 不同模型计数互不干扰，支持按模型单独覆盖上限 | `test_semaphore_pg.py` · `test_limits_are_isolated_per_model_with_overrides` |
| 旧持有者迟到归还或重复归还，绝不误删别人的活跃名额 | `test_semaphore_pg.py` · `test_releasing_stale_or_duplicate_token_never_frees_others_slot` |
| 强杀遗留的死令牌到期单独回收，同集合内更长寿命的活跃令牌不受影响 | `test_semaphore_pg.py` · `test_crashed_holder_slot_is_reclaimed_individually_while_active_slot_survives` |
| 真实 Redis 验证：429 退避睡眠期间名额已空出，其他请求可借走完成调用 | `test_semaphore_pg.py` · `test_real_redis_slot_is_free_for_others_during_retry_backoff` |
| 流式响应缺 `data: [DONE]` 抛 `LLMIncompleteStream` 且不原地重试 | `test_retry.py` · `test_stream_without_done_raises_incomplete_stream_and_is_not_retried` |
| 响应头前 `429 / 502 / ConnectError` 退牌退避重试成功；进 200 流后断线绝不重试 | `test_retry.py` · `test_pre_output_transient_errors_retry_and_release_slot_while_sleeping`、`test_error_after_streaming_starts_is_never_retried` |
| 连续失败最多重试 3 次；超长 `Retry-After`（>60s）快速失败不卡死 worker | `test_retry.py` · `test_retry_stops_at_three_retries_and_fails_fast_on_long_retry_after` |
| 主循环、并行理解题目、撰写回答共用信号量（上限 1 峰值严格为 1）并收发 `waiting` | `test_worker_pg.py` · `test_all_three_llm_paths_share_semaphore_and_publish_waiting` |
| 主线程报错立刻唤醒后台排队中的理解线程；排队期间丢租约拿牌后不调模型并退牌 | `test_worker_pg.py` · `test_main_thread_failure_wakes_queued_understand_immediately`、`test_lost_lease_while_waiting_for_slot_aborts_before_calling_llm` |
| 治理 Redis 挂掉时拒绝裸奔调模型 | `test_worker_pg.py` · `test_semaphore_redis_down_fails_attempt_without_calling_llm` |
| 提交 + 重新生成共用配额，幂等回放与 `404`/`409` 优先级正确，多用户配额隔离 | `test_quota_pg.py` · `test_quota_counts_submit_and_regenerate_and_preserves_idempotency_and_status_priority` |
| 同一用户 8 并发争最后 1 个配额名额严格只放行 1 个 | `test_quota_pg.py` · `test_concurrent_submissions_for_last_slot_never_exceed_limit` |
| 1 小时滑动窗口与调低上限后的 `Retry-After` 计算准确；历史 500 行下查询命中索引 | `test_quota_pg.py` · `test_sliding_window_and_lowered_limit_compute_accurate_retry_after`、`test_recent_attempts_query_uses_created_at_index_over_history` |
| 单用户 10 道封顶派 3 道且 `seconds_until_due` 安静休眠不空转 | `test_fair_dispatch_pg.py` · `test_single_user_capped_at_three_and_dispatcher_sleeps_without_busy_spin` |
| 第 3 道退避或重发期间，第 4 道绝不越位替补发出 | `test_fair_dispatch_pg.py` · `test_fourth_attempt_never_leapfrogs_third_in_backoff_or_redelivery` |
| 后来的用户 B 在下一个空位优先于重度用户 A 的积压发出（B5 两组场景） | `test_fair_dispatch_pg.py` · `test_latecomer_gets_next_free_slot_ahead_of_heavy_users_backlog` |
| 持有慢任务的用户跨轮次不被快任务插队饿死，且派单网络确认期间不阻塞用户交题 | `test_fair_dispatch_pg.py` · `test_slow_task_user_rotates_fairly_and_publish_does_not_lock_users_row` |
| 前端：“排队等模型…”在各阶段的标题优先级与 SSE `caught_up` 断线自动复位 | `timeline.test.ts:110`、`timeline.test.ts:129` |
| 前端 E2E：侧栏配额条实时增长、满额变红、`429` 拦截提示与“排队等模型…”标题切换 | `e2e/governance.spec.ts:11`、`e2e/governance.spec.ts:64` |

合计：后端单元 **83**、集成 **107**（M3b 前 74、90）；前端单元 **26**、端到端 **36**（M3b 前 24、34）；ruff、oxlint、构建全部通过。

**实验结果**（M3b-7，compose 全套 8 个服务，详细记录见下方 M3b-7 一节）：

| # | 实验 | 结果 |
|---|---|---|
| B1 | A、B 各交 10 道（双副本自训 `C3`，上限 3） | `1,151` 次 `0.5s` `ZCARD` 采样峰值 **`3`**；`241` 个持牌区间微秒级最大重叠 **`3`**；双副本 `111 / 130` 次；`0` 次 `429`；**`20 / 20` 全部完成** |
| B2 | 执行中 `SIGKILL` 持牌 worker 子进程 | 两张死令牌当场保留；`99.2s` 判被害执行 `lease_expired`；借牌后 **`210.56s`**（3.51 分钟）死令牌清除；5 道同伴题 **`5 / 5` 完成**，收尾 3 牌可完整借出 |
| B3 | 上限临时调 8 测网关 429 与第 1 层重试并还原 | 学校网关 `DeepSeek` 实测 `ZCARD` 冲至 **`8`**（深夜未返真实 `429`，10 工具请求遇前置 OpenResty `500` 按设计零重试）；WSL2 确定性假网关真容器链路走通 `Retry-After: 1`（睡 `1.00s`）与指数退避（睡 `2.24s`）退牌重试并 `completed`；还原后上限回 `3`、`.env` `SHA-256` 一致 |
| B4 | 第 21 次提交配额拦截、幂等重放与窗口滑出 | 提交 + 重新生成满 `20 / 20` 后第 21 次新提交与重新生成均 `429`（`Retry-After: 3490`、“请 59 分钟后再试”）；旧幂等键重放仍 `202`；滑出窗口后恢复 `202` |
| B5 | A 先交 10 道、B 再交 1 道（4 槽空余 + 3 槽饱和） | 两组派单顺序均为 `A1 → A2 → A3 → B1 → A4 … → A10`（`22 / 22` 完成），A 全程在途峰值严格为 **`3`** |

## 逐步记录

### M3b-1：按模型并发的 Redis + Lua 信号量与 HTTP 硬截止时间

**改了什么**

- 新增 [src/margin/semaphore.py](../../src/margin/semaphore.py)：`ModelSemaphore`，用 Redis 有序集合 `model_slots:<模型名>` + 一段 Lua 脚本实现跨进程信号量。每次抢名额生成随机令牌 `token`，分数设为到期时刻（`当前 Redis 毫秒时间 + 210 秒`），整键过期时间用 `PEXPIREAT` 对齐集合内最晚到期成员；`release(model, token)` 用 `ZREM` 只删自己那张令牌（遇瞬时 `RedisError` 记告警不覆盖原异常，靠 210 秒 TTL 兜底收回）。
- 修改 [src/margin/llm/client.py](../../src/margin/llm/client.py)：
  - 给 `httpx.Client` 底层的 `httpcore` 连接池（含环境变量代理挂载）换上 `_DeadlineBackend` / `_DeadlineStream`（基于线程隔离的 `ContextVar` `_call_deadline`），让域名解析、多候选地址试连、TLS 握手（含 HTTPS 代理内层 TLS）、每次部分 `send` 与每次 `recv` 全部共享同一个 180 秒绝对截止时间；
  - 流式响应改用 `iter_bytes()` 增量切行（`_iter_sse_lines`，兼容 `LF`、`CRLF` 与裸 `CR`），非流式同样走 `stream()` 按块读取。
- 修改 [src/margin/settings.py](../../src/margin/settings.py)、[.env.example](../../.env.example)：新增 `model_max_concurrency`（默认 `3`）和按模型单独覆盖上限的 `model_concurrency_overrides`（如 `{"C2": 6}`）。
- 修改 [compose.yaml](../../compose.yaml)：`redis` 服务开启 `--appendonly yes` 并挂载命名卷 `redisdata`，容器正常重启后已占用的模型名额和登录限流记录不丢失（默认每秒刷盘，宿主机异常掉电最多丢失最近约 1 秒写入）。
- 测试：[tests/test_llm_client.py](../../tests/test_llm_client.py) 增加本地真 socket 慢响应头、无换行字节滴水与连接池自愈、慢 DNS / 多地址共享截止时间、单步读超时及代理挂载测试；新增 [tests/test_semaphore_pg.py](../../tests/test_semaphore_pg.py)（真实 Redis 并发争抢、按模型隔离与覆盖、迟到/重复释放不误删他人令牌、过期与未过期令牌共存时逐成员回收）。

**为什么**

1. **为什么不用简单的 Redis `INCR / DECR` 整数计数器**：拿着名额的 worker 子进程一旦被 `kill -9`（如 Celery 硬时限或 OOM），永远执行不到 `DECR`，整数计数器就会永久少一个名额；而给整个键设过期时间又会把别人正在跑的计数一起清零。用有序集合“一个令牌占一行、分数存各自到期时间”，崩溃进程留下的死令牌到期后会被下一次申请的 `ZREMRANGEBYSCORE` 自动扫走，迟到归还的旧进程 `ZREM` 也删不到别人的令牌。
2. **为什么有了 210 秒 TTL，还要重写 `client.py` 的 180 秒硬截止时间**：`httpcore` 每次底层 `recv` 前都会用固定的 `READ_TIMEOUT`（60 秒）重设 socket 超时，且 `httpx.Response.iter_lines()` 没读到换行符 `\n` 前一直在内部缓冲不返回。如果网关每几秒滴水吐几个不带换行的字节，原来的外层循环检查永远跑不到，一次调用能拖过 210 秒——导致 Redis 名额已经过期被别人抢走，旧连接却还在占着网关并发，场上实际并发冲破上限。把硬截止压到底层每次 socket 操作前，保证活着的进程最晚在 180 秒准时掐断连接，留出整整 30 秒安全余量再归还名额。

**一个具体例子**

`DeepSeek` 上限为 3。三个 worker 分别在 `t = 0s` 抢到令牌 `tok_1`、`tok_2`、`tok_3`（Redis 里分数都是 `210_000 ms`）：
- 第四个调用在 `t = 1s` 调 `try_acquire("DeepSeek")`：Lua 先清掉 `<= 1_000` 的过期成员（0 条），看到 `ZCARD == 3 >= 3`，返回 `None`；
- 如果拿着 `tok_2` 的请求网关一直慢速吐无换行数据，到 `t = 180s` 剩余时间耗尽时 `_DeadlineStream.read` 直接抛 `LLMTimeout`，`with self.http.stream(...)` 立刻关掉这条 TCP 连接，随后 `release` 删掉 `tok_2`（M3b-2 接入时从申请令牌起算预算，确保申请到进入 HTTP 之间的耗时也不会吃掉这 30 秒安全余量）；
- 如果拿着 `tok_3` 的 worker 在 `t = 10s` 被 `kill -9`，没人调 `release`，到 `t = 210.1s` 下一个请求调 `try_acquire` 时，`ZREMRANGEBYSCORE` 把 `tok_3` 清掉并发出新令牌。

**怎么验证的**

- `conda run -n margin ruff check src tests scripts` 通过；
- `conda run -n margin pytest`（含真 socket 慢响应头与无换行滴水测试）通过；
- `conda run -n margin pytest -m integration`（含真实 Redis 多线程争抢与 TTL 回收测试）通过。

**建议重点看**

- [semaphore.py](../../src/margin/semaphore.py) 开头的 docstring 与 12 行 `ACQUIRE_SLOT` Lua 脚本；
- [client.py](../../src/margin/llm/client.py) 的 `_run_with_deadline`（怎么区分“被总截止压短导致的 `LLMTimeout`”和“正常的单步 `ConnectTimeout / ReadTimeout`”）以及 `_DeadlineStream.start_tls`（HTTPS 握手返回新流时为什么要继续包一层）。

### M3b-2：Worker 统一治理包装、异常分层与“排队等模型…”

**改了什么**

- 修改 [src/margin/semaphore.py](../../src/margin/semaphore.py)：新增 `GovernedChatModel` 与 `SlotWaitCancelled`。在底层 `ChatModel` 外包一层：每次 `chat` / `complete` 先轮询 `try_acquire`（未抢到时用 `stop_event.wait(0.2～0.5s 抖动)` 可中断睡眠，最长排队 10 分钟），拿到名额后调 `verify_lease()` 向 PG 复核租约并锚定从借牌时刻起算的 `180 秒` `call_deadline`（配合 [client.py](../../src/margin/llm/client.py) 的 `call_deadline` 上下文），最后在退出 HTTP 流后的 `finally` 中归还名额。同一次执行内任一线程排队满 `2 秒` 时发 `waiting` 提示（并每 2 秒周期刷新，只有最后一个排队超 2 秒的线程离开时才发清除片段）。
- 修改 [src/margin/lease.py](../../src/margin/lease.py)：`LeaseKeeper` 新增 `lost` 事件与 `on_lost` 回调，后台续租发现 `renew() == False` 时立刻唤醒正在排队抢名额的线程。
- 修改 [src/margin/understand.py](../../src/margin/understand.py)、[src/margin/compose.py](../../src/margin/compose.py)：显式放行 `(LeaseLost, SlotWaitCancelled, redis.RedisError, OperationalError)`，只对真正的模型报错或格式解析错误做降级，不再吞掉租约失效、数据库断连与治理故障。
- 修改 [src/margin/worker.py](../../src/margin/worker.py)：`execute_attempt` 注入进程级缓存的 `_semaphore()`；`execute` 用 `GovernedChatModel` 统一包住 `make_llm(held.model)`（完整保留 `_llm_for` 的多副本路由与 HTTP 连接池复用），主循环、`understand`、`compose` 三处全部受控；退出 `try` 时在 `finally` 置位 `stop_waiting` 唤醒后台理解线程，并为 `lease.fail` / `lease.finish` 补齐 `LeaseLost` 收口。
- 修改前端 [web/app/src/timeline.ts](../../web/app/src/timeline.ts)、[useRunStream.ts](../../web/app/src/useRunStream.ts)、[components/Work.tsx](../../web/app/src/components/Work.tsx)：支持 `kind="waiting"` 实时片段；`workLabel` 在未吐出回答首字前将“排队等模型”排在“正在撰写回答”之前（而正在流式输出思考 `live` 时保持“正在思考”）；收到实际内容片段、换 `epoch`、终态事件或 SSE 重连 `caught_up` 时自动清零 `waiting`。
- 测试：[tests/test_worker_pg.py](../../tests/test_worker_pg.py) 新增 4 个集成测试（三路径共用上限 1 峰值严格为 1 且收发 `waiting`、主线程失败秒唤醒后台排队理解线程、排队期间丢租约拿牌后不调模型并退牌、治理 Redis 挂掉拒绝裸奔调模型）；[web/app/src/timeline.test.ts](../../web/app/src/timeline.test.ts) 新增排队标题切换与 `caught_up` 断线复位测试。

**为什么**

1. **为什么只包 `make_llm(held.model)` 一处就能管住三条路径，还不能把 `GovernedChatModel` 缓存进 `_llm`**：`_llm(model, replica)` 是跨任务的进程级缓存（为了复用 `httpx.Client` 连接池）；而 `stop_waiting`、`keeper.lost`、`DeltaPublisher` 都是“这一次 attempt”独有的。在 `execute` 里把进程级复用的 `raw_llm` 套一层轻量的 `GovernedChatModel`，既保住了底层连接池，又让主线程和后台理解线程共享同一次执行的取消开关和实时推送器。
2. **为什么要区分 `keeper.lost`（真丢租约）和 `stop_waiting`（主线程结束/报错叫停后台）**：主线程加载语料报错时，租约本身还是有效的——主线程需要正常调 `lease.fail` 写失败原因，同时用 `stop_waiting` 让后台还在等名额的理解线程静默撤退；而如果是真丢了租约（`keeper.lost` 或借牌后 `verify_lease` 返回 `False`），所有线程都必须抛 `LeaseLost`，绝不再调模型、也不再写库。
3. **为什么 `waiting="1"` 要每 2 秒周期重发，同时前端在 `caught_up` 先清零**：Redis pub/sub 不落库不补发。如果断线期间 worker 已经拿到了名额，`waiting=""` 清除消息丢了，重连后 `caught_up` 先清零能防止界面永久卡死在“排队等模型…”；反过来如果用户在中途按 F5 刷新页面时 worker 仍在排队，后端每 2 秒的周期重发又能让新页面在 2 秒内恢复显示“排队等模型…”。

**一个具体例子**

学校网关 `DeepSeek` 3 个名额已被别的题占满，此时新题 `attempt 15` 进来：
- 主线程（第 0 步）和后台线程（`understand`）同时向 Redis 抢名额失败，各自进入 `0.2～0.5s` 抖动打盹；
- 满 `2.0s` 时，发出 `delta(kind="waiting", text="1")`，页面过程区标题从“正在准备资料…”切换成“排队等模型…”；
- `2.6s` 时别的题退还 1 张名额，主线程抢到、向 PG `renew` 核对租约有效后开始流式思考——即使后台 `understand` 还在等下一张名额，前端一收到首个 `reasoning` 思考片段就把标题切到“正在思考 · 已完成 0 步”，绝不遮挡实时思考；
- 等主循环 `finalize` 交卷后进入 `compose`，若此时又撞上满额超过 2 秒且尚未吐出回答首字，标题会如实显示“排队等模型 · 已完成 n 步”，一拿到名额写出首字立刻切为“正在撰写回答 · 已完成 n 步”。

**怎么验证的**

- 后端：`ruff check src tests scripts`、`pytest`、`pytest -m integration` 全部通过；
- 前端：`npm run lint`、`npm test`、`npm run build`、`npx playwright test` 全部通过。

**建议重点看**

- [semaphore.py](../../src/margin/semaphore.py) 的 `GovernedChatModel._acquire_slot` 与 `_call_once`（`_notified_waiters` 计数、借牌起算的 `call_deadline`、拿到牌后的 `verify_lease`）；
- [worker.py](../../src/margin/worker.py) 里 `execute` 的 `try / except / finally` 顺序（为什么 `stop_waiting.set()` 放在 `finally`）；
- [timeline.ts](../../web/app/src/timeline.ts) 的 `workLabel` 判断先后顺序与 `caught_up` 复位。

### M3b-3：流式 `[DONE]` 终止校验与第 1 层单次调用重试

**改了什么**

- 修改 [src/margin/llm/client.py](../../src/margin/llm/client.py)、[src/margin/llm/__init__.py](../../src/margin/llm/__init__.py)：
  - 新增 `LLMIncompleteStream`：`_chat_stream` 读完流时若未见过 `data: [DONE]` 就抛异常，拒绝把半截思考、半截正文或半截工具参数当正常回复返回；
  - 新增 `is_retryable_before_output(exc)`：只有还没进入 `200 OK` 正文读取阶段（`_after_response_start` 未置位）且属于 `HTTP 429 / 502 / 503` 或响应头前连接异常（`ConnectError / ConnectTimeout / PoolTimeout / ReadError / RemoteProtocolError`）才允许第 1 层重试。
- 修改 [src/margin/semaphore.py](../../src/margin/semaphore.py)：在 `GovernedChatModel` 外层加入 `_call_with_retry`（最多重试 3 次，指数退避 `1 / 2 / 4 秒 + 抖动`，若响应带 `Retry-After` 且 `<= 60 秒` 则按它等待，超过 60 秒直接快速失败）。重试循环包在 `_call_once` 之外——每次失败先走完 `_call_once` 的 `finally` 归还 Redis 名额，**退避睡眠期间不占用任何模型名额**，睡醒下一轮重新排队申请。
- 测试：新增 [tests/test_retry.py](../../tests/test_retry.py)（无 `[DONE]` 抛 `LLMIncompleteStream` 且不重试、`429 / 502 / ConnectError` 退避重试成功且睡眠期释放名额、已进入流式正文或纯 `tool_calls` 分片后断流绝不重试、超 3 次与超长 `Retry-After` 快速失败）；[tests/test_semaphore_pg.py](../../tests/test_semaphore_pg.py) 增加真实 Redis 退避睡眠期他人借牌测试。

**为什么**

1. **为什么重试循环要包在“借牌 / 还牌”外面，而不是拿着牌睡 1、2、4 秒**：遇到 `429` 本来就说明下游网关此刻已经满载了。如果拿着 Redis 名额原地睡觉，别的排队任务也借不走，大家干耗着；更糟的是退避期间名额白白空占。先退牌、再可中断地睡 `stop_event.wait(delay)`、醒来重新抢牌，既不空占资源，丢租约时也能立刻取消退避。
2. **为什么不能只看 `on_delta` 有没有被调用来判断“能不能重试”**：`_chat_stream` 里模型输出工具调用参数（`tool_calls`）时根本不会调 `on_delta`。用“是否已跨过 `200 OK` 响应头进入读正文阶段”结合 `saw_delta` 双重把关，只要网关已经开始吐 `200` 流（不管吐的是思考、正文还是工具参数）后中途断线，一律交给 M4 的整次执行级恢复，绝不在单次调用层重发造成重复半截话。

**一个具体例子**

`DeepSeek` 上限为 3，某次网关侧其他业务也在调，第 3 个调用撞上网关返回 `HTTP 429`（头里带 `Retry-After: 2`）：
- `_chat_stream` 在 `response.raise_for_status()` 抛 `HTTPStatusError(429)`（此时还没进正文，`_after_response_start` 为假）；
- `with self.http.stream(...)` 先关掉响应，接着 `_call_once` 的 `finally` 从 Redis `ZREM` 退掉这张令牌；
- `_call_with_retry` 算出睡 `2.0 + 抖动` 秒，睡眠期间其他就绪请求可以借走名额；
- 2 秒后醒来重新调 `_call_once` 抢牌、核对租约、重发请求，拿到完整 `data: [DONE]` 流返回。

**怎么验证的**

- `conda run -n margin ruff check src tests scripts` 通过；
- `conda run -n margin pytest` 通过；
- `conda run -n margin pytest -m integration` 通过。

**建议重点看**

- [client.py](../../src/margin/llm/client.py) 的 `is_retryable_before_output` 与 `saw_done` 检查；
- [semaphore.py](../../src/margin/semaphore.py) 的 `_call_once` 与 `_call_with_retry` 两层分工（一眼能看清 `finally` 还牌发生在 `stop_event.wait(delay)` 之前）。

### M3b-4：每人每小时 20 次提交配额 + `/auth/me` 配额返回

**改了什么**

- 新增迁移 [migrations/versions/0009_quota_and_dispatch_cursor.py](../../migrations/versions/0009_quota_and_dispatch_cursor.py)，修改 [src/margin/models.py](../../src/margin/models.py)：
  - `attempts` 表新增 `ix_attempts_created_at` B+ 树索引；
  - 新建两列小表 `user_dispatch(owner_id PK FK users.id ON DELETE CASCADE, last_sent_at)` 供下一步 `M3b-5` 公平投递记录游标（不改 `users` 表，避免派单事务与用户提交配额锁撞在同一行上）。
- 修改 [src/margin/settings.py](../../src/margin/settings.py)、[.env.example](../../.env.example)：新增 `hourly_submission_limit`（默认 `20`）。
- 修改 [src/margin/runs.py](../../src/margin/runs.py)：
  - 新增 `QuotaExceeded(retry_after)` 与 `count_recent_attempts`；
  - `create_run` 与 `regenerate` 统一按“先锁 `users` 行（`FOR UPDATE`）→ 先处理不扣配额的前置分支（`create_run` 的幂等键回放、`regenerate` 的 `404` / `409`）→ 取 `clock_timestamp()` 统计近 1 小时 `attempts` → 写入新记录”的顺序执行。
- 修改 [src/margin/api.py](../../src/margin/api.py)：`Me`（`GET /auth/me` 与 `POST /auth/login`）返回 `{ username, quota_used, quota_limit }`；`QuotaExceeded` 映射为 `HTTP 429` + `Retry-After` 头 + 中文分钟提示。
- 测试：新增 [tests/test_quota_pg.py](../../tests/test_quota_pg.py)（提交 + 重新生成满额 `429`、满额时幂等重放仍 `202`、执行中重新生成优先 `409`、8 线程并发抢最后 1 个名额不穿限、滑动窗口与调低上限后的 `Retry-After` 计算、以及 500 条历史数据下的 `EXPLAIN` 索引命中测试）。

**为什么**

1. **为什么配额直接查 PG `attempts` 表而不另放 Redis**：每次提交或重新生成本来就要在 PG 事务里插入 `attempts` 行。直接在同一事务里查询，天然与业务落库同生共死——不会出现“Redis 扣了次数但 PG 写库失败白扣额度”或“Redis 重启配额清零”的双写不一致。
2. **为什么必须先 `SELECT id FROM users ... FOR UPDATE`，且拿到锁后用 `clock_timestamp()` 而不是 `now()`**：PG 默认 `READ COMMITTED` 隔离级别下，两个并发请求不加锁会同时读到 `19` 并双双插入冲到 `21`；锁住当前用户在 `users` 表的行只串行化该用户自己的提交（仅 1～2 毫秒），丝毫不影响其他用户。而 PG 的 `now()` 返回事务开始时刻，若在等行锁上花了时间就会偏早，拿到锁后调 `clock_timestamp()` 才是真实当前时刻。

**一个具体例子**

用户 `alice` 在 `10:05` 到 `10:50` 之间一共提交 + 重新生成了 20 次：
- `10:55` 她第 21 次提交新题 `k21`：锁住 `users` 行后查出近 1 小时有 20 条记录（最早一条是 `10:05`），抛 `QuotaExceeded(600)`，API 返回 `429`、`Retry-After: 600`、“本小时提交次数已达上限，请 10 分钟后再试”；
- `10:56` 浏览器网络抖动重发了刚才已经成功的 `k20`：锁住 `users` 行后先命中 `(owner_id, idempotency_key)` 已有记录，直接返回 `202` 和原 `run_id`，不会被 `429` 误拦；
- `11:06` 她再交 `k21`：`10:05` 那条已滑出 1 小时窗口，近 1 小时剩 19 条，顺利放行。

**怎么验证的**

- `conda run -n margin ruff check src tests scripts` 通过；
- `conda run -n margin pytest` 与 `conda run -n margin pytest -m integration`（含 `0009` 迁移与 `EXPLAIN` 索引检查）通过。

**建议重点看**

- [runs.py](../../src/margin/runs.py) 的 `_lock_user`、`_check_quota` 以及 `create_run` / `regenerate` 里锁与分支的先后顺序；
- [0009_quota_and_dispatch_cursor.py](../../migrations/versions/0009_quota_and_dispatch_cursor.py) 注释里“为什么 `user_dispatch` 不加在 `users` 表上”。

### M3b-5：每人同时最多 3 道 + 跨轮严格公平投递

**改了什么**

- 修改 [src/margin/settings.py](../../src/margin/settings.py)、[.env.example](../../.env.example)：新增 `user_max_active_runs`（默认 `3`）。
- 修改 [src/margin/dispatcher.py](../../src/margin/dispatcher.py)：
  - 明确 `dispatcher` 为单实例部署约束；
  - 新增 `_eligible_pending_outbox(user_max_active)`：按用户对全部未结束执行（`Attempt.status IN ('running', 'pending')`）以 `Attempt.id` 排号 `user_pos`，只有 `user_pos <= 3` 且还在 `outbox` 待发的记录才具备投递资格；
  - `dispatch_once` 对合格到期记录按用户内编轮次号 `pending_rn`，左连 `user_dispatch` 表按 `(pending_rn ASC, last_sent_at ASC NULLS FIRST, Outbox.id ASC)` 取前 `min(free, BATCH)` 条，外层显式 `FOR UPDATE OF outbox SKIP LOCKED`，每发成一条就 `UPSERT user_dispatch.last_sent_at = clock_timestamp()`；
  - `seconds_until_due` 复用同一个 `_eligible_pending_outbox` 子查询，没有合格待发记录时返回 `TICK_SECONDS` 安静休眠。
- 测试：新增 [tests/test_fair_dispatch_pg.py](../../tests/test_fair_dispatch_pg.py)（单用户 10 道封顶 3 道且 `seconds_until_due` 不返回 `0` 空转、第 3 道退避或重发时第 4 道绝不越位、后来的 B 在下一个空位优先于 A 的积压发出、持有长跑慢任务的 B 跨轮次不被快任务饿死且派单确认期间不阻塞用户交题；同步将 [runs.py](../../src/margin/runs.py) 的用户配额锁细化为 `FOR NO KEY UPDATE`，与首次插入 `user_dispatch` 的外键 `FOR KEY SHARE` 完全兼容）。

**为什么**

1. **为什么资格门槛要给“全部未结束执行（`running + pending`）”统一排号 `user_pos <= 3`，而不是只数“已在途 `< 3`”**：如果 A 的第 3 道刚因 RabbitMQ 确认超时进入 2 秒退避（此时 `Outbox.status = 'pending'`，不算在途），只数在途 `< 3` 会把第 4 道越位发出去；等 2 秒后第 3 道也发出去，或者之前超时那条消息其实被 RabbitMQ 收下了，A 就会冲到 4 道在途。按 `Attempt.id` 固定排前 3 名，前 3 道没退场前第 4 道永远没资格动，顺带让 `seconds_until_due` 在退避期也精确睡第 3 道的退避秒数而不空转。
2. **为什么同轮次内按 `user_dispatch.last_sent_at` 排序，而不按“当前在跑题数 + 轮次”排序**：如果按当前在跑题数排序，用户 B 有一道耗时 3 分钟的慢题在跑，而另一个槽位里快题用户 A、C、D 每 20 秒跑完一轮（跑完那一刻在跑数是 0，比 B 的 1 小），B 提交的第 2 道题就会被源源不断的快题一直插队饿死。按“谁最久没被派过单”轮转，每个有资格的用户严格轮流拿槽位。

**一个具体例子**

全局 4 个 worker 槽位。用户 A 一口气交了 10 道题（`A1～A10`）：
- 第一轮 `dispatch_once`：只有 `A1, A2, A3` 满足 `user_pos <= 3`，发出 3 道后停止（留 1 个全局空位），`seconds_until_due` 看到已无合格待发记录，返回 `10s` 安静休眠；
- 5 秒后用户 B 提交 `B1` 并 `NOTIFY outbox`：dispatcher 立刻醒来，`B1` 是 B 的 `user_pos = 1` 且 `last_sent_at IS NULL`，马上填入第 4 个空位；
- 若当时只有 3 个全局槽位已被 `A1～A3` 占满，`B1` 进 `outbox` 等候；一旦 `A1` 跑完释放空位，`A4` 和 `B1` 的 `pending_rn` 都是 `1`，但 `B` 的 `last_sent_at` 为 `NULL` 排在 `A` 前面，唯一空位立刻派给 `B1`。

**怎么验证的**

- `conda run -n margin ruff check src tests scripts` 通过；
- `conda run -n margin pytest` 与 `conda run -n margin pytest -m integration` 通过。

**建议重点看**

- [dispatcher.py](../../src/margin/dispatcher.py) 的 `_eligible_pending_outbox`、`dispatch_once`（为什么窗口函数放子查询、外层写 `FOR UPDATE OF outbox`）与 `seconds_until_due`。

### M3b-6：前端侧栏配额条、429 反馈与治理 E2E 测试

**改了什么**

- 修改 [web/app/src/api.ts](../../web/app/src/api.ts)：`Me` 接口新增 `quota_used` 与 `quota_limit`。
- 修改 [web/app/src/pages/LoginPage.tsx](../../web/app/src/pages/LoginPage.tsx)、[web/app/src/App.tsx](../../web/app/src/App.tsx)：
  - `LoginPage` 登录成功后把完整的 `Me`（含刚查出的配额）交给 `App`，避免刚进首页时配额条还要多闪一次；
  - `App` 维护当前账号的 `quota`，在启动 `GET /auth/me`、登录成功、提交新题（`onCreated`）、点重新生成（`RunPage` 回调）以及收到 `429` 时刷新配额；用 `sessionVersion` + 递增序号 `quotaSeqRef` 保证切换账号或连续两次刷新时绝不被晚到的旧响应倒写。
- 修改 [web/app/src/components/Sidebar.tsx](../../web/app/src/components/Sidebar.tsx)、[web/app/src/styles/login.css](../../web/app/src/styles/login.css)、[web/app/src/styles/clean.css](../../web/app/src/styles/clean.css)：
  - 侧栏底部 `.account` 区新增 `本小时已用 X / Y 次` 与 `.quota` 进度条（复用 `clean.css` 预留的窄栏收起隐藏、悬停淡入动画，并让 `.history` 在展开时可独立纵向滚动，历史较多时也不挤掉底部的账号与配额条）；配额用满时加上 `.is-full` 切换为朱批警示色 `var(--cite)`。
- 修改 [web/app/src/components/Composer.tsx](../../web/app/src/components/Composer.tsx)、[web/app/src/pages/RunPage.tsx](../../web/app/src/pages/RunPage.tsx)：提交新题或点“重新生成”收到 `429` 时除展示后端返回的中文剩余分钟提示外，同步触发 `onQuotaChanged` 把侧栏进度条校准到最新满额状态（例如另一个标签页刚把配额用完时）。
- 修改 [web/app/e2e/mock-api.mjs](../../web/app/e2e/mock-api.mjs)、新增 [web/app/e2e/governance.spec.ts](../../web/app/e2e/governance.spec.ts)：假 API 补齐 `/auth/login` 与 `/auth/me` 的配额字段、`Idempotency-Key` 幂等回放、按用户 1 小时提交配额拦截以及 `/__next_wait_slot` 模型排队信号模拟；新增端到端测试覆盖配额条增长、满额 `429` 拦截与“排队等模型…”过程标题切换。

**为什么**

1. **为什么配额不在前端本地自己 `+1`，而是交由 `GET /auth/me` 刷新**：1 小时滑动窗口不仅会随新提交增加，也会随 1 小时前的旧提交滑出窗口而减少，还可能被用户在另一个浏览器标签页消耗。只在“提交成功 / 重新生成 / 撞上 429”这几个节点顺手调一次轻量的 `GET /auth/me`，前后端永远以数据库 `attempts` 表同源口径为准，也省去了后台轮询定时器。
2. **为什么收到 `429` 时也要调一次 `onQuotaChanged`**：假设用户开了两个标签页，在 B 标签页把配额用到了 `20 / 20`，回到 A 标签页时侧栏还停在 `18 / 20`；点发送收到 `429` 的瞬间刷新一次 `/auth/me`，侧栏立刻跳到 `20 / 20` 标红，用户一眼就能看懂为什么被拦下。

**一个具体例子**

`test_quota`（测试上限 2 次/小时）登录进首页，鼠标移到左侧栏，底部显示 `本小时已用 0 / 2 次`：
- 提交第 1 道题，跳进题目页，侧栏更新为 `1 / 2 次`（进度条 50%）；
- 跑完后点右上角“重新生成”，侧栏更新为 `2 / 2 次`（进度条 100% 变朱批红）；
- 再点“重新生成”或在底部输入框发新题，页面弹出 `本小时提交次数已达上限，请 60 分钟后再试`，不会多出半条废执行。

**怎么验证的**

- `npm run lint`（`oxlint` 0 警告 0 错误）、`npm test`（`vitest`）、`npm run build`（`tsc -b && vite build`）全部通过；
- `npm run e2e`（Playwright 全套端到端测试，含新增 `governance.spec.ts`）全部通过。

**建议重点看**

- [App.tsx](../../web/app/src/App.tsx) 的 `refreshQuota`（`quotaSeqRef` + `getSessionVersion` 防旧响应覆盖）与 [Sidebar.tsx](../../web/app/src/components/Sidebar.tsx) 的 `.account-quota` / `.quota` 结构；
- [governance.spec.ts](../../web/app/e2e/governance.spec.ts) 的两个端到端用例。

### M3b-7：实验验证（B1～B5）

**实验环境与模型配置**

- 服务栈：WSL2 Docker Compose 全套 8 个服务（`postgres`、`redis` 开启 AOF 持久化、`rabbitmq`、`embedding`、执行迁移 `0009` 后退出的 `migrate`，以及 `api`、`worker`、`dispatcher`）；各实验阶段之间若需清理临时账号与题目，统一删除 `exp_b*` 数据并将自增序列复位至基线 `195`（因此独立实验各自从 run `196` 起号）。
- 模型部署：学校网关 `DeepSeek` 单步耗时较长（约 50～60 秒/步），按作者决定：
  - **B1、B2、B4、B5** 使用实验室服务器 `csu4m`（4 × RTX 3080 10 GiB）部署的两个 `TP=2` 自训 `Qwen3.5-4B` + GRPO RL LoRA **`C3`**（`c3_v3_20261004/ckpt/step-0070`，`vllm 0.24.0`，`--max-model-len 131072`）推理副本，经 WSL2 SSH 隧道映射为容器网桥直连地址 `http://172.18.0.1:18080/v1` 与 `http://172.18.0.1:18081/v1`（用 WSL `/tmp/m3b_c3_override.yaml` 临时覆盖 `api / worker / dispatcher` 的 `MARGIN_LLM_MODEL=C3` 与 `MARGIN_LOCAL_MODELS`，不改动 `.env`）。`worker._llm_for("C3", attempt_id)` 按 `attempt_id % 2` 自动轮流分流至两个副本，全局共用 Redis 信号量键 `model_slots:C3`（默认并发上限 `3`，`worker` 子进程数 `4`）。
  - **B3** 先移除上述临时覆盖文件并重建 `api / worker / dispatcher` 切回学校网关 `DeepSeek`，实测临时将 `MARGIN_MODEL_MAX_CONCURRENCY` 调至 `8`，并配合 WSL2 内确定性 `429` 假网关验证完整容器退牌退避重试链路，结束后字节级还原 `.env`。

**总表**

| # | 实验 | 预期（PLAN §5.10） | 实际 | 结论 |
|---|---|---|---|---|
| B1 | A、B 各提交 10 道题，每 0.5 秒记 Redis 占用名额 | 最大不超过 3，没有 429 失败，20 道全部完成 | `1,151` 次 `0.5s` `ZCARD model_slots:C3` 采样峰值 **`3`**；`MONITOR` 按令牌配对全部 `241` 个成功持牌区间最大重叠 **`3`**；双副本分别承接 `111 / 130` 次调用；`0` 次 `429`、**`20 / 20` 全部 `completed`**（共 202 步） | 通过 |
| B2 | 执行中强杀持牌 worker 子进程 | 名额约 3.5 分钟内收回，其余题照常完成 | 抓准握有主循环 + 后台理解两张令牌的 PID `28` 发送 `SIGKILL` 后令牌当场保留，紧接着提交 5 道同伴题；强杀后 `99.2s` 巡检判被害执行 `lease_expired`；自借牌起 **`210.56s`**（3.51 分钟）探针确认两张过期死令牌已被清除；5 道同伴题 **`5 / 5` 全部完成**，收尾 3 张名额可完整同时借出 | 通过 |
| B3 | 上限临时调到 8 测网关 429 与第 1 层重试，做完改回 | 临时上限 8 生效；遇 429 先退牌再退避重试成功；做完恢复上限 3 | 真实学校网关实测了 `model_max_concurrency=8` 下 Redis `ZCARD` 峰值冲至 **`8`**（深夜低负载未触发真实网关 `429`，10 工具请求遇前置 OpenResty `500` 按设计零重试快速失败）；`429` 退牌退避重试由 WSL2 确定性假网关真容器链路验证：同一调用连续经历 `Retry-After: 1`（睡 `1.00s`）与指数退避（睡 `2.24s`）并先归还名额，run `197` 最终 `completed`；还原后上限回到 `3`、`.env` `SHA-256` 一致 | 通过 |
| B4 | 连续提交到第 21 次（含重新生成与幂等重放） | 第 21 次 429 并给出等待时间；幂等重放不扣；滑出窗口后恢复 | 提交 + 重新生成累计到 `20 / 20`；第 21 次新提交与重新生成均返 `429`（`Retry-After: 3490`，`“本小时提交次数已达上限，请 59 分钟后再试”`）；旧幂等键回放仍返 `202` 原 `run_id`；最早记录距满 1 小时差 3 秒时返 `Retry-After: 3`，滑出窗口后 `/auth/me` 降为 `19 / 20`、新提交恢复 `202` | 通过 |
| B5 | A 先交 10 道、B 再交 1 道 | B 在下一个空位就发出，A 同时运行从不超过 3 道 | 4 槽空余组（A 占 3 留 1 空位，B 立即被派入第 4 槽）与 3 槽饱和组（A1～A3 占满 3 槽、B 入队等候，首个空位优先派给 B）按 `outbox.sent_at` 派单顺序均为 **`A1 → A2 → A3 → B1 → A4 … → A10`**（`22 / 22` 完成），按数据库派单与结束时间重建的 A 全程在途峰值严格为 **`3`** | 通过 |

#### B1 双用户 20 道并发封顶实验

- **操作**：新建 `exp_b1_a`、`exp_b1_b` 两个测试账号，双线程同时登录并各提交 10 道金融/法规检索题（run `196～215`，共 20 道）。
- **观察**：
  1. 后台线程每 `0.5 秒` 采样 `ZCARD model_slots:C3` 与 PG 内两用户各自的在途执行数；
  2. 独立 socket 连接发送 Redis `MONITOR`：每次申请都会生成唯一随机 `token`，只有真正抢牌成功的调用才会在结束时发出配对的 `ZREM model_slots:C3 <token>`；按同一 `token` 配对 `[EVALSHA, ZREM]` 的服务端微秒时间戳，用扫描线算法计算全程任意时刻的 Redis 持牌区间重叠数；
  3. 结束后统计 `worker` 日志中的 HTTP 状态码、双副本命中次数与重试告警。
- **实际**（总耗时 `587.5 秒`）：
  - 20 道题 **`20 / 20` 全部 `completed`**，合计完成 `202` 个工具步，0 失败（其中 19 道提交了 `finalize` 进入撰写回答、1 道触发 Harness 停止条件未进入撰写）；提交完瞬间 `/auth/me` 各自显示 `quota_used = 10, quota_limit = 20`。
  - `1,151` 次 `0.5s` `ZCARD` 采样分布：`{0: 6, 1: 39, 2: 38, 3: 1068}`（92.8% 的采样时刻贴着上限 `3` 满载运行，**最大值为 `3`**，从未出现 `4`）。
  - `MONITOR` 共配对出全部 **`241` 个**成功持牌区间（主循环 202 次 + 理解题目 20 次 + 撰写回答 19 次），各并发度累计持牌时长为 `1 并发: 20.37s`、`2 并发: 21.32s`、`3 并发: 543.98s`、`>= 4 并发: 0.00s`，**微秒级 Redis 持牌区间最大重叠严格为 `3`**。
  - 副本 `18080` 承接 `111` 次、副本 `18081` 承接 `130` 次（合计 `241` 次），`HTTP 429` 为 `0` 次，退牌重试告警 `0` 条；两个用户的单人在途峰值均为 `3`。
- **结论**：通过。`GovernedChatModel` 在 `worker` 一处包装同时管住了主循环、理解题目、撰写回答三条调用路径。

#### B2 执行中强杀持牌 Worker 子进程实验

- **操作**（为确保 100% 命中“子进程手里正握着 Redis 令牌”的瞬间而非撞在工具执行的空档，采用“先抓准靶子进程持牌瞬间执行 `SIGKILL`，紧接着立刻提交 5 道同伴题”的确定性步骤）：
  1. `exp_b2_a` 先提交 1 道多步杜邦分析计算题（run `196`），轮询等到 `attempts` 进入 `running` 且 `ZRANGE model_slots:C3 0 -1 WITHSCORES` 非空：抓到 `attempt 201` 由子进程 `5b55033c7521:28`（PID `28`）持有，且此刻该子进程的主循环（第 0 步）与后台 `understand` 线程同时握有两张令牌（`5bb601d2...` 与 `de9f0aeb...`，剩余寿命均为 `209.95 秒`）；
  2. 立刻在 `worker` 容器内执行 `os.kill(28, signal.SIGKILL)` 强杀该子进程（模拟 OOM 或硬时限强杀，来不及跑 `finally`）；
  3. 紧接着由 `exp_b2_a`、`exp_b2_b` 交替提交 5 道正常题（run `197～201`），同时用 `PSUBSCRIBE run:*:live` 监听实时排队片段。
- **实际**：
  - `SIGKILL` 后 `0.2 秒` 查 Redis：两张令牌仍在 `model_slots:C3` 中（证明非正常死亡确实会留下死令牌）。此时全局 3 张名额只剩 1 张立即可用，Celery 主进程自动补起新子进程；由于多进程争抢受限名额排队常超 2 秒，Redis `run:*:live` 全程收到 **`347` 条** `kind="waiting", text="1"` 排队提示和 **`8` 条** `text=""` 抢到名额后的清除消息（预演轮中在 `210 秒` 死令牌到期前已有 3 道同伴题于 `62.7s / 76.0s / 109.3s` 靠剩余名额提前跑完）。
  - 强杀后 **`99.2 秒`**（最近一次领租/续租满 90 秒到期 + dispatcher 最多 10 秒一轮的巡检间隔）：巡检将 `attempt 201` 标为 `failed`（`error = "lease_expired"`）。
  - 令牌在借牌后 `210 秒`（`SLOT_TTL_SECONDS = 180 + 30`）到期；自最早借牌时刻起 **`210.56 秒`**（约 `3.51 分钟`）轮询探针调用 `try_acquire` 后核实两张死令牌均已从 Redis 消失（由 Lua `ZREMRANGEBYSCORE` 或整键 `PEXPIREAT` 清除）。
  - 强杀后 `264.7 秒`：5 道同伴题 **`5 / 5` 全部 `completed`**；收尾用 `ModelSemaphore.try_acquire("C3")` 一次性连借 3 张名额全部成功并归还，确认没有任何永久泄漏。
- **结论**：通过。

#### B3 临时放大并发上限至 8 与第 1 层退牌重试实验

- **操作**：
  1. 移除 `/tmp/m3b_c3_override.yaml` 并重建 `api / worker / dispatcher` 切回学校网关 `DeepSeek`；字节备份 `.env`（记录原始 `SHA-256`），追加 `MARGIN_MODEL_MAX_CONCURRENCY=8`，以 `MARGIN_WORKER_CONCURRENCY=6` 重建 `worker` / `dispatcher`，在 `worker` 容器内实测 `get_settings().model_max_concurrency == 8`；
  2. 在 `worker` 容器内按当前生效配置构造 `ModelSemaphore(r, default_limit=s.model_max_concurrency)` + `GovernedChatModel`，对真实学校网关 `DeepSeek` 并发发起 8 路单工具流式请求，同时每 `50ms` 采样 `ZCARD model_slots:DeepSeek`；再经 `POST /runs` 提交 1 道完整 10 工具题目（run `196`）；
  3. 因学校网关在当晚深夜低负载时段未返回真实 `429`，按计划在 WSL2 内启动监听 `0.0.0.0:18999` 的确定性假网关（非流式 `understand` 请求返回 JSON，流式请求返回 SSE 片段并以 `data: [DONE]` 结尾；全局第 1 次请求返 `429 + Retry-After: 1`，第 2 次返无 `Retry-After` 的 `429`，第 3 次起正常返 `200`），把 `worker` 的 `MARGIN_LLM_BASE_URL` 临时指向 `http://172.18.0.1:18999/v1`，经 `POST /runs` 提交 run `197` 走完真容器全链路；
  4. 停止假网关，恢复 `.env` 备份并重建 `worker` / `dispatcher` 回默认配置。
- **实际**：
  - **真实网关 8 并发探针（未触发真实 `429`）**：容器内 `effective_limit = 8`，Redis `ZCARD model_slots:DeepSeek` 实测峰值冲至 **`8`**（证明并发上限配置生效）；当晚深夜低负载下 8 路单工具流全部返回 `200 OK`（`tool_calls`），未出现 PLAN 原想靠放大并发撞出的真实网关 `429`。完整 10 工具题目 run `196` 中，后台 `understand`（小请求体）`200 OK` 成功写库，主循环 >16KB 请求体遇到学校网关前置 `openresty/1.27.1.2` 返回 `500 Internal Server Error`；因 `500` 不属于 `{429, 502, 503}` 临时限流/网关抖动白名单，`worker` 零重试快速判为 `llm_http_500`。
  - **真容器确定性 `429` 全链路验证**（run `197`）：
    - 新子进程首次领题时主线程需先花约 2 秒加载语料与 BM25，而无需语料的后台 `understand` 线程率先出击并连续命中前两次 `429`——`worker` 容器日志在同一线程 `ForkPoolWorker-2` 上间隔 `1.007 秒` 连续打印 `第 1/3 次` 与 `第 2/3 次` 退牌退避记录（证明两次重试落在同一次逻辑调用上）：
      `[19:09:13,852] 模型 DeepSeek 调用遇到临时错误（llm_http_429），已归还名额，1.00 秒后第 1/3 次重试`（严格按 `Retry-After: 1` 等待 `1.00 秒`）
      `[19:09:14,859] 模型 DeepSeek 调用遇到临时错误（llm_http_429），已归还名额，2.24 秒后第 2/3 次重试`（无头部时按 `2^1 + 抖动` 等待 `2.24 秒`）
    - 日志打印在 `_call_once` 的 `finally` 归还令牌之后；整轮约 10 秒执行窗口内每 `50ms` 采样 `ZCARD model_slots:DeepSeek`，最大值为 `1`、并在退避等待与调用间隙共采到 `194` 次 `0`（配合 `test_semaphore_pg.py::test_real_redis_slot_is_free_for_others_during_retry_backoff` 的事件断点断言，共同确认退避睡眠期间名额处于释放状态）；
    - 假网关累计收到 `7` 次请求（2 次 `429` + 理解题目 + `search_docs` + 引用提醒 + `finalize` + 撰写回答），run `197` 最终状态为 **`completed`**。
  - **还原校验**：恢复后 `worker` 容器内 `get_settings().model_max_concurrency == 3`，`.env` 文件 `SHA-256` 与实验前完全一致。
- **结论**：通过。

#### B4 每人每小时 20 次提交配额实验

- **操作**：新建 `exp_b4` 登录 → 真实提交第 1 题跑完 → 对第 1 题点 `POST /runs/{id}/regenerate` 跑完 → 暂停 `dispatcher` 连交第 3～20 次 → 测第 21 次新提交、第 21 次重新生成、第 1 题幂等键回放 → 将第 1 条 `attempt.created_at` 拨到距满 1 小时差 3 秒（`clock_timestamp() - interval '3597 seconds'`）测临期 `Retry-After` 与 3.6 秒滑出窗口后恢复，最后清掉暂停期积压测试题并重启 `dispatcher`。
- **实际**：
  - 登录返回 `{"username": "exp_b4", "quota_used": 0, "quota_limit": 20}`；提交 + 重新生成跑完后 `GET /auth/me` 为 `2 / 20`；交满第 20 次后为 `20 / 20`。
  - 第 21 次新提交：`HTTP 429`、`Retry-After: 3490`、`{"detail": "本小时提交次数已达上限，请 59 分钟后再试"}`。
  - 第 21 次对已完成的第 1 题点重新生成：同样返回 `HTTP 429`、`Retry-After: 3490`（同文案，不建废 `attempt`）。
  - 满额 `20 / 20` 时用第 1 题的旧 `Idempotency-Key`（带相同请求体）重发 `POST /runs`：返回 `HTTP 202` 与原 `run_id`，不误拦、不扣配额。
  - 拨到距滑出窗口还差 3 秒时提交：返回 `HTTP 429`、`Retry-After: 3`、`“本小时提交次数已达上限，请 1 分钟后再试”`；睡 `3.6 秒` 后 `GET /auth/me` 自动降至 `19 / 20`，新提交返回 `202`，随后 `/auth/me` 回到 `20 / 20`。
- **结论**：通过。

#### B5 单用户同时运行封顶 3 道与按用户公平轮转实验

- **操作**：分两组覆盖“全局有富余空位”与“全局槽位已被打满”两种真实调度场景：
  1. **组 1（默认 4 个全局 worker 槽位）**：`exp_b5_a1` 一口气连交 10 道题（`A1～A10`），轮询确认前 3 道已被标为 `outbox.status = 'sent'` 且其余 7 道仍为 `pending` 后，`exp_b5_b1` 提交 1 道题（`B1`）；
  2. **组 2（压至 3 个全局 worker 槽位）**：设 `MARGIN_WORKER_CONCURRENCY=3` 重建 `worker` / `dispatcher`，`exp_b5_a2` 连交 10 道题让 `A1～A3` 占满全部 3 个全局槽位，随后 `exp_b5_b2` 提交 `B1` 入队等待，看第一个腾出的空位归谁。
- **实际**：
  - **组 1（4 槽空余）**：B 提交前 A 只有 `3` 道被派出（实时查库快照 `exp_b5_a1` 3 道 `running / sent`、7 道 `queued / pending`，故意空出第 4 个全局槽位）；B 一提交 `B1` 立刻被派入第 4 槽（快照 `exp_b5_b1` 变为 `running / sent`）。按 `outbox.sent_at` 排序的真实派单序列为：`A1 → A2 → A3 → B1 → A4 → A5 → A6 → A7 → A8 → A9 → A10`，`11 / 11` 全部 `completed`。
  - **组 2（3 槽饱和）**：执行中途实时查库确认 `exp_b5_a2` 有 `3` 道 `running`、`7` 道 `queued`，而 `exp_b5_b2` 的 `B1` 处于 `queued` 等候状态（即 B 确在 `A1～A3` 尚未跑完时已入队等待）；当 `A1～A3` 中第一道题完成并 `NOTIFY outbox` 时，`B1`（`pending_rn = 1, last_sent_at IS NULL`）排在 `A4`（`pending_rn = 1, last_sent_at` 非空）之前抢到首个腾出的空位。按 `outbox.sent_at` 排序的真实派单序列同样为：`A1 → A2 → A3 → B1 → A4 → A5 → A6 → A7 → A8 → A9 → A10`，`11 / 11` 全部 `completed`。
  - **A 在途峰值双重核验**：0.2 秒实时轮询采样与按数据库 `[outbox.sent_at, attempts.finished_at]` 记录重建的在途（`running` + 已派发 `pending`）曲线，两组峰值均严格为 **`3`**。
- **结论**：通过。

#### 实验结论与环境还原

- **代码问题**：B1～B5 全部符合预期，未发现需要修改业务代码的问题（无 `M3b-7a` 修复提交）。
- **完整还原核对**：
  - 远端服务器 `csu4m` 已关闭 `m3b_vllm` `tmux` 会话，4 张 RTX 3080 显存全部释放回 `9 MiB` 空闲基线；WSL2 临时 SSH 隧道、监听 `18999` 的 `b3_mock_gate.py` 假网关进程、临时密钥与 `/tmp/m3b_*`、`/tmp/b3_*` 覆盖文件已全部终止并删除；
  - 本地 Docker Compose `api / worker / dispatcher` 已全部运行在原 `.env` 配置下（`DeepSeek`、模型并发上限 `3`、worker 子进程 `4`，B4 暂停过的 `dispatcher` 已恢复运行并在后续 B5 正常派单 22 题），`.env` `SHA-256` 校验未变；
  - 已删除所有 `exp_b*` 临时测试账号及其关联 `runs / attempts / steps / events / outbox / sessions / user_dispatch` 记录并复位序列：`users` 恢复为 `dev`（id 1）与 `m2-other-user`（id 2），`runs` 最大 ID 回到 `195`（共 `193` 行），`sessions` 与 `user_dispatch` 均为 `0` 行，Redis 键集合为空 `[]`，RabbitMQ `celery` 队列 `messages_ready = 0, messages_unacknowledged = 0, consumers = 1`。
