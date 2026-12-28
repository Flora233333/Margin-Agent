/*
 * 时间线：把 SSE 收到的事件，一条条合并成页面要显示的状态。纯函数，不碰浏览器，单元测试直接测（timeline.test.ts）。
 *
 * 两层事件（PLAN §5.4，后端见 live.py）：
 *   持久事件  attempt_queued / attempt_started / run_understood / step / answer_written /
 *             attempt_finished / attempt_failed，带递增的 seq，断线重连、刷新页面时服务端从断点补发；
 *             深度调研另有 checklist_proposed / attempt_waiting / checklist_confirmed / item_started / item_finished；
 *   实时片段  delta：模型逐字输出的思考和回答正文，不带 seq、不补发，只为“看着它在想、在写”。
 *
 * 三条规则：
 *   1. 持久事件按 seq 去重：seq 不大于已收到的最后一个，直接忽略（重连时服务端可能补发重叠的部分）。
 *   2. 实时片段只认当前执行：片段带 (attempt_id, epoch)，必须和最近一次 attempt_started 的一致，
 *      否则是旧执行（重新生成之前的、或被接管的）还在路上的片段，丢掉。
 *   3. 某一轮的 step 事件到了，这一轮的实时片段整体换成 step 里的完整思考；之后再到的同一轮片段丢掉。
 *      回答正文同理：answer_written 到了，逐字拼起来的正文换成校验后的（后端可能删掉了不存在的 [n]）。
 */

// waiting：深度调研的清单列好了，等用户确认
export type AttemptStatus = 'queued' | 'running' | 'waiting' | 'completed' | 'failed' | 'cancelled'

export interface StepEvent {
  attempt_id: number
  item_no?: number // 深度调研的第几项；0 或没有 = 主流程
  step_no: number // 这一项里的第几次工具调用
  turn?: number // 来自第几轮模型调用；2026-12 以前的事件没有这一项，那时步骤号就是轮次
  tool_name: string
  arguments: string
  result: Record<string, unknown>
  reasoning: string | null
  citation_no: number | null // 通过校验的引用的编号，由后端编（src/margin/citations.py）；其他步骤为 null
}

export interface Delta {
  attempt_id: number
  epoch: number
  turn: number
  retry?: number // 单轮超时原地重做序号（0 = 首次，1 = 重做 1 次，M4-1）：换号时丢弃本轮旧半截思考
  // answer：Harness 结束后撰写的回答正文（compose.py）；waiting：排队等模型并发名额超过 2 秒（M3b-2）
  kind: 'reasoning' | 'content' | 'answer' | 'waiting'
  text: string
}

/** 理解题目的结果（src/margin/understand.py） */
export interface Understood {
  title: string
  label: string | null
  answer_format: string
  research?: boolean // 这个问题更适合做深度调研：页面问一句，用户点了才启动
}

/** 撰写的回答，后端校验过：text 里的 [n] 都有对应的来源；失败时只有 error，页面退回短答案 + 依据 */
export interface Written {
  text?: string
  citations?: number[]
  unverified?: string[] // 在问题、原文、计算、提交的答案里都找不到的数字
  error?: string
  // 下面两个只有深度调研有（src/margin/research/review.py）
  review?: { rounds: number; changed: number; failed: boolean } // 审了几轮、改了几句、审核模型是不是没给出结果
  to_confirm?: ToConfirm[]
}

/** 系统定不下来、请用户自己核对的一处 */
export interface ToConfirm {
  kind: 'conflict' | 'scan' | 'dispute' // 原文有两个数；数字来自看不清的扫描页；审核和写稿没谈拢
  problem: string
  basis: number[] // 相关的引用编号
  text?: string // dispute：初稿里的哪一句
  answer?: string // dispute：写稿模型不同意的理由
}

// ---- 深度调研

export interface DocumentRef {
  id: number
  title: string
}

export interface ChecklistItem {
  name: string
  question?: string // 用户自己加的，长的话完整的一句在这里，name 是前 30 个字
  metrics?: string[] // 模型自己写的，要找哪几个指标
}

