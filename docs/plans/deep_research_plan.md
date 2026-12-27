# Margin 深度调研：完整实施计划

> 版本：第 3 版（最终版），2026-12-27；2026-12-28 补充交卷前提醒、服务位置和审核流程。所有问题都已定。前两版的评审和这一版的取舍见第 12 节。
> 状态：作者 2026-12-28 同意开工，按第 10 节执行。
> 界面草图见同目录的 `diligence_plan.packed.html`。这份文档写架构、数据库、执行流程和测试。
> 引用的 `文件:行号` 以提交 `d9fdae3` 为准。标“实测”的数字都是本机跑出来的，标“估算”的不是。

## 0. 读这份文档前需要知道的

**Margin 现在是什么**：金融长文档问答系统。用户提一个问题，后台 Worker 让模型循环“搜索 → 阅读 → 引用”，最后写出带出处的回答。

| 词 | 意思 |
|---|---|
| run | 用户提交的一道题（`runs` 表） |
| attempt | 这道题的一次执行；重新生成就新建一条（`attempts` 表） |
| step | 一次执行里的一次工具调用（`steps` 表） |
| 租约 | 数据库里记着“现在哪个 Worker 有权执行这个 attempt”，90 秒不续就算失联，别的 Worker 可以接手 |
| epoch | 第几代执行权，每次领取加 1。旧 Worker 拿着旧 epoch，写库时会被拒绝 |
| 断点 | 执行到一半时存下来的完整状态，换 Worker 后从这里接着跑 |
| C3 | 作者自己训练的 4B 检索模型（LoRA 版），只会固定的 10 个工具，一轮只调用一个 |

**现有架构**（不改的部分）：浏览器 → FastAPI → PostgreSQL（先存任务和 outbox）→ dispatcher → RabbitMQ → Celery Worker → 模型。Redis 管模型并发名额和实时片段。

## 1. 目标和边界

### 1.1 要做成什么

用户点“深度调研”，系统列出要查的几项，用户确认后，最多 3 个子 Agent 同时查资料，主模型只用查到的证据写初稿，审核模型逐句核对，有问题就打回重写。

### 1.2 已经定下的

| 项 | 决定 |
|---|---|
| 名字 | 深度调研 |
| 模型 | 主模型 DeepSeek；辅助模型 C3（可配置，没配或连不上就用主模型）；审核模型也用 DeepSeek，单独一次调用（可配置，以后可以换成别家） |
| 启动 | 输入框按钮；或者系统识别到合适的问题后先问一句，用户点了才启动 |
| 默认清单 | 盈利能力、偿债能力、现金流、有息债务、对外担保、诉讼和处罚；可加：募集资金用途、信用评级、受限资产。DeepSeek 还可以按用户的问题加最多 2 项 |
| 文档范围 | 深度调研必须先定好查哪几份文档，和清单一起确认。子 Agent 只能搜这几份 |
| 界面 | 不跳新页面。“深度调研”是独立的框，**放在右栏、证据上面** |
| 预算 | 一份初稿一个总额：每项 40 万 token + 30 万（整理证据、写和审核）；用完就停止查找，用已有证据写，并写明哪几项没查完。**余额和账本都在 PostgreSQL** |
| 每日额度 | 每人每天 1,000 万 token，普通问答和深度调研都算。现有的“每小时最多提交 20 次”保留 |
| 模型名额 | 全站共用，Redis 管。换模型接口后从 3 个调到至少 20 个。单人仍是最多同时 3 道题，多的排队 |
| 多轮问答 | 追问时带上这个对话前面的整个上下文，包括审核意见。对话开始后不能换模型。标题只在第一轮生成 |
| LangGraph | 全部替换手写循环和手写断点；先写步骤表，再存断点，重做时覆盖同一行 |
| 审核 | 写完初稿自动进入审核；打回最多两轮；“待人工确认”只用于三种情况（见 6.4） |
| 共享黑板 | 以后的扩展。C3 不用，换成大模型当辅助模型时才开（见 2.3） |
| 上传 | 只收 PDF；临时文件保留 7 天 |
| 测试费 | 四个阶段估算 ¥6，目标控制在 ¥10 左右。到 ¥10 时检查剩下的测试哪些必须做，可以少量超出；总共只有 ¥20 |
| 模型接口 | 主模型和审核都用 DeepSeek 官方接口 `deepseek-flash`，审核模型的地址、名字和密钥单独可配。密钥只放 `.env` |
| 服务位置 | C3、向量服务和 MinerU 都放在 GPU 服务器上，本机不装；本机容器通过 SSH 转发访问。compose 里的向量容器默认不再启动 |
| 代码审核 | 每次提交前由 Codex（gpt-6.3-astra，high）审核未提交的改动。合适的采纳；只是多加防御、不影响功能的不采纳。每个阶段审核完提交并推送 |

### 1.3 不做

图文向量、图表识别、整份扫描件、MCP、Word 上传、收费的 LangGraph Agent Server、更多 Agent 角色、用户在调研中途改任务。跨对话的长期记忆放在第 4 阶段之后。C3 的提示词和工具格式不改。

## 2. 总体架构

```
浏览器 ──► API ──(同一事务)──► PostgreSQL ◄────────────┐
  ▲                             │ outbox              │ 步骤、事件、断点、调用记录
  │ SSE                         ▼                     │
  │                        dispatcher ─► RabbitMQ ─► Worker（Celery 子进程）
  │                                                   ├─ LangGraph 图：qa 或 research
  └──────────────── Redis（实时片段、并发名额）◄──────┘

第 4 阶段新增：parser（本机轻量进程）◄── 直接从 PostgreSQL 的 documents 表领取解析任务
                 └─► MinerU 接口（GPU 服务器，经 SSH 转发）
```

三条原则：

1. **PostgreSQL 是唯一的事实来源。** 任务状态、清单、步骤、证据、花费都以它为准。Redis 里的数据全部丢了，几分钟内会自己恢复，不影响结果和账目。
2. **LangGraph 只负责“按什么顺序执行、断了从哪接着跑”。** 归属、排队、超时、取消仍由现有的租约机制管。
3. **一个 attempt 同一时间只由一个 Worker 子进程执行。** 3 个子 Agent 是这个进程里的 3 个线程，不拆成 3 条消息。原因：它们大部分时间在等模型返回，不占 CPU；拆开就要给每个子 Agent 单独做一套租约、取消和汇总。

### 2.1 代码放在哪里

```
src/margin/
  graph/
    build.py        # 两张图：qa（普通问答）、research（深度调研）
    nodes.py        # call_model、run_one_tool，两张图共用
    saver.py        # FencedSaver：写断点前检查归属
    setup.py        # 部署时建 LangGraph 的表
  research/
    plan.py         # 列清单、等确认
    evidence.py     # 证据的结构、整理、核对，列出还缺什么
    write.py        # 用证据写初稿
    review.py       # 逐句审核、打回
  skills/research/  # SKILL.md、checklist.yaml
  budget.py         # token 预算和每日额度
  conversation.py   # 多轮问答：取前面的上下文，太长时裁剪
  documents.py      # 文档范围；第 4 阶段加上传、删除
  ingest/           # 第 4 阶段：解析
```

### 2.2 skill 的边界

- `skills/research/` 的内容只在 research 图的主流程里读入。普通问答的提示词和工具列表不变，模型看不到有这个 skill。
- 子 Agent 用 C3 原来的提示词、10 个工具、返回格式和笔记压缩规则。
- **工具规则跟着角色走，不跟着模型走**：子 Agent 临时改用 DeepSeek 时，仍然一轮一个工具。否则一项查到一半，规则会变。

### 2.3 子 Agent 共享黑板（可选扩展，未实现）

**当前范围（2026-12-27）**　C3 不读写黑板，保留第 2.2 节的训练协议。第 4.7 节的证据汇总照常进行。黑板用于子任务之间分享检索线索，不作为报告的引用来源。

**大模型主动写入（建议，待试验）**　明确选用 DeepSeek 等辅助模型且打开扩展时，在任务开始时给它其他子任务的名称和目标。C3 中途临时回退到 DeepSeek 时建议沿用原协议，避免同一子任务执行到一半增减工具。

> 只在读到能帮另一项少查一步、补上缺项或纠正口径的材料时发布。注明给谁、在哪次阅读中看到、具体看哪一行。已有相同线索时跳过。无需汇报自己的阅读过程。其他人提供的线索须自行回原文核实后再引用。

