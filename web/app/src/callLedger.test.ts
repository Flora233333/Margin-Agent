import { describe, expect, test } from 'vitest'
import type { LLMCallOut } from './api'
import {
  findWriteNoteCallIds,
  formatCallMs,
  formatCallStage,
  formatCallStatus,
  formatCallTokens,
  formatTokenSummary,
  summarizeCallTokens,
  WRITE_NOTE_BADGE,
} from './callLedger'

function makeCall(overrides: Partial<LLMCallOut> = {}): LLMCallOut {
  return {
    id: 1,
    item_no: 0,
    lease_epoch: 1,
    taken_over: false,
    purpose: 'harness',
    step_no: 0,
    turn_retry: 0,
    http_retry: 0,
    model: 'DeepSeek',
    started_at: '2026-12-12T10:00:00Z',
    wait_ms: 0,
    first_token_ms: 320,
    duration_ms: 1450,
    prompt_tokens: 1200,
    completion_tokens: 180,
    status: 'ok',
    ...overrides,
  }
}

describe('CallLedger Token 汇总', () => {
  test('全部调用都有 usage 时直接展示总输入输出 Token，不加冗余笔数括号', () => {
    const calls = [
      makeCall({ id: 1, purpose: 'understand', prompt_tokens: 210, completion_tokens: 45 }),
      makeCall({ id: 2, purpose: 'harness', prompt_tokens: 1800, completion_tokens: 320 }),
    ]
    expect(summarizeCallTokens(calls)).toEqual({
      prompt: 2010,
      completion: 365,
      withUsage: 2,
      totalCalls: 2,
    })
    expect(formatTokenSummary(calls)).toBe('Token 2,010 入 / 365 出')
  })

  test('存在断流或报错未返回 usage（null）的调用时，标注已覆盖笔数，不把 null 静默当 0', () => {
    const calls = [
      makeCall({ id: 1, prompt_tokens: 1200, completion_tokens: 100 }),
      makeCall({ id: 2, prompt_tokens: null, completion_tokens: null, status: 'LLMIncompleteStream' }),
      makeCall({ id: 3, prompt_tokens: 1300, completion_tokens: 200, turn_retry: 1 }),
    ]
    expect(formatTokenSummary(calls)).toBe('Token 2,500 入 / 300 出（2/3 笔）')
  })

  test('旧历史题无调用记录或全部调用都未拿到 usage 时返回 null，不在账目行显示假 0', () => {
    expect(formatTokenSummary([])).toBeNull()
    expect(
      formatTokenSummary([
        makeCall({ prompt_tokens: null, completion_tokens: null, status: 'llm_http_502' }),
      ]),
    ).toBeNull()
  })
})

describe('CallLedger 单行格式化', () => {
  test('阶段名称与单轮重做、HTTP 退避重试、中断后接手的角标对齐后端字段', () => {
    expect(formatCallStage(makeCall({ purpose: 'understand', step_no: null }))).toEqual({
      label: '理解题目',
      badges: [],
    })
    expect(formatCallStage(makeCall({ purpose: 'compose', step_no: null }))).toEqual({
      label: '撰写回答',
      badges: [],
    })
    expect(
      formatCallStage(
        makeCall({
          purpose: 'harness',
          step_no: 3,
          turn_retry: 1,
          http_retry: 2,
          lease_epoch: 2,
          taken_over: true,
        }),
      ),
    ).toEqual({
      label: '第 3 轮',
      badges: ['单轮重做', '重试 #2', '中断后接着跑'],
    })
    // 深度调研确认清单后正常地再领一次，不是中断
    expect(formatCallStage(makeCall({ item_no: 1, lease_epoch: 2 }))).toEqual({
      label: '第 1 项 · 第 0 轮',
      badges: [],
    })
  })

  test('写笔记压缩步骤仅在最终成功的主循环调用上标识 Write Note，不误标前置失败重试行', () => {
    const calls = [
      makeCall({ id: 10, purpose: 'harness', step_no: 13, status: 'RemoteProtocolError' }),
      makeCall({ id: 11, purpose: 'harness', step_no: 13, http_retry: 1, status: 'ok' }),
      makeCall({ id: 12, purpose: 'harness', step_no: 14, status: 'ok' }),
    ]
    const steps = [
      { step_no: 13, tool_name: 'write_note', result: { ok: true, data: { revision: 1 } } },
      { step_no: 14, tool_name: 'write_note', result: { ok: false, error: 'bad_args' } },
    ]
    const noteIds = findWriteNoteCallIds(calls, steps)
    expect([...noteIds]).toEqual([11])
    expect(formatCallStage(calls[0], { wroteNote: noteIds.has(calls[0].id) }).badges).toEqual([])
    expect(formatCallStage(calls[1], { wroteNote: noteIds.has(calls[1].id) })).toEqual({
      label: '第 13 轮',
      badges: [WRITE_NOTE_BADGE, '重试 #1'],
    })
  })

  test('耗时、空值与错误状态码格式化可读', () => {
    expect(formatCallMs(null)).toBe('—')
    expect(formatCallMs(0)).toBe('0 ms')
    expect(formatCallMs(428)).toBe('428 ms')
    expect(formatCallMs(1540)).toBe('1.54 s')
    expect(formatCallTokens(makeCall({ prompt_tokens: null, completion_tokens: null }))).toBe('—')
    expect(formatCallTokens(makeCall({ prompt_tokens: 3400, completion_tokens: 215 }))).toBe('3,400 / 215')
    expect(formatCallStatus('ok')).toEqual({ text: '正常', ok: true })
    expect(formatCallStatus('llm_http_429')).toEqual({ text: 'HTTP 429', ok: false })
    expect(formatCallStatus('LLMIncompleteStream')).toEqual({ text: '流中断', ok: false })
    expect(formatCallStatus('LLMTimeout')).toEqual({ text: '调用超时', ok: false })
    expect(formatCallStatus('LLMCallAborted')).toEqual({ text: '已中止', ok: false })
  })
})

test('深度调研：几项的轮次各自从 0 数起，笔记角标不能标到别的项上', () => {
  const calls = [makeCall({ id: 1, item_no: 1, step_no: 3 }), makeCall({ id: 2, item_no: 2, step_no: 3 })]
  const note = { item_no: 2, step_no: 3, turn: 3, tool_name: 'write_note', result: { ok: true } }
  expect([...findWriteNoteCallIds(calls, [note])]).toEqual([2])
  expect(formatCallStage(calls[1]).label).toBe('第 2 项 · 第 3 轮')
})
