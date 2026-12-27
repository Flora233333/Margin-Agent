/*
 * 端到端测试用的假 API：接口和真 API（src/margin/api.py）一样，内容来自录好的固定数据（e2e/fixtures/）。
 * 不起数据库、不调模型，几秒钟跑完一道题；浏览器那一侧（页面、SSE、Vite 转发）都是真的。
 *
 * 两种题：
 *   已结束的题  启动时每份固定数据一道（id 1、2、3……），打开就是全部历史，和真 API 一样补发完就关闭连接；
 *   实时的题    在页面上提交固定数据里的那个问题时新建（id 从 1001 起），按录下的顺序、加上间隔一条条推出来。
 *               实时片段（思考、回答正文）不落库、录不到，用每一步的完整思考、撰写好的回答切成片段补上。
 *
 * 追问（POST /runs 带 conversation_id）：也是一道实时的题，问的必须是固定数据里的问题；固定数据里的题都可以追问。
 *
 * 深度调研：放到 attempt_waiting 停下，等页面确认清单（POST /runs/{id}/checklist）再接着放。
 * 之后的进度按录下的清单来，和页面确认了什么无关；确认的内容记在 run.checklist 里，测试用 /__checklist 查。
 *
 * 推流的规则和真 API 相同：先补发 after 之后已经发生的事件，再发 caught_up，之后实时推；
 * 这次执行结束（attempt_finished / attempt_failed）后关闭连接。重新生成时推下一次执行的录制（有的话）。
 *
 * 登录（M3a）：接口、状态码、cookie 和真 API 一样，账号写死在 USERS 里（密码都是 PASSWORD）。
 *   没登录访问 /auth/me、/runs… 都是 401；别人的题 404；已结束的题都属于 dev，实时的题属于提交它的人。
 *   登录限流：同一个用户名最多错 10 次、锁 600 秒；test_lock 这个账号只能错 3 次、锁 5 秒，测试不用等 10 分钟。
 *
 * 给测试用的控制接口（真 API 没有）：
 *   GET  /__ids          固定数据名 -> 已结束的题的 id
 *   POST /__stall/{id}?down_ms=N
 *                        这道题现有的连接从此一个字都不发、也不关（模拟“半死”的连接）；
 *                        之后 N 毫秒内新连接都返回 502（模拟 API 进程重启中，Vite 代理就是这样回的），再之后照常
 *   POST /__drop/{id}    直接断开这道题现有的事件流连接，但新连接立刻恢复 200（模拟 API 优雅停机瞬间切流或网关空闲断连，
 *                        触发浏览器 EventSource 原生带 Last-Event-ID 自动重连）
 *   GET  /__event_requests/{id}
 *                        返回这道题收到过的 /events 请求记录（各自的 after 查询参数与 Last-Event-ID 请求头）
 *   POST /__slow?name=X&batches=N&gap_ms=M
 *                        新建一道已结束的题（固定数据 X），打开时补发的历史分成 N 批、每批之间隔 M 毫秒（模拟慢网络），
 *                        返回 { id }。不出现在 /__ids 里，不影响按名字打开的其他测试
 *   POST /__expire?username=X
 *                        让这个用户的登录全部过期，并断开他正开着的事件流（浏览器会重连，重连时拿到 401）
 *   GET  /__checklist/{id}
 *                        页面确认深度调研清单时提交的内容
 *   GET  /__document_ids/{id}
 *                        这道题提交时带的 document_ids（只查哪几份），没带是 null
 *   POST /__reset_quota?username=X
 *                        清空这个用户的本小时提交计数、幂等键记录及其新建的实时题（配额测试开始前归零）
 *   POST /__next_wait_slot?username=X&ms=N
 *                        让指定用户的下一道实时题在订阅连上后先发 N 毫秒的 waiting 提示（模拟排队等模型并发槽）
 *
 * 用法：node e2e/mock-api.mjs（端口 MOCK_PORT，默认 8100）。由 playwright.config.ts 自动启动。
 */

import { readdirSync, readFileSync } from 'node:fs'
import { randomUUID } from 'node:crypto'
import { createServer } from 'node:http'
import { makePdf } from './pdf.mjs'

