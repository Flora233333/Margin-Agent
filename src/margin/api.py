"""HTTP 接口（FastAPI）。只负责收请求、校验、读写数据库，不执行 Agent——执行在后台 worker 里。

    POST /runs                      提交一道题（需要 Idempotency-Key 请求头），立即返回 202
    GET  /runs                      最近提交的题目（前端左侧历史列表）
    GET  /runs/{run_id}             题目、状态、每次执行及其每一步
    POST /runs/{run_id}/regenerate  重新生成：新建一次执行
    POST /runs/{run_id}/cancel      停止当前正在排队或执行中的题目
    GET  /runs/{run_id}/events      SSE 事件流，断线重连带 Last-Event-ID（或 ?after=）从断点补发
    POST /runs/{run_id}/checklist   确认深度调研的清单和文档范围
    GET  /research/checklist        深度调研的清单模板：有哪些项可以选
    GET  /documents                 深度调研可以选的文档，和自己上传的文件（带解析进度）
    POST /documents                 上传一份 PDF，立即返回 202，后台解析
    DELETE /documents/{id}          删除自己上传的文件，立即搜不到，后台清理
    GET  /documents/{id}/file       打开 PDF 原文（支持分段读取），点引用跳到原页用
    POST /auth/login                登录：用户名 + 密码，成功后下发 session cookie
    POST /auth/logout               退出：删掉这个 session，清掉 cookie
    GET  /auth/me                   当前登录的用户（前端判断“是否已登录”）
    GET  /metrics                   Prometheus 监控指标（仅内网抓取，外网 Nginx 网关侧拦截 404）

除了登录、退出、/health 和 /metrics，所有接口都要先登录（带着有效的 session cookie），否则 401。

运行（开发）：conda run -n margin --no-capture-output uvicorn margin.api:app --reload
接口文档：启动后打开 http://127.0.0.1:8000/docs（FastAPI 按下面的类型自动生成）
"""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from functools import cache
from typing import Annotated, Any, Literal, Self

import redis
from fastapi import (
    Body,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Engine

from . import auth, documents, live, metrics, runs, uploads
from .auth import CurrentUser
from .db import get_engine
from .event_hub import NEW_EVENTS, EventHub
from .ratelimit import SlidingWindowLimiter
from .research.skill import CHECKLIST
from .runs import (
    BudgetTooLarge,
    ChecklistConflict,
    ConversationBusy,
    DailyQuotaExceeded,
    DocumentsUnavailable,
    IdempotencyConflict,
    QuotaExceeded,
    ResearchBusy,
    RunBusy,
    RunNotFound,
)
from .settings import get_settings

SESSION_COOKIE = "margin_session"  # 放 session 令牌的 cookie 名
# SSE 平时等“有新事件”的通知（event_hub.py）；最多等 10 秒也查一次库（兜底：通知不持久，
# LISTEN 连接重连期间会丢），同时发一个心跳事件（见 stream_events 里 event: ping 的说明）
SSE_FALLBACK_SECONDS = 10.0
FINISHED = {"completed", "failed", "cancelled"}
RECENT_RUNS = 50  # 历史列表最多返回几道题


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """进程启动时开始监听事件通知，退出时停止。yield 之前是启动，之后是关闭。"""
    hub = EventHub(get_settings().database_url)
    hub.start()
    app.state.hub = hub
    yield
    hub.stop()


SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}  # 只读的请求，不改数据