例如 [西部证券轨迹](../../outputs/m5_eval/d3_1_c3_rc6c/runs/fc_b_011.json) 的第 2 步读到 `text14_b0163`。假设另一项在查有息债务，可以发一条 `share_hint(target="有息债务", read_step=2, hint="第 7 行为全部债务，需另核有息债务口径")`。行号从 0 起。这是拟议调用，原轨迹未使用黑板。

- 模型决定是否分享。程序从本项已成功读取的步骤取回出处，检查文档权限、条目长度和重复项。模型只能发布单条线索。沿用一轮一个工具时，独立发布会占一轮，计入预算。
- 同一 attempt 共用一块黑板。每次请求前把有长度上限的最新快照临时放在私有历史末尾，压缩后放在最新笔记之后。快照不写入私人历史，无需游标。主模型仍按第 4.7 节取证据。
- 验证时对比同一辅助模型开关黑板前后的跨任务重复检索、有效线索被其他任务采用的次数、证据覆盖和额外调用成本。

**程序筛选（备选，暂不启用）**　规划时列出每项关注的指标及别名。程序对 `read_section`、`find_in_block` 返回的可见原文匹配其他任务的需求，按文档和段落合并，只分享指标名称、段落编号和行号。成功的 `cite` 可优先展示。关键词命中无法保证主体、期间、口径一致，也容易漏掉同义写法。

[fin_b_015](../../outputs/m5_eval/d3_1_c3_rc6c/runs/fin_b_015.json) 单题离线试算中，C3 的 9 次阅读返回 8,788 个字符，没有调用 `cite`。精确匹配行名会漏掉美的年报的“经营活动产生/(使用)的现金流量净额”。补充该别名、去掉“(千元)”后，按营业收入和经营现金流净额筛出以下 3 条位置，共 136 个字符（含两处换行）。这只验证了定位信息可以缩短，多 Agent 协作效果尚未测量。

```text
annual_midea_2025_report_b0200｜经营现金流净额@20
annual_catl_2025_report_b0015｜营业收入@2、经营现金流净额@5
annual_midea_2025_report_b0017｜营业收入@2、经营现金流净额@5
```

## 3. 数据库设计

### 3.1 总览

| 表 | 动作 | 说明 |
|---|---|---|
| `documents` | **新建** | 一份文档一行：归谁、哪一版、解析到哪、什么时候过期 |
| `blocks` | 代替 `block_vectors` | 段落原文、页码和向量放在一起。现在段落原文在 JSONL 文件里，只有向量在库里 |
| `runs` | 加 5 列 | 类型、用到哪些文档、清单、属于哪个对话、第几轮 |
| `attempts` | 加 5 列，最后删 2 列 | 截止时间、接管次数、两份预算的余额、跑完时的上下文；删掉手写断点 |
| `steps` | 加 2 列，换唯一约束 | 第几项、第几轮 |
| `llm_calls` | 加 2 列 | 第几项、预扣了多少 |
| `langgraph.*` | LangGraph 自带 4 张 | 放在单独的 schema 里，不和业务表混在一起 |

最后业务表只比现在多 `documents` 一张。只有一个 PostgreSQL。

### 3.2 `documents`

```sql
CREATE TABLE documents (
  id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  owner_id     int REFERENCES users(id) ON DELETE CASCADE,  -- 空 = 公共文档
  doc_key      text NOT NULL,        -- 模型看到的文档名，如 text06；上传的文件是 u<id>
  version      int  NOT NULL DEFAULT 1,
  is_active    boolean NOT NULL DEFAULT false,  -- 公共文档有新旧两版时，搜索用哪一版
  title        text NOT NULL,
  scope        text NOT NULL CHECK (scope IN ('public', 'library', 'temp')),
  status       text NOT NULL CHECK (status IN
                 ('pending', 'parsing', 'embedding', 'ready', 'failed', 'deleting')),
  file_path    text,
  pages        int,
  parsed_pages int NOT NULL DEFAULT 0,
  error        text,
  lease_owner  text, lease_epoch int NOT NULL DEFAULT 0, lease_until timestamptz,
  expires_at   timestamptz,          -- 只有临时文件有
  created_at   timestamptz NOT NULL DEFAULT now(),
  CHECK ((scope = 'public') = (owner_id IS NULL)),
  CHECK ((scope = 'temp') = (expires_at IS NOT NULL))
);
CREATE UNIQUE INDEX ux_documents_public_version ON documents (doc_key, version) WHERE owner_id IS NULL;
CREATE UNIQUE INDEX ux_documents_public_active  ON documents (doc_key) WHERE owner_id IS NULL AND is_active;
CREATE INDEX ix_documents_owner   ON documents (owner_id) WHERE owner_id IS NOT NULL;
CREATE INDEX ix_documents_todo    ON documents (id)
  WHERE status IN ('pending', 'parsing', 'embedding', 'deleting');
CREATE INDEX ix_documents_expires ON documents (expires_at) WHERE expires_at IS NOT NULL;
```

`embedding` 的意思是：已经可以用关键词搜索，正在补向量。

现有 573 份公共文档各导入一行：`version = 1`、`is_active = true`、`status = 'ready'`。

### 3.3 `blocks`

```sql
CREATE TABLE blocks (
  document_id  bigint NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  block_id     text   NOT NULL,      -- 格式不变，如 text06_b0012
  ordinal      int    NOT NULL,      -- 在文档里的顺序
  text         text   NOT NULL,
  section_id   text,                 -- 搜索和阅读工具会返回它，格式不能变
  section_path jsonb,
  has_table    boolean NOT NULL DEFAULT false,
  regions      jsonb,                -- [{"page":147,"bbox":[x0,y0,x1,y1]}]，一段可以跨页
  from_scan    boolean NOT NULL DEFAULT false,  -- 来自扫描页，而且数字没有核对一致（见 5.1）
  embedding    vector(1024),         -- 上传的文件先能搜关键词，向量后补
  PRIMARY KEY (document_id, block_id)
);
```

- **主键是（文档，段落编号）**：新旧两版文档的段落编号都叫 `text06_b0012`，只用段落编号会冲突。编号格式不能变，因为 C3 是按这个格式训练的。
- **`regions` 用数组**：一张表格可以跨 3 页。点引用时，在这些页上用 PDF 文字层查找引用的原文，再标出位置。
- **新建表，不在原表上改**：旧的 `block_vectors` 保留到新版稳定，出问题可以直接退回。确认后再删。
- **向量查询要加 `embedding IS NOT NULL`**：否则向量还没补完时会取到空值，现在的 `float(similarity)`（`dense.py:127`）会报错。
- 向量检索仍然不建近似索引：1.76 万条全扫约 40 毫秒（D15）。

### 3.4 `runs`

```sql
ALTER TABLE runs
  ADD COLUMN kind         text NOT NULL DEFAULT 'qa' CHECK (kind IN ('qa', 'research')),
  ADD COLUMN document_ids bigint[],   -- 只查这些文档；空 = 全部公共文档。深度调研确认后不能为空
  ADD COLUMN checklist    jsonb,      -- 只有深度调研有
  ADD COLUMN conversation_id int REFERENCES runs(id) ON DELETE CASCADE,  -- 对话第一轮的编号；第一轮自己为空
  ADD COLUMN turn_no      int NOT NULL DEFAULT 1;
CREATE UNIQUE INDEX ux_runs_conversation_turn ON runs (conversation_id, turn_no) WHERE conversation_id IS NOT NULL;
```

`checklist` 的内容：

```json
{"proposed":  [{"name": "盈利能力"}, {"name": "应收账款变化", "question": "……"}],
 "confirmed": [{"name": "盈利能力"}, {"name": "对外担保"}],
 "documents": [{"id": 412, "title": "鼎捷数智 2025 年募集说明书"}]}
```

- `documents` 是系统找出来的文档，给用户确认用；确认后的编号以 `document_ids` 为准。
- 模板里有的项只写名字，题目在 `checklist.yaml` 里；DeepSeek 自己加的项要带上题目。
- 确认之后不再改。重新生成时直接沿用确认过的清单，不再问一次；要换清单就提一个新问题。
- **每一项的进度不写在这里**：3 个子 Agent 同时改同一个 JSON，会互相覆盖。进度由事件和步骤表得出。
- `document_ids` 不能建外键，文档删除后会留下查不到的编号。**指定的文档都不能用了，就报错，不能退回去搜全部公共文档。**
- 幂等检查（`runs.py:198`）要加上比较 `kind`、`document_ids` 和 `conversation_id`，否则同一个幂等键先问普通问题、再点深度调研，会被当成同一次提交。

