# 技术决策记录

每条：日期、决定、为什么、考虑过的替代方案。新决策追加在末尾，旧决策被推翻时不删除，写一条新的说明。

---

### D1 · 2026-10-03 · 后端独立成新仓库

- **决定**：从 `D:\competition\finetune` 拆出，新建 `margin-agent` 仓库，只移植 RC6-C Harness。
- **为什么**：finetune 有 3 万行研究代码、密钥文件和比赛数据，不适合公开；独立仓库可以放进简历链接，代码量小便于 review。
- **替代**：在 finetune 内开发（2026-09-17 文档的建议），已放弃。

### D2 · 2026-10-03 · 后端语言用 Python，框架用 FastAPI

- **为什么**：Agent 岗主流是 Python，Harness 本身是 Python；FastAPI 原生异步、SSE 自然、Pydantic 校验。
- **替代**：Java/Spring（两种语言 + RPC，无新价值）；Django（全家桶以同步为主，后台和模板用不上）。

### D3 · 2026-10-03 · 队列用 Celery + Redis，不用 RabbitMQ / Kafka

- **为什么**：Redis 同时承担队列、限流、通知、缓存；任务正确性由数据库租约保证，队列只是“唤醒信号”，可替换。
  Kafka 是事件流平台，适合高吞吐多消费者，不适合少量长任务的确认与取消。
- **替代**：RabbitMQ（只讲原理，不实现切换）。
- **2026-10-06 更新**：队列部分已由 D19 改为 RabbitMQ；Redis 保留限流、通知、缓存。

### D4 · 2026-10-03 · 不用 LangGraph

- **为什么**：需要精确控制每步状态、与训练轨迹对齐；WeSeeker 项目已覆盖 LangGraph 经验。

### D5 · 2026-10-03 · Harness 轻量移植，模型接口原样保留

- **决定**：提示词、工具 schema、消息拼接、笔记压缩、思考回灌原样保留；数据加载、缓存、版本校验重写或删除。详见 MIGRATION.md。
- **为什么**：自训模型依赖模型接口；其余部分是研究期的防御代码，增加理解成本。

### D6 · 2026-10-03 · 依赖管理用 uv，不用 conda

- **为什么**：企业 Python 项目的标准做法（pyproject + lock 文件 + .venv），Docker 镜像里也直接用 uv。新项目不与 AFAC2026 环境混用。

### D7 · 2026-10-03 · BM25 用 scipy 稀疏矩阵自己实现

- **新增依赖**：`numpy`、`scipy`。
- **为什么**：rank_bm25 把每个 block 存成 Python 字典，1.76 万个 block 内存很大；稀疏矩阵缓存只有 41MB、加载 1.3 秒。公式与 rank_bm25 一致。

### D8 · 2026-10-03 · 模型调用失败在 Harness 内直接抛异常

- **为什么**：重试属于服务层（attempt 级重试 + 网关退避），Harness 不吞异常，失败语义只在一处处理。

### D9 · 2026-10-03 · 测试只写企业风格的单元 / 接口 / 集成测试

- **为什么**：作者的要求。每个测试对应一个会出事故的场景；不写 smoke 脚本和哈希校验。

### D10 · 2026-10-03 · 运行环境分两层：Windows 跑 Python，WSL2 Docker 跑基础服务

- **决定**：Python 代码、测试、FastAPI 开发服务器在 Windows 的 `.venv` 里跑；PostgreSQL、Redis、Celery worker 在 WSL2 的 Docker 里跑，通过 localhost 端口互通。细则见 AGENTS.md“运行环境约定”。
- **为什么**：Celery 官方不支持 Windows；Docker 只装在 WSL 里。日常编辑、调试、跑单元测试留在 Windows 最顺手。
- **替代**：全部在 WSL 里开发（仓库放在 WSL 文件系统 + VS Code Remote）。更接近线上 Linux 环境，但与当前 Windows 上的编辑和 AI 助手工作流不一致，暂不采用。

### D11 · 2026-10-03 · 前端设计稿只在本地运行

- **决定**：设计稿放 `web/design/`，用浏览器直接打开，不发布到任何在线平台。

### D12 · 2026-10-03 · 本地 Python 环境改用 conda 环境 `margin`（推翻 D6）

- **决定**：本地开发用 conda 环境 `margin`（`environment.yml`：Python 3.11 + pip + 环境变量），
  依赖仍以 `pyproject.toml` 为准，用 `pip install -e . --group dev` 安装。删除 `.venv` 和 `uv.lock`。
  D10 里“Windows `.venv`”相应改为 `margin` 环境，其余分层不变。
- **为什么**：作者的其他项目都用 conda 管理，统一工具更好维护；原来用的 uv 是随 Hermes 一起装的，
  不是独立安装，卸载或升级 Hermes 会影响本项目。
- **代价**：pip 没有锁文件，依赖只按 pyproject 的版本下限安装。到 M5 写 Dockerfile 时再生成
  固定版本的依赖清单，保证镜像可复现。
- **替代**：保留 uv（锁文件更完善，但多一个工具要学）；conda 环境里再套 uv（两套工具叠加，不采用）。

### D13 · 2026-10-03 · 设计稿按“公共层 + 风格层”拆分 CSS

- **决定**：`base.css` 放结构、组件、动效和来源区交互；`clean.css` / `sketch.css` / `swiss.css` 只用
  `:root[data-style="..."]` 覆盖外观；颜色、字体都走 `tokens.css` 变量。
- **为什么**：作者已认可手绘风，新增简洁风重做和瑞士风时不能影响它；交互（画圈打勾、来源展开等）
  只写一次，三种风格共用。将来写 React 前端时，`base.css` 对应组件样式，风格层对应主题。
- **待定**：最终用哪种风格、字体和配色，由作者看完设计稿后决定。

### D14 · 2026-10-03 · 前端候选方案：简洁风（衬线 + 石墨 + 浅色）与手绘风

- **决定**：主方案为简洁风「批注版式」+ 衬线字体 + 石墨配色 + 浅色；候选二为手绘风。瑞士风保留在设计稿里，不再作为候选。
- **对后端的影响：没有**。两种风格只是同一套前端的两个主题：后端提供的接口、SSE 事件、数据结构完全相同；
  前端也只写一套 React 组件，风格靠 `<html data-style>` 切换 CSS（对应设计稿里 base.css + 风格层的拆分，见 D13）。
- **唯一的差别**：简洁风的页边旁注需要一段“旁注对齐到引用位置”的前端布局逻辑（设计稿 demo.js 第 4 部分），
  手绘风不需要；两者用的数据相同（来源列表 + 每条来源对应的引用位置）。

### D15 · 2026-10-04 · 向量直接存 PostgreSQL（pgvector），精确检索，文档向量沿用 RC6-C 索引 v2

- **决定**：M1 起向量存在 PG 的 `block_vectors` 表（pgvector 扩展，`vector(1024)`），不再用 Chroma 做运行时检索。
  文档向量从 RC6-C 当前用的索引 `rc6-local-qwen3emb06b-q8_0-v2`（RL 环境服务和 E80 都用它，服务器 GPU 建库）
  原样导入（`scripts/import_vectors.py`）；查询向量由本机 CPU 上的 llama.cpp 服务实时计算。不建 HNSW 索引，用精确检索。
- **为什么**：
  - 少维护一个存储；向量和业务数据在同一个库里，以后能用 SQL 一边按条件过滤一边做相似度检索，也支持文档增量入库。
  - 精确检索：1.76 万条顺序扫描约 45ms，相对秒级的模型调用可以忽略；没有近似误差，也没有参数要调。
    pgvector 的 HNSW 有个坑：`ef_search` 默认 40，一次最多只返回约 40 条，而向量路一次要 256 条。