/** 系统列出来的清单 */
export interface Checklist {
  title: string
  proposed: ChecklistItem[]
  documents: DocumentRef[] // 建议查的
  candidates: DocumentRef[] // 按问题搜到的，最多 8 份
}

/** 用户确认的内容：第 1 项的编号是 1 */
export interface Confirmed {
  attempt_id: number // 在哪次执行里确认的
  items: ChecklistItem[]
  document_ids: number[]
}

/** 一项查到哪儿了 */
export interface ItemProgress {
  running: boolean
  round: number // 0 第一次查，1 补查缺的，2 审核时要求的补查
  evidence: number // 核对通过的证据有几条
  missing: string[]
  violation: string | null // 不是正常查完的，是什么原因
}

interface ItemFinished extends Omit<ItemProgress, 'running'> {
  attempt_id: number
  item_no: number
}

export type StreamEvent =
  | { type: 'checklist_proposed'; seq: number; data: { attempt_id: number; checklist: Checklist } }
  | { type: 'attempt_waiting'; seq: number; data: { attempt_id: number } }
  | { type: 'checklist_confirmed'; seq: number; data: Confirmed }
  | { type: 'item_started'; seq: number; data: { attempt_id: number; item_no: number; round: number } }
  | { type: 'item_finished'; seq: number; data: ItemFinished }
  | {
      type: 'attempt_queued'
      seq: number
      data: { attempt_id: number; attempt_no: number; trigger: string; model?: string }
    }
  | { type: 'attempt_started'; seq: number; data: { attempt_id: number; epoch: number } }
  | { type: 'run_understood'; seq: number; data: Understood }
  | { type: 'step'; seq: number; data: StepEvent }
  | { type: 'answer_written'; seq: number; data: { attempt_id: number } & Written }
  | {
      type: 'attempt_finished'
      seq: number
      data: { attempt_id: number; final: Record<string, unknown> | null; violation: string | null }
    }
  | {
      type: 'attempt_failed'
      seq: number
      data: { attempt_id: number; error: string; will_retry?: boolean }
    }
  | { type: 'attempt_cancelled'; seq: number; data: { attempt_id: number; error?: string } }
  | { type: 'delta'; data: Delta }
  | { type: 'caught_up' }

/** 正在输出、还没有对应 step 事件的那一轮 */
export interface LiveTurn {
  turn: number
  retry: number
  reasoning: string
  content: string
}

export interface Attempt {
  id: number
  no: number
  trigger: string
  model?: string
  status: AttemptStatus
  willRetry: boolean // 本次失败是否已在同事务排入第 2 层自动重试（为 true 时即使中间断网也不提前关 SSE）
  steps: StepEvent[]
  items: Record<number, ItemProgress> // 深度调研每一项的进度，按编号
  live: LiveTurn | null
  waiting: boolean // 正在排队等模型名额（超过 2 秒置 true；收到实际输出或重连 caught_up 时清零）
  understood: Understood | null // 这次执行里理解了题目（只有第一次执行有；重新生成沿用标题）
  answer: string // 正在逐字输出的回答正文；answer_written 到了清空
  written: Written | null
  final: Record<string, unknown> | null
  violation: string | null
  error: string | null
}

export interface Timeline {
  lastSeq: number // 已收到的最后一个持久事件的 seq，重连时从它之后补发
  attempts: Attempt[]
  current: { attemptId: number; epoch: number } | null // 最近一次 attempt_started
  // 清单跟着题走，不跟着某次执行走：确认过的，重新生成时直接沿用，不再发这两个事件
  checklist: Checklist | null
  confirmed: Confirmed | null
}

export const EMPTY_TIMELINE: Timeline = {
  lastSeq: 0, attempts: [], current: null, checklist: null, confirmed: null,
}

function updateAttempt(timeline: Timeline, id: number, change: (a: Attempt) => Attempt): Timeline {
  let changed = false
  const attempts = timeline.attempts.map((a) => {
    if (a.id !== id) return a
    const next = change(a)
    if (next !== a) changed = true
    return next
  })
  return changed ? { ...timeline, attempts } : timeline
}

/** 这一步来自第几轮模型调用（实时片段、调用账目都按轮次编号） */
export function turnOf(step: Pick<StepEvent, 'step_no' | 'turn'>): number {
  return step.turn ?? step.step_no
}

