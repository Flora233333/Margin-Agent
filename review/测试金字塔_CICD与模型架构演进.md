# 测试金字塔、Pytest / CI 机制与大模型生产架构演进

本文把你在侧边对话和主对话里追问的两大工程板块合为一篇：
* **上篇**：这个项目的 4 层测试到底在测什么、`pytest` 与 `conftest.py` 怎么自动建库扫地、GitHub Actions CI/CD 怎么在云端空机器上跑完全套验证；
* **下篇**：大模型单次调用超时与思考耗尽边界、**商业公司后台如何无感热切模型**、以及 AI Agent 后端面试怎么讲这套系统的架构取舍（Trade-off）。

---

# 上篇：软件测试金字塔、Pytest 机制与 CI/CD

## 问题 1：项目的测试到底是什么？不花钱调真模型怎么测业务？

> **你的原问**：“其实我测试方面不是很了解，能不能结合代码简洁易懂地讲讲这个项目的测试是什么？”

一句话：**测试就是“写一段代码，每次改完功能自动替你把几十种正常和故障场景全试一遍，改坏了立刻标红报警”。**
项目的核心测试原则（`AGENTS.md`）：**一个测试对应一个真会出事故的场景，且全部自动化测试不调真大模型、不花钱、不联网**（后端喂剧本假模型 `tests/fakes.py`，前端喂录制回放假接口 `web/app/e2e/mock-api.mjs`）。

### 项目的 4 层自动化测试金字塔

| 层级 | 命令 / 工具 | 测什么（大白话） | 速度 | 代码里的典型例子 |
|---|---|---|---|---|
| **1. 后端单元测试** | `pytest` | 测**单个函数**的纯逻辑，不连 PG / Redis | ~1 秒 | `test_auth.py`：同一密码哈希两次结果必须不同（随机盐）；`test_loop.py`：喂 `FakeLLM` 验证写笔记后上下文真的被压缩 |
| **2. 后端集成测试** | `pytest -m integration` | 连**真实 PostgreSQL + Redis**，测 SQL、行锁、事务、Cookie、Lua 限流与公平派单（文件名带 `_pg`） | 十几秒 | `test_quota_pg.py`：同用户多线程抢最后 1 个配额严格只放行 1 个；`test_ratelimit_pg.py`：30 线程同时撞登录限流绝不穿限 |
| **3. 前端单元测试** | `npm test`（Vitest） | 不开浏览器，测前端**纯 TS 函数** | < 1 秒 | `auth.test.ts`：地址栏被塞进 `next=https://钓鱼网站` 时必须拦回首页 `/`；`timeline.test.ts`：SSE 断线重连后清零排队状态 |
| **4. 前端端到端（E2E）** | `npm run e2e`（Playwright） | 开**真实无头浏览器**，模拟真人点按钮、登账号、看流式动画和旁注排版 | ~2 分钟 | `auth.spec.ts`：开两个独立浏览器窗口登 A 和 B，验证 B 看不到 A 的题；`replay.spec.ts`：验证长文本回退不与右栏重叠 |

*(注：在这 4 层之上，每个里程碑收尾还有一轮**真实环境故障演练**，如 `V1~V11`、`A1~A6`、`B1~B5`，是在全套 Docker 容器 + 真实大模型上人为 `kill -9` 进程、断网、压并发。)*

所有测试代码打开看都只有固定三步（**准备 → 执行 → `assert` 断言**）：
```python
def test_password_hash_is_salted_and_only_the_right_password_verifies():
    # 1 & 2. 准备并执行
    first, second = hash_password("correct horse"), hash_password("correct horse")
    # 3. 断言（只要有一条为 False，pytest 就立刻标红报错）
    assert first.startswith("$argon2id$") and "correct horse" not in first
    assert first != second
    assert verify_password(first, "correct horse")
```

---

## 问题 2：测试代码里没写清表，为什么 `pytest -m integration` 会自动建库扫地？

> **你的原问**：“测试代码和 `src` 是隔离的吗？我怎么在 `test_other_users_run_returns_404(client, make_client)` 里没看到 `db` 先扫地？哪里配置了要找 `conftest.py`？写了 `@pytest.fixture` 是不管用没用到每个测试都会跑一次吗？”