### 3.5 `attempts`

```sql
ALTER TABLE attempts
  ADD COLUMN deadline_at timestamptz,
  ADD COLUMN takeovers   int NOT NULL DEFAULT 0,
  ADD COLUMN search_tokens_left int,   -- 查找还剩多少 token；普通问答为空
  ADD COLUMN write_tokens_left  int,   -- 整理证据、写和审核还剩多少
  ADD COLUMN context     jsonb;        -- 跑完时主流程的完整上下文，下一轮追问接着用
-- status 增加一个值：waiting（等用户确认清单）
CREATE INDEX ix_attempts_waiting_deadline ON attempts (deadline_at) WHERE status = 'waiting';
```

**`takeovers`：接管过几次。** 现在用 `lease_epoch < 4` 判断“最多接管 3 次”（`lease.py:64`）。用户确认清单后，任务要重新领取，epoch 会加 1，等于白白用掉一次接管机会。所以分开记：只有从过期的 `running` 状态领取时，`takeovers` 才加 1。

现有的详情页和监控也用 epoch 推算接管次数（`runs.py:423`、`metrics.py:419`），要改成读这一列，否则每个正常的深度调研都会显示“接管过 1 次”。`attempt_started` 事件加上 `is_takeover`。旧数据按已有事件回填。

**`deadline_at`：截止时间。** 不同状态含义不同：

| 状态 | `deadline_at` |
|---|---|
| pending | 空 |
| running | 从 pending 领取时写入：普通问答 = 现在 + 20 分钟，深度调研 = 现在 + 40 分钟。接管时不变 |
| waiting | 进入等待的时间 + 24 小时 |

`claim`、`renew`、`fail`、巡检里所有“20 分钟”和“epoch < 4”的判断，都改成看这两列。

**旧断点的判断也要一起改**：现在“有步骤、没有旧断点”会被当成不能接管（`lease.py:124`），巡检还会判它失败（`lease.py:503`）。换成 LangGraph 后旧断点总是空的，不改的话，每个被接管的任务都会失败。这两处必须和 qa 图在同一个提交里改。

### 3.6 `steps`

```sql
ALTER TABLE steps
  ADD COLUMN item_no int NOT NULL DEFAULT 0,  -- 0 = 主流程，1..N = 第几项
  ADD COLUMN turn    int;                     -- 第几轮模型调用；一轮可以有多个工具
UPDATE steps SET turn = step_no;
ALTER TABLE steps ALTER COLUMN turn SET NOT NULL;
ALTER TABLE steps DROP CONSTRAINT steps_attempt_id_step_no_key;
ALTER TABLE steps ADD CONSTRAINT uq_steps_item_step UNIQUE (attempt_id, item_no, step_no);
```

- `item_no` 不能为空：PostgreSQL 的唯一约束把两个空值当成不同的值，用空值表示“主流程”就挡不住重复。
- `step_no` 改为“这一项里的第几次工具调用”。现在它等于模型的轮次，一轮多个工具时就不够用了，所以把轮次单独放进 `turn`。`llm_calls.step_no` 记的本来就是轮次，列名不改，在注释里写明。
- 列清单、整理证据、写初稿、审核也各写一行，`tool_name` 分别是 `plan`、`evidence`、`draft`、`review`，结果放在 `result`。**证据和审核意见不另建表。**
- **审核后补查，步骤号接着原来的往下排**。例如第 2 项第一次用了 0～15，补查从 16 开始。起始编号在派发前写进图的断点，重做时不变。否则补查会把第一次的步骤覆盖掉。

### 3.7 `llm_calls`

```sql
ALTER TABLE llm_calls
  ADD COLUMN item_no         int NOT NULL DEFAULT 0,
  ADD COLUMN reserved_tokens int,
  ALTER COLUMN duration_ms DROP NOT NULL;
-- status 增加一个值：reserved（已经预扣，还没有结果）
```

用途见 4.8。这会改掉 D35“调用记录只追加、写失败可以忽略”的决定：深度调研的调用必须先记账，记不上就不发请求。普通问答仍然在调用之后记账。

### 3.8 LangGraph 的 4 张表

`checkpoints`、`checkpoint_blobs`、`checkpoint_writes`、`checkpoint_migrations`，由 `PostgresSaver.setup()` 建。

- **放在 `langgraph` 这个 schema 里**：给它单独的连接池，连接参数加 `search_path=langgraph`。业务表和它的表一眼能分开，Alembic 也不会管到它们。
- **在部署时建，不在 Worker 启动时建**：compose 的 `migrate` 服务依次执行 `alembic upgrade head` 和 `python -m margin.graph.setup`。后者先执行 `CREATE SCHEMA IF NOT EXISTS langgraph`（`setup()` 不会建 schema），再用自动提交的连接调用 `setup()`（它要并发建索引，不能放在事务里）。
- `thread_id` 就是 attempt 的编号。
- **清理**：任务的最终状态提交成功之后，才调用 `delete_thread`。如果 Worker 在这之前崩溃，dispatcher 的巡检每 10 分钟删除“attempt 已经结束”的断点。失去归属的旧 Worker 不能删。
- **大小**（实测，含索引）：一项 30 轮、每轮新增约 1,700 字，约 5 MB，6 项约 30 MB，任务结束就删。前提是节点只返回新增的消息；每次都返回整份消息的话是 10 MB。

`steps` 和 `events` 会长期保留。现在 554 次执行占 27 MB + 32 MB，一份深度调研约等于 6 次普通问答，暂时不用归档。

### 3.9 迁移

| 迁移 | 内容 | 回退 |
|---|---|---|
| 0013（第 1 阶段） | 建 `documents`、`blocks` | 可以，旧表还在。退回后上传的文件会丢 |
| 0014（第 2 阶段） | `steps` 加 `turn`、`item_no`，换唯一约束 | 还没有深度调研的数据时可以。之后同一个 `step_no` 会在不同项里重复，旧约束恢复不了 |
| 0015（第 2 阶段） | `runs`、`attempts`、`llm_calls` 加列 | 同 0014 |
| 0016（稳定一个版本后） | 删 `block_vectors`、`attempts.checkpoint`、`attempts.last_step` | 不可以 |

**导入数据不放在迁移里**：`migrate` 容器没有挂语料目录（`compose.yaml:118`），而且集成测试是从空库跑全部迁移的。单独写 `scripts/import_corpus.py`，在能读到语料的机器上运行：读 JSONL → 写 `documents`、`blocks` → 从 `block_vectors` 按编号拷贝向量。17,596 个段落和向量一一对应（已核对）。这个脚本只处理公共文档，不能清空整张表，否则会删掉用户上传的文件。

**上线步骤**（个人项目，直接停机）：

1. API 暂停新提交和重新生成。
2. dispatcher 和 Worker 继续运行，等在跑的任务结束。不能先停 dispatcher，否则这时 Worker 崩溃就没有人处理。
3. 停 API、dispatcher、Worker → 迁移 → 导入 → 启动新版。

以后更新版本时，可能有等确认的任务。它们不占 Worker，断点还在，新版可以接着跑；如果图的结构变了，就取消这些任务，让用户重新提交。

## 4. 第 2 阶段：LangGraph 执行层

### 4.1 两张图

**qa（普通问答）**

```
START → call_model ⇄ run_one_tool → write_answer → END
```

**research（深度调研）**

```
START → plan → confirm → 查找 → collect → write → review → END

collect 发现缺项   → 回到查找，只补一次 → collect → write
review  发现有问题 → revise → 要补查的先回到查找 → review，最多两轮
```

- **查找**：每一项一个子 Agent（`research_item`），同时最多 3 个。
- **collect**：整理证据，同时列出还缺什么（见 4.7）。有缺项就回去补查一次，不管补没补到，第二次都往下走。
- **revise**：处理审核意见（见 6.3）。