/** 放进步骤列表：同一个步骤再来一次就替换（worker 崩溃后重做了这一步，结果和上次不同）。每一项的步骤各自从 0 编号 */
function putStep(steps: StepEvent[], step: StepEvent): StepEvent[] {
  const same = (s: StepEvent) => s.step_no === step.step_no && (s.item_no ?? 0) === (step.item_no ?? 0)
  return steps.some(same) ? steps.map((s) => (same(s) ? step : s)) : [...steps, step]
}

function applyDelta(timeline: Timeline, delta: Delta): Timeline {
  const { current } = timeline
  if (current?.attemptId !== delta.attempt_id || current.epoch !== delta.epoch) {
    return timeline // 规则 2：不是当前执行的片段
  }
  return updateAttempt(timeline, delta.attempt_id, (a) => {
    if (delta.kind === 'waiting') {
      const nextWaiting = delta.text !== ''
      return a.status === 'running' && a.waiting !== nextWaiting ? { ...a, waiting: nextWaiting } : a
    }
    if (delta.kind === 'answer') {
      return a.status === 'running' && !a.written
        ? { ...a, waiting: false, answer: a.answer + delta.text }
        : a
    }
    const lastStep = a.steps.at(-1)
    if (a.status !== 'running' || (lastStep && delta.turn <= turnOf(lastStep))) {
      return a // 规则 3：这一轮已经有完整的 step 了，迟到的片段不再显示
    }
    const retry = delta.retry ?? 0
    if (a.live && a.live.turn === delta.turn && retry < a.live.retry) {
      return a // 同一轮已进入超时重做（retry=1），迟到的首次半截片段直接丢弃
    }
    // 新的一轮开始、或同一轮超时进入 retry=1 重做：旧片段整体丢弃，不把两次半截思考拼在一起
    const live =
      a.live?.turn === delta.turn && a.live.retry === retry
        ? a.live
        : { turn: delta.turn, retry, reasoning: '', content: '' }
    const kind = delta.kind as 'reasoning' | 'content'
    return { ...a, waiting: false, live: { ...live, [kind]: live[kind] + delta.text } }
  })
}

