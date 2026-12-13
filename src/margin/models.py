"""数据库表（SQLAlchemy ORM 模型）。表结构的变更一律通过 Alembic 迁移（migrations/）执行。

几张表的关系：
    users ─< runs ─< attempts ─< steps
      │         │          ├──< llm_calls（每次模型 HTTP 调用账本，M5）
      │         │          └──< outbox
      │         └──< events
      ├──< sessions（登录状态，M3a）
      └─── user_dispatch（最近一次派单时间，M3b）
    block_vectors（向量检索用，和业务表无关）

    run      = 用户提交的一道题
    attempt  = 这道题的一次执行；用户点“重新生成”就新建一条，旧的保留
    step     = 一次执行里的一轮（模型调了哪个工具、参数、结果）
    llm_call = 一次真实发出的模型 HTTP 请求（含理解题目、撰写回答、失败重试与接管前调用）
    event    = 给前端看的事件流，按 seq 编号，断线后按 seq 补发
    outbox   = “要把这个 attempt 投递给 Celery”的待办记录，见 dispatcher.py

状态取值（用普通文本列，取值写在注释里）：
    runs.status      queued / running / completed / failed（跟随最新一个 attempt）
    attempts.status  pending（等 worker 领取）/ running / completed（Harness 正常结束，
                     不一定答出了题，见 violation）/ failed（出错、接管超限或总时长超限）
    outbox.status    pending（待投递）/ sent（已发等认领）/ claimed（已认领）/ cancelled（已作废）
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import DateTime, ForeignKey, Index, Text, UniqueConstraint, func, text, true
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Qwen3-Embedding-0.6B 的向量维度
EMBEDDING_DIM = 1024


class Base(DeclarativeBase):
    # Python 类型 -> 数据库列类型的默认映射：
    #   dict 存成 PG 的 JSONB（二进制 JSON，可建索引、可按字段查询）；时间一律带时区
    type_annotation_map = {dict[str, Any]: JSONB, datetime: DateTime(timezone=True)}


class User(Base):
    """账号。用 scripts/create_user.py 建，没有注册页（D30）。

    迁移 0001 预置了开发用户 dev（id=1），旧题都归它。
    """

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(Text, unique=True)
    # argon2 哈希（auth.hash_password），迁移 0008 加；为空 = 还没设密码，登录不了
    password_hash: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class LoginSession(Base):
    """一次登录（迁移 0008）。不叫 Session，免得和 SQLAlchemy 的 Session（数据库会话）混淆。

    浏览器 cookie 里是随机令牌，这里只存它的 SHA-256：库泄露了也拿不到能直接用的令牌。
    """

    __tablename__ = "sessions"
    # 按用户找 session：改密码时全部删掉、登录时清掉已过期的
    __table_args__ = (Index("ix_sessions_user_id", "user_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    token_hash: Mapped[str] = mapped_column(Text, unique=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    # 过期时间：登录时 = 现在 + 7 天；用户在用就顺延（auth.resolve_session）
    expires_at: Mapped[datetime]


class Run(Base):
    __tablename__ = "runs"
    # 同一个用户的同一个幂等键只能有一个 run：重复提交时插入会撞上这个唯一约束
    __table_args__ = (UniqueConstraint("owner_id", "idempotency_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    idempotency_key: Mapped[str] = mapped_column(Text)
    question: Mapped[str] = mapped_column(Text)
    options: Mapped[dict[str, Any] | None]  # 选择题的选项 {"A": "...", ...}
    # 调用方给定的答案格式（评测回放），finalize 严格按它校验；产品里的题为空（迁移 0006）
    answer_format: Mapped[str | None] = mapped_column(Text)
    # 理解题目猜的格式：只用来规范化和显示，交的答案对不上时按文本收下（worker.py）
    guessed_format: Mapped[str | None] = mapped_column(Text)
    # 理解题目写出的提纲，左栏显示；空时显示问题原句
    title: Mapped[str | None] = mapped_column(Text)
    # 结论旁边的说明，如“广晟控股 · 2022 年营业收入（亿元）”
    answer_label: Mapped[str | None] = mapped_column(Text)
    # 没有引用就交答案时，finalize 提醒一次（迁移 0005）；评测回放关闭
    require_citation: Mapped[bool] = mapped_column(server_default=true())
    model: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default="queued")
    # 这个 run 已分配到的最大事件序号。分配新序号 = 把它加 1（会锁住这一行），
    # 所以同一个 run 的事件序号按提交顺序连续递增，见 runs.add_event
    last_seq: Mapped[int] = mapped_column(server_default="0")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Attempt(Base):
    __tablename__ = "attempts"
    __table_args__ = (
        UniqueConstraint("run_id", "attempt_no"),
        # 巡检要找“running 且租约已过期”的 attempt；部分索引只收录 running 的行，又小又快
        Index("ix_attempts_running_lease", "lease_until",
              postgresql_where=text("status = 'running'")),
        # 算空位、找重发要找“已发出、还没被领取”的 attempt（dispatcher.free_slots / resend_lost）：
        # 只收录 pending 的行，正常时只有刚提交的几条，查询不随历史变慢（迁移 0007）
        Index("ix_attempts_pending", "id", postgresql_where=text("status = 'pending'")),
        # 配额要数“最近 1 小时新建的 attempt”（runs.py）：直接定位到索引末尾，不扫旧账（迁移 0009）
        Index("ix_attempts_created_at", "created_at"),
        # 监控要查“最近 5 分钟已结束的 attempt”（metrics.py）：部分索引只收录已结束的行（迁移 0012）
        Index("ix_attempts_finished_at", "finished_at",
              postgresql_where=text("finished_at IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"))
    attempt_no: Mapped[int]  # 第几次执行：1、2、3……
    trigger: Mapped[str] = mapped_column(Text)  # submit（首次提交）/ regenerate（用户重新生成）
    model: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default="pending")
    # ---- 租约（见 lease.py）----
    lease_owner: Mapped[str | None] = mapped_column(Text)  # 哪个 worker 进程，如 "host:1234"
    lease_epoch: Mapped[int] = mapped_column(server_default="0")  # 第几代执行权，每次领取 +1
    lease_until: Mapped[datetime | None]  # 租约到期时间，worker 不断续租往后推
    last_step: Mapped[int | None]  # 最后一个已提交步骤的序号
    # 最新一步提交后的 Harness 断点（messages + episode_state + loop_counters，迁移 0010）：
    # 崩溃接管时据此从下一步续跑；none_as_null=True 确保赋 None 时写 SQL NULL 而不是 JSON 'null'
    checkpoint: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    # ---- 结果 ----
    final: Mapped[dict[str, Any] | None]  # finalize / escalate 的结果
    violation: Mapped[str | None] = mapped_column(Text)  # Harness 的停止原因，正常提交为空
    error: Mapped[str | None] = mapped_column(Text)  # 执行出错（网关报错、超时、租约过期）
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]


class Step(Base):
    __tablename__ = "steps"
    # 同一个 attempt 的同一步只能写一次；created_at 供 5m 滑窗检索超时统计走索引（迁移 0012）
    __table_args__ = (
        UniqueConstraint("attempt_id", "step_no"),
        Index("ix_steps_created_at", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    attempt_id: Mapped[int] = mapped_column(ForeignKey("attempts.id"))
    step_no: Mapped[int]  # = Harness 的轮次 turn
    tool_name: Mapped[str] = mapped_column(Text)
    arguments: Mapped[str] = mapped_column(Text)  # 模型给出的原始 JSON 字符串，原样保存
    result: Mapped[dict[str, Any]]
    reasoning: Mapped[str | None] = mapped_column(Text)
    llm_ms: Mapped[int]  # 这一轮模型调用耗时
    prompt_tokens: Mapped[int]
    completion_tokens: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class LLMCall(Base):
    """一次真实发出的模型 HTTP 调用记录（迁移 0011，M5 调用账本与开发者视图）。

    为什么单独建表，而不是复用 steps：
        steps 只记“成功调了工具的一步”，而理解题目（understand）、撰写回答（compose）、
        没调工具的协议修复轮、429 网关重试、流式断流重做、旧 worker 失权前调用都不在 steps 里。
        只追加不回改地记在这里，才能完整观测成本、排队等牌时间与首字延迟（TTFT）。
    """

    __tablename__ = "llm_calls"
    __table_args__ = (
        Index("ix_llm_calls_attempt_id", "attempt_id"),
        Index("ix_llm_calls_created_at", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    attempt_id: Mapped[int] = mapped_column(ForeignKey("attempts.id"))
    lease_epoch: Mapped[int]  # 发起调用时 worker 持有的租约代次（区分原 worker 与接管 worker）
    purpose: Mapped[str] = mapped_column(Text)  # understand / harness / compose
    step_no: Mapped[int | None]  # 主循环轮次 turn；understand 与 compose 为空
    turn_retry: Mapped[int] = mapped_column(server_default="0")  # 单轮超时/断流重做序号（0/1）
    http_retry: Mapped[int] = mapped_column(server_default="0")  # 网关退避重试序号（0..3）
    model: Mapped[str] = mapped_column(Text)
    started_at: Mapped[datetime]  # 拿到并发名额、真正发起 HTTP 调用的时刻（并行线程按它排序）
    wait_ms: Mapped[int]  # 在 Redis 信号量排队等名额的毫秒数
    # 流式首字延迟 TTFT（首个非空思考/正文/工具块；断流也保留已测得的值；非流式或首包前失败为空）
    first_token_ms: Mapped[int | None]
    duration_ms: Mapped[int]  # 本次 HTTP 请求自身耗时（毫秒，不含 wait_ms）
    # 未拿到 usage 时存 NULL，绝不填 0 污染均值
    prompt_tokens: Mapped[int | None]
    completion_tokens: Mapped[int | None]
    status: Mapped[str] = mapped_column(Text)  # "ok" 或脱敏错误码（describe_error）
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (
        UniqueConstraint("run_id", "seq"),
        Index("ix_events_created_at", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"))
    seq: Mapped[int]  # 同一个 run 内从 1 开始连续编号，SSE 断线后按它补发
    type: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict[str, Any]]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Outbox(Base):
    __tablename__ = "outbox"
    __table_args__ = (
        # 部分唯一索引：同一个 attempt 最多一条 pending 记录（已发送的不限）。
        # 以后巡检给“消息丢了”的 attempt 补投递时，重复补也只会有一条生效
        Index("ux_outbox_pending_attempt", "attempt_id", unique=True,
              postgresql_where=text("status = 'pending'")),
        # 从 pending 的 attempt 找它那一行 outbox（上面的部分唯一索引只收录 pending 的行，
        # 找 sent 的用不上）。迁移 0007 加上，同时删掉了 M1.6 后没有查询用到的 ix_outbox_sent_at
        Index("ix_outbox_attempt_id", "attempt_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    attempt_id: Mapped[int] = mapped_column(ForeignKey("attempts.id"))
    status: Mapped[str] = mapped_column(Text, server_default="pending")
    tries: Mapped[int] = mapped_column(server_default="0")  # 投递失败过几次（算退避时间用）
    # 对账判定“消息丢了”后补发过几次（改回 pending 重新投递）；到上限就把 attempt 判失败
    redeliveries: Mapped[int] = mapped_column(server_default="0")
    # 下次允许投递的时间：投递失败后往后推，Redis 挂了时不会每秒疯狂重试
    next_attempt_at: Mapped[datetime] = mapped_column(server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    sent_at: Mapped[datetime | None]


class UserDispatch(Base):
    """每个用户最近一次被 dispatcher 派发任务的时间（迁移 0009，M3b-5 公平轮转投递用）。

    单独放一张表而不是加在 users 上：dispatcher 派单时涉及 RabbitMQ 网络确认，不碰 users 表就不会和
    用户提交新题时的配额行锁互相阻塞。
    """

    __tablename__ = "user_dispatch"

    owner_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    last_sent_at: Mapped[datetime]


class BlockVector(Base):
    """每个文档块的向量，从 RC6-C 的 v2 索引导入（scripts/import_vectors.py）。"""

    __tablename__ = "block_vectors"

    block_id: Mapped[str] = mapped_column(Text, primary_key=True)
    doc_id: Mapped[str] = mapped_column(Text)
    # vector(1024)：pgvector 的列类型，维度写进类型里，维度不对的数据插不进去
    embedding: Mapped[Any] = mapped_column(Vector(EMBEDDING_DIM))