- **验证（2026-10-04）**：
  - 本机 CPU 重算 20 个文档块（含最长 5 块，最长 9,606 字）与 v2 存的向量比，余弦最低 0.99947、平均 0.99969。
  - 导入 PG 后读回，与 Chroma 里的 float32 逐位相同（最大误差 0）。
  - E80 的 80 个问题：`search_docs` 最终给模型的 8 个文档（含顺序和最佳块），pgvector 与 Chroma 完全相同 76/80，
    文档集合相同 77/80，文档重合 99.4%。差异来自 Chroma 本身是近似检索（HNSW）：
    Chroma 与精确结果相比，前 256 块只重合 96.4%。
- **代价**：检索结果和 RC6-C（Chroma 近似检索）有约 5% 的题不完全一样；对自训模型的影响要在 E80 上实测。
- **替代**：继续用 Chroma（与 RC6-C 完全一致，但多一套存储，无法与业务数据联查）；
  pgvector HNSW `ef_search=300`（前 10 与精确完全一致，但多一个要调的参数，数据量小时没有速度优势）。

### D16 · 2026-10-04 · embedding 服务放进 Compose；仓库移到 D:\competition\margin-agent

- **决定**：llama.cpp 用官方 CPU 服务镜像（按摘要固定，build 11371）作为 compose 的 `embedding` 服务，
  端口 127.0.0.1:18082；模型只保留一份 `models/Qwen3-Embedding-0.6B-Q8_0.gguf`（不进 git），只读挂载进容器。
  不再用 Windows 版 llama.cpp。仓库从 `D:\projects` 移到 `D:\competition\margin-agent`，比赛根仓库用
  `/margin-agent/` 忽略它（和 `finetune/` 一样是独立仓库）。
- **为什么**：M1 的 worker 跑在 WSL 的容器里，连不到 Windows 上的进程；放进 compose 后，PG、embedding（以后还有
  Redis、API、worker）一条 `docker compose up` 全部起来，部署时也是同一份配置。
  模型从 D 盘挂载进容器只在启动时读一次（实测加载 3.4 秒），所以不必复制到 WSL 里，避免两份模型占空间。
- **验证**：容器版重算 20 个文档块与 v2 比，余弦最低 0.99947、平均 0.99969（与 Windows 版相同）。
  查询（E80 问题，平均 64 字）串行平均 180ms、P95 376ms；4 并发吞吐 6.2 条/秒。
- **代价**：WSL 空闲会自动关机，服务随之停止；`restart: unless-stopped` 让 Docker 重启后自动拉起容器，
  但 WSL 本身要有人唤醒（打开 WSL 终端或运行任意 wsl 命令）。

### D17 · 2026-10-05 · 租约方案修订：接管从断点继续、超时预算 + 监督者、卡死进程直接结束

- **决定**：见 PLAN §5.2（完整推导、时间线和 10 条问答见 `review/03_架构对齐与租约方案.md` 第四版）。
  核心四条：① 接管与重试分开，接管从最后一个已提交步骤之后继续（每步存断点）；② 每类操作有超时预算，
  心跳线程兼任监督者，“举旗后 60 秒无回应”判定卡死并 `os._exit` 结束子进程；③ 任何写入都带 epoch 条件，
  被取代的 worker 立即停止、释放资源；④ Celery `acks_late=True` + `prefetch_multiplier=1`，队列只是唤醒信号。
- **为什么**：原方案的心跳只证明进程活着、不证明任务在推进（主线程卡住时租约永不过期）；接管后从头执行浪费
  每题约 36 万输入 token；没有 Inspector 时崩溃的任务永远没人接手；早确认 + 预取会让空闲 worker 拿不到任务。
- **依据**：E80 实测 2,881 次模型调用最长 120.6 秒、单题最长 687 秒，超时预算不会误杀正常请求。
  十个工具都是只读的，被打断的一轮整轮重做没有副作用。
- **代价**：Harness 要支持断点恢复（`run_episode` 增加 checkpoint / on_step / should_stop 参数），
  断点每步覆盖写一次 JSONB；`os._exit` 不执行 finally，资源靠操作系统、PG 断连回滚和 Redis 名额过期兜底。
- **作者补充**：只结束监督者线程也能保证正确性（租约过期后被接管、旧主线程写入被 epoch 拒绝），
  结束整个子进程只是让槽位和内存立刻回收，不必等 25 分钟硬时限。

### D18 · 2026-10-05 · M1 实现时的取舍

- **新依赖**：pydantic-settings（配置集中、缺项启动即报错、报错不带输入值以免密钥进日志）；
  SQLAlchemy 2（ORM + 连接池）+ Alembic（表结构版本化，`alembic check` 能发现模型与迁移不一致）；
  FastAPI + uvicorn（接口与自动文档）；Celery[redis]（后台任务队列）。都写在 pyproject，镜像和 CI 用同一份。
- **M1 加入最小巡检**：dispatcher 每 15 秒把租约过期的 running attempt 判为失败并 epoch+1。
  原因：Celery 硬时限只杀进程、不改库，没有巡检时崩溃的任务会永远停在 running。M4 把“判失败”改成“接管”。
  实测：执行中途 `docker compose kill worker`，86 秒后被判为 `lease_expired`，已完成的 6 步保留。
- **推迟到用到时再做**：`attempts.checkpoint` 和 Harness 的 checkpoint / should_stop 参数推迟到 M4（接管时才读断点，
  先写不读的数据没有测试能保护）；`llm_calls` 表推迟到 M3 开发者视图，M1 的耗时和 token 记在 steps 上。
  以后加列 / 加表正好用第二个迁移演示 Alembic 的增量升级。
- **模型调用超时**：连接 10s、等数据 60s、总时长 180s。httpx 的读超时只有一个值，区分不了“首块”和“块间”，
  所以块间是 60s 而不是方案里的 30s；worker 一律走流式，等数据的超时才对每一块生效。
- **事件序号**：由 `runs.last_seq` 行锁分配，而不是全表自增 id：自增 id 的分配顺序不等于提交顺序，
  按 “id 大于上次” 读会永久漏掉后提交的小 id。
- **错误信息**：写进库、展示给用户的只有异常类型或 HTTP 状态码（如 `llm_http_502`），因为 httpx 的报错文本带网关地址。
- **实测**：worker 容器在 1 个子进程加载语料 + BM25 后约 1.2GB；4 个子进程都加载后估计约 4.5GB（未满载实测，本机 23GB）。
  容器内向量查询 47ms；Windows 经 localhost 连 WSL 时发送大于约 20KB 的请求会固定多约 45ms（转发层的问题，
  与 PG 无关），所以本机跑脚本时向量查询约 92ms。

### D19 · 2026-10-06 · 任务队列换成 RabbitMQ；巡检增加消息丢失对账（M1.5）

- **起因（M1 review）**：dispatcher 投递并标记 sent 后，如果消息在 Redis 里丢失（compose 里的 Redis 没挂数据卷、
  没开 AOF，重启即清空），attempt 会永远停在 pending；M1 的巡检只处理 running，重新生成也会因为“有 pending 的执行”返回 409。
- **决定**：
  1. Celery 的消息中转站从 Redis 换成 RabbitMQ：原生消息确认（worker 断开时消息立即回队列，不用等 2 小时的可见性超时）、
     队列和消息持久化、发送确认（收到确认才标记 sent）、自带管理界面。Redis 保留实时通知、限流、缓存。
  2. 巡检增加对账 `requeue_lost`：用“水位线（比我晚投递的已被领取）/ 队列为空 / 30 分钟兜底”判定消息丢失，
     复用同一行 outbox 补发，最多 3 次，之后把 attempt 判为 `delivery_lost` 失败。细节见 PLAN §5.7。
- **为什么两件都做**：RabbitMQ 让消息很少丢，但不能保证不丢（队列被清空、磁盘损坏）；PG 才是唯一的裁判，
  对账不管用哪种队列都需要。对账只用超时会在积压时误判，只看“队列为空”又会在持续有流量时一直等，所以以水位线为主。
- **代价**：多运维一个服务（启动、监控、数据卷、密码），集成测试环境也要能起它。
  （原来这里还写着“`consumer_timeout` 必须调到大于 Celery 硬时限（定为 1 小时），否则超时会关闭整个通道”。
  M1.5 review 查文档发现 RabbitMQ 4.3 起经典队列不检查确认期限，这项配置不生效，M1.6 删除，见 D28。）