def check_origin(request: Request) -> None:
    """防跨站伪造请求（CSRF）：改数据的请求，Origin 头必须在允许列表里，否则 403。

    CSRF 是什么：你登录着 Margin，又打开了一个坏网站，它的页面里偷偷向 Margin 发一个 POST
    （比如提交一道题）。浏览器会自动带上 Margin 的 cookie，服务端看到 cookie 就以为是你本人操作。
    两道防线：
      1. cookie 设 SameSite=Lax（set_session_cookie）：别的网站发起的 POST，浏览器不带这个 cookie；
      2. 这里：浏览器发 POST 时总会带 Origin 头，写明“请求是从哪个网站的页面发出的”，
         页面里的脚本改不了它。不在允许列表里（例如 https://evil.example）就拒绝。
         只靠第 1 道的话，老浏览器、或者同一个站点下的其他子域名（SameSite 只看站点）还是能发过来。
    没有 Origin 头的也拒绝：现在的浏览器发 POST 一定带；不带的是 curl、脚本之类，
    它们本来也拿不到别人的 cookie，让它们自己加上这个头就行（取舍 33）。
    GET 不检查：GET 不改数据；别的网站即使发了 GET 也读不到响应内容（同源策略），
    Lax 下也不带 cookie。
    """
    if request.method in SAFE_METHODS:
        return
    if request.headers.get("origin") not in get_settings().allowed_origins:
        raise HTTPException(403, "请求来源不在允许列表里")


# dependencies：对每个路由都先执行一遍 check_origin（以后新加的接口也自动带上，不会漏）
app = FastAPI(title="Margin", lifespan=lifespan, dependencies=[Depends(check_origin)])
app.add_middleware(metrics.ApiMetricsMiddleware)


# ---- 依赖：路由函数通过参数声明“我需要什么”，FastAPI 负责提供；测试里可以整体替换 ----

def get_db() -> Engine:
    return get_engine()


DB = Annotated[Engine, Depends(get_db)]


def get_hub(request: Request) -> EventHub:
    return request.app.state.hub


def get_redis_url() -> str:
    """实时片段从哪个 Redis 订阅。每个 SSE 连接用它建自己的订阅连接（live.forward_deltas）。"""
    return get_settings().redis_url


def set_session_cookie(response: Response, token: str) -> None:
    """下发 session cookie。几个属性各防一件事：
      httponly  页面里的 JavaScript 读不到它（document.cookie 里看不见），
                就算页面被注入了恶意脚本（XSS），也偷不走登录状态；
      samesite  lax：别的网站发起的 POST、别的网站页面里嵌的图片 / 脚本请求，浏览器不带这个 cookie
                （防 CSRF）；从别的网站点链接跳过来（顶层导航的 GET）仍然带，不用重新登录；
      secure    只在 HTTPS 连接上发送。开发是 http://localhost，打开了浏览器就不发了，
                所以由配置决定，M6 上 HTTPS 后打开；
      max_age   和 session 的有效期一样是 7 天；path=/ 整个网站都带。
    """
    response.set_cookie(SESSION_COOKIE, token, max_age=int(auth.SESSION_TTL.total_seconds()),
                        path="/", httponly=True, samesite="lax",
                        secure=get_settings().cookie_secure)


def current_user(request: Request, response: Response, db: DB) -> CurrentUser:
    """从 cookie 查出当前用户：没带 cookie、令牌不对或已过期都是 401（前端收到就跳登录页）。

    这次顺延了有效期，就把 cookie 重新下发一遍（浏览器那边的 7 天也从现在重新算）。
    response 是 FastAPI 给依赖准备的“临时响应”，在它上面设的 cookie 会合并进路由返回的响应。
    注意：路由自己返回 Response 对象时（SSE 的 StreamingResponse）不合并，
    那里顺延了也不重发 cookie——打开一道题总是先 GET /runs/{id} 再连事件流，前一个请求已经重发过了。
    """
    token = request.cookies.get(SESSION_COOKIE)
    resolved = auth.resolve_session(db, token) if token else None
    if resolved is None:
        raise HTTPException(401, "请先登录")
    user, renewed = resolved
    if renewed:
        set_session_cookie(response, token)
    return user


@cache
def get_login_limiter() -> SlidingWindowLimiter:
    """登录限流器，整个进程共用一个（里面的 Redis 客户端自带连接池，多线程同时用没问题）。"""
    settings = get_settings()
    return SlidingWindowLimiter(live.make_redis(settings.redis_url), settings.login_max_attempts,
                                settings.login_window_seconds)


@cache
def get_login_ip_limiter() -> SlidingWindowLimiter:
    """同一个 IP 的登录总次数，和上面那个共用时间窗口，只是上限更宽。"""
    settings = get_settings()
    return SlidingWindowLimiter(live.make_redis(settings.redis_url), settings.login_ip_max_attempts,
                                settings.login_window_seconds)


