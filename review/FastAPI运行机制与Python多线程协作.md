# FastAPI / Uvicorn 运行机制与 Python 多线程协作速记

本文汇总你在阅读 `src/margin/api.py`、`compose.yaml` 和 `src/margin/worker.py` 时最困惑的 **5 组底层运行机制问题**：没有 `main()` 的 Web 代码怎么跑起来、进程与线程怎么分工通讯、FastAPI 的“自动注入/异常拦截”怎么工作、以及子线程凭什么能叫停主线程。

---

## 问题 1：整个后端有哪几个进程？它们之间通过什么通讯？

> **你的原问**：“其实我对于整个程序如何启动运行的线程/进程流程有疑问……他们之间通过什么通讯？”

看 `compose.yaml` 的最后三段：同一份 Python 代码镜像，用三条不同的启动命令跑起了 **3 个完全独立的后台服务进程**：
1. **`api`**：`uvicorn margin.api:app --host 0.0.0.0 --port 8000`（接客大门：收 HTTP 请求、推 SSE 事件流）
2. **`dispatcher`**：`python -m margin.dispatcher`（调度员：把 `outbox` 待办发往队列、每 10 秒巡检过期租约与丢消息）
3. **`worker`**：`celery -A margin.worker worker --concurrency 4`（干活车间：1 个主进程 + 4 个子进程，跑 Agent 调大模型）

**最关键的一句话：`api`、`dispatcher`、`worker` 三个进程之间从不直接通话（没有互相发 HTTP 或 RPC）！**
它们全部靠中间的 **PostgreSQL、RabbitMQ、Redis** 三个基础设施传话（在 Docker 虚拟内网里走 TCP）：

```mermaid
flowchart LR
    API["api 进程"]
    DISP["dispatcher 进程"]
    WORK["worker 进程 (×4 子进程)"]

    PG[("PostgreSQL\n唯一业务账本 + LISTEN/NOTIFY")]
    MQ[("RabbitMQ\n任务派单队列")]
    RD[("Redis\n逐字片段 Pub/Sub + 限流/信号量")]

    API -->|"1. 写 run/attempt/outbox + NOTIFY outbox"| PG
    PG -.->|"2. 唤醒扫表"| DISP
    DISP -->|"3. 发送任务消息"| MQ
    MQ -->|"4. 投递给空闲子进程"| WORK
    WORK -->|"5. 领租约 / 每步写库 + NOTIFY run_events"| PG
    PG -.->|"6. 唤醒补读持久事件"| API
    WORK -->|"7. 实时吐字片段 / 抢模型名额"| RD
    RD -.->|"8. 订阅实时片段推给 SSE"| API
```

---

## 问题 2：`api.py` 里连 `main()` 都没有，它是怎么跑起来的？

> **你的原问**：“`api.py` 这个代码是怎么运行的，我没看到他有什么 `main` 这种？1. `uvicorn` 是什么？`--host 0.0.0.0` 是绑定本机 8000 端口吗？2. 从上到下把 `api.py` 跑一遍是不是只会跑外面没有 `def / class` 的顶层代码？那些是干什么的？”

一句话比喻：**`api.py` 只是一本“菜谱 + 价目表”，真正开门营业、带 `while True` 死循环守着 8000 端口的餐厅老板叫 `uvicorn`。**

### 1. `uvicorn` 与 `--host 0.0.0.0 --port 8000`
* **`uvicorn`**：Python 的 **ASGI Web 服务器**。它自带 `main()` 和底层网络死循环，专门负责监听 TCP 端口、把原始 HTTP 字节拆包成 Python 对象交给 FastAPI，再把返回值打包发回浏览器。
* **`--host 0.0.0.0 --port 8000` vs `127.0.0.1`**：
  * `127.0.0.1` 只接“容器自己内部”发来的请求——如果容器里绑 `127.0.0.1`，外面 Windows 浏览器连容器端口会被直接拒之门外；
  * `0.0.0.0` 意思是**“本容器所有网卡上的 8000 端口都接客”**，再配合 `compose.yaml` 里的 `"127.0.0.1:8000:8000"` 映射，你的电脑本机就能访问，同时局域网外人进不来。