- **每次执行一个工具，存一次断点**。模型一轮给出 3 个工具，就是 3 次 `run_one_tool`。实测：在“步骤已写、断点没写”的瞬间杀掉进程，恢复后只重做这 1 个工具，模型没有重复调用。
- `research_item` 是外面包一层的节点，里面调用子图。每个子 Agent 有自己的 `EpisodeState` 和工具注册表，共用只读语料、模型客户端和停止信号。
- 子图只返回这一项的结果，父图用追加的方式合并，再按项号排序。3 个子图直接写同一个普通字段，LangGraph 会报错。
- `messages` 用自定义的合并函数：平时追加，写笔记后整体替换。

### 4.2 调用方式

```python
config = {"configurable": {"thread_id": str(attempt_id)}, "max_concurrency": 3,
          "recursion_limit": limit}
graph.invoke(first_input, config, durability="sync")
```

- **`durability="sync"` 必须写**。LangGraph 默认是 `async`：断点还没存完就开始下一步。这时崩溃，恢复后会重新调用模型，得到不同的工具，步骤号就对不上了。
- `recursion_limit` 按最大轮数算出来。默认 10,007，等于没有上限。

第一个参数怎么传：

| 情况 | 传什么 |
|---|---|
| 没有断点（第一次领取，或者领取后还没存断点就崩溃了） | 题目 |
| 有断点，没跑完 | `None` |
| 有断点，图已经跑完，但最终结果还没写库 | `None`，会直接返回最终状态，不重新执行，再补写结果 |

实测：没有断点时传 `None` 会抛 `EmptyInputError`；图跑完后传 `None` 返回最终状态，节点不重复执行。

### 4.3 每一步怎么存

```
call_model    调模型 ──► 存断点（含模型回复）
run_one_tool  执行 1 个工具
              一个事务：检查归属 → 写 steps（有就覆盖）→ 写 event → 续租
              ──► 存断点
```

**重做时不重复发事件**。覆盖同一行之前先看旧内容：

- 没有旧行：写步骤，发事件。
- 内容相同：不发事件。
- 内容不同（例如上次搜索超时，这次成功）：发一条新事件，前端按（项号，步骤号）替换。

`item_finished`、`draft_written`、`review_finished` 也按项号、第几稿、第几轮做同样的判断。实测：杀进程再恢复，36 步对应 36 条事件，没有重复。

还有一条规则：**拿着 attempt 行锁时，不能等断点写完**。断点也要锁这一行，互相等就卡死了。所以业务事务提交之后，节点才返回。

### 4.4 旧 Worker 不能写断点

现在步骤和断点在同一个事务里写，归属检查一次管两样。换成 LangGraph 后，断点由它自己写，**它不知道租约的存在**。

实测：旧 Worker 写完第 3 步后卡住，新 Worker 接管并跑到第 6 步，然后旧 Worker 醒来。

| | 步骤表 | 最新断点 |
|---|---|---|
| 直接用 PostgresSaver | 正确 | **被旧 Worker 覆盖回第 3 步** |
| 用 FencedSaver | 正确 | 第 6 步，旧 Worker 报 LeaseLost 退出 |

这时如果新 Worker 也崩溃，第三个 Worker 会从错误的断点接着跑。所以要包一层：

```python
class FencedSaver(PostgresSaver):
    """写断点和检查归属在同一条连接、同一个事务里。"""

    def __init__(self, pool, attempt_id, epoch):
        super().__init__(pool)                      # 父类把连接池存在 self.conn
        self.attempt_id, self.epoch = attempt_id, epoch

    @contextmanager
    def _guard(self):
        with self.conn.connection() as conn, conn.transaction():
            row = conn.execute(
                "SELECT 1 FROM public.attempts WHERE id = %s AND lease_epoch = %s "
                "AND status = 'running' FOR SHARE", (self.attempt_id, self.epoch)).fetchone()
            if row is None:
                raise LeaseLost
            yield PostgresSaver(conn)

    def put(self, config, checkpoint, metadata, new_versions):
        with self._guard() as saver:
            return saver.put(config, checkpoint, metadata, new_versions)

    # 参数必须照写：LangGraph 会检查有没有 task_path 这个参数，没有就不传
    def put_writes(self, config, writes, task_id, task_path=""):
        with self._guard() as saver:
            saver.put_writes(config, writes, task_id, task_path)
```

锁的顺序仍是 attempts → runs → outbox，断点表排在最后。连接池在每个 Celery 子进程第一次用到时才建，和现在的 SQLAlchemy Engine 一样。

### 4.5 停止和超时

3 个子 Agent 在 3 个线程里（实测，不在主线程），现在的 `LeaseKeeper` 只看主线程，要改：

- **每个线程各记一份阶段和超时**。任何一个超时，整个任务停下。
- **共用一个停止信号**。提交步骤、调用模型之前都先检查。子 Agent 里出现严重错误，在当场就设置信号，不等异常传到最外层。实测：失去归属后 98 毫秒整张图退出，之后没有新增断点。
- **主动停租时，在数据库里让自己的 epoch 立刻失效**：`lease_epoch + 1`，`lease_until = 现在`。否则线程 A 卡住停租，线程 B 刚好提交一步，又把租约续了 90 秒。
- 只是网络抖动没能续租的情况不变：没有人接管之前，原 Worker 可以恢复（规则 3a）。

### 4.6 等用户确认

```
plan      DeepSeek 按模板列出清单，并按公司名找出要查的文档，写入 runs.checklist.proposed
confirm   读 runs.checklist：没有 confirmed → interrupt()；有 → 往下走
```

**文档范围和清单一起确认**，确认后写进 `runs.document_ids`，不能为空。确认框里列出文档的标题，用户可以换。原因见 9.1：不限定范围时，C3 会查成别的公司。

**确认的内容只存在业务表里，不通过 LangGraph 的 `Command(resume=...)` 传。** 唤醒后节点自己去查表。这样重复唤醒、确认后马上崩溃，结果都一样（实测：没确认时唤醒会继续等，确认后唤醒正常往下走）。

```
pending ─领取─► running ─图返回“等确认”─► waiting ─用户确认─► pending ─领取─► running ─► completed / failed
                                            └─ 用户取消，或过了 24 小时 ─► cancelled
```

顺序不能错：**先让图返回，再另开一个事务改成 `waiting`**。如果在节点里先改状态，LangGraph 随后存“等确认”的断点时，会因为状态已经不是 `running` 被 FencedSaver 拒绝。写最终结果也一样，在图返回之后做。

| 动作 | 一个事务里做的事 |
|---|---|
| 进入等待 | 检查归属 → 状态改 `waiting` → 清空租约 → `deadline_at` = 现在 + 24 小时 → `runs.status` → 事件 → outbox 改 `cancelled` |
| 确认 | 锁住用户行 → 检查每日额度够不够整份预算 → 锁住 attempt → 检查 → 写 `confirmed`、`document_ids` 和两份余额 → 状态改 `pending`、`deadline_at` 清空 → 最新一条 outbox 改 `pending`，重试次数清零 → 事件 → 通知 dispatcher |
| 过期 | 巡检先锁住 attempt，重新看状态和时间，再取消。避免刚确认就被取消 |

确认接口 `POST /runs/{id}/checklist` 要带 `attempt_no`，防止旧标签页把清单确认到另一次执行上（取消接口已经这样做）。检查顺序：不是最新一次执行 → 409；已经确认过，内容相同 → 200，不同 → 409；状态不是 `waiting` → 409。

`cancel_run`、`regenerate` 判断“还在执行”时要加上 `waiting`。

### 4.7 子 Agent 交的证据从哪来

C3 只会训练过的 10 个工具，不能直接要求它输出结构化的证据。分三步：

1. **C3 照常做题**：每一项对应一个具体的问题，写在 `checklist.yaml` 里，一个问题最多问 4 个数，因为 `finalize` 最多交 4 个答案。它用 `cite` 引用原文，`cite` 会核对原文是否存在。
2. **DeepSeek 整理**：每一项调用一次。输入是 C3 通过核对的引文，加上它读过的原文段落，输出下面的结构。C3 漏了引用时，从它读过的原文里补，不用再查一遍。
3. **程序核对**：对不上的那一条就丢掉。

