import { describe, expect, test } from 'vitest'
import {
  applyEvent, EMPTY_TIMELINE, isSettled, researchLabel, type StreamEvent, type Timeline, understoodOf, workLabel,
} from './timeline'

function play(events: StreamEvent[], from: Timeline = EMPTY_TIMELINE): Timeline {
  return events.reduce(applyEvent, from)
}

const queued = (seq: number, attempt_id: number, attempt_no = 1): StreamEvent => ({
  type: 'attempt_queued', seq, data: { attempt_id, attempt_no, trigger: attempt_no === 1 ? 'submit' : 'regenerate' },
})
const started = (seq: number, attempt_id: number, epoch = 1): StreamEvent => ({
  type: 'attempt_started', seq, data: { attempt_id, epoch },
})
const step = (seq: number, attempt_id: number, step_no: number, reasoning = `完整思考 ${step_no}`): StreamEvent => ({
  type: 'step', seq,
  data: { attempt_id, step_no, tool_name: 'search_docs', arguments: '{}', result: { ok: true }, reasoning, citation_no: null },
})
const delta = (attempt_id: number, epoch: number, turn: number, text: string, retry?: number): StreamEvent => ({
  type: 'delta', data: { attempt_id, epoch, turn, ...(retry !== undefined ? { retry } : {}), kind: 'reasoning', text },
})
const finished = (seq: number, attempt_id: number): StreamEvent => ({
  type: 'attempt_finished', seq, data: { attempt_id, final: { submitted: ['1'] }, violation: null },
})

describe('持久事件', () => {
  test('断线重连后服务端补发了重叠的事件，步骤不会重复显示', () => {
    const before = play([queued(1, 7), started(2, 7), step(3, 7, 0)])
    // 重连时起点算错或网络重放，3 又来了一次
    const after = play([step(3, 7, 0), step(4, 7, 1)], before)
    expect(after.attempts[0].steps.map((s) => s.step_no)).toEqual([0, 1])
    expect(after.lastSeq).toBe(4)
  })

  test('worker 崩溃后重做了一步、结果和上次不同：替换那一步，不多出一条', () => {
    const redone = step(5, 7, 1, '重做的那一次')
    const t = play([queued(1, 7), started(2, 7), step(3, 7, 0), step(4, 7, 1), redone])
    expect(t.attempts[0].steps.map((s) => s.reasoning)).toEqual(['完整思考 0', '重做的那一次'])
  })

  test('回放一道重新生成过的题：第一次执行结束后还有第二次，不能当成已结束而断开推流', () => {
    const replay = play([queued(1, 7), started(2, 7), finished(3, 7), queued(4, 8, 2)])
    expect(isSettled(replay)).toBe(false)
    expect(isSettled(play([started(5, 8), finished(6, 8)], replay))).toBe(true)
  })
})