- **替代**：
  - 只修对账、继续用 Redis（再挂数据卷、开 AOF）：也能用，但 Redis 的确认机制是模拟的；作者希望用上标准的消息队列。
  - 把 PG 当队列（SKIP LOCKED + LISTEN / NOTIFY）：不需要 Outbox，也不存在丢消息，但 PG 压力和连接数上升，
    并且失去 Celery 的 worker 管理。当前规模其实够用，作为面试时的对比方案。
  - Kafka / RocketMQ：前者是事件流，不适合少量长任务的确认与取消（D3）；后者 Python 客户端弱。
- **同时**：dispatcher 从每秒轮询改为 PG LISTEN / NOTIFY 唤醒（写 outbox 的事务里 NOTIFY，提交后才发出），
  保留最长 10 秒的兜底扫描处理退避重试和错过的通知（通知不持久）。SSE 的“有新事件”通知是否也用它，M2 再定（PLAN §5.4）。
- **是否需要重新评测**：不需要，不涉及模型接口和检索。

### D20 · 2026-10-06 · M2 的“有新事件”通知用 PG LISTEN / NOTIFY，不用 Redis

- **决定**：SSE 不再每秒查 events 表。`add_event` 在写事件的同一事务里 `NOTIFY run_events, '<run_id>'`；
  每个 API 进程只开一条专用的 LISTEN 连接，收到后在内存里转给关注该 run 的 SSE 连接，再按 seq 查库；保留低频兜底查询。
- **为什么**：事件本来就存在 PG，NOTIFY 随事务提交才发出，天然不会出现“通知到了、事件还没提交”；
  和 M1.5 里 dispatcher 的唤醒用同一套机制，少一种做法要维护。
- **替代**：Redis 通知（worker 提交事务后再 publish）——要自己保证“先提交后通知”，且多一个依赖点；没选。
- **不变**：模型逐字输出的思考片段仍走 Redis pub/sub（不落库、量大，NOTIFY 单条上限 8KB 且会经过 PG）。
- **是否需要重新评测**：不需要。

### D21 · 2026-10-06 · M1.5 实现时的取舍（作者 2026-10-13 review 后确认，定稿）

执行时作者不在场，按“选最稳妥的方案继续、记进 STATUS”处理；作者 2026-10-13 review M1.5 后逐条确认。细节和实测见
`review/02_代码导读/M1.5_队列与对账.md`。

- **发送确认开在 dispatcher 自己的 Celery 实例上**（`dispatcher.make_publisher`），不在 worker.py 的 `celery_app` 上：
  只有 dispatcher 发任务消息；它的连接还要加 socket 读写超时，不想影响 worker 的连接。两处都用默认的任务队列 `celery`。
- **发送要有超时，且关掉 Celery 内部重试**：实测（celery 5.6.3 / RabbitMQ 4.3.6）连不上、拒收、迟迟不确认三种失败都抛
  `kombu.exceptions.OperationalError`，所以 except 范围不变；但 RabbitMQ 内存告警时，只设 `confirm_timeout` 会让
  dispatcher 永远卡在关闭通道，加 `read_timeout` / `write_timeout` 10 秒后约 27 秒抛出。Celery 默认的 3 次立即重试会再放大 4 倍，
  dispatcher 已有退避，所以 `task_publish_retry=False`。代价：RabbitMQ 重启后第一条投递失败一次、2 秒后重发（演练已见）。
- **dispatcher 的时间用 `clock_timestamp()`**：`now()` 是事务开始时间，发送耗时超过退避时间时退避失效；同一批的 `sent_at`
  完全相同会让水位线分不出先后。是 M1 就有的问题，被新的退避测试暴露。
- **水位线的“已被领取”用 `attempts.started_at IS NOT NULL`**（PLAN §5.7 原写 `status <> 'pending'`）：判为
  `delivery_lost` 的 attempt 不是 pending 但从未被领取，按状态算会抬高水位线、误判前面正常排队的任务。
  （M1.6 删掉水位线后这条随之作废，见 D28。）
- **读队列状态时队列不存在当作“没有消费者”**：否则 `NotFound` 会让 dispatcher 每 15 秒崩溃一次。
- **worker 的远程控制 / 事件队列改为独占**（`control_queue_exclusive`、`event_queue_exclusive`）：RabbitMQ 4 禁止
  不持久又不独占的队列，worker 启动即报错。
- **注意**：py-amqp 的 `read_timeout` 按 Linux 格式设置 `SO_RCVTIMEO`，在 Windows 上会被当成毫秒。
  dispatcher 只跑在容器里不受影响；在 Windows 上做 RabbitMQ 实验时数字不可信。
- **是否需要重新评测**：不需要，不涉及模型接口和检索。

### D22 · 2026-10-06 · M2 实现时的取舍（暂按现状定稿）

执行时作者不在场，按“选最稳妥的方案继续、记进 STATUS”处理。细节和浏览器实测见
`review/02_代码导读/M2_过程可视化.md`。

> **作者注（2026-10-06）**：下面几条作者还没有完全弄懂背后的原因，但试用下来效果没有问题，暂时先按现状定下；
> 之后和 M1.5 一起 review（D21），有不同意见再改。

- **API 的事件通知用后台线程 + 同步 psycopg 做 LISTEN**（`event_hub.py`）：psycopg 的异步连接不支持 Windows 默认的
  Proactor 事件循环，开发和测试都在 Windows 上。线程收到通知后用 `loop.call_soon_threadsafe` 交给事件循环。
- **实时片段每个 SSE 连接各自订阅 Redis**，不像 PG 那样每进程一条再分发：Redis 连接便宜，代码简单；同时观看的人上千时再改。
- **Redis 不可用时只丢实时片段**：worker 第一次 publish 失败后这次执行不再发；API 订阅失败只记日志，持久事件照常推。
- **SSE 心跳是具名事件 `event: ping`（不带 id），前端 25 秒无数据就重建连接**：SSE 注释（`: ping`）浏览器不交给 JS，
  前端无法据此判断连接是否活着。联调实测 Vite 代理在 API 进程死掉后不关闭浏览器侧连接，页面会永远等下去。
  另给 uvicorn 设 `--timeout-graceful-shutdown 5`，停 API 时不必等 docker 10 秒后强杀。
- **前端页面状态全部来自事件流**（`?after=0` 补发全部历史），`GET /runs/{id}` 只取题目和判断 404：刷新、从历史进入、执行中是同一条路径。
- **“重新生成”按钮执行中也能点，以后端 409 为准**：前端状态可能是旧的（另一个标签页刚点过）。
- **旁注对齐**：最初是设计稿算法的简化版（每帧按当前位置重算、不画连线）；M2 补完已改成提前算动画终点、画连线，
  D24 又改成从过程区上沿排起。来源上下文只取自模型读过的步骤。
- **历史列表不轮询**：只在打开页面、提交、正在看的题结束时重新取；别的题的状态点不实时。
- **前端依赖**：Vite 8、React 19、TypeScript 6、vitest 5，只装在 `web/app/node_modules`；不用 react-router（三种页面）、
  不用状态管理库（一个 reducer）。样式从 `web/design` 原样复制三个文件，应用的补充单独放 `app.css`。
- **后端新增依赖 `redis`**（Python 客户端）：worker publish、API 订阅实时片段。
- **是否需要重新评测**：不需要，提示词、工具说明和检索都没变；worker 改为流式调用模型（M0.5 实现的 `on_delta`），
  请求内容相同，只是响应分片返回。

### D23 · 2026-10-06 · 回答形态（M2.5）：先 finalize 再撰写，引用只提醒一次，实验只用 DeepSeek

方案细节见 PLAN §5.8。

