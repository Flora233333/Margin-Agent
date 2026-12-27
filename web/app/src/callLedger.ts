/*
 * 模型调用账单的纯格式化与汇总函数（M5-5）。
 * 与组件文件拆开存放，既方便单测直接覆盖边界，又保持 Vite React Fast Refresh 零警告。
 */

import type { AttemptOut, LLMCallOut } from './api'
import { type StepEvent, turnOf } from './timeline'

export const WRITE_NOTE_BADGE = 'Write Note'

/** 一次执行从 worker 领取到结束用了多少秒；还没结束（或没取到时间）为 null */
export function secondsOf(attempt: AttemptOut | undefined): number | null {
  if (!attempt?.started_at || !attempt.finished_at) {
    return null
  }
  return (Date.parse(attempt.finished_at) - Date.parse(attempt.started_at)) / 1000
}

export interface TokenTotals {
  prompt: number
  completion: number
  withUsage: number
  totalCalls: number
}

/** 汇总当前执行已记录调用的输入 / 输出 Token；未拿到 usage 的失败调用（null）不充当 0 混算覆盖率 */
export function summarizeCallTokens(calls: LLMCallOut[]): TokenTotals {
  let prompt = 0
  let completion = 0
  let withUsage = 0
  for (const c of calls) {
    if (c.prompt_tokens !== null && c.completion_tokens !== null) {
      prompt += c.prompt_tokens
      completion += c.completion_tokens
      withUsage += 1
    }
  }
  return { prompt, completion, withUsage, totalCalls: calls.length }
}

/** 底部账目行的一句 Token 摘要；历史旧题或全部调用都未返回 usage 时不显示 */
export function formatTokenSummary(calls: LLMCallOut[]): string | null {
  const { prompt, completion, withUsage, totalCalls } = summarizeCallTokens(calls)
  if (withUsage === 0) {
    return null
  }
  const base = `Token ${prompt.toLocaleString('en-US')} 入 / ${completion.toLocaleString('en-US')} 出`
  return withUsage < totalCalls ? `${base}（${withUsage}/${totalCalls} 笔）` : base
}

/**
 * 找出实际触发了笔记压缩（write_note 成功）的那几笔模型调用 id。
 *
 * 账目里的 step_no 记的是第几轮模型调用，对应步骤的 turn。
 * 为什么按“同一轮最后一条成功（ok）的主循环调用”匹配，而不是只看轮次：
 *   同一轮在落库前可能先经历过 HTTP 429/断连重试、流式超时单轮重做，
 *   或旧 worker 崩溃前未提交步骤的孤儿调用；只有该轮最后那笔成功的调用真正产出了 write_note。
 */
export function findWriteNoteCallIds(
  calls: readonly LLMCallOut[],
  steps: readonly Pick<StepEvent, 'item_no' | 'step_no' | 'turn' | 'tool_name' | 'result'>[] = [],
): Set<number> {
  // 深度调研的每一项各自从第 0 轮数起，所以要连同第几项一起比
  const noteSteps = new Set<string>()
  for (const step of steps) {
    if (step.tool_name === 'write_note' && step.result.ok === true) {
      noteSteps.add(`${step.item_no ?? 0}:${turnOf(step)}`)
    }
  }
  if (noteSteps.size === 0) {
    return new Set()
  }
  const lastOkByStep = new Map<string, number>()
  for (const call of calls) {
    const turn = `${call.item_no}:${call.step_no}`
    if (
      call.purpose === 'harness' &&
      call.status === 'ok' &&
      noteSteps.has(turn)
    ) {
      lastOkByStep.set(turn, call.id)
    }
  }
  return new Set(lastOkByStep.values())
}

const PURPOSE: Record<string, string> = {
  understand: '理解题目',
  compose: '撰写回答',
  review: '审核初稿',
  reply: '处理审核意见',
  plan: '列清单',
  subject: '确认公司和报告期',
  evidence: '整理证据',
  write: '写初稿',
}

/** 调用所属阶段与笔记压缩 / 重试 / 接管角标 */
export function formatCallStage(
  call: LLMCallOut,
  options: { wroteNote?: boolean } = {},
): { label: string; badges: string[] } {
  let label = PURPOSE[call.purpose] ?? call.purpose
  if (call.purpose === 'harness') {
    label = call.step_no !== null ? `第 ${call.step_no} 轮` : '主循环'
  }
  if (call.item_no > 0) {
    label = `第 ${call.item_no} 项 · ${label}`
  }
  const badges: string[] = []
  if (options.wroteNote) {
    badges.push(WRITE_NOTE_BADGE)
  }
  if (call.turn_retry > 0) {
    badges.push('单轮重做')
  }
  if (call.http_retry > 0) {
    badges.push(`重试 #${call.http_retry}`)
  }
  if (call.lease_epoch > 1) {
    // 不说“接管”：用户确认清单后也会重新领取。不写第几次：Worker 主动交出执行权时编号会多加 1
    badges.push('重新领取后')
  }
  return { label, badges }
}

/** 毫秒格式化：< 1s 显示 ms，>= 1s 显示两位小数秒；空值显示 — */
export function formatCallMs(ms: number | null): string {
  if (ms === null) {
    return '—'
  }
  if (ms < 1000) {
    return `${Math.round(ms)} ms`
  }
  return `${(ms / 1000).toFixed(2)} s`
}

export function formatCallTokens(call: LLMCallOut): string {
  if (call.prompt_tokens === null || call.completion_tokens === null) {
    return '—'
  }
  return `${call.prompt_tokens.toLocaleString('en-US')} / ${call.completion_tokens.toLocaleString('en-US')}`
}

export function formatCallStatus(status: string): { text: string; ok: boolean } {
  if (status === 'ok') {
    return { text: '正常', ok: true }
  }
  if (status === 'LeaseLost' || status === 'LLMCallAborted') {
    return { text: '已中止', ok: false }
  }
  if (status === 'LLMTimeout') {
    return { text: '调用超时', ok: false }
  }
  if (status === 'LLMIncompleteStream') {
    return { text: '流中断', ok: false }
  }
  const http = /^llm_http_(\d+)$/.exec(status)
  if (http) {
    return { text: `HTTP ${http[1]}`, ok: false }
  }
  return { text: status, ok: false }
}