// 唯一的一份 PDF：num_short 引用的表格在第 2 页（固定数据里的 source.document_id 是 7）
const PDF = makePdf([
  [[60, 760, '某公司 2024 年年度报告']],
  [[60, 760, '主要经营指标'], [60, 700, '新签合同总额'], [220, 700, '亿元人民币'], [330, 700, '45,027'],
    [400, 700, '43,241'], [470, 700, '4.1']],
])

const TEMPLATE = ['盈利能力', '偿债能力', '现金流', '有息债务', '对外担保', '诉讼和处罚', '募集资金用途', '信用评级', '受限资产']
const DOCUMENTS = [
  [626, '海峡股份重大资产重组报告书（草案）'],
  [625, '鼎捷数智可转换公司债券募集说明书（注册稿，2025 年 9 月）'], [623, '安克创新可转换公司债券募集说明书（2025 年 6 月）'],
  [635, '广晟控股 2026 年科技创新公司债券（第一期）募集说明书'], [593, '宁德时代 2025 年年度报告'],
].map(([id, title]) => ({
  id, title, pages: 200, mine: false, status: 'ready', parsed_pages: 200, error: null, expires_at: null,
}))
const UPLOAD_PAGES = 120
const uploads = [] // 上传的文件：{ owner, id, title, at（什么时候传的） }
let nextUploadId = 900

/** 上传的文件每隔 0.8 秒解析 40 页，解析完就能用。文件名里有“扫描”的，解析失败 */
function uploadOut({ id, title, at }) {
  const done = Math.min(UPLOAD_PAGES, Math.floor((Date.now() - at) / 800) * 40)
  const status = title.includes('扫描') ? 'failed' : done === UPLOAD_PAGES ? 'ready' : 'parsing'
  return {
    id, title, pages: UPLOAD_PAGES, mine: true, status, parsed_pages: done,
    error: status === 'failed' ? 'scanned' : null,
    expires_at: new Date(at + 7 * 86_400_000).toISOString(),
  }
}

const PORT = Number(process.env.MOCK_PORT ?? 8100)
const PING_MS = 10_000 // 和真 API 一样，10 秒没有数据发一个心跳
// 实时的题的节奏（毫秒）：比真实快很多，但每一步、每个片段都分开到达，页面的动效照样会播
const GAP = { queued: 300, event: 250, chunk: 15, item: 60 } // item：深度调研一次有上百步
const CHUNKS = 30 // 一段思考 / 回答最多切成几片

const fixtures = new Map()
for (const file of readdirSync(new URL('./fixtures/', import.meta.url)).sort()) {
  const fixture = JSON.parse(readFileSync(new URL(`./fixtures/${file}`, import.meta.url), 'utf8'))
  fixtures.set(file.replace(/\.json$/, ''), fixture)
}

const runs = new Map()
let nextLiveId = 1001
const nextWaitSlotByUser = new Map() // 用户名 -> 下一道实时题要模拟等模型槽位的毫秒数

/** 按 attempt_queued 把录下的事件分成每次执行一段 */
function attemptsOf(events) {
  const segments = []
  for (const event of events) {
    if (event.type === 'attempt_queued') {
      segments.push([])
    }
    segments.at(-1).push(event)
  }
  return segments
}

function newRun(id, name, live, owner = 'dev', conversation = id) {
  const fixture = fixtures.get(name)
  const waitSlotMs = live ? (nextWaitSlotByUser.get(owner) ?? 0) : 0
  if (live) {
    nextWaitSlotByUser.delete(owner)
  }
  const run = {
    id, name, fixture, live, owner,
    conversation, // 这个对话第一轮的编号
    segments: attemptsOf(fixture.events),
    played: 0, // 已经开始推的执行段数
    playToken: 0, // 每次启动或取消回放递增，旧定时回放见序号变了立即停手（M4-5）
    confirm: null, // 停在“等确认清单”时，调用它就接着放
    checklist: null, // 页面确认的清单
    published: [], // 已经发生的持久事件
    subscribers: new Set(),
    eventRequests: [], // 每次 /events 连接带过来的 { after, lastEventId }
    running: false,
    downUntil: 0, // 在这个时刻之前 /events 返回 502
    waitSlotMs,
  }
  if (!live) {
    run.published = fixture.events
    run.played = run.segments.length
  }
  runs.set(id, run)
  return run
}