- **决定**：
  - 交答案仍用原来的 `finalize`（短答案，供评测打分）；Harness 结束后，同一个模型再用一份独立提示词把证据写成带 [n] 的回答（“撰写”）。
    答题前也用同一个模型做一次“理解题目”（标题、结论说明、答案格式），用户不再手选格式、不再填选项。
  - 产品模式下没有引用就交答案时，`finalize` 提醒一次（工具错误 `citation_required`），第二次照收；
    没有引用的回答在页面上标出“本回答没有引用原文”。评测回放和自训模型对照实验不开这条。
  - 实验（E1–E5）只用学校网关的 DeepSeek；GLM 不再单独跑；自训模型等实验室服务器空出来后按同样的脚本复测。
- **为什么**：
  - 一次交齐（`finalize` 直接带回答正文）更好，但现在的模型没为此训练过，硬改工具说明会改变模型行为；先用“撰写”拿到产品效果，
    E5 做一次交齐的对照，为后续专项 RL 定目标。用 RL 而不是 SFT，是担心 SFT 让自训模型忘掉已有的答题能力（灾难性遗忘）。
  - 硬性要求引用的话，模型确实找不到可引用原文时会连续被拒、触发 `repeated_tool_error` 停止，用户什么都看不到；
    提醒一次既能把“忘了引用”的情况救回来，又不会卡死。
  - 只用一个模型：额外的两次调用不维护第二个模型，配额、并发都按同一个模型算。
- **替代**：硬性要求至少一处引用（没选，理由同上）；`finalize` 改参数直接带回答（等 RL 之后再比较）；用小模型做理解题目（没选，多维护一个模型）。
- **是否需要重新评测**：系统提示词和工具说明不变。产品模式多一种工具错误，E3 对比开 / 关；评测回放不开，不影响已有的 E80 结果。
- **实验结果（2026-10-06，作者确认）**：E2 撰写回答达标（非法 [n] 0、未核实数字 0、中位数 14.7 秒）；E3 提醒开 / 关准确率相同；
  E4 格式判断约 89/90。按结果调整两处：撰写回答的输入不放完整思考；理解题目和 Harness 并行。每道题固定多两次模型调用，
  token 不到 Harness 的 1%，代价主要是结束后多约 15 秒的撰写（流式显示）。细节见 PLAN §5.8“实验结果”。

### D24 · 2026-10-06 · 结束后右栏从过程区上沿排起，不再逐张对齐回答里的 [n]

- **决定**：执行结束后，来源卡片从最近一次过程区（收起时那个框）的上沿开始，按编号往下排；悬停 [n] 时用连线指到对应卡片。
- **为什么**：作者试用时发现，展开过程区看步骤，回答被推下去，对齐 [n] 的卡片也跟着整栏下移，右边一片空白。
  过程区展开是往下长的，上沿不动，从这里排起，展开 / 收起都不动；卡片和 [n] 的对应关系由悬停高亮 + 连线表达。
- **替代**：保持对齐 [n]、展开过程区时让卡片留在原地（没选：收起后又要和 [n] 重新对齐，来回跳）。
- 修订的是 M2 补完（A）的“页边旁注对齐 [n]”（D14 提到的旁注对齐逻辑）；窄屏仍是普通列表。
- **补充（同日，作者第二次试用）**：执行中也从过程区上沿排起，和结束后一致；执行中只让卡片轨道吸顶，
  先跟着页面往上走，到右栏标题下方停住（原来是整栏从最上面吸顶）。

### D25 · 2026-10-06 · 理解题目猜的答案格式只“软校验”，和给定的格式分开存

- **问题（run 66）**：“金融机构对存量客户的受益所有人识别有什么时间要求？”被理解题目猜成日期。主流程模型看不到格式，
  交的规定原文被 finalize 以“没法按日期规范化”退回 4 次，最后自己推出两个截止日期交上去；撰写回答又给日期标了 [1]，
  而引用的条文里并没有这两个日期。实验 E4 里这题就判错过（当时统计的“约 89/90”剩下的那 1 处），我没有评估判错的后果。
- **决定**：
  - 猜的格式只用来规范化和显示：产品里的题交的答案按猜的格式规范化不了，就按文本收下（结果标 `answer_format_fallback`），不退回；
  - `runs.answer_format` 只放调用方给定的格式（评测回放，严格校验），猜的放 `runs.guessed_format`（迁移 0006），重新生成时也不硬卡；
  - 理解题目提示词加一条：问“有什么时间要求 / 期限多久 / 多长时间内”的是文本，只有问“哪一天”才是日期。作者决定不重跑 E4。
- **没做**：数字核对仍把提交的答案算作出处（不算的话，模型心算的单位换算也会被标出来，误报多）。
- **补充（同日，作者确认）**：按文本收下之前先试一次去掉单位。模型看不到格式，数值题常交“541.61亿元”，
  按 num 收不下、页面就没有大字（实测 3 道里 2 道）。单位不查表，只认结论说明末尾括号里的那个（“（亿元）”），
  答案的每一项都以它结尾才去掉；对不上（“1.2万亿元”对“（亿元）”）照旧按文本收，宁可没有大字也不把数显示错。
  结果里 `raw` 仍是模型交的原文，`unit_removed` 记去掉的单位。

### D26 · 2026-10-06 · 前端端到端测试用 Playwright，后端换成回放录制数据的假 API

- **为什么要**：M2 / M2.5 反复出的问题（大字晚一拍、收起后满屏空白、思考整段重播、刷新时乱画连线）都只在浏览器里才看得出来，
  单元测试测不到；每次靠临时脚本逐帧截图验证，脚本不进仓库，改别的地方时没人守着。
- **怎么测**：Playwright 开真浏览器，像用户一样输入问题、点发送、点重新生成、刷新页面。后端换成 `e2e/mock-api.mjs`：
  接口和真 API 一样，内容是录下来的真实运行（`e2e/record.mjs` 从运行中的 API 导出，11 道：数值长短、带单位、多值、百分比、
  日期、判断、开放长题、放弃作答、撰写失败、执行失败、重新生成过的）。实时片段录不到，用完整思考和撰写好的回答切片补上。
- **没选**：真实后端 + 假模型。要起 PG、RabbitMQ、embedding 和语料，又慢又重；后端那一侧已有接口、集成测试。
  代价是假 API 的推流规则要和真 API 保持一致（补发 → caught_up → 实时 → 结束关闭），改 api.py 的推流时要同步改它。
- **新增开发依赖** `@playwright/test`（只在 `web/app` 的 devDependencies）。本机用已装的 Chrome，不下载浏览器；
  CI 上装 Playwright 自带的 Chromium（见 D27）。
- 测试不调模型、不联网，符合 AGENTS.md 的测试约定；23 个测试约 2 分钟。

### D27 · 2026-10-06 · CI 用 GitHub Actions，后端集成测试和前端端到端测试都在 CI 里跑

- **为什么要**：测试原来只在本机跑，忘了跑或者本机环境刚好“碰巧能过”（例如本机有 `.env`、装了 Chrome）都发现不了。
  push 时自动跑一遍，坏了在 GitHub 上一眼看到。
- **两个任务并行**（`.github/workflows/ci.yml`）：
  - backend：官方 Python 3.11 + pyproject 的 `pip install -e . --group dev`（不用 conda，AGENTS.md 早就这样约定）；
    PG（`pgvector/pgvector:pg18`）、Redis 用 Actions 的 services 起，和 compose.yaml 同一个镜像；
    跑 `pip check`、ruff、单元测试、`pytest -m integration`。
  - frontend：Node 24，`npm ci` 后跑 oxlint、vitest、`npm run build`（含 tsc 类型检查）、端到端测试；失败时上传截图和 trace。
- **没有密钥**：测试用 FakeLLM 和 conftest 里的小语料，不调模型、不读语料。`Settings` 的必填项
  （模型地址、语料路径）在 worker.py 导入时就会读，CI 里填不存在的占位地址。
- **没放进 CI**：RabbitMQ（只有一个测试用到 broker，故意连一个不存在的端口）、embedding 服务、真实模型。
- 本机验证：在没有 `.env` 的目录用 CI 同样的环境变量跑 pytest，单元 61、集成 53 全过。

### D28 · 2026-10-13 · 投递与对账改造：有空位才发 + 只看时间的重发（M1.6，作者 review M1.5 后决定）