describe('实时片段', () => {
  test('同一轮的片段拼接起来，逐字显示', () => {
    const t = play([queued(1, 7), started(2, 7), delta(7, 1, 0, '先找'), delta(7, 1, 0, '年报')])
    expect(t.attempts[0].live).toEqual({ turn: 0, retry: 0, reasoning: '先找年报', content: '' })
  })

  test('这一轮的 step 到了，片段换成完整思考；之后迟到的同一轮片段丢掉', () => {
    const t = play([
      queued(1, 7), started(2, 7), delta(7, 1, 0, '先找'),
      step(3, 7, 0, '先找年报。'), delta(7, 1, 0, '年报'),
    ])
    expect(t.attempts[0].live).toBeNull()
    expect(t.attempts[0].steps[0].reasoning).toBe('先找年报。')
  })

  test('有一轮没调用工具，步骤号比轮次小：下一轮的片段照常显示', () => {
    const late = step(3, 7, 0) as Extract<StreamEvent, { type: 'step' }>
    const t = play([
      queued(1, 7), started(2, 7), { ...late, data: { ...late.data, turn: 1 } },
      delta(7, 1, 1, '迟到的片段'), delta(7, 1, 2, '新一轮'),
    ])
    expect(t.attempts[0].live?.reasoning).toBe('新一轮')
  })

  test('重新生成后，旧执行还在路上的片段不显示', () => {
    const t = play([
      queued(1, 7), started(2, 7), finished(3, 7), queued(4, 8, 2), started(5, 8),
      delta(7, 1, 3, '旧执行的片段'),
    ])
    expect(t.attempts.every((a) => a.live === null)).toBe(true)
  })

  test('同一次执行被接管（epoch 变了），保留已完成步骤并清掉旧 worker 的半截思考、排队状态与半截回答', () => {
    // M4-2：租约过期后别的 worker 接管同一个 attempt，epoch 从 1 变成 2；
    // 包括旧 worker 崩溃在 compose 回答写到一半的场景，接管后新回答不和旧半截拼接
    const halfAnswer: StreamEvent = {
      type: 'delta',
      data: { attempt_id: 7, epoch: 1, turn: 1, kind: 'answer', text: '旧半截回答' },
    }
    const waiting: StreamEvent = {
      type: 'delta',
      data: { attempt_id: 7, epoch: 1, turn: 1, kind: 'waiting', text: '1' },
    }
    const t = play([
      queued(1, 7),
      started(2, 7, 1),
      step(3, 7, 0, '第 0 步完整思考'),
      delta(7, 1, 1, '旧半截思考'),
      halfAnswer,
      waiting,
      started(4, 7, 2),
      delta(7, 1, 1, '旧 worker 迟到片段'),
    ])
    expect(t.attempts[0].steps.map((s) => s.step_no)).toEqual([0])
    expect(t.attempts[0].live).toBeNull()
    expect(t.attempts[0].waiting).toBe(false)
    expect(t.attempts[0].answer).toBe('')
    expect(play([delta(7, 2, 1, '新 worker 续跑')], t).attempts[0].live?.reasoning).toBe('新 worker 续跑')
  })

  test('单轮超时原地重做（retry 0 -> 1）时丢弃旧半截思考，断线重连或迟到旧片段也不拼接', () => {
    const firstTry = play([
      queued(1, 7),
      started(2, 7, 1),
      step(3, 7, 0),
      step(4, 7, 1),
      delta(7, 1, 2, '半截卡住的', 0),
      delta(7, 1, 2, '思考…', 0),
    ])
    expect(firstTry.attempts[0].live?.reasoning).toBe('半截卡住的思考…')

    // 单轮重做刚启动（text=''、retry=1）还未拿到并发名额时：旧半截思考已被清空，正常显示“排队等模型…”
    const retryQueued = play(
      [
        delta(7, 1, 2, '', 1),
        { type: 'delta', data: { attempt_id: 7, epoch: 1, turn: 0, kind: 'waiting', text: '1' } },
      ],
      firstTry,
    )
    expect(workLabel(retryQueued.attempts[0])).toBe('排队等模型 · 已完成 2 步')

    // 即使浏览器在重做切换瞬间短暂断线、重连后直接收到 retry=1 的后续片段，也自动换新缓冲
    const retried = play([delta(7, 1, 2, '重做后的', 1), delta(7, 1, 2, '完整思考', 1)], firstTry)
    expect(retried.attempts[0].live).toEqual({
      turn: 2,
      retry: 1,
      reasoning: '重做后的完整思考',
      content: '',
    })

    // 乱序迟到的 retry=0 残余片段直接忽略，不会冲掉正在输出的 retry=1
    const afterStale = play([delta(7, 1, 2, '迟到旧片段', 0)], retried)
    expect(afterStale.attempts[0].live?.reasoning).toBe('重做后的完整思考')

    // SSE 断线重连收到 caught_up 时，断线前的孤儿半截思考一并清空，不留残片
    const afterReconnect = applyEvent(firstTry, { type: 'caught_up' })
    expect(afterReconnect.attempts[0].live).toBeNull()
  })
})