1. **测试代码和 `src/` 不隔离，而是直接 `from margin.xxx import ...` 调用 `src/` 里的真实业务代码**（`pyproject.toml` 里配了 `pythonpath = ["src"]`）。
2. **`conftest.py` 是 Pytest 规定好的保留文件名**：不需要在任何地方配置，也不要手动 `import conftest`——`pytest` 一启动就会自动扫描 `tests/conftest.py`，把里面所有贴了 `@pytest.fixture` 标签的“准备函数”记进备忘录。
3. **按需触发 + 作用域控制（没用到的绝不白跑！）**：
   Pytest 会检查每条测试函数的**参数名字**，像顺藤摸瓜一样自动拼出依赖链。以你问的这条测试为例：

```python
def test_other_users_run_returns_404(client, make_client):
    submit(client)                                        # A 提交第 1 道题
    other = make_client("test_b")                         # 建账号 B 并登录
    assert other.get("/runs/1").status_code == 404        # B 偷看 A 的题 → 404
```

当你运行它时，Pytest 在后台自动走完下面这条装配链（见 `tests/conftest.py`）：

```text
test_other_users_run_returns_404 要用 (client, make_client)
  └─► client 依赖 make_client
        └─► make_client 依赖 (db, hub)
              ├─► engine  [@pytest.fixture(scope="session")]
              │     👉 整个测试会话只跑 1 次！连上 PG 删掉并新建独立的 margin_test 库，
              │        跑完 alembic upgrade head 建好所有表（完全不碰你平时的开发库）。
              ├─► db      [@pytest.fixture（默认 scope="function"）]
              │     👉 每跑 1 条用到它的测试函数前都跑 1 次！执行 TRUNCATE 清空所有业务表并重置自增 ID 为 1
              │        （所以上面测试敢直接断言 /runs/1，因为表刚被扫干净！）。
              └─► make_client
                    👉 把 FastAPI 的数据库偷梁换柱指向 margin_test，清空 Redis 里的旧登录限流键，注册并登录账号返回客户端。
```

* **如果另一条纯单元测试 `def test_xxx():` 参数里没写 `db` 或 `client` 呢？**
  那 `engine` 和 `db` **一次都不会执行**——所以平时直接跑 `pytest`（默认跳过 `integration`）连 Docker 都不用开，1 秒跑完。

---

## 问题 3：GitHub 上的 CI/CD 是什么？云端数据库里没数据，CI 到底在测什么？

> **你的原问**：“GitHub 上的 CI/CD 是什么？CI 测试的数据库里都没数据，到底是在跑什么？前后端是两台机器吗？CD 又是什么？”

### 1. CI（持续集成）vs CD（持续交付 / 持续部署）
* **CI（Continuous Integration，本项目已配好 `.github/workflows/ci.yml`）**：“自动验卷机器人”。每次你 `git push` 或提 PR，GitHub 自动开全新的云端虚拟机，从零装依赖、做语法体检、跑全套测试，防止“在我电脑上能跑，推上去其实缺文件或把旧功能改崩了”。
* **CD（Continuous Deployment，上线阶段才配）**：“自动发货机器人”。等 CI 全绿通过后，自动把代码打包成 Docker 镜像推到云服务器重启上线。

### 2. 云端空机器、空数据库是怎么测完整业务的？
打开 `.github/workflows/ci.yml` 看，每次你 `git push`，GitHub 会同时分配 **两台全新的 Ubuntu 云主机** 并行开跑：

* **机器 1（`backend` 任务）**：
  1. 先用 Docker 拉起干净的 **`postgres`（`pgvector:pg18`）** 和 **`redis`（`redis:7.4-alpine`）** 容器；
  2. 装 Python 3.11 + `pip install -e . --group dev`；
  3. 依次跑：`pip check`（依赖冲突检查）→ `ruff check`（代码规范）→ `pytest`（84 项单测）→ **`pytest -m integration`（107 项真库集成测试）**。
  * *“空库没数据怎么测？”*——靠的就是问题 2 里的 fixture！每条测试自己现场执行 Alembic 迁移建表、现场创建用户 `test_a / test_b`、现场提交题目、现场调 `dispatcher` 和 `worker` 跑完并查库核对结果。不需要老数据，反而越干净越准！
* **机器 2（`frontend` 任务）**：
  1. 装 Node 24 + `npm ci`；
  2. 依次跑：`oxlint` → `vitest`（27 项前端单测）→ `npm run build`（TS 类型编译 + 打包）→ 安装 Linux 无头 Chromium → **`npm run e2e`（起 `mock-api.mjs` 假后端 + Vite 前端，真浏览器跑完 40 项交互测试）**。

