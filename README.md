<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme/hero-dark.webp">
  <img src="docs/assets/readme/hero-light.webp" width="100%" alt="Margin：言必有据。金融长文档 Agent 问答系统，每个数字，都有来处">
</picture>

<p align="center">
  <img src="docs/assets/readme/logo.svg" width="104" alt="Margin 标志：一根朱线写成的 M">
</p>

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme/pills-dark.webp">
  <img src="docs/assets/readme/pills-light.webp" width="88%" alt="技术栈：Python、FastAPI、PostgreSQL、RabbitMQ、Celery、Redis、React、Grafana">
</picture>
</p>

<p align="center">
  <a href="#看它怎么答题">演示</a> ·
  <a href="#寻读算证">工作方式</a> ·
  <a href="#实测结果">实测结果</a> ·
  <a href="#系统架构">架构</a> ·
  <a href="#快速启动">快速启动</a> ·
  <a href="#深入阅读">深入阅读</a>
</p>

<br>

**Margin 是一个金融长文档 Agent 问答系统。** 它面向年报、募集说明书、监管规则和保险条款，自主检索、阅读原文、完成计算，再给出带引用的回答。

margin 有两个意思：一是页边，读书人在这里批注；二是金融里的保证金、利润率。这个系统做的事也在这里：**在页边为每个结论标出原文**。

## 看它怎么答题

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme/demo-dark.webp">
  <img src="docs/assets/readme/demo-light.webp" width="100%" alt="提问比亚迪境外收入增幅，Agent 检索、计算并作答，点击引用后展开对应的年报原文">
</picture>

<p align="center"><sub>界面实录，内容来自一次真实运行（原耗时 46 秒，画面加速播放）。悬停引用，连线指向来源；点击引用，展开年报原文。</sub></p>

## 寻读算证

<p align="center">
  <img src="docs/assets/readme/step-seek.webp" width="24%" alt="寻 · 混合检索：BM25、向量、实体别名三路召回，RRF 融合排序">
  <img src="docs/assets/readme/step-read.webp" width="24%" alt="读 · 原文阅读：按段落和表格整行阅读，用工作笔记压缩上下文">
  <img src="docs/assets/readme/step-calc.webp" width="24%" alt="算 · 确定性计算：同比、占比、日期交给计算工具，不靠模型心算">
  <img src="docs/assets/readme/step-prove.webp" width="24%" alt="证 · 引文核验：引文与原文逐字比对，通过后才能成为引用">
</p>

除了答题，它也是一套完整的后端服务：

- **实时进度**：通过 SSE 推送思考过程和执行步骤，断线后从上次的位置继续。
- **多用户**：登录隔离、每小时配额、按用户公平排队，任务可随时取消。
- **模型可切换**：接入 DeepSeek、GLM，或用 vLLM 部署的自训 Qwen3.5-4B。
- **看得到出处**：点击引用，打开 PDF 原页，并标出引用的那一句。

## 深度调研

要看一家公司的财务状况和主要风险，一个问题问不完。深度调研把它拆成一张清单，逐项查原文，写成一份能逐句核对的初稿：

1. **列清单**：给出要查的文档和要查的项目（盈利、偿债、现金流、有息债务等），由你确认或增减后再开始。
2. **分头查**：每一项由一个子 Agent 查原文，几项同时进行。子 Agent 可以用自己部署的模型，长原文都由它读；找到一条存一条，程序当场和原文核对，对不上的退回去改。
3. **写初稿**：主模型只看整理好的证据，写出带引用的初稿；比率由程序计算。
4. **逐句审核**：程序核对每个数字，另开的审核模型核对说法。有问题的句子打回去改写、删除或补查，谈不拢的列出来请你核对。

写完可以接着追问，也可以上传自己的 PDF 来查。上传的文件只有本人可见，7 天后自动删除，也可以随时删除。

10 份募集说明书和重组报告书各写一份初稿，事先从原文整理的 80 个财务数字全部找到；从确认清单到写完，中位 298 秒。
这是功能验收，样本少，不代表准确率。

## 实测结果

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme/stats-dark.webp">
  <img src="docs/assets/readme/stats-light.webp" width="100%" alt="并发压测 226/226 个任务全部完成；提交接口 P95 延迟 67 ms；自训 4B 模型单题 Token 降低 42.5%，准确率与 DeepSeek 同为 76.2%；354 项自动化测试">
</picture>