describe('理解题目与撰写回答（M2.5）', () => {
  const understood: StreamEvent = {
    type: 'run_understood', seq: 3, data: { title: '甲公司 2023 年营业收入', label: null, answer_format: 'num' },
  }
  const answer = (text: string): StreamEvent => ({ type: 'delta', data: { attempt_id: 7, epoch: 1, turn: 1, kind: 'answer', text } })

  test('重新生成后标题仍然来自第一次执行的理解结果', () => {
    const t = play([queued(1, 7), started(2, 7), understood, finished(4, 7), queued(5, 8, 2), started(6, 8)])
    expect(understoodOf(t)?.title).toBe('甲公司 2023 年营业收入')
    expect(t.attempts[1].understood).toBeNull()
  })

  test('回答正文逐字拼接，answer_written 到了换成校验后的文字；之后迟到的片段不再追加', () => {
    const writing = play([queued(1, 7), started(2, 7), step(3, 7, 0), answer('营业收入[1]'), answer('[3]。')])
    expect(writing.attempts[0].answer).toBe('营业收入[1][3]。')
    const written: StreamEvent = {
      type: 'answer_written', seq: 4, data: { attempt_id: 7, text: '营业收入[1]。', citations: [1], unverified: [] },
    }
    const t = play([written, answer('迟到')], writing)
    expect([t.attempts[0].answer, t.attempts[0].written?.text]).toEqual(['', '营业收入[1]。'])
  })
})

describe('排队等模型提示（M3b-2）', () => {
  const waiting = (text: string, epoch = 1): StreamEvent => ({
    type: 'delta', data: { attempt_id: 7, epoch, turn: 0, kind: 'waiting', text },
  })
  const finalizeStep: StreamEvent = {
    type: 'step', seq: 4,
    data: {
      attempt_id: 7, step_no: 1, tool_name: 'finalize', arguments: '{}',
      result: { ok: true }, reasoning: '交卷', citation_no: null,
    },
  }
  const answer = (text: string): StreamEvent => ({
    type: 'delta', data: { attempt_id: 7, epoch: 1, turn: 2, kind: 'answer', text },
  })

  test('第 0 步、普通步骤间、以及撰写回答拿到首个字前都能显示排队等模型，重复通知不触发新引用', () => {
    const t0 = play([queued(1, 7), started(2, 7), waiting('1')])
    expect(workLabel(t0.attempts[0])).toBe('排队等模型…')
    // 后端周期重发 waiting='1' 时状态没变，返回原 timeline 引用，不引起多余重绘
    expect(applyEvent(t0, waiting('1'))).toBe(t0)

    const t1 = play([delta(7, 1, 0, '开始思考')], t0)
    expect(t1.attempts[0].waiting).toBe(false)
    expect(workLabel(t1.attempts[0])).toBe('正在思考 · 已完成 0 步')

    // Harness 已 finalize 交卷，轮到 compose 抢模型名额：还没吐出第一个回答字前优先显示排队等模型
    const afterFinalize = play([step(3, 7, 0), finalizeStep, waiting('1')], t1)
    expect(workLabel(afterFinalize.attempts[0])).toBe('排队等模型 · 已完成 2 步')

    const writing = play([answer('营业收入')], afterFinalize)
    expect(writing.attempts[0].waiting).toBe(false)
    expect(workLabel(writing.attempts[0])).toBe('正在撰写回答 · 已完成 2 步')
  })

  test('SSE 断线重连漏收 waiting 清除片段时，caught_up 会自动复位，不会永久卡在排队等模型', () => {
    const stuck = play([queued(1, 7), started(2, 7), step(3, 7, 0), waiting('1')])
    expect(workLabel(stuck.attempts[0])).toBe('排队等模型 · 已完成 1 步')

    const reconnected = applyEvent(stuck, { type: 'caught_up' })
    expect(reconnected.attempts[0].waiting).toBe(false)
    expect(workLabel(reconnected.attempts[0])).toBe('正在执行 · 已完成 1 步')
  })

  test('派单排队提示不暴露 worker 术语，个人同时满 3 题时明确说明个人上限', () => {
    const t = play([queued(1, 7)])
    expect(workLabel(t.attempts[0])).toBe('排队中，即将开始…')
    expect(workLabel(t.attempts[0], true)).toBe('排队中 · 已达同时 3 题上限，完成后自动开始')
  })
})