### 2. 启动那一刻，从上到下跑 `api.py` 到底干了什么？
执行 `uvicorn margin.api:app` 时，`uvicorn` 先 `import margin.api`（把文件从头到尾执行**唯一的一次**）：
1. **顶层赋值与建总管**：创建 `SESSION_COOKIE = "margin_session"` 等常量，执行 `app = FastAPI(...)` 创建路由总管；
2. **装饰器“登记花名册”（最核心！）**：遇到 `@app.post("/runs")`、`@app.get("/auth/me")`、`@app.exception_handler(...)` 时，Python **不会执行 `def` 里面的业务代码**，而是把“函数对象”登记到 `app` 的通讯录里：
   * *“以后有人发 `POST /runs`，就去调 `create_run` 这个函数！”*
   * *“以后代码里抛了 `QuotaExceeded` 异常，就去调 `quota_exceeded` 这个函数！”*
3. 登记完毕后，`uvicorn` 跑起 `lifespan` 启动 `EventHub` 监听线程，正式开门守着 8000 端口等客人上门。

---

## 问题 3：`uvicorn` 主线程在哪里跑循环？来了请求怎么和工作线程池分工？

> **你的原问**：“`uvicorn` 自己的主线程是什么，他在哪里跑循环？来了消息会发生什么？工作线程池对应 Java 里的什么线程池？”

`uvicorn` 启动后，**主线程**一直在跑 Python 标准库的 **`asyncio` 事件循环（Event Loop）**（底层是操作系统的 `epoll / IOCP` 多路复用监听 8000 端口）。当一个 HTTP 请求到达时，FastAPI 按你写的函数是 `async def` 还是普通 `def` 自动分流：

```text
HTTP 请求进入 8000 端口
   │
   ▼
uvicorn 主线程（asyncio 事件循环）
   ├── 路由是 async def（如 api.py 的 stream_events SSE 长连接）
   │     └─► 直接在主线程运行！遇到 await inbox.get() 等通知时立刻“挂起让出主线程”，
   │         1 个主线程就能同时挂着几百条空闲的 SSE 长连接，几乎不占内存。
   │
   └── 路由是普通 def（如 create_run / login / get_run，里面有同步查 PG / 算 argon2）
         └─► 自动丢进后台【工作线程池】（默认最多 40 个线程）去跑！
             跑完把结果交回主线程发给浏览器——绝不把主线程卡死。
```

* **对比 Java 生态**：
  * `uvicorn` 主线程事件循环 ≈ **Netty 的 Boss/IO EventLoop 线程**（只管非阻塞收发网络事件，绝不能在上面干慢活）；
  * FastAPI 的后台工作线程池（AnyIO Worker ThreadPool）≈ **Spring Boot / Tomcat 的业务工作线程池（`http-nio-exec-*`）** 或 `Executors.newFixedThreadPool(40)`，专门扛同步阻塞的数据库查询和 Argon2 哈希计算。

---

## 问题 4：FastAPI 的三个“自动魔法”是怎么工作的？

### 1. 为什么参数写 `limiter: LoginLimiter` 就能直接当实例用？
> **你的原问**：“我理解 `LoginLimiter` 是数据类型、不是实例，为什么 `login` 里直接 `limiter.hit(key)` 了？为什么不直接在代码里调 `get_login_limiter().hit(key)`？”

看 `src/margin/api.py` 第 141～152 行：
```python
@cache
def get_login_limiter() -> SlidingWindowLimiter:
    settings = get_settings()
    return SlidingWindowLimiter(live.make_redis(settings.redis_url), ...)

LoginLimiter = Annotated[SlidingWindowLimiter, Depends(get_login_limiter)]
```
* **`Annotated[类型, Depends(工厂函数)]` 一石二鸟**：
  * 前半截 `SlidingWindowLimiter` 给编辑器和类型检查看（写 `limiter.` 能自动补全 `.hit()`）；
  * 后半截 **`Depends(get_login_limiter)`** 是给 FastAPI 看的指令：**“在调用路由函数前，先替我执行 `get_login_limiter()`，把返回的实例塞进 `limiter` 参数里！”**
* **为什么整个进程只有一个实例**：靠头顶的 `@cache`（记忆化缓存）——第一次调用时建好 `SlidingWindowLimiter` 存起来，后面第 2～10000 次请求调 `get_login_limiter()` 都直接返回同一个对象（不是因为 `redis_url` 唯一，没加 `@cache` 的话每次请求都会新建一个对象）。
* **为什么不直接在函数体里硬写 `get_login_limiter().hit(key)`**：为了**测试可替换（依赖注入）**！接口测试里只要写一行 `app.dependency_overrides[get_db] = lambda: 测试库`，所有用了 `Depends(get_db)` 的接口就自动切到测试库，业务代码一行不用改。

### 2. 为什么 `GET /auth/me` 函数体里一行查 Cookie 的代码都没有？
> **你的原问**：“我看 `def me(db: DB, user: User)` 直接返回 `username`，完全没有任何 Cookie 的检查啊？”