export function applyEvent(timeline: Timeline, event: StreamEvent): Timeline {
  if (event.type === 'delta') {
    return applyDelta(timeline, event.data)
  }
  if (event.type === 'caught_up') {
    // 断线期间可能漏收了实时片段（pub/sub 不补发）：补发结束时复位临时 waiting 与断线前的半截思考，
    // 若当前仍在排队或输出，新连接上紧接着到达的片段会继续显示
    const attemptId = timeline.current?.attemptId ?? -1
    return updateAttempt(timeline, attemptId, (a) =>
      a.waiting || a.live ? { ...a, waiting: false, live: null } : a,
    )
  }
  if (event.seq <= timeline.lastSeq) {
    return timeline // 规则 1：重复的持久事件
  }
  const next = { ...timeline, lastSeq: event.seq }
  switch (event.type) {
    case 'attempt_queued': {
      const { attempt_id, attempt_no, trigger, model } = event.data
      const attempt: Attempt = {
        id: attempt_id,
        no: attempt_no,
        trigger,
        model,
        status: 'queued',
        willRetry: false,
        steps: [],
        items: {},
        live: null,
        waiting: false,
        understood: null,
        answer: '',
        written: null,
        final: null,
        violation: null,
        error: null,
      }
      return { ...next, attempts: [...timeline.attempts, attempt] }
    }
    case 'attempt_started': {
      const { attempt_id, epoch } = event.data
      // 新 worker 从断点接管同一 attempt 时，保留已落库的 steps 与标题，只清掉旧 worker 未落库的半截思考与半截回答
      return updateAttempt(
        { ...next, current: { attemptId: attempt_id, epoch } },
        attempt_id,
        (a) => ({ ...a, status: 'running', live: null, waiting: false, answer: '' }),
      )
    }
    case 'run_understood': {
      // 持久事件里没有 attempt_id：理解题目发生在当时正在执行的那一次
      const attemptId = timeline.current?.attemptId ?? -1
      return updateAttempt(next, attemptId, (a) => ({ ...a, understood: event.data }))
    }
    case 'checklist_proposed':
      return { ...next, checklist: event.data.checklist }
    case 'attempt_waiting':
      return updateAttempt(next, event.data.attempt_id, (a) => ({ ...a, status: 'waiting' }))
    case 'checklist_confirmed': {
      const confirmed = event.data
      return updateAttempt({ ...next, confirmed }, confirmed.attempt_id, (a) => ({ ...a, status: 'queued' }))
    }
    case 'item_started': {
      const { attempt_id, item_no, round } = event.data
      return updateAttempt(next, attempt_id, (a) => {
        const before = a.items[item_no] ?? { evidence: 0, missing: [], violation: null }
        return { ...a, items: { ...a.items, [item_no]: { ...before, round, running: true } } }
      })
    }
    case 'item_finished': {
      const { attempt_id, item_no, round, evidence, missing, violation } = event.data
      return updateAttempt(next, attempt_id, (a) => ({
        ...a,
        items: {
          ...a.items,
          // 补查只交新找到的证据，和前面的加在一起；还缺什么以补查之后的为准。
          // 审核时要求的补查（round 2）找的不是清单里的指标，不影响这一项还缺什么
          [item_no]: {
            running: false, round,
            ...(round === 2 ? { missing: a.items[item_no].missing, violation: a.items[item_no].violation }
              : { missing, violation }),
            evidence: evidence + (round > 0 ? a.items[item_no].evidence : 0),
          },
        },
      }))
    }
    case 'answer_written': {
      const { attempt_id, ...written } = event.data
      return updateAttempt(next, attempt_id, (a) => ({ ...a, written, answer: '', waiting: false }))
    }
    case 'step': {
      const step = event.data
      return updateAttempt(next, step.attempt_id, (a) => ({
        ...a,
        steps: putStep(a.steps, step),
        live: a.live && a.live.turn > turnOf(step) ? a.live : null,
        waiting: false,
      }))
    }
    case 'attempt_finished': {
      const { attempt_id, final, violation } = event.data
      return updateAttempt(next, attempt_id, (a) => ({
        ...a, status: 'completed', final, violation, live: null, waiting: false,
      }))
    }
    case 'attempt_failed': {
      const { attempt_id, error, will_retry } = event.data
      return updateAttempt(next, attempt_id, (a) => ({
        ...a,
        status: 'failed',
        error,
        willRetry: Boolean(will_retry),
        live: null,
        waiting: false,
      }))
    }
    case 'attempt_cancelled': {
      const { attempt_id, error } = event.data
      return updateAttempt(next, attempt_id, (a) => ({
        ...a,
        status: 'cancelled',
        error: error ?? null,
        willRetry: false,
        live: null,
        waiting: false,
        answer: '',
      }))
    }
  }
}

/** 题目的理解结果：在哪次执行里得到的都一样（只有一次） */
export function understoodOf(timeline: Timeline): Understood | null {
  return timeline.attempts.find((a) => a.understood)?.understood ?? null
}

/** 最近一次执行已经彻底落定（若失败但标了 willRetry，说明紧接着还有自动重试事件，保持连接继续收） */
export function isSettled(timeline: Timeline): boolean {
  const latest = timeline.attempts.at(-1)
  if (!latest) return false
  if (latest.status === 'completed' || latest.status === 'cancelled') return true
  if (latest.status === 'failed') return !latest.willRetry
  return false
}

/** Harness 已经交了答案或放弃作答：之后就是撰写回答 */
export function hasEndedHarness(attempt: Attempt): boolean {
  const last = attempt.steps.at(-1)
  return !!last && (last.tool_name === 'finalize' || last.tool_name === 'escalate') && last.result.ok === true
}

/** 单人同时在途提问上限（与后端 settings.user_max_active_runs 默认值一致） */
export const USER_ACTIVE_LIMIT = 3

