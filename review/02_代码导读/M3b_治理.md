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