@cache
def _redis_client(redis_url: str) -> redis.Redis:
    """按 redis_url 缓存连接池：供取消广播复用，测试替换 get_redis_url 时也自动跟随。"""
    return live.make_redis(redis_url)


User = Annotated[CurrentUser, Depends(current_user)]
Hub = Annotated[EventHub, Depends(get_hub)]
RedisURL = Annotated[str, Depends(get_redis_url)]
LoginLimiter = Annotated[SlidingWindowLimiter, Depends(get_login_limiter)]
LoginIpLimiter = Annotated[SlidingWindowLimiter, Depends(get_login_ip_limiter)]


# ---- 请求 / 响应的数据格式（Pydantic 校验用户输入，不合格自动返回 422）----

# 要写进数据库的文字。空字符（\x00）在 JSON 里合法，但 PostgreSQL 的 text 存不了、查询时也会报错，
# 不在这里拦下就会变成 500
DbText = Annotated[str, Field(pattern=r"^[^\x00]*$")]


class RunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")  # 多传了未知字段也算错，及早暴露前端 bug

    question: DbText = Field(min_length=1, max_length=2000)
    options: dict[Literal["A", "B", "C", "D"], DbText] | None = None  # 选择题的选项
    # 产品里不传，由 worker 理解题目后判断（PLAN §5.8 ①）；评测回放按题集给定的格式传
    answer_format: Literal["num", "pct", "tf", "mcq", "multi", "date", "rank", "text"] | None = None
    # 没有引用就交答案时提醒一次（PLAN §5.8 ②）；评测回放、自训模型对照实验传 false，规则和以前一样
    require_citation: bool = True
    # 评测回放可指定白名单内的模型（如 DeepSeek / C3）；页面默认不传，走 settings.llm_model
    model: str | None = Field(default=None, min_length=1, max_length=64)
    kind: Literal["qa", "research"] = "qa"  # 普通问答 / 深度调研
    # 只查这些文档（文档编号）；不传 = 全部公共文档
    document_ids: list[int] | None = Field(default=None, min_length=1, max_length=20)
    # 追问时带上：这个对话第一轮的编号。模型、文档范围等都沿用前面的，不能再传
    conversation_id: int | None = None

    @model_validator(mode="after")
    def follow_up_only_takes_a_question(self) -> Self:
        if self.conversation_id is not None:
            extra = self.model_fields_set - {"conversation_id", "question"}
            if extra:
                raise ValueError(f"追问沿用前面的设置，不能再传 {'、'.join(sorted(extra))}")
        return self


class ChecklistItem(BaseModel):
    """调研清单的一项。模板里有的只传名字；用户自己加的可以写明要查什么。"""

    model_config = ConfigDict(extra="forbid")

    name: DbText = Field(min_length=1, max_length=30)
    question: DbText | None = Field(default=None, min_length=1, max_length=300)


class ChecklistBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    attempt_no: int = Field(ge=1)  # 页面上看到的是第几次执行，防止旧标签页确认到新的执行上
    items: list[ChecklistItem] = Field(min_length=1, max_length=10)
    document_ids: list[int] = Field(min_length=1, max_length=20)


class TemplateItem(BaseModel):
    name: str
    default: bool  # 常用的六项


class DocumentOut(BaseModel):
    id: int
    title: str
    pages: int | None
    mine: bool  # 自己上传的，不是公共文档
    # 上传的：pending / parsing / embedding（已经能用）/ ready / failed
    status: str
    parsed_pages: int
    error: str | None  # 失败原因，或 service_unavailable（解析服务连不上，会自动再试）
    expires_at: datetime | None


class DocumentAccepted(BaseModel):
    id: int


class LoginBody(BaseModel):
    # 上限防止有人发几 MB 的“密码”让 argon2 白算；用户名的格式在建账号时检查过，这里不重复
    username: DbText = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class Me(BaseModel):
    username: str
    quota_used: int
    quota_limit: int
    tokens_today: int  # 今天用了多少 token，含没做完的深度调研还留着的预算
    daily_token_limit: int