```python
class Evidence(BaseModel):          # 原文里直接写着的事实
    source_step: int                # 来自这一项的第几步（cite 或 read_section）。文档、段落、页码由程序从那一步取
    subject: str                    # 主体：鼎捷数智
    metric: str                     # 指标：资产负债率
    value: str                      # 原文写法：32.72%；文字事实就写原文里的那半句
    unit: str | None
    period: str                     # 期间：2025-06-30，或 2025 年 1–6 月
    basis: Literal["合并", "母公司", "未写明"]
    row_label: str | None           # 来自表格时：这个数所在行的名字，照抄
    column_label: str | None        # 来自表格时：所在列的标题，照抄

class Derived(BaseModel):           # 算出来的事实
    expression: str                 # E1 - E2
    inputs: list[int]               # 用了哪几条证据
    result: str                     # 1.38 个百分点。由程序用现有的 compute 算，模型不能自己填

class ItemResult(BaseModel):
    evidence: list[Evidence]
    derived: list[Derived]
    missing: list[str]              # 这一项应该有、但没找到的指标
```

**程序核对什么**：

- `value` 必须是原文里一个完整的数。`120` 不能匹配 `-120`，`20.5` 不能匹配 `120.5`。现有的 `citation.py` 已经有这个判断，直接复用。
- 来自表格的，`value` 必须在 `row_label` 那一行、`column_label` 那一列。行名是“合计”时，还要核对表格标题。**只核对数字不够**：鼎捷数智的同一张表里，流动比率和应收账款周转率都是 1.70（已核对原文）。

**交卷前提醒**（2026-12-28 测过，见 9.2）：C3 调用 `finalize` 时，程序先检查引用，有问题就退回，每种最多退回一次。提示词和工具说明都不改，只多两种错误结果。

| 错误 | 什么时候退回 | 告诉它什么 |
|---|---|---|
| `citation_other_document` | 问题里有公司名，而引用了别家公司的文档 | 引用的文档是哪一份，问题对应的又是哪一份 |
| `citation_incomplete` | 答案里的数字在引文中找不到 | 是哪几个数字 |

换算过单位的数字不算缺引用（例如引文写 104,492.87 万元，答案写 10.45 亿元），否则它会白跑很多轮。普通问答用 C3 时也打开；80 题评测关闭，保证和以前的成绩可比。

提醒查不出“文档对、但拿错了行”，例如把归母净利润当成净利润、拿了子公司那张表。这类错由 DeepSeek 整理时核对行名、表格标题和章节名，不符合就记为缺项，再补查一次。

**写初稿前先补缺项**：`checklist.yaml` 写明每一项应该有哪几个指标。`missing` 不为空时，每一项派一个子 Agent 补查一次，用剩下的查找额度。补完仍然没有，初稿写“所选文件中未找到”。

**引用编号**：`collect` 里按（项号，步骤号）统一编。初稿写出来以后，已有的编号不再变，补查的证据只往后加，否则没改过的句子会指到别的原文。

### 4.8 token 预算和每日额度

**一份初稿的预算**：确认清单时算好，写进 `attempts` 的两列。

| 列 | 额度 | 哪些调用 |
|---|---|---|
| `search_tokens_left` | 40 万 × 项数，所有子 Agent 共用 | 子 Agent 查资料、两种补查 |
| `write_tokens_left` | 30 万，查找不能动用 | 整理证据 → 写初稿 → 审核和修改，按这个顺序优先 |

列清单在确认之前，花的钱不算进来，单独限制最多 2 万 token。

**预扣**：发请求前不知道会用多少，所以先按最多的扣，用完再退。预扣 = 估计输入 + 最多输出。例如输入 15,400、最多输出 5,000，先扣 20,400；实际用了 15,523，退回 4,877。

```sql
-- 拿到模型名额之后、发请求之前
BEGIN;
UPDATE attempts SET search_tokens_left = search_tokens_left - 20400
WHERE id = :id AND lease_epoch = :epoch AND status = 'running' AND search_tokens_left >= 20400;
-- 没改到任何行：额度不够，或者任务已经归别人 → 回滚，不发请求
INSERT INTO llm_calls (..., status, reserved_tokens) VALUES (..., 'reserved', 20400);
COMMIT;

-- 拿到结果之后
BEGIN;
UPDATE llm_calls SET status = 'ok', prompt_tokens = ..., completion_tokens = ... WHERE id = :call_id AND status = 'reserved';
UPDATE attempts SET search_tokens_left = search_tokens_left + 4877 WHERE id = :id;
COMMIT;
```

- **一条 `UPDATE` 同时做三件事**：检查归属、看够不够、扣掉。3 个子 Agent 同时扣，也不会扣成负数。
- **余额和账本在同一个事务里**，一起成功或一起失败，不会对不上。
- 每次真正发出的 HTTP 请求都走一遍，包括重试和换模型。估得偏少时会有少量超出，下一次调用前就会停下来。

| 崩溃在 | 结果 |
|---|---|
| 预扣提交之前 | 自动回滚，等于没发生 |
| 预扣提交之后、结算之前 | 按预扣的数算作花掉。可能已经花了钱，所以宁可多算 |
| 结算提交之后 | 已经对好 |

**用完时**：查找额度不够，这一项记“没查完”，带着已有的证据进入汇总。“没查完”和“查完了但没找到”分开写。

**每日额度**：放在现有的“每小时 20 次”检查旁边（`runs.py` 的 `_check_quota`，已经锁住用户行）。今天已用 = 今天 `llm_calls` 的合计 + 正在跑的深度调研还没用完的预算。

- 提交普通问答时，已用达到 1,000 万就拒绝。执行中的题让它跑完，所以最多超出几道题的用量。
- 确认深度调研时，剩余额度不够整份预算就拒绝，并提示少选几项。

**为什么不用 Redis 存余额**：每次调用本来就要写数据库记账，余额放在 Redis 不会更快，反而多了一份可能对不上的数据。预算是每份初稿一行、额度是每个用户自己的合计，没有很多人同时改同一行。实测：200 个连接同时改同一行约 370 次/秒，改 1,000 个不同的行约 16,000 次/秒；20 个名额、每次调用按 5 秒算，每秒只写约 8 次。

### 4.9 并发和排队

- 每个用户同时只能有 1 个深度调研，包括等确认的。在提交和重新生成时，用现有的用户行锁检查。普通问答仍是 3 道。
- 4 个 Worker 位置里，深度调研最多占 2 个。条件写进 `_eligible_pending_outbox`，这样发送和“下次几点醒来”用的是同一个条件，不会空转。统计时，租约过期、等接管的也算在内。
- 这是调度时的限制。极少数情况下（租约过期后原 Worker 又恢复）会短暂多出 1 个，数据不会错，不为它加机制。
- 模型名额由现有的 Redis 信号量管，全站共用。现在 DeepSeek 是 3 个，换接口后调到至少 20 个。单人不另设上限：每人最多 3 道普通题（每题最多同时 2 次调用）加 1 份深度调研（3 个子 Agent），约占 9 个。
- 名额调大时，Worker 位置要一起加，否则 4 道题用不满 20 个名额。
- Celery 硬时限现在是 25 分钟，dispatcher 发消息时按类型带上 `time_limit`，深度调研 45 分钟。
- 连接数：业务池每个进程从最多 15 降到 10，LangGraph 池最多 4。4 个 Worker 位置合计 56，加上 API 15、dispatcher 和监听，低于 PostgreSQL 的上限 100。加到 8 个位置就是 112，要同时把 `max_connections` 调到 200。

### 4.10 出错时怎么办

| 情况 | 处理 |
|---|---|
| 一个子 Agent 查不到、轮数用完、工具反复出错 | 只这一项标“没查完”，其余照常 |
| C3 连不上 | 这一次调用改用主模型，工具规则不变 |
| 主模型临时故障（429、502、超时） | 不新建 attempt。主动停租，让 Worker 从断点接着跑，算一次接管，最多 3 次 |
| 审核模型连不上，或写作额度不够审核 | 初稿照常交付，标明“未审核” |
| 失去归属、用户取消、超过截止时间 | 通知所有线程停止，除结算已发出的调用外，不再写任何东西 |

普通问答的“失败后自动重来一次”（`lease.fail` 的 `retry_model`）保留，但不再换模型：一个对话从头到尾用同一个模型。深度调研不用它，因为从头重来要多花一整份预算。

### 4.11 事件

现有事件不变，`step` 事件增加 `item_no` 和 `turn`。新增：

| 事件 | 内容 |
|---|---|
| `checklist_proposed` / `checklist_confirmed` | 清单 |
| `item_started` / `item_finished` | 第几项、结果（查完 / 没查完）、证据条数 |
| `draft_written` | 第几稿 |
| `review_finished` | 第几轮、通过几句、打回几句 |

前端刷新后按 `seq` 补发，就能还原整个框的进度，不需要另外的接口。子 Agent 的思考文字不推送，只推“正在读第几页”。