<p align="center"><sub>压测：16 用户、4 个 Worker、45 秒，使用模拟模型接口。Token：自训 4B 对比 DeepSeek，准确率同为 76.2%。</sub></p>

### 模型对比

同一套系统在线作答 80 道金融问答题，自训 4B 以 Qwen3.5-4B 为底座：

| 模型 | 部署 | 准确率 | 多选题 | 工具步数 | 单题 Token | 耗时 P95 |
|---|---|---:|---:|---:|---:|---:|
| DeepSeek | 商用接口 | 76.2% | 66.0% | 18.3 | 436.2K | 354 s |
| **自训 4B** | RTX 3080 × 4 | **76.2%** | 66.0% | 13.4 | **250.9K** | **244 s** |
| 自训 4B（强化笔记） | L4 × 1 | 71.2% | 63.8% | 13.1 | 247.5K | 216 s |
| 自训 4B（强化笔记、新提示词） | L4 × 1 | 72.5% | 70.2% | 12.7 | 241.4K | 231 s |

<details>
<summary><b>展开并发压测与故障演练的完整记录</b></summary>
<br>

| 实验代号 | 压测 / 故障演练内容 | 核心实测数据与一致性结论 |
|---|---|---|
| **G1 网关热恢复 & 双路径续传** | 不重启 `web` 重建 `api` 换 IP；真模型运行中分别杀 Nginx worker 与停 `api` `4.2s` | `api` 换 IP 后本次实测 **`2.05s`** 自动重解析恢复 `200`；CDP 抓包实证浏览器原生 `Last-Event-ID: 7 → seq=8` 续传与 `502 → ?after=8 → seq=9..12` 回退全程零重零漏 |
| **L1a 稳态多租户背压** | `16` 并发用户经 Nginx 交题读流 `45s`（4 Worker 全池预热，并发牌 `=4`） | 完成 **`226 / 226 (100.0%)` `valid`**（`694` 次真实 HTTP 请求，`0` 失败、`0` 账本违例）；12+ 道排队背压留在 PG `Outbox`，23 次采样 `RabbitMQ ready` 峰值仅 **`1.0`**（结束归 `0.0`）、误补发 **`0`**；`submit` P50/P95 **`57 / 67 ms`**，`sse_first_event` P50/P95 **`7 / 18 ms`**，终态详情拉取 P50/P95 **`11 / 31 ms`**，含排队端到端完题 P50/P95 **`2,700 / 3,400 ms`** |
| **L1b 多租户隔离与防饿死** | 大户一口气连交 `15` 题占满个人槽位，新用户随后交 `1` 题 | 大户在途严格封顶 **`<= 3`**；新用户在单人槽位隔离与 `(pending_rn=1, NULLS FIRST)` 轮转下于第 `8` 顺位发出，**越过大户后 `8` 道排队题**，`16/16 valid` |
| **L2 配额行锁原子性** | `10/h` 配额下 `20` 会话 `Barrier(20)` 同步并发异键提交 + 满额幂等校验 | 精确返回 **`10 × 202` + `10 × 429`**（`10` 个 `429` 响应均带正整数 `Retry-After`，`0` 死锁 / `5xx`）；满额后同键同体重放仍返 **`202`**、同键篡改题干返 **`409`** |
| **L3a 七项单故障告警闭环** | 逐项注入 `429`、流缺 `[DONE]`、主模型全 `502`、`compose 502`、`SIGKILL` 持牌 Worker、清空 MQ、停 `dispatcher` | 主模型全 `502` 时免费切 `GLM` **`3/3 valid`**（仅 `MarginAttemptFailureRateHigh` 点亮，`MarginFinalDeliveryFailureRateHigh` 保持 `inactive`）；`SIGKILL` 持牌子进程后 **`99.55s`** 以 `epoch=2` 零重复接管完题、死牌 **`216.91s`** 探针确认跨过 `210s` TTL 回收；清空 MQ 后 **`65.69s`** `resend_lost` 补发完题；`dispatcher` 停启完整走通 `pending → firing → resolved` |
| **L3b 三角色混沌混压** | `12` 并发（普通读流 + 突发大户 + 中途取消）叠加 `8% 429` + `6% 残流` + `8% compose 502` 混压 `40s` | 共 `141` 题：主动取消 `12` 题（取消受理延迟 `cancel_ms` P50/P95 **`59 / 73 ms`**），其余 **`129 / 129 (100.0%)` 全部 `valid`**！假网关命中 `58` 次 `429` + `14` 次 `compose 502` + `30` 次残流，PG 账本精确吻合 `72` 次 L1 退牌重试 + `30` 次 L2 单轮重做，`0` 账本违例 |