class RunAccepted(BaseModel):
    run_id: int


class RegenerateAccepted(BaseModel):
    attempt_no: int


class CancelBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    attempt_no: int | None = Field(default=None, ge=1)


class CancelResult(BaseModel):
    status: str
    cancelled: bool


class StepOut(BaseModel):
    item_no: int  # 第几项；0 = 主流程
    step_no: int  # 这一项里的第几次工具调用
    turn: int  # 来自第几轮模型调用，对应 LLMCallOut.step_no
    tool_name: str
    arguments: str
    result: dict[str, Any]
    reasoning: str | None
    llm_ms: int


class LLMCallOut(BaseModel):
    id: int
    item_no: int
    lease_epoch: int
    taken_over: bool  # 上一个 Worker 中断了，由这次领取接着跑的
    purpose: str
    step_no: int | None
    turn_retry: int
    http_retry: int
    model: str
    started_at: datetime
    wait_ms: int
    first_token_ms: int | None
    duration_ms: int | None  # 还没有结果时为空
    prompt_tokens: int | None
    completion_tokens: int | None
    status: str


class AttemptOut(BaseModel):
    attempt_no: int
    trigger: str
    model: str
    status: str
    final: dict[str, Any] | None
    violation: str | None
    error: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    takeover_count: int = 0
    steps: list[StepOut]
    llm_calls: list[LLMCallOut] = Field(default_factory=list)


class RunSummary(BaseModel):
    """左栏的一行是一个对话：编号、问题、标题是第一轮的，状态是最后一轮的。"""

    id: int
    kind: str
    question: str
    title: str | None  # 理解题目后得到的标题；还没理解完时为空，前端显示问题原句
    status: str
    created_at: datetime


class RoundOut(BaseModel):
    run_id: int
    question: str
    status: str


class RunDetail(BaseModel):
    id: int
    question: str
    title: str | None
    answer_label: str | None  # 结论旁边的一行说明
    options: dict[str, str] | None
    answer_format: str | None  # 调用方给定的格式；产品里的题为空
    guessed_format: str | None  # 理解题目猜的格式
    model: str
    kind: str
    checklist: dict[str, Any] | None  # 只有深度调研有
    document_ids: list[int] | None  # 只查这些文档；空 = 全部公共文档
    turn_no: int  # 这是对话的第几轮
    rounds: list[RoundOut]  # 这个对话的全部轮次，按先后排
    can_follow_up: bool  # 这一轮跑完了，可以接着追问
    documents_gone: bool  # 选的文件到期、删除或换了新版，不能追问和重新生成
    status: str
    created_at: datetime
    attempts: list[AttemptOut]


# ---- 业务异常 -> HTTP 状态码 ----