- **决定**：① worker 先 claim 再加载语料；② dispatcher 只在 worker 有空位时发消息，积压留在 outbox；
  ③ 对账改为只看时间的重发（发出 1 分钟还没 claim 就重发，间隔 2、4 分钟，3 次后再过 8 分钟判 `delivery_lost`），
  前提是读得到队列状态、有消费者、就绪数为 0；④ dispatcher 的兜底扫描和巡检都改成 10 秒；
  ⑤ 删掉不生效的 `consumer_timeout` 配置。方案见 PLAN §5.9。
- **为什么**：M1.5 的对账（D19）要靠水位线、队列为空这些证据区分“排队”和“丢了”，前提是一个队列 + 先进先出 +
  额度等于子进程数，积压超过 30 分钟还会误补发、约 2 小时误判失败；“收到消息到 claim”之间的加载时间也会导致误判。
  先 claim 让这段间隔只剩几毫秒，有空位才发让 RabbitMQ 里不积压，只看时间就能可靠地判断丢失。
- **推翻了 D19 的哪部分**：对账的三条规则和 30 分钟兜底；“确认期限 1 小时、超时会关闭整个通道”的说法
  （RabbitMQ 4.3 起经典队列不检查确认期限，quorum 队列也改成只放回超时的那条）。D19 的“换 RabbitMQ、发送确认、
  持久化、补发上限”不变。
- **考虑过的替代方案**：
  - 只看时间、不做“有空位才发”（作者最初的想法）：判失败的总时长必须长于最长的正常排队，否则排队的题被误判失败；
    拉长总时长又让“永远送不到”的题要等很久才失败。
  - 在巡检里直接调 publish 重发、不改 outbox：RabbitMQ 告警时发一条约 27 秒才报错，会卡住整个 dispatcher；
    改回 pending 交给投递，失败退避现成就有。
  - 逐条查消息在不在 RabbitMQ 里：AMQP 没有按 id 查消息的功能；管理接口只能取出再放回，看不到已推送未确认的，还会打乱顺序。
- **代价**：加载中子进程死了不再自动补发，要等租约过期、用户重新生成（M4 接管后解决）；worker 被 kill 后约 100 秒内
  空位少算；子进程数要和 dispatcher 共用一个配置。多用户下的稳定性在 M6 压测时验证。

### D29 · 2026-10-21 · M1.6 实现时的取舍（作者 2026-10-21 review 后确认，定稿）

逐条的理由和“不同意时怎么改”在 STATUS“执行中的取舍”15～27，这里只记结论。
作者按阶段报告第八节的建议全部同意：第 16 条补发没到齐时加一行“加载中…”，第 22 条下次迁移删掉 `ix_outbox_sent_at`，
第 27 条 0 步失败的文案改掉（这三处 2026-10-22 已在 M1.6-9 做完）。

- **修了一个 Celery 的问题（M1.6-7a）**：broker 重连时 Celery 5.6.3 会把预取数从 4 临时调到 3，之后没真正通知 RabbitMQ 调回，
  worker 一直只拿 3 条；“有空位才发”按 4 个空位发，第 4 条在 RabbitMQ 里排队，重发也因“就绪数不为 0”暂停。
  配置 `worker_enable_prefetch_count_reduction=False` 关掉这个调低；不会多拿，因为发多少由 dispatcher 按空位决定。
  实验 V8 发现，修好后重做通过。
- **前端**：打开时已经结束的题，补发历史时还没到齐（看起来是排队中 / 执行中）的执行先不显示；这期间右栏不提示“没有引用”。
  慢网络下要等补发到齐才出现内容（V11：限速后 12.3 秒空白，然后整段出现）。
- **dispatcher**：一轮里先巡检（每 10 秒）再投递；投递的容量 = 最近一次巡检读到的消费者数 × `MARGIN_WORKER_CONCURRENCY`，
  这个变量由 compose 同时传给 worker 的 `--concurrency` 和 dispatcher；没有空位时最多睡 10 秒；
  重发是否到期在 Python 里算；积压超过 2 分钟每段只记一次 warning；`requeue_lost` 改名 `resend_lost`；`ix_outbox_sent_at` 暂留。
- **worker**：理解题目的线程在加载语料之前就开始，和加载并行。
- **实验里看到、按设计不改的现象**：停 worker 后 10 秒内提交的题会被发出、在 RabbitMQ 里等（消费者数最多 10 秒前读的）；
  worker 主进程冻住时心跳断开前（实测约 2.6 分钟）会多重发一次；RabbitMQ 内存告警时“发送失败”的消息解除后可能仍被收下。
  三种情况多出的消息都由 claim 挡住，不会重复执行。

### D30 · 2026-10-22 · M3 多用户与治理的方案：拆成 M3a / M3b，开发者视图和证据缓存挪出（作者批准）

- **决定**：方案见 PLAN §5.10。M3 拆成 M3a 登录和隔离、M3b 治理两段，各自验收；M3a 先做，M3b 等作者 review 完 M3a 再开工。
  账号用脚本建，不做注册页；密码 argon2；登录状态用服务端 session + HttpOnly cookie（PG 存令牌的 SHA-256）；
  防跨站伪造请求用 SameSite=Lax + 检查 Origin；登录按“用户名 + IP”在 Redis 做滑动窗口限流。
  M3b：模型调用并发上限按模型计数（DeepSeek 默认 3），管这个模型的所有调用（主循环、理解题目、撰写回答）；
  第 1 层重试只在还没收到片段时做；每小时提交 20 次（含重新生成）超出 429；每人同时 3 道，超出排队不拒绝；按用户轮流投递。
  开发者视图挪到 M5；证据缓存保留，挪到 M4 之后的 M4.5，和检索服务一起做（做不做到时再看）。
- **为什么**：
  - 拆两段：登录隔离和治理互不依赖，分开 review 更容易；治理的配额要用到“当前用户”，必须在登录之后。
  - 不做注册页：演示和学习用的项目，开放注册就得防刷号，和要学的东西无关。
  - 并发上限要管所有调用：理解题目和加载语料并行，一道题有时同时调两次模型，4 个子进程最多约 8 个调用，
    学校网关到 4 个就 429（run 62 第 9 步就是这样失败的）；只限主循环挡不住。
  - 超出同时运行上限排队而不拒绝：M1.6 已经让积压留在 outbox，排队对用户更友好，实现也只是改投递时取哪几条。
  - 证据缓存挪后：证据原文现在在 worker 进程自己的内存里，读 Redis 反而更慢；检索拆成独立服务、原文要隔着网络取时才有用。
- **考虑过的替代方案**：JWT（EventSource 不能带自定义请求头，吊销也麻烦，PLAN §5.5 已定）；
  每小时上限用 Redis 计数（配额要准确、频率很低，PG 里数最近一小时的提交更简单）；减少 worker 子进程数代替并发上限
  （挡不住一道题内的并行调用，也浪费 worker）。
- **代价**：多一个依赖 `argon2-cffi`；一个用户单独用时最多同时 3 道；模型上限 3 时第 4 个子进程常在等名额；
  拿着名额的 worker 被 kill 后名额最多约 3.5 分钟才收回。

### D31 · 2026-10-22 · 新增依赖 argon2-cffi：登录密码用 argon2id 哈希（M3a-1）

- **决定**：`pyproject.toml` 加 `argon2-cffi`，用它的 `PasswordHasher` 默认参数（argon2id，t=3、m=64MB、p=4，RFC 9106 的低内存配置）。
- **为什么**：密码哈希要“故意慢、占内存”，库泄露后才难以用显卡暴力猜；SHA-256 这类通用哈希太快，不能用来存密码。
  argon2 是 2015 年密码哈希竞赛的胜出算法、OWASP 首选；argon2-cffi 是 Python 里的标准实现（C 扩展，有现成 wheel），
  自带随机盐，哈希串里带算法和参数，以后调参数旧哈希仍能验证。