</details>

## 系统架构

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme/architecture-dark.webp">
  <img src="docs/assets/readme/architecture-light.webp" width="100%" alt="浏览器经 Nginx 到 FastAPI，任务写入 PostgreSQL，由 Dispatcher 派单到 RabbitMQ，Celery Worker 执行 Agent 并调用模型，每一步写回数据库">
</picture>

<details>
<summary><b>展开详细组件图</b></summary>
<br>

```mermaid
flowchart LR
  Browser["浏览器 SPA"] -->|":8080 静态资源 & /api/* 同源 SSE"| Nginx["Nginx 反向代理<br/>(零缓冲 SSE / 动态 DNS / 防伪造头)"]
  Nginx --> API["FastAPI (:8000)<br/>Session · Origin · 配额行锁 · /metrics"]
  API <-->|"事务写 Run+Attempt+Outbox<br/>LISTEN/NOTIFY 持久事件"| PG[("PostgreSQL 18 + pgvector<br/>唯一业务事实源")]
  API <-->|"登录限流 / 实时思考片段<br/>取消加速广播"| Redis[("Redis 7.4<br/>Lua ZSET 带 TTL 信号量")]
  Dispatcher["Dispatcher (:9101)<br/>有空位才按用户公平轮转派单<br/>租约过期重排 · 60s 丢消息对账"] <--> PG
  Dispatcher -->|"Publisher Confirm"| MQ[["RabbitMQ 4"]]
  MQ --> Worker["Celery Prefork Worker (×4)<br/>10 工具 Harness · 5s 监督者心跳<br/>阶段预算 + 60s 自杀 · 断点续跑"]
  Worker <--> PG
  Worker <-->|"借牌 -> 复核租约 -> 调模型 -> 第一顺位退牌"| Redis
  Worker --> Emb["llama.cpp (:18082)<br/>Qwen3-Embedding-0.6B"]
  Worker --> LLM["LLM 网关<br/>DeepSeek / GLM / vLLM 自训 4B"]
  Prom["Prometheus (:9090)<br/>5s 抓取 + 16 条告警规则"] --> API
  Prom --> Dispatcher
  Grafana["Grafana (:3000)<br/>五层容错全景大盘"] --> Prom
```

</details>

### 出错之后，接着往下跑

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme/fault-dark.webp">
  <img src="docs/assets/readme/fault-light.webp" width="100%" alt="模型限流或网关报错：退还并发令牌，等待后重试。回答传到一半断流：只重做当前这一轮，已完成的步骤保留。主模型持续不可用：自动切换备用模型，不扣用户配额。Worker 进程崩溃：新 Worker 从最近的断点继续执行。检索超时、消息丢失：单步降级，定时对账并补发">
</picture>

<details>
<summary><b>展开五层容错的一致性机制、监控指标与告警</b></summary>
<br>

> **状态一致性边界说明**：这五层防线不是“串行盲目重试五次”，而是分别守护 **单次网络调用（L1/L2）→ 整次模型可用性（L3）→ Worker 进程生命周期（L4）→ 外围步骤与队列投递对账（L5）** 的正交防线。系统严格保证 **已落库步骤与业务账本的状态一致性（`lease_epoch` 围栏挡住旧进程脏写，已提交步骤绝不重复落库）**；而在 Worker 崩溃瞬间尚未落库的在途外部模型 HTTP 调用属于“至少一次”，由新代次从 LangGraph 的最新断点接续重做。

