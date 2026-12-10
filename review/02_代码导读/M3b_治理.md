# 代码导读 · M3b：多用户资源治理

方案见 [docs/PLAN.md](../../docs/PLAN.md) §5.10（M3b 部分），[docs/DECISIONS.md](../../docs/DECISIONS.md) D30。运行方式见 `../01_运行链路.md`。

一句话：M3a 区分了“当前是谁”，M3b 防止多个人（或单个人连交几十道题）把下游模型网关和上游工作队列打垮——下游按模型限制全局同时调用数（Redis + Lua 信号量，默认 3）并做首片段前退避重试，上游限制每人每小时最多提交 20 次、每人最多同时运行 3 道、调度器按用户轮流公平派单。

前半部分总览在 M3b-8 收尾时补齐；下方“逐步记录”按提交顺序记录每一步改了什么、为什么、具体例子、验证与 review 重点。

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
- 修改 [src/margin/understand.py](../../src/margin/understand.py)、[src/margin/compose.py](../../src/margin/compose.py)：显式放行 `(LeaseLost, SlotWaitCancelled, redis.RedisError)`，只对真正的模型报错或格式解析错误做降级，不再吞掉租约失效与治理故障。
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

- [semaphore.py](../../src/margin/semaphore.py) 的 `GovernedChatModel._acquire_slot` 与 `_call`（`_notified_waiters` 计数、借牌起算的 `call_deadline`、拿到牌后的 `verify_lease`）；
- [worker.py](../../src/margin/worker.py) 里 `execute` 的 `try / except / finally` 顺序（为什么 `stop_waiting.set()` 放在 `finally`）；
- [timeline.ts](../../web/app/src/timeline.ts) 的 `workLabel` 判断先后顺序与 `caught_up` 复位。

### M3b-3：流式 `[DONE]` 终止校验与第 1 层单次调用重试

**改了什么**

- 修改 [src/margin/llm/client.py](../../src/margin/llm/client.py)、[src/margin/llm/__init__.py](../../src/margin/llm/__init__.py)：
  - 新增 `LLMIncompleteStream`：`_chat_stream` 读完流时若未见过 `data: [DONE]` 就抛异常，拒绝把半截思考、半截正文或半截工具参数当正常回复返回；
  - 新增 `is_retryable_before_output(exc)`：只有还没进入 `200 OK` 正文读取阶段（`_after_response_start` 未置位）且属于 `HTTP 429 / 502 / 503` 或响应头前连接异常（`ConnectError / ConnectTimeout / PoolTimeout / RemoteProtocolError`）才允许第 1 层重试。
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