@app.exception_handler(RequestValidationError)
def invalid_request(request: Request, exc: RequestValidationError) -> Response:
    """请求格式不对（422）。FastAPI 自带的处理会把用户传来的原值放进响应里，有两个毛病：
      - 原值里有残缺的 Unicode 字符（半个表情符号，如 \\ud800）时，编码不成 UTF-8，422 变成 500；
      - 登录时密码不合格，密码会原样出现在响应里。
    所以只返回前端要用的三项。json.dumps 默认把非 ASCII 字符写成 \\uXXXX，残缺的字符也写得出来
    （字段路径 loc 里也可能有：选项的键是用户传的）。
    """
    errors = [{"loc": e["loc"], "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
    return Response(json.dumps({"detail": errors}), status_code=422, media_type="application/json")


@app.exception_handler(RunNotFound)
def not_found(request: Request, exc: RunNotFound) -> JSONResponse:
    return JSONResponse({"detail": "run 不存在"}, status_code=404)


@app.exception_handler(documents.DocumentNotFound)
def document_not_found(request: Request, exc: documents.DocumentNotFound) -> JSONResponse:
    return JSONResponse({"detail": "找不到这份文件"}, status_code=404)


@app.exception_handler(uploads.DocumentInUse)
def document_in_use(request: Request, exc: uploads.DocumentInUse) -> JSONResponse:
    return JSONResponse({"detail": "有任务正在用这份文件，请先停止任务再删除"}, status_code=409)


@app.exception_handler(IdempotencyConflict)
def idempotency_conflict(request: Request, exc: IdempotencyConflict) -> JSONResponse:
    return JSONResponse({"detail": "同一个 Idempotency-Key 已用于提交另一道题"}, status_code=409)


@app.exception_handler(RunBusy)
def run_busy(request: Request, exc: RunBusy) -> JSONResponse:
    return JSONResponse({"detail": "这道题还在执行中"}, status_code=409)


@app.exception_handler(ConversationBusy)
def conversation_busy(request: Request, exc: ConversationBusy) -> JSONResponse:
    return JSONResponse({"detail": str(exc)}, status_code=409)


@app.exception_handler(ResearchBusy)
def research_busy(request: Request, exc: ResearchBusy) -> JSONResponse:
    return JSONResponse({"detail": "已经有一个深度调研没有结束，请先等它完成或停止它"},
                        status_code=409)


@app.exception_handler(ChecklistConflict)
def checklist_conflict(request: Request, exc: ChecklistConflict) -> JSONResponse:
    return JSONResponse({"detail": "这份清单已经不能确认了，请刷新页面查看最新状态"},
                        status_code=409)


@app.exception_handler(DocumentsUnavailable)
def documents_unavailable(request: Request, exc: DocumentsUnavailable) -> JSONResponse:
    return JSONResponse({"detail": "选的文档里有不能用的，请重新选择"}, status_code=422)


@app.exception_handler(BudgetTooLarge)
def budget_too_large(request: Request, exc: BudgetTooLarge) -> JSONResponse:
    return JSONResponse({"detail": str(exc)}, status_code=409)


@app.exception_handler(DailyQuotaExceeded)
def daily_quota_exceeded(request: Request, exc: DailyQuotaExceeded) -> JSONResponse:
    return JSONResponse(
        {"detail": "今天的 token 额度用完了，明天 0 点恢复"},
        status_code=429,
        headers={"Retry-After": str(exc.retry_after)},
    )


@app.exception_handler(QuotaExceeded)
def quota_exceeded(request: Request, exc: QuotaExceeded) -> JSONResponse:
    minutes = math.ceil(exc.retry_after / 60)
    return JSONResponse(
        {"detail": f"本小时提交次数已达上限，请 {minutes} 分钟后再试"},
        status_code=429,
        headers={"Retry-After": str(exc.retry_after)},
    )


def _build_me(db: Engine, user_id: int, username: str) -> Me:
    return Me(
        username=username,
        quota_used=runs.count_recent_attempts(db, user_id),
        quota_limit=get_settings().hourly_submission_limit,
        tokens_today=runs.tokens_today(db, user_id),
        daily_token_limit=get_settings().daily_token_limit,
    )
# 普通 def 路由：FastAPI 放到线程池里执行，里面可以直接调用同步的数据库代码。

@app.get("/health")
def health() -> dict[str, bool]:
    return {"ok": True}


@app.get("/metrics", include_in_schema=False)
def prometheus_metrics(db: DB, redis_url: RedisURL) -> Response:
    """向容器内网 Prometheus 暴露运行指标与 5 分钟滑窗容错统计（外网 Nginx 已在网关层拦截 404）。"""
    payload, content_type = metrics.render_api_metrics(db, redis_url)
    return Response(content=payload, media_type=content_type)


@app.post("/auth/login")
def login(body: LoginBody, request: Request, db: DB, response: Response,
          limiter: LoginLimiter, ip_limiter: LoginIpLimiter) -> Me:
    """用户名或密码不对一律同一句话、同一个 401：不告诉对方是哪一个不对
    （否则能试出哪些用户名存在）。

    防暴力猜密码：同一个“用户名 + IP”10 分钟最多试 10 次，第 11 次起 429，
    Retry-After 头给出还要等几秒。
    先计数、再验密码：超了就不再花 30 毫秒算 argon2。登录成功清零：输错几次后登录上的人，
    不会被之前的次数拖累（取舍 35）。
    只有这一道还不够：拿一个常见密码挨个试几百个用户名，每个用户名都只试了一次，永远拦不住。
    所以同一个 IP 再加一道总次数（10 分钟 60 次）。它登录成功也不清零：
    否则攻击者每试几十次就用自己的账号登录一下，又能从头开始。
    先数用户名、再数 IP：一个账号已被锁住还在反复点，不会把同一个网络里其他人的次数用完。
    IP 取直接连过来的那一端（request.client）：开发时都经 Vite 转发，大家是同一个 IP，
    所以键里还带用户名；M6 放到 Nginx 后面时要让 uvicorn 认 X-Forwarded-For（取舍 36）。
    Redis 连不上时不放行，返回 503（取舍 37）：防线失效时宁可暂时登不上；
    已登录的人不受影响（session 在 PG）。
    """
    ip = request.client.host
    key = f"login:{body.username}:{ip}"
    try:
        wait = limiter.hit(key) or ip_limiter.hit(f"login-ip:{ip}")
    except redis.RedisError as exc:
        raise HTTPException(503, "暂时无法登录，请稍后再试") from exc
    if wait:
        raise HTTPException(429, f"尝试次数太多，请 {math.ceil(wait / 60)} 分钟后再试",
                            headers={"Retry-After": str(wait)})
    user = auth.authenticate(db, body.username, body.password)
    if user is None:
        raise HTTPException(401, "用户名或密码不对")
    limiter.reset(key)
    set_session_cookie(response, auth.create_session(db, user.id))
    return _build_me(db, user.id, user.username)


@app.post("/auth/logout", status_code=204)
def logout(request: Request, response: Response, db: DB) -> None:
    """没登录也返回 204：退出是“确保之后是未登录状态”，重复点、cookie 已过期都算成功。"""
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        auth.delete_session(db, token)
    # 删除 = 下发一个同名、已过期的 cookie；属性要和下发时一致，浏览器才认为是同一个
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="lax",
                           secure=get_settings().cookie_secure)


@app.get("/auth/me")
def me(db: DB, user: User) -> Me:
    return _build_me(db, user.id, user.username)


@app.post("/runs", status_code=202)
def create_run(
    body: RunCreate, db: DB, user: User,
    idempotency_key: Annotated[str, Header(min_length=1, max_length=200)],
) -> RunAccepted:
    """202 Accepted：已收下、在后台执行。同一个幂等键再次提交，返回同一个 run_id。

    请求头写作 Idempotency-Key，FastAPI 会把参数名 idempotency_key 自动对应过去。
    """
    settings = get_settings()
    if body.conversation_id is not None:
        run_id, _ = runs.follow_up(db, user.id, idempotency_key, body.conversation_id,
                                   body.question, hourly_limit=settings.hourly_submission_limit,
                                   daily_limit=settings.daily_token_limit)
        return RunAccepted(run_id=run_id)
    chosen_model = settings.llm_model.strip() if body.model is None else body.model
    if chosen_model not in settings.allowed_models():
        raise HTTPException(422, f"模型不在允许列表中：{chosen_model}")
    if body.kind == "research" and chosen_model in settings.local_models:
        raise HTTPException(422, "深度调研的主流程要用通用大模型，自训模型只负责查资料")
    run_id, _ = runs.create_run(
        db,
        user.id,
        idempotency_key,
        body.question,
        body.options,
        body.answer_format,
        chosen_model,
        kind=body.kind,
        document_ids=body.document_ids,
        require_citation=body.require_citation,
        hourly_limit=settings.hourly_submission_limit,
        daily_limit=settings.daily_token_limit,
    )
    return RunAccepted(run_id=run_id)


@app.get("/runs")
def list_runs(db: DB, user: User) -> list[RunSummary]:
    """最近 50 道题，前端左侧的历史列表。只返回当前用户自己的。"""
    return [RunSummary.model_validate(r) for r in runs.list_runs(db, user.id, RECENT_RUNS)]


@app.get("/runs/{run_id}")
def get_run(
    run_id: int,
    db: DB,
    user: User,
    include_steps: Annotated[bool, Query()] = True,
) -> RunDetail:
    """题目详情；?include_steps=false 跳过步骤查询（steps 返回空数组），保留状态与调用账本。"""
    return RunDetail.model_validate(runs.get_run(db, user.id, run_id, include_steps=include_steps))


@app.post("/runs/{run_id}/checklist", status_code=204)
def confirm_checklist(run_id: int, body: ChecklistBody, db: DB, user: User) -> None:
    """确认深度调研的清单和文档范围，任务重新排队。重复确认同样的内容也返回 204。"""
    items = [item.model_dump(exclude_none=True) for item in body.items]
    runs.confirm_checklist(db, user.id, run_id, body.attempt_no, items, body.document_ids,
                           daily_limit=get_settings().daily_token_limit)


@app.get("/research/checklist")
def checklist_template(user: User) -> list[TemplateItem]:
    return [TemplateItem.model_validate(item) for item in CHECKLIST]


@app.post("/runs/{run_id}/regenerate", status_code=202)
def regenerate(run_id: int, db: DB, user: User) -> RegenerateAccepted:
    attempt_no = runs.regenerate(
        db, user.id, run_id, hourly_limit=get_settings().hourly_submission_limit,
        daily_limit=get_settings().daily_token_limit,
    )
    return RegenerateAccepted(attempt_no=attempt_no)


@app.post("/runs/{run_id}/cancel")
def cancel_run(
    run_id: int,
    db: DB,
    user: User,
    redis_url: RedisURL,
    body: Annotated[CancelBody | None, Body()] = None,
) -> CancelResult:
    """停止这道题当前正在排队或运行的执行（已结束则幂等返回当前状态，200 OK；已扣配额不退还）。"""
    status, cancelled = runs.cancel_run(
        db,
        user.id,
        run_id,
        attempt_no=body.attempt_no if body is not None else None,
        live_redis=_redis_client(redis_url),
    )
    return CancelResult(status=status, cancelled=cancelled)


@app.get("/documents")
def list_documents(db: DB, user: User) -> list[DocumentOut]:
    return [DocumentOut.model_validate(row) for row in documents.list_named(db, user.id)]


@app.post("/documents", status_code=202)
def upload_document(file: UploadFile, db: DB, user: User) -> DocumentAccepted:
    settings = get_settings()
    if not settings.mineru_base_url:
        raise HTTPException(503, "这台服务器没有配置解析服务，不能上传文件")
    try:
        document_id = uploads.save_upload(db, settings, user.id, file.file, file.filename or "")
    except uploads.UploadRejected as exc:
        raise HTTPException(422, str(exc)) from exc
    return DocumentAccepted(id=document_id)


@app.delete("/documents/{document_id}", status_code=204)
def delete_document(document_id: int, db: DB, user: User) -> None:
    uploads.delete_upload(db, user.id, document_id)


@app.get("/documents/{document_id}/file")
def document_file(document_id: int, db: DB, user: User) -> FileResponse:
    """PDF 原文。FileResponse 认识 Range 请求头：前端的 PDF 阅读器只取要看的那几页，
    几十 MB 的年报不用整份下载。nosniff：让浏览器只按 PDF 处理，不去猜内容是不是网页。
    no-cache：浏览器可以留着文件，但每次用之前要来问一次。换账号登录后，权限会重新检查。
    """
    path = documents.pdf_path(db, get_settings(), user.id, document_id)
    return FileResponse(path, media_type="application/pdf", headers={
        "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-cache"})


@app.get("/runs/{run_id}/events")
async def stream_events(
    run_id: int, db: DB, user: User, hub: Hub, redis_url: RedisURL,
    last_event_id: Annotated[int, Header()] = 0,
    after: Annotated[int, Query(ge=0)] = 0,
) -> StreamingResponse:
    """SSE（Server-Sent Events）：一个不结束的 HTTP 响应，服务端有新事件就往里写一段。

    每段格式：id: 序号 / event: 类型 / data: JSON，空行结束。浏览器的 EventSource 断线后会
    自动重连，并在请求头 Last-Event-ID 里带上最后收到的 id，这里从它之后补发——这就是事件要
    连续编号、并且存进数据库的原因。执行结束（completed / failed）后关闭流。

    什么时候去查新事件：worker 每提交一个事件，PG 发一个“run N 有新事件”的通知（runs.add_event），
    event_hub 收到后往这个连接的收件箱里放一个 NEW_EVENTS；没有通知时最多等 10 秒也查一次（兜底）。
    M1 是每个连接每秒查一次库，看的人越多查询越多；现在只有真的有新事件时才查。

    两层事件（PLAN §5.4）：除了上面的持久事件，还转发模型逐字输出的思考片段（event: delta），
    它们由 worker 发到 Redis（live.py），不落库、不补发，这一步结束后由持久事件里的完整思考替换。

    这里是 async 路由：等待时 await 让出，不占线程；查库仍是同步代码，
    用 run_in_threadpool 放到线程池执行，不阻塞事件循环。

    event: caught_up：执行中打开页面，先一次性补发历史事件，补发完发这个标记（不带 id），
    之后才是新发生的。前端靠它区分“回放”和“实时”：例如来源卡片出现时的连线动画，只给实时出现的卡片画。

    ?after=N：和 Last-Event-ID 作用相同。前端新开一个 EventSource（例如点“重新生成”后，原来的流
    已在执行结束时关闭）没法自己设置 Last-Event-ID 请求头，就用这个参数。两者都有时取大的：
    浏览器自动重连时会带上更新的 Last-Event-ID，而地址里的 after 还是最初的值。
    """
    start = max(last_event_id, after)
    # 先查一次：run 不存在或不属于这个用户时，在开始推流之前就返回 404
    first = await run_in_threadpool(runs.events_after, db, user.id, run_id, start)

    async def generate() -> AsyncIterator[str]:
        events, status = first
        last_seq = start
        caught_up = False
        # 收件箱里有两种东西：NEW_EVENTS（库里有新的持久事件）和实时片段（JSON 字符串）
        with hub.watch(run_id) as inbox:
            async with live.forward_deltas(redis_url, run_id, inbox):
                # first 是登记之前查的：查完到登记之间提交的事件不会叫醒我们，所以先放一个标记，
                # 第一轮直接补查
                inbox.put_nowait(NEW_EVENTS)
                while True:
                    for event in events:
                        data = json.dumps(event.payload, ensure_ascii=False)
                        yield f"id: {event.seq}\nevent: {event.type}\ndata: {data}\n\n"
                        last_seq = event.seq
                    if status in FINISHED:
                        return
                    if not caught_up:
                        caught_up = True
                        yield "event: caught_up\ndata: {}\n\n"
                    events = []
                    try:
                        item = await asyncio.wait_for(inbox.get(), SSE_FALLBACK_SECONDS)
                    except TimeoutError:
                        # 心跳：10 秒没有任何数据就发一个。两个作用：
                        # 中间的代理不会把“安静”的连接当成空闲断掉；
                        # 前端超过 25 秒什么都没收到，就知道连接已经“半死”（例如 API 进程被杀、
                        # 中间的代理却没把浏览器那一侧关掉），主动重连。
                        # 所以要用具名事件而不是 SSE 注释（": ping"）：注释浏览器不交给 JS。
                        # 不带 id，不影响 Last-Event-ID
                        yield "event: ping\ndata: {}\n\n"
                        item = NEW_EVENTS  # 兜底：10 秒没动静也查一次库
                    if item == NEW_EVENTS:
                        # 查库期间到达的通知会再放一个标记进收件箱，下一轮立刻再查，不会漏
                        events, status = await run_in_threadpool(runs.events_after, db,
                                                                 user.id, run_id, last_seq)
                    else:
                        # 实时片段不带 id：浏览器重连时的 Last-Event-ID 只跟着持久事件走
                        yield f"event: delta\ndata: {item}\n\n"

    # X-Accel-Buffering: no 让 Nginx（M6）不要攒满缓冲区才转发，否则事件会一批批延迟到达
    return StreamingResponse(generate(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