- **考虑过的替代方案**：bcrypt（老牌，但密码超过 72 字节会被截断，也不占内存，显卡上比 argon2 好破）；
  标准库 `hashlib.scrypt`（不用加依赖，但要自己拼盐和参数的存储格式，容易写错）；passlib（多一层封装，维护已停滞）。
- **代价**：多一个带 C 扩展的依赖；每次登录约 30 毫秒 CPU（本机实测 31 毫秒）、64MB 内存（登录很少，可以接受；防暴力猜由 M3a-4 的限流负责）。
- session 令牌只用 SHA-256（不用 argon2）：令牌是 32 字节的随机数，没有“常见令牌表”可猜，普通哈希就够，而且每个请求都要查，要快。

### D32 · 2026-10-22 · M3a 实现时的取舍（作者 2026-12-10 review 后确认，定稿）

逐条的理由和“不同意时怎么改”在 STATUS“执行中的取舍”28～41，阶段报告 `review/M3a_阶段报告.html` 第八节按“这是什么 → 选了什么 →
另一种 → 代价 → 建议”写了一遍，这里只记结论。作者 2026-12-10 决定把第 28 条登录页换成方案 B 细化版（已在 M3a-9 完成），29～41 全部按原方案确认。

- **登录页**：设计稿三个方案（A 居中卡片、B 左右两栏、C 页边批注），初版网页用 A；作者 review 后改为方案 B 细化版（M3a-9）：
  `1 : 1.618` 黄金比例双栏画幅，左栏不放写死的假问答，改放抽象三层书卷纸雕（`folio-light.webp` / `folio-dark.webp`，深色带烛光补光与 WebGL 32-bit IGN 抖动消色带背景）和题记“朱丝系卷 · 落墨有据”，中间以 9 节点弹簧朱丝联动右侧当前输入框，右栏为双层装裱极简登录卡片（去掉副标题与登录提示句末句号）；手机窄屏（≤780px）自动收起左栏与朱丝、只留居中卡片。后端与路由不动。
- **session**：用户不存在（或没设密码）时也空算一次 argon2，失败的登录花同样的时间；顺延按“剩余不到 6 天”判断（等价于
  “距上次顺延超过 1 天”，不加列），顺延时重发 cookie，SSE 响应不重发；过期的 session 在这个人下次登录时顺手删，不做定时清理；
  退出总是 204。
- **防跨站伪造**：没有 Origin 头的改数据请求也拒绝；检查做成 FastAPI 全局依赖（不用中间件），登录、退出也检查。
- **登录限流**：验密码之前先计数（被拦的请求不算 argon2），登录成功清零；IP 取 `request.client.host`，不读 X-Forwarded-For
  （M6 放到 Nginx 后面时用 uvicorn 的 `--proxy-headers` 只信任 Nginx）；Redis 连不上时登录返回 503，已登录的人不受影响。
- **前端**：打开页面先问 `/auth/me`，问到之前不画；跳登录页和登录后回原页面都替换历史记录；手机宽度没有“退出”入口
  （侧栏在这个宽度本来就藏掉）；被锁住时按 `Retry-After` 倒计时，到点按钮自动恢复；已登录打开 `/login` 仍显示登录页。
- **实验**：A1～A6 全部一次通过，没有修复提交。看到、按设计不改的：已经开着的事件流不会因为 session 过期被掐断，重连时才发现。
  收尾前重跑测试发现限流的滑动窗口测试余量太小（本机 Redis 在 WSL 里，时钟比 Windows 慢约 4%），放宽了测试（M3a-4a）。

### D33 · 2026-12-11 · M3b 实现时的取舍（作者 2026-12-11 review 后确认，定稿）

逐条的理由和“不同意时怎么改”在 STATUS“执行中的取舍”42～53，阶段报告 `review/M3b_阶段报告.html` 第八节按“这是什么 → 我选了 → 另一种 → 代价 → 我的建议”列出，作者 2026-12-11 review 与实机体验后全部确认（并在 `M3b-9` / `M3b-10` 补齐了 SSE 错误帧识别、跨标签页配额乱序、重新生成联动、长文本回退断行及去 `worker` 术语的个人 3 题上限排队提示）：

- **Redis 信号量与故障策略**：用有序集合 `model_slots:<模型>` + 随机令牌 + 每张令牌独立到期分数（`210 秒 = 180 秒调用硬截止 + 30 秒余量`），不用整数 `INCR / DECR`（防 `kill -9` 永久漏牌，整键用 `PEXPIREAT` 对齐最晚到期成员）；`compose.yaml` 给 Redis 开 `--appendonly yes` 并挂数据卷。申请名额时 Redis 连不上就让错误抛出、拒绝裸奔调爆网关（取舍 42）；归还名额时遇瞬时 Redis 抖动只记告警不覆盖已拿到的回复，靠 TTL 收回。单次排队等名额设 10 分钟硬上限（取舍 46）。
- **180 秒硬截止与租约复核**：把硬截止下沉到 `httpcore` 连接池每次 DNS、多地址建连、TLS 握手和部分读写前（`iter_bytes` 增量切行替代无换行会卡死的 `iter_lines`），且从申请名额那一刻起算预算（取舍 47）；拿到名额后、发 HTTP 前调 `lease.renew` 向 PG 重新确认执行权（`status='running'` 且 `epoch` 未变）并续租（取舍 48）；用 `keeper.lost`（真丢租约）和 `stop_waiting`（主线程结束/报错叫停后台排队理解线程）两个开关分别收口（取舍 49）；排队满 2 秒后每 2 秒重发 `waiting="1"`，前端在 SSE `caught_up` 先清零防断线卡死（取舍 50）。
- **第 1 层重试边界**：流式响应读到 EOF 时必须见过 `data: [DONE]`，否则抛 `LLMIncompleteStream`；只在尚未跨过 `200 OK` 响应头进入读正文阶段、且属于 `429 / 502 / 503` 或响应头前连接错误时重试（最多 3 次，`Retry-After > 60s` 快速失败，`HTTP 500` 与流中途断线不重试，取舍 43；主循环因此失败时整次执行判 `failed`，`understand` 与 `compose` 的普通模型错误仍各自降级为默认标题 / 短答案）；退避睡眠前先退出 `_call_once` 归还 Redis 名额，若归还失败则不进入重试防一人占两坑。
- **每小时配额与跨轮公平调度**：每小时 20 次配额直接在同一 PG 事务里查 `attempts.created_at`（迁移 `0009` 建索引），先对 `users` 行加 `FOR NO KEY UPDATE` 行锁，先处理幂等键分支（同请求体返 `202`、异请求体返 `409`）与 `404`/`409` 再计数（取舍 44）；单用户 3 道上限按“该用户全部未结束执行（`running + pending`）按 `attempt.id` 排前 3 名”判定，防第 3 道退避或待重发时第 4 道越位（取舍 51）；跨轮轮转用独立小表 `user_dispatch(owner_id, last_sent_at)` 对已到期合格记录按 `(pending_rn ASC, last_sent_at ASC NULLS FIRST, outbox.id ASC)` 派单（单实例 `dispatcher`），既防持有慢任务的用户被快任务插队饿死，又不在 RabbitMQ 确认期间阻塞用户交题（取舍 52）。
- **前端配额刷新与实验模型**：侧栏配额不设后台定时轮询、也不在前端本地 `+1`，登录直取 `POST /auth/login` 返回的初始配额，页面初始化、提交、重新生成和收到 `429` 时调 `GET /auth/me` 同源刷新（取舍 45）。实验 B1/B2/B4/B5 按作者决定在实验室双副本自训 `Qwen3.5-4B + C3` 上完成实测，B3 在学校网关 `DeepSeek` 实测 8 并发探针（深夜未返 `429`、10 工具请求遇前置 OpenResty `500` 零重试快速失败）并配 WSL2 确定性 `429` 假网关跑通真容器退牌重试闭环（取舍 53）。

### D34 · 2026-12-11 · M4 可靠性实现时的取舍（作者 2026-12-12 review 后确认，定稿）