---

# 下篇：大模型调用边界、生产无感热切换与面试架构思考

## 问题 4：180 秒硬截止是整道题 180 秒吗？被掐断后能从半截接着续写吗？

> **你的原问**：“M3b-1 最多单次只能调用 180s，应该不是指单题 180s 吧？下次工具调用后再调用模型就刷新？被掐断的前端是怎么显示的？无法进行接续对吗目前？”

1. **管的是“单次模型 HTTP 调用”，不是整道题**：
   一道题跑 15 步就是 15 次独立的模型调用。第 3 步调模型最多给 180 秒；工具执行完进入第 4 步再调模型时，**重新领一张新令牌、重新获得一个全新的 180 秒倒计时**。（整道题的总上限是 M4 监督者管的 20 分钟。）
2. **流式输出到一半被掐断（或断流少 `[DONE]`）会怎样**：
   * `client.py` 发现流结束前没收到 `data: [DONE]`（或收到 SSE 错误帧）会抛 `LLMIncompleteStream`，超过 180 秒抛 `LLMTimeout`；
   * 已经吐出过半截思考/正文分片的调用**绝不在单步内自动重发**（否则前端页面上会出现两段重叠拼接的半截话）；
   * 主循环因此报错后，这次执行直接标为 `failed`，前端收起半截思考、显示失败提示卡片；目前不支持从“半截句子中间”续写，需要整轮重新生成（到 M4 接管时，也是以**已落库的上一步工具边界**为断点重做当前这一轮，而不是续写半句话）。

---

## 问题 5：为什么测“查一下美的集团的业绩”时，撰写回答会失败退回原始短答案？

> **你的原问**：“我连续测试了几次‘查一下美的集团的业绩’，发现是不是回答生成那里只要没有模型信号量拿，就会直接失败输出原始结果？”

**不是因为没拿到模型信号量！**
* 如果 `compose`（撰写回答）阶段暂时抢不到模型信号量，它会在 `_acquire_slot` 里安静排队（满 2 秒前端标题变成 **`排队等模型 · 已完成 n 步`**），等别人还牌后正常生成，绝不会直接跳过判失败。
* **真正的原因是自训小模型（`Qwen3.5-4B + LoRA C3`）在开放大题上的思考长度耗尽**：
  * `C3` 平时在 10 工具主循环里受过强化学习训练，思考非常精炼（2～3 秒一步）；
  * 但到了最后不带工具的 `compose` 阶段，面对“查一下美的集团的业绩”这种跨年度、几十个财务指标的大题，模型开启 `<think>` 后在思考区反复核对表格列和数字，把单次调用给的 **`max_tokens` 额度全部花在了 `<think>...</think>` 思考里**，一个字的正文还没来得及吐就撞上长度上限结束了（`finish_reason = "length"`，`content` 为空）；
  * `compose.py` 检测到 `empty_reply`，触发了 M2.5 设计的**安全降级兜底**：不让整道辛辛苦苦查了十几步的题白费判失败，而是直接把 `finalize` 已核实的短答案 + 右侧原文依据卡片展示出来，并提示“回答生成失败，上面是提交的答案和依据”。

---

## 问题 6：真正的商业公司后台是怎么实现“不停机无感热切模型”的？

> **你的原问**：“这种模型的切换难道能实现热切换？真正的商业公司背后切换模型是怎么实现的（不是用户层切模型，而是直接后台切）？改一下路由表时如果有很多人在用怎么办，这是不是原子的？”

### 1. 我们当前项目为什么切模型要重启容器？
因为我们把模型地址（`MARGIN_LLM_BASE_URL` / `MARGIN_LOCAL_MODELS`）放在环境变量 `.env` 里，并且 `settings.py` 和 `worker.py` 用 `@cache` 在进程启动时读进内存建好了客户端连接池——所以改了 `.env` 必须重建 `worker`（若改了默认模型名还要带上 `api`）才能读到新配置。

### 2. 商业公司的做法：加一层独立的 **LLM Gateway（模型路由网关）**
商业公司的业务 `Worker` 代码里**永远不写死具体模型的物理地址**，而是统一连向公司内部的模型网关（如 `http://llm-gateway.internal/v1`，开源代表有 LiteLLM / Higress / OneAPI / Kong AI Gateway）：