| 防线层级 | 守护故障边界 | 核心兜底动作与一致性机制 | 对应监控指标与 Prometheus 告警 |
|---|---|---|---|
| **L1 网关前退牌重试** | 单次调用在跨过 HTTP `200` 正文前遇 `429 / 502 / 503` 或建连失败 | **第一顺位退还 Redis 并发令牌** → 按 `Retry-After` 或指数退避 + 抖动睡眠 → 重新借牌复核租约再试（最多 3 次，防占牌死等） | `margin_defense_l1_http_retries_5m`<br/>`MarginLLMUpstreamDegraded` |
| **L2 单轮流中断重做** | 已进 `200` 流后遇静默读超时、`RemoteProtocolError / ReadError` 或缺 `[DONE]` EOF | 当前轮原地重做 1 次；Redis 实时流携带 `retry=1` 让前端自动丢弃半截思考残片，此前已落库步骤毫发无损 | `margin_defense_l2_turn_retries_5m`<br/>`MarginLLMUpstreamDegraded` |
| **L3 整题免费重试** | 主循环仍因可重试上游故障失败（首次交题或手动重新生成轮） | `lease.fail` 同事务免费新建 `trigger='retry'` 执行（免扣每小时配额），用同一个模型从头再做一次，SSE 带 `will_retry=true` 无缝续流 | `margin_defense_l3_attempt_retries_5m`<br/>`MarginAttemptFailureRateHigh`（warning） vs `MarginFinalDeliveryFailureRateHigh`（critical） |
| **L4 租约监督与断点接管** | Worker 被 `SIGKILL` / OOM，或主线程死锁超阶段预算（`LeaseKeeper` 停租后冻满 `60s` 执行 `os._exit(1)` 自杀） | `90s` 租约到期后巡检重置 `Outbox`（保留规则 3a 自愈窗口）；新 Worker `claim` 推进 `lease_epoch + 1` 从 LangGraph 断点续跑（满 3 次接管封顶判 `worker_lost`），死令牌由 Redis `210s` TTL 自动收回 | `margin_lease_expired_requeues_total`<br/>`margin_defense_l4_takeovers_5m`<br/>`MarginWorkerTakeoverOccurred` |
| **L5 外围局部降级 & 队列对账** | ① `understand` 异常；② 向量检索超 `30s`；③ `compose` 报错；④ 无引文二次交卷；⑤ MQ 丢消息 | ① 退回题干前 20 字（记 `degraded=true`）；② 事务级 `statement_timeout` 转可修正 `tool_timeout`；③ 落库 `written.error` 退回短结论 + 引文卡；④ 标 `uncited` 放行；⑤ `60s` 指数退避 `resend_lost` 补发 | `margin_defense_l5_degradations_5m`<br/>`margin_outbox_redeliveries_total`<br/>`MarginOutboxRedelivery` / `MarginDispatchNoProgress` |

![Grafana 四行十六面板全景监控大盘实拍](docs/assets/grafana-m6-overview.png)

</details>

## 快速启动

### 1. 前置准备（首次克隆只需做一次）

1. **环境变量**：复制 [.env.example](.env.example) 为 `.env`，填入上游 OpenAI 兼容模型地址 `MARGIN_LLM_BASE_URL` 与密钥 `MARGIN_LLM_API_KEY`（绝不入库）。
2. **语料、向量持久化索引与 Embedding 模型**：
   - 准备段落文件 `blocks.jsonl`、文档清单 `manifest.json` 和实体别名表 `entity_alias_catalog.jsonl`。前两个由下方脚本导入 PostgreSQL 一次；别名表仍是文件，`compose.yaml` 把相邻目录 `../finetune/data` 只读挂载到 `worker` 容器 `/data:ro`（宿主机直接跑脚本时读 `.env` 的 `MARGIN_ALIAS_PATH`）；
   - 查询向量服务二选一：本机 CPU（`.env.example` 的默认值，把 `Qwen3-Embedding-0.6B-Q8_0.gguf` 放入 `models/`），或 GPU 服务器上同参数的 llama.cpp（改 `.env` 的 `MARGIN_COMPOSE_EMBEDDING_URL`）；
   - 准备离线预计算的文档块向量 Chroma 持久化目录（集合 `afacpt_canonical_blocks_v1`，默认路径 `.cache/chroma/rc6-local-qwen3emb06b-q8_0-v2/chroma`），供下方脚本一次性导入 PostgreSQL `pgvector`。
   - 点引用打开原页需要公共文档的 PDF：放进一个目录，填 `.env` 的 `MARGIN_PUBLIC_FILES_DIR` 和 `MARGIN_COMPOSE_PUBLIC_FILES`。
3. **深度调研和上传（可选）**：
   - 上面的导入脚本只给普通问答用。深度调研按名字认公共文档，需要再用 `scripts/rebuild_documents.py` 依次执行 `load`、`activate --version 2`、`name`：
     写入 MinerU 的解析结果和 PDF 路径、切换到新版、写上给人看的文件名（用法见脚本开头）。只上传自己的 PDF 来查，可以不做；
   - 主模型用能一轮调用多个工具的接口，例如 DeepSeek 官方接口（地址 `https://api.deepseek.com`，模型 `deepseek-flash`）；
   - 子 Agent 默认也用主模型。有自己部署的模型时，填 `MARGIN_LOCAL_MODELS` 和 `MARGIN_RESEARCH_SUB_MODEL`；
   - 开放上传需要一个 MinerU 接口服务（`mineru-api`）：填 `MARGIN_COMPOSE_MINERU_URL`，并在 `COMPOSE_PROFILES` 里加上 `upload`，解析进程才会启动。