因为门卫藏在参数 **`user: User`** 里！`User = Annotated[CurrentUser, Depends(current_user)]`：
请求还没进 `def me` 的大门，FastAPI 就先跑了 `current_user`——读 Cookie、算 SHA-256 查 `sessions` 表、判断是否顺延；如果没带 Cookie 或已过期，**在门外就直接抛 `HTTPException(401)` 打回去了**，根本走不到 `def me` 第一行。

### 3. 为什么 `def quota_exceeded(...)` 在整个文件里没人调用却能生效？
> **你的原问**：“为什么我看 `def quota_exceeded(request: Request, exc: QuotaExceeded)` 这个函数在 `api.py` 中没有被调用？”

看它头顶的装饰器（`api.py` 第 248 行）：
```python
@app.exception_handler(QuotaExceeded)
def quota_exceeded(request: Request, exc: QuotaExceeded) -> JSONResponse:
    minutes = math.ceil(exc.retry_after / 60)
    return JSONResponse({"detail": f"本小时提交次数已达上限，请 {minutes} 分钟后再试"}, status_code=429, ...)
```
这叫**全局异常拦截表**（类似 Spring Boot 的 `@ExceptionHandler`）：内层 `runs._check_quota` 只管纯粹的业务逻辑，发现超限直接 `raise QuotaExceeded(wait)`；异常一路往外冒泡到 FastAPI 框架层，FastAPI 查表发现*“哦！`QuotaExceeded` 归 `quota_exceeded` 函数管”*，就自动调用它把异常翻译成带 `Retry-After` 头的 `429` JSON 响应。

---

## 问题 5：为什么子线程能“控制”主线程停下？信号灯是怎么传过去的？

> **你的原问**：“为什么子线程能控制主线程 `worker` 的运行？主线程怎么传给子线程这个信号灯呢？写个简单的代码案例看看？”

**核心真相：Python 里没有任何办法从一个线程安全地“强行杀掉”另一个线程；所谓的“子线程控制主线程”，其实是主线程自己建了一盏共享内存里的“红绿灯（`threading.Event`）”，把同一盏灯递给子线程——子线程负责按红灯，主线程每走一步看一眼灯，看到红灯自己抛异常停下。**

用 25 行最简代码还原 `worker.py` + `lease.py` + `semaphore.py` 的真实配合：

```python
import threading
import time

class LeaseLost(Exception):
    pass

# ---- 子线程：后台每 15 秒续租一次（对应 LeaseKeeper）----
def keep_lease_thread(lease_lost_lamp: threading.Event) -> None:
    time.sleep(1.0)  # 模拟跑了 1 秒后，去 PG 续租发现执行权已被别人接管！
    print("[子线程] 糟糕，租约丢了！按亮红灯！")
    lease_lost_lamp.set()  # 👈 按亮同一盏红灯（内存里一个布尔位变成 True）

# ---- 主线程：执行 Agent 任务（对应 worker.execute）----
def main_worker() -> None:
    # ① 主线程亲手造一盏信号灯（默认是灭的 is_set() == False）
    lease_lost_lamp = threading.Event()

    # ② 把“这盏灯的对象引用”作为参数传给子线程（两边捏着的是内存中同一盏灯！）
    t = threading.Thread(target=keep_lease_thread, args=(lease_lost_lamp,), daemon=True)
    t.start()

    # ③ 主线程在排队等名额、发 HTTP 前、每收到一块流式数据时都看一眼这盏灯
    try:
        for step in range(5):
            # wait(0.4) 比 time.sleep(0.4) 聪明：平时睡 0.4 秒，一旦子线程按亮红灯，0 毫秒立刻惊醒返回 True！
            if lease_lost_lamp.wait(0.4) or lease_lost_lamp.is_set():
                raise LeaseLost("看到红灯，主线程主动撤退！")
            print(f"[主线程] 正常执行第 {step} 步…")
    except LeaseLost as e:
        print(f"[主线程] {e}（退出 with 自动掐断连接、finally 归还 Redis 名额）")

main_worker()
```

* **那万一主线程卡死在一个死循环或没设超时的底层调用里，连“看灯”那一行都走不到怎么办？**
  那就是 `M4` 监督者要补的最后一招：子线程按亮红灯满 60 秒发现主线程还没反应，子线程直接调 `os._exit(1)` 把**整个子进程**一起结束掉（让 Celery 主进程重开一个干净的新子进程，任务由别的 Worker 从断点接管）。