describe('第 2 层整次自动重试（M4-4）', () => {
  test('收到 attempt_failed(will_retry=true) 后即使 SSE 恰好断线，isSettled 仍保持未结束以继续重连补齐重试事件', () => {
    const firstFailedWillRetry: StreamEvent = {
      type: 'attempt_failed',
      seq: 3,
      data: { attempt_id: 7, error: 'LLMTimeout', will_retry: true },
    }
    const midDisconnect = play([
      { type: 'attempt_queued', seq: 1, data: { attempt_id: 7, attempt_no: 1, trigger: 'submit', model: 'DeepSeek' } },
      started(2, 7, 1),
      firstFailedWillRetry,
    ])
    expect(midDisconnect.attempts[0].willRetry).toBe(true)
    // 关键：此时紧跟在同事务里的 attempt_queued(seq=4) 还没发到浏览器就断了网，绝不能误判已结束而关流
    expect(isSettled(midDisconnect)).toBe(false)

    // 重连后补齐第 2 次自动重试（切备用模型 GLM）并完成
    const afterRetry = play(
      [
        { type: 'attempt_queued', seq: 4, data: { attempt_id: 8, attempt_no: 2, trigger: 'retry', model: 'GLM' } },
        started(5, 8, 1),
        finished(6, 8),
      ],
      midDisconnect,
    )
    expect(afterRetry.attempts.map((a) => [a.no, a.trigger, a.model, a.status])).toEqual([
      [1, 'submit', 'DeepSeek', 'failed'],
      [2, 'retry', 'GLM', 'completed'],
    ])
    expect(isSettled(afterRetry)).toBe(true)

    // 对照：will_retry=false（配额已满、配置错或已是第 2 次重试）时，收到失败事件立即落定关流
    const terminalFail = play([
      queued(1, 9),
      started(2, 9, 1),
      { type: 'attempt_failed', seq: 3, data: { attempt_id: 9, error: 'llm_http_401', will_retry: false } },
    ])
    expect(isSettled(terminalFail)).toBe(true)
  })
})

describe('用户点击“停止”取消（M4-5）', () => {
  test('attempt_cancelled 清空在途思考、排队提示与半截回答，保留已完成步骤并标记已结束', () => {
    const cancelled = play([
      queued(1, 7),
      started(2, 7, 1),
      step(3, 7, 0, '第 0 步检索完成'),
      delta(7, 1, 1, '半截思考'),
      { type: 'delta', data: { attempt_id: 7, epoch: 1, turn: 2, kind: 'answer', text: '半截回答' } },
      { type: 'delta', data: { attempt_id: 7, epoch: 1, turn: 0, kind: 'waiting', text: '1' } },
      { type: 'attempt_cancelled', seq: 4, data: { attempt_id: 7 } },
    ])
    const attempt = cancelled.attempts[0]
    expect(attempt.status).toBe('cancelled')
    expect([attempt.live, attempt.waiting, attempt.answer]).toEqual([null, false, ''])
    expect(attempt.steps.map((s) => s.step_no)).toEqual([0])
    expect(isSettled(cancelled)).toBe(true)
    expect(workLabel(attempt)).toBe('思考与检索 · 1 步 · 已取消')
  })
})