4. **本地 Python 环境**（含一次性向量导入可选组 `dense` 与开发测试组 `dev`）：
   ```bash
   conda env create -f environment.yml
   conda run -n margin python -m pip install -e ".[dense]" --group dev
   ```

### 2. 一键构建并启动全栈容器

```bash
# 构建前后端镜像，自动跑完 Alembic 0001~0016 迁移（migrate 0 退出），并拉起 10 个常驻服务（其中配置健康探针的 9 个服务全部 healthy）
# （注：若在 Windows + WSL2 环境下开发，docker compose 在 WSL 内执行，下方 conda 脚本在安装了 margin 环境的终端执行）
docker compose up -d --build --wait

# 首次启动后导入一次语料：先导入文档和段落（同时建好 BM25 索引缓存，约几分钟），再补上向量
conda run -n margin --no-capture-output python scripts/import_corpus.py <blocks.jsonl> <manifest.json>
conda run -n margin --no-capture-output python scripts/import_vectors.py .cache/chroma/rc6-local-qwen3emb06b-q8_0-v2/chroma
# 给预置账号 dev 设置登录密码（至少 8 位，终端不回显）
conda run -n margin --no-capture-output python scripts/create_user.py dev
```

启动完成后各服务入口（均默认仅绑定本机 `127.0.0.1` 回环保证安全）：

| 入口地址 | 服务组件 | 用途说明 |
|---|---|---|
| `http://localhost:8080` | **Web + Nginx 网关** | 产品统一访问入口（前端 SPA + `/api/*` 同源反代 + 零缓冲 SSE 事件流） |
| `http://127.0.0.1:3000` | **Grafana 监控大盘** | 开箱自动加载《Margin — Agent 服务与五层容错监控大盘》（本机默认匿名只读 Viewer） |
| `http://127.0.0.1:9090` | **Prometheus 告警中心** | 每 `5s` 抓取 `api:8000/metrics` 与 `dispatcher:9101/metrics`，实时评估 16 条告警规则 |
| `http://127.0.0.1:15672` | **RabbitMQ 管理台** | 查看 `celery` 队列的消费者、预取数与在途未确认消息（账号 `margin`） |
| `http://127.0.0.1:8000/docs` | **FastAPI OpenAPI** | 后端调试文档（对外生产部署去掉 `8000` 宿主机映射即可完全收归 Nginx 内网） |

## 开发

<a href="https://github.com/Flora233333/Margin-Agent/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/Flora233333/Margin-Agent/ci.yml?branch=main&style=flat&label=CI&labelColor=374e63&color=5f8a6e" alt="CI"></a>

<details>
<summary><b>展开目录结构、测试与压测命令</b></summary>
<br>

```text
src/margin/
  harness/       Agent 十工具循环、提示词协议（rc6c / rc6c_v2 / multi_tool）与单轮重做
  graph/         用 LangGraph 执行普通问答：断点存 PostgreSQL，旧 Worker 醒来写不进断点
  research/      深度调研：列清单、分项查找、核对证据、写初稿、逐句审核
  ingest/        解析结果切成段落；解析进程（领取上传的 PDF、调用 MinerU、写库、补向量）
  retrieval/     BM25 + 实体别名 + pgvector 向量三路 RRF 检索（30s 端到端截止预算）
  llm/           OpenAI 兼容流式客户端（180s 硬截止、0.5s 可中断读片、TTFT 采集）
  api.py         FastAPI 接口（认证、幂等交题、按需瘦身详情、取消、双层 SSE 流、/metrics）
  budget.py      深度调研的 token 预算（先扣后发）与每人每天的额度
  conversation.py  追问：把前面几轮的上下文接到新问题前面
  uploads.py     保存、删除、到期清理用户上传的文件
  runs.py        事务 Outbox、配额行锁、幂等键比对、REPEATABLE READ 事件补发
  lease.py       租约 + lease_epoch 围栏、5s 监督者心跳（预算停租 + 60s 自杀）、同事务切备用模型、免围栏记账
  semaphore.py   Redis ZSET + Lua 带 TTL 分布式并发信号量、第一顺位退牌与 L1 退避重试
  dispatcher.py  有空位才按用户公平轮转派单、过期租约补投、60s 丢消息对账、:9101/metrics
  worker.py      Celery prefork 执行入口（并行理解题目 + 主循环 + 撰写带 [n] 回答）
  metrics.py     纯 ASGI 流耗时中间件 + 独立 1 连接只读监控池 / 非阻塞锁 4s 缓存集群快照与五层容错指标采集器
  eval.py        answer-contract-v3 八类格式评分器与三套准确率评测汇总
deploy/          Nginx 反代配置、Prometheus 抓取与 16 条告警规则（含 promtool 单测）、Grafana Provisioning 大盘
scripts/         建账号、导向量、在线评测回放（eval_replay.py）、真实工具协议假网关与 Locust 压测套件
web/             React + TypeScript 前端应用（web/app）、多阶段 Dockerfile 与交互设计稿（web/design）
migrations/      Alembic 数据库迁移脚本（0001 ~ 0016）
review/          全链路运行导图、M1.6~M6 逐提交代码导读与可视化阶段报告 HTML
```