逐条的理由和“不同意时怎么改”在 STATUS“执行中的取舍”54～64，阶段报告 `review/M4_阶段报告.html` 第八节按“这是什么 → 我选了 → 另一种 → 代价 → 我的建议”列出。作者 2026-12-12 review 后决定把第 57 条改为“系统自动重试免扣用户每小时配额”（已在 M4-11 完成，并在 M4-10 一并收口了金融引文数字语义、长回答数字客观核验、理解等待防 `TimeoutError` 空转与 `calc` 原始字面量 `Decimal` 精度），54～56、58～64 全部按原方案确认：

- **断点快照位置与时机**：在 `attempts` 表新增可空 `JSONB(none_as_null=True)` 列 `checkpoint`（迁移 `0010`），不往 `steps` 每行塞一份快照，任务进终态（`completed / failed / cancelled`）即清空为 SQL `NULL`；`run_episode` 在每步完成 `write_note` 笔记压缩与停止条件判定**之后**再打快照回调 `on_step`——保证快照体积受压缩控制，且若崩溃发生在 `finalize` 落库后的 `compose` 阶段，接管 worker 零次调模型直接跳入回答撰写（取舍 54）。
- **过期补投、Outbox 四态与规则 3a**：`Outbox.status` 显式扩为 `pending -> sent -> claimed / cancelled` 四态（取代靠时间戳比大小猜是否已补投），且 `dispatch_once` 改为每条消息独立小事务确认即提交（防同批后一条慢确认锁住前一条 `claim`）（取舍 55）；`requeue_expired_leases` 补投时保持 `Attempt.status='running'` 与原 `lease_epoch` 不变（保留规则 3a 原 worker 在无人接管前的自愈窗口），`free_slots` 只统计租约未过期的 `running` 与待领 `sent`（防单槽或全员崩溃死锁），满 3 次接管（共 4 代，`lease_epoch >= 4`）判 `worker_lost`（取舍 56）。
- **监督者心跳、0.5s 可中断读片与 30s 检索预算**：`LeaseKeeper` 升级为 5 秒巡检监督者，仅跟踪主线程已登记阶段（`keeper.phase` 放在抢到模型并发名额之后，等待后台理解期间 `suspend_phase` 暂停工具计时）；单阶段超预算（加载 300s、持牌后单次 LLM 195s、检索工具 35s、普通工具 60s、DB/收尾 30s）立即置 `stopped_renewing` 停续租等待断点接管，冻在同一登记阶段满 60 秒未退出执行 `os._exit(1)` 交由 Celery 补新进程；**单次执行（`Attempt`）**自首次 `started_at` 起算满 20 分钟硬上限直接判 `deadline_exceeded`（自动重试新建 `Attempt` 重新计时）（取舍 59）。流式读取维持 D18 的 `60s` 单步读超时 + `180s` 总截止，挂有 `call_abort` 时在读线程 socket 读取阶段用 `selectors` 按 `0.5s` 时间片安全检查停止标志（不跨线程关 `SSLSocket`）（取舍 60）。向量检索设 30 秒单调预算（`embed_query` 受 `call_deadline` 约束，`engine.begin()` 借出连接后将剩余预算扣入事务内 `SET LOCAL statement_timeout`），仅超时、网络错误与 `HTTP 408/429/500/502/503/504` 转为可重试 `tool_timeout`，`401/404` 配置错原样暴露（取舍 61）。
- **分级重试、自动重试免扣配额与并发锁序**：单轮超时/残流原地重做 1 次时，每条实时片段携带 `retry: 0 | 1` 序号驱动前端自动换新缓冲（防一次性 `reset` 消息在断网重连时漏收），且将等名额满 600 秒独立为 `SlotWaitTimeout` 防重等第二遍（取舍 62）。首次提交或手动重新生成的主循环若遇上游临时故障（`is_retryable_for_attempt`），在 `lease.fail` 同一事务内切换到 `MARGIN_LLM_FALLBACK_MODEL`（默认空串回退当前模型，本地 `.env` 配 `GLM`）新建 `trigger="retry"` 执行；初版按开工前约定扣 1 次配额（实验 C4 实测），**作者 review 后改为系统自动重试免扣用户每小时配额（`Attempt.trigger != 'retry'`，首次提交/手动重生成那 1 次照常计入不退，M4-11）**（取舍 57）。对同一现有 `Attempt` 的并发状态流转（`lease.fail`、`cancel_run`、`requeue_expired_leases`、`resend_lost`）统一按 `Attempt -> Run -> Outbox` 加锁（消除同一执行在多表更新间的锁反转），`events_after` 开启 `REPEATABLE READ` 快照，并在 `attempt_failed` 带 `will_retry` 防浏览器在两条事件之间断线提前关流（取舍 63）。
- **用户主动取消**：`POST /runs/{id}/cancel`（顶栏“停止”按钮）不退还已扣配额，支持可选 `attempt_no` 取消当前执行及其派生的 `retry` 而不误伤另一标签页新开的手动 `regenerate`，终态重复点幂等返回 `200`（取舍 58）；Redis 仅作即时唤醒加速器（`attempt:{id}:stop` 300s 短期键补 `claim -> subscribe` 空隙 + `_watch_stop` 单线程收妥 `SUBSCRIBE` 回执后再查键 + 收到广播仍调 PG `renew()` 核实唯一事实源），停止标志置位后配合 `0.5s` 读片快速中断在途流并归还并发名额（取舍 64）。

### D35 · 2026-12-13 · M5 评测回放、调用账本与开发者视图实现时的取舍（作者 2026-12-13 review 后确认，定稿）

逐条的理由和“不同意时怎么改”在 STATUS“执行中的取舍”65～73，阶段报告 `review/M5_阶段报告.html` 第九节按“这是什么 → 我选了 → 另一种 → 代价 → 我的建议”列出。作者 2026-12-13 review 与实机体验后全部确认（并在 `M5-8` 补齐了调用明细表对 `write_note` 压缩步骤的 `Write Note` 主题色角标，以及单轮重做 `TURN_RETRYABLE_ERRORS` 对已进 `200` 响应流后底层 TCP/chunked 闪断 `RemoteProtocolError / ReadError` 的原地重做兜底）：