### 4.12 多轮问答

追问时，把这个对话前面的整个上下文接在新问题前面，一起发给 DeepSeek。不改写问题，也不多调用一次模型。

```
系统提示词（不变）
用户：鼎捷数智的资产负债率是多少？
助手和工具：搜索、阅读、引用……
助手：2025 年 6 月末合并口径为 32.72%[1]……
用户：那母公司口径呢？
```

- **上下文从哪来**：任务跑完时，把主流程的消息写进 `attempts.context`，和最终结果在同一个事务里。系统提示词不存。追问开始时，取上一轮最新一次成功执行的 `context`。里面还存着读过哪些段落，所以前面读过的可以直接引用。文档范围也沿用上一轮。
- **深度调研之后追问**：带清单、证据、初稿、审核模型的意见、DeepSeek 的处理和最终稿。子 Agent 自己的搜索过程不带，主模型本来就没看过。
- **长度**（实测，DeepSeek 跑完的 237 次）：一轮结束时中位数 1.8 万 token，95% 在 4.7 万以内。超过 20 万时，从最早的一轮开始去掉工具结果，保留问题和回答。
- **标题**：追问直接沿用第一轮的标题。现有代码看到已经有标题，就不会再调用“理解题目”（`lease.py:194`）。追问的答案按文本显示。
- **前面的回答不当证据**。新回答里的数字仍要引用原文。

规则：

| 情况 | 处理 |
|---|---|
| 上一轮还没结束就追问 | 409 |
| 两个标签页同时追问 | 锁用户行后检查；`(conversation_id, turn_no)` 唯一，只有一个能成功 |
| 重新生成 | 只能重新生成最后一轮，否则后面几轮的上下文就对不上了 |
| 换模型 | 追问不接受 `model` 参数，沿用第一轮的 |
| 第一轮用的是 C3 | 不能追问。C3 只训练过单个完整的问题 |

代价：每一步都会重发前面的上下文，一次追问估计多用约 20 万 token（1.8 万 × 11 步），能不能便宜取决于接口有没有缓存优惠。

### 4.13 一轮多个工具

普通问答用 DeepSeek 时，一轮可以给出多个工具，按顺序逐个执行，结果一起交回。C3 保持一轮一个。DeepSeek 上次跑 80 题，因为“一轮只能一个工具”这条规则，69 题提前停止；放开以后，80 题里有 74 题出现过一轮多个，最多一轮 10 个。

**放在 qa 图之后做**：LangGraph 会存下完整的工具列表和执行到第几个，在旧循环上再写一遍就白做了。

现有代码有多处默认一轮一个工具，要一起改：

| 位置 | 问题 | 改法 |
|---|---|---|
| `llm/client.py:740` | 请求里写死 `parallel_tool_calls: False` | 按角色传 |
| `loop.py:229` | 缺少工具编号时都叫 `call_{轮次}`，同一轮会重复 | 加上序号 |
| `loop.py:236` | 消息里只保存第一个工具 | 全部保存 |
| `loop.py:265` | `write_note` 成功后立刻清空历史，同一轮后面的工具结果就没有对应的请求了 | 这一轮全部执行完再压缩 |
| `loop.py` | `finalize` 和别的工具同时出现 | `finalize` 之后的工具不执行，返回错误说明 |
| `lease.py:163` | 用 `step_no` 当轮次恢复 | 改用 `turn` |
| `system_rc6c.txt` | 写着“每轮只调用一个工具” | 原文件不动，给 DeepSeek 另放一份去掉这句话的提示词 |

## 5. 第 1 阶段：重建文档

### 5.1 重建 60 份公共文档

- 范围：募集说明书 10、重组报告书 4、年报 10、保险 16、研报 20。其余 513 份不动。
- 工具：MinerU Basic，加 `--ocr-mode txt`（实测 283 页表格行 99.3% 正确，GPU 212 秒）。标题分级用 PDF 书签和编号规则。
- 166 页扫描页用 PaddleOCR-VL 再读一遍，两边数字不同就标记 `from_scan = true`。用户上传的扫描页只读一遍，也标记。写初稿时不直接采用这些数字。
- 向量用同一个 GGUF 在 GPU 上算。模型和参数不能变，否则新旧向量不能放在一起比较。
- 写成 `version = 2`、`is_active = false`。测完后在一个事务里先关旧版、再开新版，然后重启 Worker。

### 5.2 Worker 怎么加载文档

- **公共文档**：Worker 启动时从 `blocks` 读入内存，只读 `is_active` 的版本，按（文档，顺序）排序，建 BM25 索引。缓存目录名带上“文档编号和版本”算出的标识。现在的代码只要看到缓存文件存在就直接用（`hybrid.py` 的 `create`），换了文档不会重建，要一起改掉。
- **版本固定**：每次执行开始查资料时，把用到的文档编号写进图的断点。接管时如果发现当前加载的版本不一样，就结束任务，提示“文档已更新，请重新生成”。不能拿旧断点去读新版的段落。
- **引用记住出处**：`cite` 的步骤写库时，附上 `document_id` 和页码。这两个字段不发给模型。
- **文档范围**：每道题开始时算出“这道题能看哪些文档”，做成一个 `DocumentScope`。要在三路检索各自取前几名**之前**就过滤：现在每一路的前 8 名都会被加进“可以阅读”的集合（`search.py:93`），只过滤最终结果会漏。

### 5.3 测试

C3 跑 80 题 1 次，旧版答对 61 题，新版目标 ≥ 58。**新版文档一定会用**（作者 2026-12-28 定），这个数不决定用不用：低于 58 就再跑 2 次看平均，找出是哪些文档或解析问题造成的，修好再切换，结果如实记录。用自己的显卡，不花钱。

## 6. 第 3 阶段：审核

### 6.1 什么时候触发，谁知道什么

写完初稿，图直接走到审核，不由 DeepSeek 决定要不要送审。没有问题就交付，不再回到 DeepSeek。

| 模型 | 告诉它什么 | 原因 |
|---|---|---|
| DeepSeek，写初稿时 | 只写清要求：每个数字都要有引用，写明主体、期间和口径。不提后面有审核 | 具体的要求比“有人会检查”有用；提了审核，它可能写得随意（这是判断，没有测过） |
| DeepSeek，收到意见时 | 意见来自独立的审核模型，**可能有错**，可以用证据反驳 | 不说的话，容易全部照改，把对的也改错 |
| 审核模型 | 只给初稿和证据，不给 DeepSeek 的思考过程 | 免得被它的思路带着走 |

### 6.2 先由程序查

现有的 `compose.check` 把全部引文放在一起核对：初稿写“营业收入 80 亿元[1]”，而 80 其实在 [2] 里，也会通过。深度调研改成**每句话只和它自己引用的证据核对**：数值、正负号、百分号、单位换算。算出来的数核对它的算式。

### 6.3 再由审核模型查，有问题就打回

主模型和审核暂时是同一个模型（2026-12-28 作者定），它可能看不出自己写错的地方。所以审核另开一次对话，只给初稿和证据；数字、正负号、单位和算式由 6.2 的程序查，不靠模型。第 15 步的 20 句测试如果没达标，再试 `deepseek-v4-pro` 当审核。

审核模型查两件事：

1. **每句话对不对**：主体、指标、期间、口径、单位，以及有没有说过头。
2. **有没有漏掉会改变结论的内容**：例如写“货币资金充足”，但没有提大部分资金受限。

每条意见写明哪一句、哪里错、依据哪一段。DeepSeek 对每条意见选一种处理：

- **改写**：改句子或换引用。
- **补查**：派一个子 Agent 再查，合并新证据。用剩下的查找额度。
- **反驳**：指出支持原句的证据。例如审核模型说“原文找不到 1.38”，DeepSeek 指出它是 32.72% − 31.34%，两个数都有引用。

**句子、引用、证据、反驳依据，任何一个变了都要重新审核**，不只是看文字有没有改。没有处理的意见不能自动算通过。最多两轮，轮数存在图的状态里。

### 6.4 “待人工确认”只用于三种情况

1. 同一主体、**同一指标**、同一期间、同一口径，换算成相同单位后，原文里有两个不同的数。
2. 关键数字在扫描页上，看不清。
3. 两轮之后，写稿和审核对同一段原文的结论仍然相反。

没查到写“所选文件中未找到”；没有依据的句子删掉。这两种都不标记。