let replayId = 1
for (const name of fixtures.keys()) {
  newRun(replayId++, name, false)
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

function pieces(text) {
  const size = Math.max(4, Math.ceil(text.length / CHUNKS))
  const out = []
  for (let i = 0; i < text.length; i += size) {
    out.push(text.slice(i, i + size))
  }
  return out
}

function broadcast(run, message) {
  for (const subscriber of run.subscribers) {
    subscriber(message)
  }
}

/** 推一次执行：持久事件按顺序发生，step 之前先推这一步的思考片段，answer_written 之前先推回答片段 */
async function play(run, segment) {
  const token = ++run.playToken
  run.running = true
  let current = null
  for (const [i, event] of segment.entries()) {
    if (event.type === 'checklist_confirmed') {
      await new Promise((resolve) => (run.confirm = resolve))
    }
    await sleep(event.type === 'attempt_started' ? GAP.queued : event.data.item_no ? GAP.item : GAP.event)
    if (run.playToken !== token) {
      return
    }
    if (event.type === 'attempt_started') {
      current = event.data
    }
    const delta = (turn, kind, text) => ({
      type: 'delta', data: { attempt_id: current.attempt_id, epoch: current.epoch, turn, kind, text },
    })
    // 子 Agent 的思考真 API 也不逐字推
    if (event.type === 'step' && event.data.reasoning && !event.data.item_no) {
      for (const text of pieces(event.data.reasoning)) {
        if (run.playToken !== token) {
          return
        }
        broadcast(run, delta(event.data.turn ?? event.data.step_no, 'reasoning', text))
        await sleep(GAP.chunk)
        if (run.playToken !== token) {
          return
        }
      }
    }
    if (event.type === 'answer_written' && event.data.text) {
      const turn = run.published.filter((e) => e.type === 'step' && e.data.attempt_id === current.attempt_id).length
      for (const text of pieces(event.data.text)) {
        if (run.playToken !== token) {
          return
        }
        broadcast(run, delta(turn, 'answer', text))
        await sleep(GAP.chunk)
        if (run.playToken !== token) {
          return
        }
      }
    }
    // 最后一个事件发出之前就算结束：订阅者据此在发完它之后关闭连接；seq 单调递增兼容中途取消后再重新生成
    const seq = Math.max(event.seq, (run.published.at(-1)?.seq ?? 0) + 1)
    const nextEvent = seq === event.seq ? event : { ...event, seq }
    run.running = i < segment.length - 1
    run.published.push(nextEvent)
    broadcast(run, nextEvent)
    if (event.type === 'attempt_started' && run.waitSlotMs > 0) {
      const waitMs = run.waitSlotMs
      run.waitSlotMs = 0
      // 等页面的 EventSource 连上之后再开始计时，慢机器上也绝不会错过 waiting 窗口
      const connectDeadline = Date.now() + 5000
      while (run.subscribers.size === 0 && Date.now() < connectDeadline) {
        await sleep(30)
        if (run.playToken !== token) {
          return
        }
      }
      await sleep(60) // 先让“正在准备资料…”画出来，再进入等模型并发槽
      if (run.playToken !== token) {
        return
      }
      const deadline = Date.now() + waitMs
      while (Date.now() < deadline) {
        if (run.playToken !== token) {
          return
        }
        broadcast(run, delta(0, 'waiting', '1'))
        await sleep(Math.min(120, Math.max(20, deadline - Date.now())))
      }
      if (run.playToken !== token) {
        return
      }
      broadcast(run, delta(0, 'waiting', ''))
    }
  }
}

function finished(event) {
  return (
    event.type === 'attempt_finished' ||
    event.type === 'attempt_failed' ||
    event.type === 'attempt_cancelled'
  )
}

function normalizeAttempt(attempt, fallbackCreatedAt, includeSteps) {
  return {
    ...attempt,
    created_at: attempt.created_at ?? fallbackCreatedAt,
    takeover_count: attempt.takeover_count ?? 0,
    steps: includeSteps ? attempt.steps : [],
    llm_calls: (attempt.llm_calls ?? []).map((call) => ({ item_no: 0, ...call })), // 早先录的没有 item_no
  }
}

/** 同一个对话的各轮，按先后排 */
function roundsOf(run) {
  return [...runs.values()].filter((r) => r.conversation === run.conversation).sort((a, b) => a.id - b.id)
}

function detailOf(run, includeSteps = true) {
  const detail = roundOf(run, includeSteps)
  const rounds = roundsOf(run)
  return {
    ...detail,
    kind: detail.kind ?? 'qa',
    turn_no: rounds.indexOf(run) + 1,
    rounds: rounds.map((r) => ({
      run_id: r.id, question: r.fixture.detail.question, status: roundOf(r, false).status,
    })),
    can_follow_up: detail.status === 'completed',
    document_ids: run.documentIds ?? null,
    documents_gone: (run.documentIds ?? []).some((id) => id >= 900 && !uploads.some((file) => file.id === id)),
  }
}

/** 一轮的内容：实时的题按已经发生的事件拼出当前的样子（标题理解完才有，执行没结束就没有结束时间） */
function roundOf(run, includeSteps) {
  const recorded = run.fixture.detail
  if (!run.live) {
    return {
      ...recorded,
      id: run.id,
      attempts: recorded.attempts.map((a) => normalizeAttempt(a, recorded.created_at, includeSteps)),
    }
  }
  const understood = run.published.find((e) => e.type === 'run_understood')?.data
  const terminalByAttempt = new Map(run.published.filter(finished).map((e) => [e.data.attempt_id, e.type]))
  const queued = run.published.filter((e) => e.type === 'attempt_queued').length
  const attempts = recorded.attempts.slice(0, queued).map((attempt, i) => {
    const id = run.segments[i][0].data.attempt_id
    const terminal = terminalByAttempt.get(id)
    if (terminal === 'attempt_cancelled') {
      const stepsDone = run.published.filter((e) => e.type === 'step' && e.data.attempt_id === id).length
      return normalizeAttempt({
        ...attempt,
        status: 'cancelled',
        final: null,
        violation: null,
        error: null,
        finished_at: new Date().toISOString(),
        steps: attempt.steps.slice(0, stepsDone),
      }, recorded.created_at, includeSteps)
    }
    const base = terminal ? attempt : { ...attempt, status: 'running', final: null, finished_at: null }
    return normalizeAttempt(base, recorded.created_at, includeSteps)
  })
  const lastTerminal = [...terminalByAttempt.values()].at(-1)
  const settledStatus =
    lastTerminal === 'attempt_cancelled'
      ? 'cancelled'
      : lastTerminal === 'attempt_failed'
        ? 'failed'
        : lastTerminal === 'attempt_finished'
          ? 'completed'
          : recorded.status
  return {
    ...recorded,
    id: run.id,
    status: run.running ? (run.confirm ? 'waiting' : 'running') : settledStatus,
    title: understood?.title ?? (run.played > 1 ? recorded.title : null),
    answer_label: understood?.label ?? (run.played > 1 ? recorded.answer_label : null),
    guessed_format: understood?.answer_format ?? (run.played > 1 ? recorded.guessed_format : null),
    attempts,
  }
}

function sendJson(response, status, body) {
  response.writeHead(status, { 'Content-Type': 'application/json' })
  response.end(JSON.stringify(body))
}

function readBody(request) {
  return new Promise((resolve) => {
    let body = ''
    request.on('data', (chunk) => (body += chunk))
    request.on('end', () => resolve(body ? JSON.parse(body) : {}))
  })
}

/** 慢网络：已结束的题，补发的历史分几批写出，批与批之间停一会儿，写完关闭 */
async function writeInBatches(response, events, write, { batches, gap }) {
  const size = Math.ceil(events.length / batches)
  for (let i = 0; i < events.length; i += size) {
    if (i > 0) {
      await sleep(gap)
    }
    events.slice(i, i + size).forEach(write)
  }
  response.end()
}

function stream(request, response, run, after) {
  response.writeHead(200, { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache' })
  const write = (event) => {
    if (event.type === 'delta') {
      response.write(`event: delta\ndata: ${JSON.stringify(event.data)}\n\n`)
    } else {
      response.write(`id: ${event.seq}\nevent: ${event.type}\ndata: ${JSON.stringify(event.data)}\n\n`)
    }
  }
  const backlog = run.published.filter((e) => e.seq > after)
  if (run.slow) {
    void writeInBatches(response, backlog, write, run.slow)
    return
  }
  for (const event of backlog) {
    write(event)
  }
  // 和真 API 一样：执行已经结束就补发完关闭（不发 caught_up），前端据此判断“已结束、不用重连”
  if (!run.running) {
    response.end()
    return
  }
  response.write('event: caught_up\ndata: {}\n\n')
  const subscriber = (event) => {
    if (subscriber.stalled || response.writableEnded) {
      return
    }
    write(event)
    if (event.type !== 'delta' && !run.running) {
      response.end()
    }
  }
  const ping = setInterval(() => subscriber.stalled || response.write('event: ping\ndata: {}\n\n'), PING_MS)
  subscriber.user = run.owner
  subscriber.end = () => response.end()
  run.subscribers.add(subscriber)
  request.on('close', () => {
    clearInterval(ping)
    run.subscribers.delete(subscriber)
  })
}

// ---------------------------------------------------------------- 登录（M3a）与配额（M3b）

const PASSWORD = 'e2e password'
const USERS = new Set(['dev', 'test_b', 'test_c', 'test_lock', 'test_quota', 'test_wait'])
const COOKIE = 'margin_session'
const QUOTA_MS = 3_600_000
const sessions = new Map() // 令牌 -> 用户名
const attempts = new Map() // 用户名 -> { count: 连续输错几次, lockedUntil: 锁到什么时刻（毫秒），0 = 还没锁 }
const submissions = new Map() // 用户名 -> 近 1 小时新建 attempt 的时刻（毫秒）
const idempotency = new Map() // "用户名:幂等键" -> { question, runId }

function limitOf(username) {
  return username === 'test_lock' ? { max: 3, lockMs: 5000 } : { max: 10, lockMs: 600_000 }
}

function quotaOf(username) {
  if (username === 'test_quota') {
    return { limit: 2, enforce: true }
  }
  // 整套 E2E 共用一个假 API 进程，dev 在其他测试里累计会交约 20 道实时题；
  // dev 照常返回真实的 quota_used / quota_limit，但不拦 429，避免无关测试重试时互相串扰
  if (username === 'dev') {
    return { limit: 20, enforce: false }
  }
  return { limit: 20, enforce: true }
}

function recentSubmissions(username, now = Date.now()) {
  const recent = (submissions.get(username) ?? []).filter((t) => t > now - QUOTA_MS)
  if (recent.length) {
    submissions.set(username, recent)
  } else {
    submissions.delete(username)
  }
  return recent
}

function meOf(username) {
  const { limit } = quotaOf(username)
  return {
    username, quota_used: recentSubmissions(username).length, quota_limit: limit,
    tokens_today: 123_456, daily_token_limit: 10_000_000,
  }
}

function checkQuota(response, username) {
  const { limit, enforce } = quotaOf(username)
  const now = Date.now()
  const recent = recentSubmissions(username, now)
  if (enforce && recent.length >= limit) {
    const retryAfter = Math.max(1, Math.ceil((recent[0] + QUOTA_MS - now) / 1000))
    const minutes = Math.ceil(retryAfter / 60)
    response.setHeader('Retry-After', String(retryAfter))
    sendJson(response, 429, { detail: `本小时提交次数已达上限，请 ${minutes} 分钟后再试` })
    return false
  }
  return true
}

function recordSubmission(username) {
  const now = Date.now()
  submissions.set(username, [...recentSubmissions(username, now), now])
}

function resetQuota(username) {
  submissions.delete(username)
  for (const key of idempotency.keys()) {
    if (key.startsWith(`${username}:`)) {
      idempotency.delete(key)
    }
  }
  for (const [id, run] of runs) {
    if (run.live && run.owner === username) {
      runs.delete(id)
    }
  }
}

function tokenOf(request) {
  return /(?:^|;\s*)margin_session=([^;]+)/.exec(request.headers.cookie ?? '')?.[1]
}

function currentUser(request) {
  return sessions.get(tokenOf(request))
}

/**
 * 状态码和响应头同真 API：先看次数再验密码，超了 429 + Retry-After；成功清零、下发 HttpOnly cookie。
 * 真 API 用滑动窗口（10 分钟内最多 10 次），这里改成错满后从第一次被拦下开始计时：
 * 窗口缩到几秒时，慢机器上还没错满，最早那次就过期了，锁不住，测试时好时坏。
 */
function login(response, { username, password }) {
  const limit = limitOf(username)
  const now = Date.now()
  let tried = attempts.get(username) ?? { count: 0, lockedUntil: 0 }
  if (tried.lockedUntil && now >= tried.lockedUntil) {
    tried = { count: 0, lockedUntil: 0 } // 锁到期，重新计数
  }
  if (tried.count >= limit.max) {
    const lockedUntil = tried.lockedUntil || now + limit.lockMs
    attempts.set(username, { ...tried, lockedUntil })
    response.setHeader('Retry-After', String(Math.ceil((lockedUntil - now) / 1000)))
    return sendJson(response, 429, { detail: '尝试次数太多' })
  }
  attempts.set(username, { ...tried, count: tried.count + 1 })
  if (!USERS.has(username) || password !== PASSWORD) {
    return sendJson(response, 401, { detail: '用户名或密码不对' })
  }
  attempts.delete(username)
  const token = randomUUID()
  sessions.set(token, username)
  response.setHeader('Set-Cookie', `${COOKIE}=${token}; HttpOnly; Max-Age=604800; Path=/; SameSite=Lax`)
  return sendJson(response, 200, meOf(username))
}

function expire(username) {
  for (const [token, user] of sessions) {
    if (user === username) {
      sessions.delete(token)
    }
  }
  for (const run of runs.values()) {
    for (const subscriber of run.subscribers) {
      if (subscriber.user === username) {
        subscriber.end()
      }
    }
  }
}

const server = createServer(async (request, response) => {
  const url = new URL(request.url, 'http://localhost')
  const path = url.pathname
  let match

  if (request.method === 'GET' && path === '/health') {
    return sendJson(response, 200, { ok: true })
  }
  if (request.method === 'POST' && path === '/auth/login') {
    return login(response, await readBody(request))
  }
  if (request.method === 'POST' && path === '/auth/logout') {
    sessions.delete(tokenOf(request))
    response.writeHead(204, { 'Set-Cookie': `${COOKIE}=""; Max-Age=0; Path=/; HttpOnly; SameSite=Lax` })
    return response.end()
  }
  if (request.method === 'POST' && path === '/__expire') {
    expire(url.searchParams.get('username'))
    return sendJson(response, 200, { ok: true })
  }
  if (request.method === 'POST' && path === '/__reset_quota') {
    resetQuota(url.searchParams.get('username'))
    return sendJson(response, 200, { ok: true })
  }
  if (request.method === 'POST' && path === '/__next_wait_slot') {
    const targetUser = url.searchParams.get('username') ?? 'dev'
    nextWaitSlotByUser.set(targetUser, Number(url.searchParams.get('ms') ?? 0))
    return sendJson(response, 200, { ok: true })
  }
  if (request.method === 'GET' && path === '/__ids') {
    const ids = {}
    for (const run of runs.values()) {
      if (!run.live && !run.slow) {
        ids[run.name] = run.id
      }
    }
    return sendJson(response, 200, ids)
  }
  if (request.method === 'POST' && (match = path.match(/^\/__stall\/(\d+)$/))) {
    const run = runs.get(Number(match[1]))
    for (const subscriber of run.subscribers) {
      subscriber.stalled = true
    }
    run.downUntil = Date.now() + Number(url.searchParams.get('down_ms') ?? 0)
    return sendJson(response, 200, { ok: true })
  }
  if (request.method === 'POST' && (match = path.match(/^\/__drop\/(\d+)$/))) {
    const run = runs.get(Number(match[1]))
    for (const subscriber of [...run.subscribers]) {
      subscriber.end()
    }
    return sendJson(response, 200, { ok: true })
  }
  if (request.method === 'GET' && (match = path.match(/^\/__event_requests\/(\d+)$/))) {
    const run = runs.get(Number(match[1]))
    return sendJson(response, 200, run?.eventRequests ?? [])
  }
  if (request.method === 'GET' && (match = path.match(/^\/__checklist\/(\d+)$/))) {
    return sendJson(response, 200, runs.get(Number(match[1])).checklist)
  }
  if (request.method === 'GET' && (match = path.match(/^\/__document_ids\/(\d+)$/))) {
    return sendJson(response, 200, runs.get(Number(match[1])).documentIds)
  }
  if (request.method === 'POST' && path === '/__slow') {
    const run = newRun(nextLiveId++, url.searchParams.get('name'), false)
    run.slow = { batches: Number(url.searchParams.get('batches')), gap: Number(url.searchParams.get('gap_ms')) }
    return sendJson(response, 200, { id: run.id })
  }
  // 以下都要登录：没登录 401（前端跳登录页）
  const user = currentUser(request)
  if (!user && (path === '/auth/me' || ['/runs', '/documents', '/research'].some((p) => path.startsWith(p)))) {
    return sendJson(response, 401, { detail: '请先登录' })
  }
  if (request.method === 'GET' && path === '/documents/7/file') {
    response.writeHead(200, { 'Content-Type': 'application/pdf', 'Content-Length': PDF.length })
    return response.end(PDF)
  }
  if (request.method === 'GET' && path === '/documents') {
    return sendJson(response, 200, [
      ...DOCUMENTS, ...uploads.filter((file) => file.owner === user).map(uploadOut)])
  }
  if (request.method === 'POST' && path === '/documents') {
    const chunks = []
    for await (const chunk of request) {
      chunks.push(chunk)
    }
    const filename = /filename="([^"]*)"/.exec(Buffer.concat(chunks).toString('utf8'))[1]
    if (!filename.endsWith('.pdf')) {
      return sendJson(response, 422, { detail: '只能上传 PDF 文件' })
    }
    const file = { owner: user, id: nextUploadId++, title: filename.slice(0, -4), at: Date.now() }
    uploads.push(file)
    return sendJson(response, 202, { id: file.id })
  }
  if (request.method === 'DELETE' && (match = path.match(/^\/documents\/(\d+)$/))) {
    uploads.splice(uploads.findIndex((file) => file.id === Number(match[1])), 1)
    response.writeHead(204)
    return response.end()
  }
  if (request.method === 'GET' && path === '/research/checklist') {
    return sendJson(response, 200, TEMPLATE.map((name, i) => ({ name, default: i < 6 })))
  }
  if (request.method === 'GET' && path === '/auth/me') {
    return sendJson(response, 200, meOf(user))
  }
  if (request.method === 'GET' && path === '/runs') {
    const mine = [...runs.values()].filter((run) => run.owner === user && run.conversation === run.id)
    const list = mine.sort((a, b) => b.id - a.id).map((run) => {
      const detail = detailOf(run)
      return {
        id: run.id, kind: detail.kind, question: detail.question, title: detail.title,
        status: detail.rounds.at(-1).status, created_at: detail.created_at,
      }
    })
    return sendJson(response, 200, list)
  }
  if (request.method === 'POST' && path === '/runs') {
    const { question, kind = 'qa', conversation_id: conversation, document_ids: documentIds } = await readBody(request)
    // 深度调研只录了一次，问什么都放它
    const name = kind === 'research'
      ? 'research'
      : [...fixtures.keys()].find((key) => fixtures.get(key).detail.question === question)
    if (!name) {
      return sendJson(response, 422, { detail: '假 API 没有录过这个问题' })
    }
    const idemKey = request.headers['idempotency-key']
    if (typeof idemKey === 'string' && idemKey) {
      const existing = idempotency.get(`${user}:${idemKey}`)
      if (existing) {
        if (existing.question !== question) {
          return sendJson(response, 409, { detail: '同一个 Idempotency-Key 已用于提交另一道题' })
        }
        return sendJson(response, 202, { run_id: existing.runId })
      }
    }
    if (conversation !== undefined && roundsOf(runs.get(conversation)).at(-1).running) {
      return sendJson(response, 409, { detail: '上一轮还没有结束，请等它完成再追问' })
    }
    if (!checkQuota(response, user)) {
      return
    }
    recordSubmission(user)
    const run = newRun(nextLiveId++, name, true, user, conversation)
    if (typeof idemKey === 'string' && idemKey) {
      idempotency.set(`${user}:${idemKey}`, { question, runId: run.id })
    }
    run.documentIds = documentIds ?? null
    run.played = 1
    void play(run, run.segments[0])
    return sendJson(response, 202, { run_id: run.id })
  }
  if ((match = path.match(/^\/runs\/(\d+)(\/regenerate|\/cancel|\/checklist|\/events)?$/))) {
    const run = runs.get(Number(match[1]))
    if (!run || run.owner !== user) {
      return sendJson(response, 404, { detail: 'run 不存在' }) // 别人的题和不存在一样
    }
    if (request.method === 'GET' && !match[2]) {
      const includeSteps = url.searchParams.get('include_steps') !== 'false'
      return sendJson(response, 200, detailOf(run, includeSteps))
    }
    if (request.method === 'POST' && match[2] === '/cancel') {
      const body = await readBody(request)
      if (!run.running || run.played === 0) {
        return sendJson(response, 200, { status: detailOf(run).status, cancelled: false })
      }
      const currentSegment = run.segments[run.played - 1]
      const queuedEvent = currentSegment[0]
      const latestQueued = queuedEvent.data
      const targetNo = body.attempt_no
      const matchesTarget =
        targetNo == null ||
        latestQueued.attempt_no === targetNo ||
        (latestQueued.attempt_no === targetNo + 1 && latestQueued.trigger === 'retry')
      if (!matchesTarget) {
        return sendJson(response, 200, { status: detailOf(run).status, cancelled: false })
      }
      run.playToken += 1
      // 若提交后 250ms 内极快点停止、attempt_queued 还未发到队列，先补齐它再把 running 置 false 发取消事件
      const hasQueued = run.published.some(
        (e) => e.type === 'attempt_queued' && e.data.attempt_id === latestQueued.attempt_id,
      )
      if (!hasQueued) {
        const qSeq = Math.max(queuedEvent.seq, (run.published.at(-1)?.seq ?? 0) + 1)
        const qEv = qSeq === queuedEvent.seq ? queuedEvent : { ...queuedEvent, seq: qSeq }
        run.published.push(qEv)
        broadcast(run, qEv)
      }
      run.running = false
      const seq = (run.published.at(-1)?.seq ?? 0) + 1
      const cancelEvent = { type: 'attempt_cancelled', seq, data: { attempt_id: latestQueued.attempt_id } }
      run.published.push(cancelEvent)
      broadcast(run, cancelEvent)
      return sendJson(response, 200, { status: 'cancelled', cancelled: true })
    }
    if (request.method === 'POST' && match[2] === '/checklist') {
      if (!run.confirm) {
        return sendJson(response, 409, { detail: '这份清单已经不能确认了，请刷新页面查看最新状态' })
      }
      run.checklist = await readBody(request)
      run.confirm()
      run.confirm = null
      response.writeHead(204)
      return response.end()
    }
    if (request.method === 'POST' && match[2] === '/regenerate') {
      if (run.running) {
        return sendJson(response, 409, { detail: '这道题还在执行中' })
      }
      if (!checkQuota(response, user)) {
        return
      }
      if (!run.live || run.played >= run.segments.length) {
        return sendJson(response, 409, { detail: '假 API 没有录过更多的执行' })
      }
      recordSubmission(user)
      run.played += 1
      void play(run, run.segments[run.played - 1])
      return sendJson(response, 202, { attempt_no: run.played })
    }
    if (request.method === 'GET' && match[2] === '/events') {
      run.eventRequests.push({
        after: url.searchParams.get('after'),
        lastEventId: request.headers['last-event-id'] ?? null,
      })
      if (Date.now() < run.downUntil) {
        return sendJson(response, 502, { detail: 'API 重启中' })
      }
      const after = Math.max(Number(url.searchParams.get('after') ?? 0), Number(request.headers['last-event-id'] ?? 0))
      return stream(request, response, run, after)
    }
  }
  sendJson(response, 404, { detail: 'not found' })
})

server.listen(PORT, '127.0.0.1', () => console.log(`假 API：http://127.0.0.1:${PORT}，${fixtures.size} 份固定数据`))