/** 过程区折叠栏标题（不暴露 worker 等后台术语；个人同时满 3 题时明确提示个人上限） */
export function workLabel(attempt: Attempt, atUserLimit = false): string {
  const n = attempt.steps.length
  switch (attempt.status) {
    case 'queued':
      return atUserLimit
        ? `排队中 · 已达同时 ${USER_ACTIVE_LIMIT} 题上限，完成后自动开始`
        : '排队中，即将开始…'
    case 'waiting':
      return '清单列好了，等你确认'
    case 'running':
      if (attempt.live && (attempt.live.reasoning || attempt.live.content)) {
        return `正在思考 · 已完成 ${n} 步`
      }
      // 放在撰写回答判断前面：compose 调模型前若在等名额且尚未吐出首个字，优先如实显示在等模型
      if (attempt.waiting && attempt.answer === '' && !attempt.written) {
        return n === 0 ? '排队等模型…' : `排队等模型 · 已完成 ${n} 步`
      }
      if (hasEndedHarness(attempt)) {
        return `正在撰写回答 · 已完成 ${n} 步`
      }
      // worker 领取后先加载语料（约 2 秒，索引缓存丢了要重建约 100 秒，M1.6 起挪到领取之后），
      // 这段时间既没有步骤、也没有思考片段，说“已完成 0 步”像是卡住了
      return n === 0 ? '正在准备资料…' : `正在执行 · 已完成 ${n} 步`
    case 'completed':
      return `思考与检索 · ${n} 步`
    case 'failed':
      return `思考与检索 · ${n} 步 · 未完成`
    case 'cancelled':
      return `思考与检索 · ${n} 步 · 已取消`
  }
}

/** 这一项还要接着查：正在查；或者第一次查完有缺的，马上要补查（额度用完的不补，同后端 missing_jobs） */
function isPending(item: ItemProgress): boolean {
  return item.running || (item.round === 0 && item.missing.length > 0 && item.violation !== 'out_of_budget')
}

/** 深度调研：每一项都查完了（补查也做完了），正在写初稿 */
export function isDrafting(attempt: Attempt, itemCount: number): boolean {
  const items = Object.values(attempt.items)
  return attempt.status === 'running' && itemCount > 0 && items.length === itemCount && !items.some(isPending) &&
    reviewSteps(attempt).length === 0 && !hasDraft(attempt)
}

/** 初稿写完了（审核时还会改） */
export function hasDraft(attempt: Attempt): boolean {
  return attempt.steps.some((step) => step.tool_name === 'draft')
}

/** 审核的过程：一轮审核（review）、处理意见（reply）交替 */
export function reviewSteps(attempt: Attempt): StepEvent[] {
  return attempt.steps.filter((step) => step.tool_name === 'review' || step.tool_name === 'reply')
}

/** 初稿写完以后正在做什么；不在这个阶段返回 null */
export function reviewStage(attempt: Attempt): string | null {
  if (attempt.status !== 'running' || !hasDraft(attempt)) {
    return null
  }
  if (Object.values(attempt.items).some((item) => item.running)) {
    return '正在按审核意见补查…'
  }
  const last = reviewSteps(attempt).at(-1)
  const { issues = [], replies = [] } = (last?.result.data ?? {}) as { issues?: unknown[]; replies?: { action: string }[] }
  // 有意见，或者刚补查回来：轮到写稿模型处理；否则轮到审核
  return issues.length > 0 || replies.some((reply) => reply.action === 'search') ? '正在按审核意见修改…' : '正在审核初稿…'
}

/** 深度调研的过程区标题。itemCount：清单确认了几项，0 = 还没确认 */
export function researchLabel(attempt: Attempt, itemCount: number, atUserLimit = false): string {
  if (attempt.status === 'completed') {
    return `深度调研 · ${itemCount} 项 · ${attempt.steps.length} 步`
  }
  if (attempt.status !== 'running') {
    return workLabel(attempt, atUserLimit)
  }
  if (itemCount === 0) {
    return '正在列清单…'
  }
  const stage = reviewStage(attempt)
  if (stage) {
    return stage
  }
  if (isDrafting(attempt, itemCount)) {
    return '正在写初稿…'
  }
  const items = Object.values(attempt.items)
  if (items.length === itemCount && !items.some((i) => i.running && i.round === 0)) {
    return '正在补查没找到的内容…'
  }
  return `正在查资料 · ${items.filter((i) => !i.running).length} / ${itemCount} 项`
}