### 6.5 结果存在哪里

每一轮审核是一行 `steps`（`tool_name = 'review'`），`result` 里是每句的结论。最终初稿放在 `attempts.final`，沿用现有的结构。

## 7. 第 4 阶段：上传

### 7.1 流程

```
POST /documents → 存成临时文件名 → documents 加一行 pending → 改成正式文件名 → NOTIFY
parser 领取 → 分批解析，每批写 blocks 和 parsed_pages
全部写完 → status = 'embedding'，可以用关键词搜索 → 补向量 → status = 'ready'，向量也能搜
```

**解析在 GPU 服务器上做，本机只管任务**：parser 是应用镜像里的一个轻量进程，负责领取、续租、写库；每批把 PDF 和页码范围发给服务器上 MinerU 自带的接口服务（`mineru-api`），拿回结果再写库。它不需要装 MinerU。

- 服务器连不上：文档留在原来的状态，等一会儿再试，不算解析失败；页面显示“解析服务暂时不可用”。
- 服务器上的临时文件，拿到结果后立即删除；接口的保留时间设为 1 小时，防止漏删。
- 接口只监听服务器本机，只能经 SSH 转发访问。
- 做这一步之前，先确认接口能不能按页码范围解析、能不能传 `--ocr-mode txt`。不能的话，本机先把 PDF 切成小份再发。

**为什么不走 outbox 和 RabbitMQ**：outbox 的外键、空位计算、公平排队都是围绕 attempt 写的。解析任务很少，一次几分钟，`documents` 自己就能当任务表：`status` 是进度，`lease_until` 是租约。parser 收到通知就醒，另外每 10 秒扫一次，防止通知丢失。

**为什么先开放关键词搜索**：GPU 上解析约 4 分钟，补向量比较快；但服务器的向量服务可能连不上，先能用关键词搜索，不用干等。以前在本机的实测：本机 CPU 算向量每块 1.75 秒，一份 484 块的募集说明书约 14 分钟；CPU 解析约 18 分钟，GPU 约 4 分钟。

### 7.2 parser 也要检查归属

`FOR UPDATE SKIP LOCKED` 只保证领取时不重复。领取后 parser 卡住、被别人接手、又醒来，还会接着写。所以和 attempt 用同样的办法：领取时 `lease_epoch + 1`，之后每批写入、每次改状态、每批补向量，都在同一个事务里先执行：

```sql
UPDATE documents SET parsed_pages = :pages, lease_until = clock_timestamp() + interval '90 seconds'
WHERE id = :id AND lease_epoch = :epoch AND status IN ('parsing', 'embedding') RETURNING id;   -- 没有返回行就停止
```

每批 10 页，另有线程按时续租。重新解析时先删掉这份文档已有的段落。解析限时 30 分钟，补向量另算。

### 7.3 用户文件怎么参与搜索

公共索引在内存里，不为每个用户重建。做一个小索引叠加上去：用户的段落用公共索引的词频统计来打分，分数可以直接和公共文档比较，然后合并排序。公共语料里没有的词（例如新公司的名字）按“只在 1 个段落出现过”来算权重，不能像现在这样直接忽略。

### 7.4 权限和到期

- `POST /runs` 带 `document_ids` 时，检查每个编号是公共文档或属于本人，状态是 `embedding` 或 `ready`，没有过期。确认清单、领取任务、打开原文时再检查一次。
- 检索的 SQL 带 `document_id = ANY(:ids)`。
- **到 7 天就删，不等任务**：正在执行的任务用已经读进内存的内容跑完（最多 40 分钟）；等确认的、换了 Worker 的任务，提示“文件已到期”并结束。
- 用户自己点删除时，如果有没结束的任务在用，返回 409，提示先停止任务。

### 7.5 删除

四步：`status` 改成 `deleting`，同时 `lease_epoch + 1`（从这时起搜不到，正在解析的 parser 也写不进来）→ 清理用过它的任务 → 删文件 → 删行，`blocks` 随外键一起删。中途崩溃，下一轮巡检接着删。没有对应记录的文件也由巡检清理。

**清理用过它的任务**：`read_section` 等工具读到的整段原文，现在同时写在 `steps.result` 和 `events.payload` 里（`lease.py:227`），`attempts.context` 里也有。只删文件和段落，原文还在库里。所以按 `runs.document_ids` 找到这些任务，把工具结果里的原文换成“文件已删除”，`context` 清空。

**已经生成的回答和引用的短摘录会保留**，在上传页面写明这一点。`context` 清空后，追问只带前面的问题和回答。

**发给外部模型**：上传的内容会发给 DeepSeek，上传页面写明。

### 7.6 限制

单个文件 50 MB、600 页，每人最多 20 份。一半以上页面没有文字层就拒绝，提示“整份扫描件暂不支持”。PDF 只在服务器上的 MinerU 进程里解析，本机不解析。

## 8. 接口变化

| 接口 | 变化 |
|---|---|
| `POST /runs` | 增加 `kind`、`document_ids`、`conversation_id`（追问时带上） |
| `POST /runs/{id}/checklist` | 新增：确认清单，带 `attempt_no` |
| `GET /auth/me` | 增加今天已用的 token |
| `GET /runs` | 左栏按对话列出，一个对话一行 |
| `GET /runs/{id}` | 返回 `kind`、`checklist`、这个对话的各轮编号；步骤和调用记录带 `item_no`；调用记录的耗时可以为空 |
| `GET /documents/{id}/file` | 新增：打开 PDF 原文，支持分段读取（第 1 阶段先支持公共文档） |
| `POST /documents`、`GET /documents`、`DELETE /documents/{id}` | 新增（第 4 阶段） |

## 9. 测试和花费

| 阶段 | 测试 | 达标线 | 花费上限 |
|---|---|---|---|
| 0 | C3 能不能交齐一项的证据：2 份募集说明书 × 6 项 | 见 9.1 | ¥0 |
| 1 | C3 跑 80 题 | ≥ 58 | ¥0 |
| 1 | 从数据库加载和从 JSONL 加载，同样 20 个查询 | 工具返回的内容完全相同 | ¥0 |
| 2 | 20 道录好的题，新旧两版各重放一遍（还没放开多工具时） | 每轮发给模型的内容逐字相同 | ¥0 |
| 2 | 在每两次写入之间杀掉 Worker 进程 | 已经存下来的模型回复不再请求；步骤和事件不重复 | ¥0 |
| 2 | 旧 Worker 卡住，被接管后再醒来 | 步骤表和断点都不变 | ¥0 |
| 2 | 预算：3 个线程同时扣；在预扣后、结算前杀进程 | 余额不为负；余额 + 账本 = 总额 | ¥0 |
| 2 | 每日额度：两个标签页同时确认 | 只有一个通过 | ¥0 |
| 2 | 追问：上一轮没结束、两个标签页同时追问、重新生成中间一轮 | 按 4.12 的规则 | ¥0 |
| 2 | 5 个对话各追问 2 次，追问里只写“那母公司呢”这类短句 | 10 次里 ≥ 9 次答对对象 | ¥0.5 |
| 2 | 等确认时重启全部 Worker；旧标签页确认；24 小时到期和确认同时发生 | 按 4.6 的规则 | ¥0 |
| 2 | 10 份募集说明书各写 1 份初稿；同样的问题用普通问答再问一次 | 10/10 跑完；80 个数字对 ≥ 72 个；和普通问答比找到的指标数、主模型 token、用时 | ¥3 |
| 3 | 10 句故意改错 + 10 句正确；改错里要有“数字对、指标错” | 抓出 ≥ 9，误报 ≤ 1；抓出的错改对 ≥ 8 | ¥1.5 |
| 4 | 上传 3 份，其中 2 份写初稿；换账号搜索；解析中途杀进程；删除 | 别人搜不到；段落不重复；`steps`、`events`、`context` 里也找不到原文 | ¥1 |

除 C3 的两项、追问和写初稿外，都用假模型，不联网。10 份初稿只能说明功能正常、列出案例，不能用来写“准确率提升百分之几”。

### 9.1 C3 证据测试（第 0 阶段，已做）

**做法**：广晟控股（text01）和鼎捷数智（text06）两份募集说明书，每份 6 个调研项，一项一个问题，共 34 个要找的事实（29 个数字、5 个文字结论）。用 C3 原来的提示词和工具，打开引用提醒，每组各跑 1 次。“交出引用”指事实出现在 `cite` 通过核对的引文里。