### 本地开发、测试与压测复现

```bash
# 1. 后端静态检查、单元测试与隔离库（margin_test）PG/Redis 集成测试
conda run -n margin ruff check src tests scripts
conda run -n margin pytest
conda run -n margin pytest -m integration

# 2. 前端依赖安装、静态检查、组件单测、生产构建与 Playwright E2E（子 shell 执行不改变当前目录）
(cd web/app && npm ci && npm run lint && npm test && npm run build && npm run e2e)

# 3. 启用无侵入压测覆盖栈（零改动本地 .env）运行 Locust 压测，跑完一键清理恢复
# ⚠️ 注意：压测与默认栈共用同一开发库，仅在可清理的开发环境中执行！
#    lt_ 为压测保留用户名空间：seed/warmup 会重置同名 lt_* 账号密码，cleanup 会删除全部 lt_ 前缀账号及其关联业务数据。
docker compose -f compose.yaml -f compose.loadtest.yaml up -d --wait
LOADTEST_PASSWORD='<临时随机密码>' conda run -n margin --no-capture-output python scripts/loadtest/run_suite.py warmup
LOADTEST_PASSWORD='<临时随机密码>' conda run -n margin --no-capture-output python scripts/loadtest/run_suite.py l1a --users 16 --duration 45
LOADTEST_PASSWORD='<临时随机密码>' conda run -n margin --no-capture-output python scripts/loadtest/run_suite.py l1b
LOADTEST_PASSWORD='<临时随机密码>' conda run -n margin --no-capture-output python scripts/loadtest/run_suite.py l3b --users 12 --duration 40
# 若需单独以空账本 10/h 配额复现 L2，可在 up 时传 LOADTEST_HOURLY_LIMIT=10 后执行 run_suite.py l2
conda run -n margin --no-capture-output python scripts/loadtest/run_suite.py cleanup
docker compose up -d --remove-orphans --wait
```

</details>

## 深入阅读

- **架构与决策主文档**：[docs/PLAN.md](docs/PLAN.md)（架构设计与里程碑蓝图） · [docs/DECISIONS.md](docs/DECISIONS.md)（`D1`～`D37` 全部技术选型与取舍记录） · [STATUS.md](STATUS.md)（各阶段实测基线与演进台账）
- **五分钟串起整条调用链**：[review/01_运行链路.md](review/01_运行链路.md)
- **分里程碑逐提交代码导读**：[review/02_代码导读/README.md](review/02_代码导读/README.md)
  - [M1.6 投递与对账改造](review/02_代码导读/M1.6_投递与对账改造.md) · [M3a 登录和隔离](review/02_代码导读/M3a_登录和隔离.md) · [M3b 多用户资源治理](review/02_代码导读/M3b_治理.md) · [M4 可靠性与断点接管](review/02_代码导读/M4_可靠性.md) · [M5 评测回放与开发者视图](review/02_代码导读/M5_评测回放与开发者视图.md) · [M6 部署压测与监控交付](review/02_代码导读/M6_部署压测与监控交付.md)
- **深度调研**：[docs/plans/deep_research_plan.md](docs/plans/deep_research_plan.md)（完整方案） · `review/深度调研_阶段报告.html`
- **交互式阶段报告（本地浏览器打开）**：`review/M1.6_阶段报告.html` ～ `review/M6_阶段报告.html`

<br>

<p align="center"><img src="docs/assets/readme/scroll.webp" width="100%" alt="山水手卷：孤舟缓行，飞雁掠过"></p>
<p align="center"><sub>朱丝系卷，落墨有据</sub></p>