describe('深度调研', () => {
  const checklist = { title: '初稿', proposed: [{ name: '偿债能力' }], documents: [{ id: 6, title: '说明书' }], candidates: [] }
  const waiting: StreamEvent[] = [
    queued(1, 7), started(2, 7),
    { type: 'checklist_proposed', seq: 3, data: { attempt_id: 7, checklist } },
    { type: 'attempt_waiting', seq: 4, data: { attempt_id: 7 } },
  ]
  const running: StreamEvent[] = [
    ...waiting,
    { type: 'checklist_confirmed', seq: 5, data: { attempt_id: 7, items: [{ name: '偿债能力' }, { name: '现金流' }], document_ids: [6] } },
    started(6, 7, 2),
    { type: 'item_started', seq: 7, data: { attempt_id: 7, item_no: 1, round: 0 } },
    { type: 'item_started', seq: 8, data: { attempt_id: 7, item_no: 2, round: 0 } },
  ]
  const done = (seq: number, item_no: number, round: number, evidence: number, missing: string[] = [], violation: string | null = null): StreamEvent => ({
    type: 'item_finished', seq, data: { attempt_id: 7, item_no, round, evidence, missing, violation },
  })

  test('等确认的时候不能当成已结束：断开推流的话，确认以后页面就再也不动了', () => {
    const t = play(waiting)
    expect(t.attempts[0].status).toBe('waiting')
    expect(isSettled(t)).toBe(false)
    expect(play(running).attempts[0].status).toBe('running')
  })

  test('几项同时查，步骤号各自从 0 开始：不同项的同号步骤不能互相覆盖', () => {
    const of = (seq: number, item_no: number): StreamEvent => {
      const e = step(seq, 7, 0) as Extract<StreamEvent, { type: 'step' }>
      return { ...e, data: { ...e.data, item_no } }
    }
    const t = play([...running, of(9, 1), of(10, 2)])
    expect(t.attempts[0].steps.map((s) => s.item_no)).toEqual([1, 2])
  })

  test('有没找到的指标也直接写初稿，标题不能停在“还在查”', () => {
    const first = play([...running, done(9, 1, 0, 4), done(10, 2, 0, 1, ['2023 年度'])])
    expect(researchLabel(play([...running, done(9, 1, 0, 4)]).attempts[0], 2)).toBe('正在查资料 · 1 / 2 项')
    expect(researchLabel(first.attempts[0], 2)).toBe('正在写初稿…')
  })

  test('以前的记录里有自动补查（round 1）：证据加在一起，还缺什么以补查之后的为准', () => {
    const t = play([...running, done(9, 1, 0, 4), done(10, 2, 0, 1, ['2023 年度']),
      { type: 'item_started', seq: 11, data: { attempt_id: 7, item_no: 2, round: 1 } }, done(12, 2, 1, 2)])
    expect(t.attempts[0].items[2]).toEqual({ running: false, round: 1, evidence: 3, missing: [], violation: null })
  })

  test('审核时的标题跟着走：审核 → 修改 → 补查 → 再改 → 再审；审核要求的补查不改变还缺什么', () => {
    const main = (seq: number, step_no: number, tool_name: string, data = {}): StreamEvent => {
      const e = step(seq, 7, step_no) as Extract<StreamEvent, { type: 'step' }>
      return { ...e, data: { ...e.data, item_no: 0, tool_name, result: { ok: true, data } } }
    }
    const events: StreamEvent[] = [
      done(9, 1, 0, 4), done(10, 2, 0, 1, ['2023 年度']), main(11, 1, 'draft'),
      main(12, 2, 'review', { issues: [{}] }),
      main(13, 3, 'reply', { replies: [{ action: 'search' }] }),
      { type: 'item_started', seq: 14, data: { attempt_id: 7, item_no: 2, round: 2 } },
      done(15, 2, 2, 2, [], 'max_turns'),
      main(16, 4, 'reply', { replies: [{ action: 'rewrite' }] }),
    ]
    const labels = [3, 4, 6, 7, 8].map((n) => researchLabel(play([...running, ...events.slice(0, n)]).attempts[0], 2))
    expect(labels).toEqual([
      '正在审核初稿…', '正在按审核意见修改…', '正在按审核意见补查…', '正在按审核意见修改…', '正在审核初稿…'])
    expect(play([...running, ...events]).attempts[0].items[2]).toMatchObject({
      evidence: 3, missing: ['2023 年度'], violation: null, recheckStopped: true })
  })

  test('重新生成时沿用确认过的清单：后端不再发清单事件，页面照样知道有哪几项', () => {
    const t = play([...running, finished(9, 7), queued(10, 8, 2), started(11, 8)])
    expect(t.confirmed?.items.map((i) => i.name)).toEqual(['偿债能力', '现金流'])
    expect(t.attempts[1].items).toEqual({})
  })
})