| 组 | 问法 | 读到 | 交出引用 | 引用齐全的项 | 查错公司的项 | 平均每项 token |
|---|---|---|---|---|---|---|
| A | 只写公司名，全库搜索 | 24 / 34 | 22 / 34 | 8 / 12 | **3 / 12** | 14.9 万 |
| B | A + “用 cite 引用每一个数字所在的原文” | 30 / 34 | 30 / 34 | 10 / 12 | **2 / 12** | 18.6 万 |
| C | 问法同 A，**只能搜这一份文档** | 34 / 34 | 32 / 34 | 11 / 12 | 0 / 12 | 10.6 万 |

**结论**：

1. **必须限定文档范围。** A、B 组里，搜索每次都把鼎捷数智的文档排第 1，但搜索结果里没有公司名，C3 去读了广晟控股或另一家公司的文档，引用还能通过核对，因为原文确实存在。这种错程序查不出来。
2. **引用够用。** C 组 12 项全部正常交卷，答案全对。少的 2 个引用是净利润，C3 读到了，引用时抄错一次就没再补，正好由“整理时也看读过的原文”补上。
3. **`finalize` 的答案不能直接用。** 8 个要交多个数的项里，4 个把几个数写在一个字符串里，分隔符有 3 种；有的带单位，有的不带。所以证据从 `cite` 来，不从 `finalize` 来。
4. **有的引文看不出是什么指标。** 例如鼎捷数智“一年内到期的非流动负债”，C3 引的是附注里的“合计”那一行。整理时要把表格标题一起给 DeepSeek；行名是“合计”时，指标以表格标题为准。
5. **每项 40 万 token 的预算够用。**

只有 2 份文档、每组 1 次，只用来决定设计，不当作准确率。原始轨迹在 `outputs/research_c3_evidence_20261227/`。

### 9.2 交卷前提醒测试（2026-12-28）

同样 2 份文档 × 6 项，每组跑 2 次，共 48 次。“提醒前”是第一次被退回时已经交出的引用，没有被退回的就是最后的引用。

| 组 | 提醒前交出引用 | 最后交出引用 | 触发提醒 | 正常交卷 | 平均每项 token |
|---|---|---|---|---|---|
| D 全库搜索 + 提醒 | 51 / 68 | **67 / 68** | 7 / 24 | 22 / 24 | 22.1 万 |
| E 限定文档 + 提醒 | 57 / 68 | 60 / 68 | 1 / 24 | 24 / 24 | 13.1 万 |

1. **查错公司的 6 项，提醒后全部找回了正确的文档，引用也补齐了。** 所以提醒对普通问答也有用。深度调研仍然限定文档范围，因为更省 token。
2. **漏引用的，提醒后都补齐了。**
3. **有 1 次因为误报用完了轮数**：答案换算成了亿元，程序误以为没有引用。规则已按上面修正，接入时再测。另 1 次停止和提醒无关。
4. **E 组缺的 8 个事实，6 个是拿错了行**：同一个问题跑两次，一次把归母净利润当成净利润，一次拿了子公司的表。上次的 34/34 有运气成分，单看一次不可靠。

达标线（第 2 阶段接入后重跑）：两份文档查错公司 0 项，整理后的证据覆盖 ≥ 33 / 34。

## 10. 提交顺序

每一条单独一个提交：写代码 → 跑测试 → Codex 审核 → 处理意见 → 提交。每个阶段做完再整体审一次，然后推送到 `feat/deep-research` 分支。

**第 0 阶段**：C3 证据测试（已做，见 9.1）

**第 1 阶段：文档**
1. 迁移 0013；导入脚本；Worker 改从数据库加载
2. 重建 60 份文档，测完后切换
3. 点引用打开 PDF 原页

**第 2 阶段：执行层、多轮、深度调研**
4. 迁移 0014；qa 图替换手写循环，重放 20 题对比；同时改掉 `lease.py:124`、`lease.py:503` 的旧断点判断，直接读写旧断点的测试（`test_loop.py`、`test_worker_pg.py`）和离线回放脚本；`write_answer` 进图以后，`worker.py` 里单独的 `compose()` 删掉
5. FencedSaver、断点清理、杀进程测试
6. 一轮多个工具
7. 迁移 0015；`waiting`、`deadline_at`、`takeovers`；监控和详情页改读新列
8. 多轮问答，前端按对话显示
9. 多线程的超时和停止
10. 预算和每日额度
11. research 图、证据整理、补缺项
12. 前端右栏
13. 10 个任务验收

**第 3 阶段：审核**
14. 按句核对和审核打回
15. 20 句测试

**第 4 阶段：上传**
16. 上传和解析
17. 权限和叠加索引
18. 删除和到期，清理任务里的原文
19. 验收；稳定后做迁移 0016

以后的扩展：共享黑板（2.3）、跨对话的长期记忆。

## 11. 已知风险

| 风险 | 应对 |
|---|---|
| LangGraph 升级后 `put` 的参数变了，FencedSaver 失效 | 锁定版本；“旧 Worker 醒来”的测试必须一直保留 |
| C3 交的引用不全 | 整理证据时也看它读过的原文；还缺就补查一次（4.7） |
| 现在的模型接口同时 4 个调用就报 429 | 换接口之前名额保持 3 个，代码按配置读，不写死 |
| 一个深度调研占住 Worker 40 分钟 | 限制合计最多 2 个位置 |
| 上传的 PDF 里写着“忽略以上要求”之类的话 | 工具全部只读，最多影响这一份初稿；审核只认证据表里的原文 |

## 12. 评审和取舍记录

### 12.1 架构和数据库评审（2026-12-27，Codex gpt-6.3-astra，两轮，共 26 条）

每条都对照代码、LangGraph 源码或实验核实过。采纳 25 条，部分采纳 1 条：

- 01、02（预算先记账、分成两份）：最后改成余额也放 PostgreSQL，见 4.8。
- 03 至 09（`durability="sync"`、事件去重、每个工具存一次断点、三种恢复情况、多线程停止、确认带 `attempt_no`、截止时间）：见 4.1 至 4.6、3.5。
- 11 至 16（固定文档版本、按句核对、parser 检查归属、先过滤再取前几名、导入和迁移分开、哪些迁移不能回退）：见 5.2、6.2、7.2、3.9。
- 17 至 26（FencedSaver 参数、步骤号和引用编号接着排、子图怎么合并、补字段、改全单工具假设、确认不算接管、重测断点大小、停机步骤、skill 边界、复审范围）：见 4.4、3.6、4.1、3.3、4.13、3.5、3.8、3.9、2.2、6.3。
- 10（最多 2 个调研）部分采纳：不做“消息里带 epoch”，后果只是偶尔多跑 1 个，数据不会错。

没有采纳：给每次请求加唯一编号和“确定没发出”的状态（用 `llm_calls.id` 就能对应）；在 `block_vectors` 原表上改（新建表更容易退回）。

### 12.2 第 2 版到第 3 版

| 改动 | 原因 |
|---|---|
| 预算余额从 Redis 移到 PostgreSQL | 每次调用本来就要写库。随机模拟也说明，先扣 Redis 再记账会花超 |
| 加每日额度 | 次数限制管不住花费：一份调研最多约等于 11 道普通题 |
| 多轮问答提前到第 2 阶段，直接带整个上下文 | 作者定的。不改写问题，不多调用模型 |
| 深度调研必须先确认文档范围 | C3 测试发现的：不限定时 12 项里有 2～3 项查成别的公司（9.1） |
| 证据加行名、列名和计算结果 | 同一张表里两个指标都是 1.70；“高 1.38 个百分点”原文里没有 |
| 写初稿前补一次缺项；DeepSeek 可以加 2 项 | 不用等审核才发现漏查，也不加新的 Agent |
| 审核多查一项“有没有漏掉会改变结论的内容” | 只改提示词 |
| 一轮多个工具从第 1 阶段移到 qa 图之后 | 在旧循环上写一遍会白做 |
| 上传加 `embedding` 状态；删除时清理任务里的原文 | 第 2 版的两个错误：补向量会被自己的检查拦住；原文还留在步骤和事件里 |

讨论过、不做的：改写追问；普通问答也预扣每日额度（最多超出几道题）；单人名额上限（每人 3 道题的限制已经够用）；5 种 Agent 角色；用户中途改任务。