- **只追加调用账本、先退牌后写库与失权记账**：迁移 `0011` 新建独立的 16 列 `llm_calls` 表（不往 `steps` 塞非工具调用，取舍 65），通过 `ContextVar`（`observe_llm_call` / `llm_call_scope`）无侵入采集 `understand / harness / compose`、协议修复轮、429 重试与单轮重做。`GovernedChatModel._call_once` 严格在 `except / finally` 第一顺位执行 `semaphore.release()` 归还 Redis 并发名额（完整保留失败未确认时的 `_slot_not_released` 保护），退牌后再写 PG `llm_calls`，写库失败只记告警不覆盖业务结果，拿牌后未实际发起 HTTP 请求即被拦下（`dispatched=False`）不记假账单（取舍 66）。`lease.record_llm_call` 故意不走 `_fence` 租约围栏，以发起调用时的 `lease_epoch` 直接追加落库，如实保留用户点“停止”或旧 worker 被接管前已产生的真实调用开销（取舍 67）。
- **流式首字 TTFT、`NULL` Token 覆盖率与详情按需瘦身**：流式读取跳过网关首帧空壳 `{"role":"assistant"}`，锁定首个非空 `reasoning_content / reasoning / content / tool_calls` 增量计算 `first_token_ms`（中途断流亦保留已测值）；未返回 `usage` 的调用存 SQL `NULL` 绝不填 `0`，前后端显式展示已覆盖笔数（取舍 68）。`GET /runs/{id}` 默认保留 `include_steps=true` 向后兼容，同时启用 `REPEATABLE READ` 只读快照与 `defer(Attempt.checkpoint)`；前端 `RunPage` 与批量轮询传 `?include_steps=false` 跳过 `steps` 查询（D1 实测 26 步长题响应从 `131,336 B` 降至 `8,865 B`，削减 `93.25%`）（取舍 69）。
- **白名单选模型、三层准确率评测、轻量开发者视图与流中断单轮重做补齐**：`POST /runs` 新增可选白名单校验字段 `model`（汇总 `Settings.allowed_models()`，纳入幂等键比对防同键换模型，前端提问框不暴露模型选择器）（取舍 70）。移植完整 `answer-contract-v3` 8 类格式评分器（240 份历史 E80 样本 100% 逐题对齐），评测报告分离 `first_attempt`（首次执行）、`standard_auto`（标准同模型自动容错，作为跨模型公平对比主口径）与 `after_manual_regenerate`（最新最终 Attempt，含跨模型备用重试与手动重新生成补交）三套准确率及排队 vs 执行墙钟耗时，单模型 A/B 回放期置空 `MARGIN_LLM_FALLBACK_MODEL`（取舍 71）。开发者视图做成回答底部账目行与失败卡下方的默认折叠抽屉（不另建后台管理页），通过单调 `appliedMetaSeq` + 终态 `650ms` 延迟补刷 + 展开按需补刷兜住并行理解线程迟到账单，并在成功触发 `write_note` 压缩的那笔主循环调用上展示 `Write Note` 角标（取舍 72，M5-8）；同时按跨洋隧道实测反馈将进 `200` 响应流后底层 TCP/chunked 断开的 `RemoteProtocolError / ReadError` 纳入 `TURN_RETRYABLE_ERRORS` 单轮原地重做 1 次（M5-8）。
- **无侵入双协议开关与四批 320 题 A/B 消融实测结论**：新增 `MARGIN_HARNESS_VERSION=rc6c|rc6c_v2` 开关与并列只读文件 `system_rc6c_v2.txt`（默认 `rc6c` 一字不动，协议版本写入 `attempts.checkpoint`，历史旧无字段断点固定回退 `"rc6c"`）（取舍 73）。在线 E80 同链路回放实测自训 `Qwen3.5-4B C3`（实验室 `4×RTX 3080` 双副本）与学校网关 `DeepSeek` 标准准确率同为 `61/80 (76.2%)`（`C3` 步数降 `26.8%`、Token 降 `42.5%`、P95 耗时降 `31.2%`）；Colab 单卡 `NVIDIA L4`（`vLLM 0.34.0 + MTP k=3`）在线回放 `G4_NoteRL (step_0010)` 在 `rc6c -> rc6c_v2` 下准确率从 `57/80 (71.2%)` 升至 `58/80 (72.5%)`（跨文档多选 `multi 33/47 = 70.2%` 反超 `DeepSeek / C3`，双 4B 并集 `68/80 = 85.0%`，`44.63 tok/s` 突破 L4 单字带宽墙追平 4 卡 `RTX 3080`），同时诊断出无 KL 专项 GRPO 的长表翻页重复与省 `cite` 奖励捷径，确立线上主力保留 `C3 + rc6c`；四路检索与多轮搜索消融实测多轮改写搜索将 40 道多文档题全找齐率推升至 `92.5%～97.5%`（突破单次原问题直查 `62.5%` 天花板）。

### D36 · 2026-12-13 · M6 上线网关部署、五层失败兜底可观测性与 Locust 并发压测实现时的取舍（待作者确认）

逐条的理由和“不同意时怎么改”在 STATUS“执行中的取舍”74～81，阶段报告 `review/M6_阶段报告.html` 第八节按“这是什么 → 我选了 → 另一种 → 代价 → 我的建议”列出，这里记核心决定：

- **Web 多阶段镜像与 Nginx 同源反代网关**：新增 `web/Dockerfile.dockerignore` 按白名单隔离 `web/design/` 与宿主机 `node_modules`（不破坏后端根 `.dockerignore`），用 `node:24-slim`（glibc）编译解决 Alpine musl 下 Vite 8 `lightningcss` 原生包问题，运行阶段用 `nginx:1.27-alpine`（取舍 74）。Nginx 配 Docker 内置 DNS `resolver 127.0.0.11 valid=10s` + 变量 `$api_upstream` + `rewrite ^/api/(.*)$ /$1 break;` 支持不重启 `web` 热重建 `api` 换 IP（`G1` 实测 `2.05s` 自动恢复），开启 SSE 零缓冲与 `65s` 空闲读超时，用 `$remote_addr` 直接覆盖 `X-Forwarded-For` 配合 `ProxyHeadersMiddleware` 防伪造限流 IP，外部显式拦截 `/metrics` 与 `/api/metrics` 返回 `404`，`/assets/` 仅对成功响应设 1 年 `immutable` 强缓存（取舍 75）；默认 `allowed_origins` 同时放行 `http://localhost:8080` 与 `http://localhost:5173`。
- **新增依赖 `prometheus-client`、双端点 `/metrics` 与两级失败率分级告警**：在 `pyproject.toml` 新增官方 `prometheus-client>=0.21`（零外部守护要求，直接输出标准文本格式），迁移 `0012` 为 `attempts / steps / llm_calls / events` 补齐 5m 滑窗时间索引。`api:8000/metrics` 采用纯 ASGI 中间件精确追踪 `StreamingResponse` 真流关闭与路由模板（404 折叠为 `unmatched`，非常规 HTTP 方法收敛为 `OTHER`），并用独立 1 连接短超时（借连 `0.5s`、建连 `2s`、单句 `2s`）`REPEATABLE READ` 只读监控池 + 非阻塞刷新锁 + `4s` 缓存 + `3.2s` 抓取预算（锁外无阻塞直接暴露业务连接池水位）采集集群快照，将合规弃答 `escalate` 单列为 `abstained`、将本地超时 `deadline_exceeded` 归入 `aborted`，Redis 信号量按 `TIME + ZCOUNT (now_ms +inf` 只读剔除过期死牌（取舍 76）；`Understanding` 用 `PrivateAttr` 记录内部降级标记写入 `run_understood` 事件（取舍 77）。`dispatcher:9101/metrics` 暴露墙上时钟巡检戳与队列/槽位/重发/过期重排计数（Broker 失联时隐藏 `consumers` 防误报）。16 条 Prometheus 告警规则显式用跨 Job `on()` 关联，将单次 Attempt 失败率（`warning`）与合并 `trigger='retry'` 后的终端用户交付失败率（`critical`）解耦分级，派单停摆仅统计 `eligible_due_rows` 排除大户正常单人 3 槽封顶排队，连同 Grafana 四分组 12 数据面板全部 41 条 PromQL 一并纳入 CI `deploy` 作业 `promtool` 自动校验（取舍 78）。
- **无侵入压测覆盖栈、五步真实工具协议假网关与四分类对账**：新增 `compose.loadtest.yaml` 在内网启动状态机假网关 `mock_llm_gateway.py`（零改动本地 `.env`，显式清空模型并发覆盖项，按真实 `messages` 逐步推进 `search_docs -> read_section -> cite -> write_note -> finalize -> compose` 并提供 `/__admin/faults` 确定性故障注入）（取舍 79）；`dev` 依赖组新增 `locust>=2.32` 实现普通读流（读尽 SSE EOF + `finally` 显式关流与提交前真 E2E 计时）、突发大户与中途取消三类虚拟用户，独立核验器严格按 `valid / degraded / invalid / cancelled` 四分类对账与闭合不变量校验（剥离 `violation` 伪成功与 `compose` 降级，配套实验退出码门禁与 Prometheus 空集 `None` 保护），并保留 `lt_` 压测专属用户名空间配合 `starts_with(username, 'lt_')` 消除 SQL `LIKE '_'` 通配符误删风险（在 README 明确标注开发库清理边界）（取舍 80）。真容器实测 `G1`（关闭未决问题 #7）、`L1a`（16 并发 `226/226 = 100%` `valid`，MQ `ready<=1` 结束归 `0`）、`L1b`（单人 `<= 3` 封顶、新用户越过 8 题优先发出）、`L2`（`10×202 + 10×429`）、`L3a (1～7)`（含强杀持牌子进程 `99.55s` `epoch=2` 零重复接管与 `65.69s` 队列丢消息补发）与 `L3b`（混沌混压 `129/129 = 100%` `valid`）全部通过；门面仅入库 `3.3MB` 演示动图与 `458KB` 大盘插图（取舍 81）。