```text
                       ┌──► 集群 A：DeepSeek-V4 网关
业务 Worker ──► LLM Gateway（内存路由表）
（永远不重启）          └──► 集群 B：自训 Qwen-4B vLLM 双卡副本
```

### 3. 很多人正在用的时候改路由表，是原子的吗？在途请求会断吗？
**完全无感、零中断，而且对单次请求是原子的**，靠的是两条成熟的架构机制：
1. **配置热推送 + 内存指针原子替换（Copy-on-Write）**：
   工程师在后台管理页面把“默认主力模型”从 `DeepSeek` 改成 `Qwen-C3` 点保存 → 配置中心（etcd / Nacos / Redis）毫秒级推送给所有网关节点 → 网关先在内存里组装好新路由表对象，然后用一条**引用赋值（指针切换，天然原子）**替换掉旧路由表。不会有任何一个请求读到“改了一半”的路由表。
2. **新老连接自然分流（Connection Draining）**：
   * **切换前 1 毫秒已经连上的在途流式请求**：TCP/HTTP 流已经建在旧模型 `DeepSeek` 上了，会安稳把剩下的字全部吐完，绝不会吐到一半突然换脑子；
   * **切换后 1 毫秒新进来的请求**：查到新路由表，直接发往 `Qwen-C3`（甚至支持先切 `5%` 流量灰度观察报错率，没问题再推到 `100%`，上游挂了还能自动熔断切回备用模型）。
   * 整个过程人真的只需要在后台改一下配置，业务 `api` 和 `worker` 一个进程都不用重启。

---

## 问题 7：AI Agent 面试时，怎么讲这套架构的 Trade-off（取舍）？

> **你的原问（Codex 侧边）**：“与现实中企业会使用的技术栈组合比如何？不只是单纯炫技，而是做了认真的 trade-off；现在 AI Agent 面试主要问外围的健壮性、失败补发、兜底。”

面试被问“你为什么这么设计后端”时，顺着下面 **4 组取舍 + 容错闭环** 讲，说服力最强：

1. **为什么手写 Harness 循环，不用 LangGraph？**
   * *取舍*：通用框架接原型快，但本项目需要精确控制“写笔记即丢弃历史工具上下文（Note Compaction）”“思考 `reasoning_content` 原样回灌”以及每步状态快照，必须与自训 4B 模型的强化学习（RL）训练轨迹 100% 字节级对齐；手写不到 200 行（`loop.py`），零黑盒魔法，断点续跑也完全可控。
2. **为什么用 PostgreSQL Outbox + RabbitMQ，而不直接 API 调异步任务或只用 Redis 队列？**
   * *取舍*：“写数据库”和“发 MQ 消息”跨两个系统，中间崩溃就会丢单；**事务 Outbox** 让新任务和待发记录同提交同回滚，保证“只要返回 `202` 就一定会被投递”。RabbitMQ 提供原生 `publisher confirm` 和消费者 `ack`；同时坚持 **“PG 是唯一裁判，队列只是唤醒信号”**——就算消息重复投递或队列被清空，前者靠 `lease.claim` 条件更新去重，后者靠 `dispatcher` 按空位背压投递 + 按时间指数退避重发兜底。
3. **为什么设计“PG 持久事件 + Redis 瞬时片段”双层 SSE 事件流？**
   * *取舍*：全走 Redis Pub/Sub 断线刷新就丢历史；每个逐字 token 都写 PG 一道题会放大出上万次写库。拆成两层后，逐字思考/回答走 Redis 内存低延迟转发，每步完整结果与序号 `seq` 落 PG 并通过单连接 `LISTEN / NOTIFY` 推送，兼顾了“打字机实时感”与“随时按 F5 刷新 / `?after=seq` 断线精确续传”。
4. **外围健壮性兜底怎么闭环？（Agent 面试核心加分项）**
   * **防下游被打爆**：Redis ZSET + Lua 分布式信号量（`210s` 独立令牌 TTL + 借牌起算 `180s` `httpcore` 底层硬截止 + 首包前退牌指数退避重试）；
   * **防单用户饿死他人**：PG 用户行锁滑动窗口配额（20 次/小时）+ 单人最多 3 道在途 + `user_dispatch` 跨轮公平轮转；
   * **防静默假死与脏写**：每次写库校验 `lease_epoch`（Fencing Token 挡住旧 Worker 写回），MQ 探测独立 Socket 超时防卡死巡检，配合 M4 的断点接管、操作超时监督者与用户取消即刻断流退牌。
