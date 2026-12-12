/*
 * 模型调用账单的纯格式化与汇总函数（M5-5）。
 * 与组件文件拆开存放，既方便单测直接覆盖边界，又保持 Vite React Fast Refresh 零警告。
 */

import type { LLMCallOut } from './api'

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

/** 调用所属阶段与重试 / 接管角标；步骤序号与右侧来源卡片“第 k 步引用”保持同一编号起点 */
export function formatCallStage(call: LLMCallOut): { label: string; badges: string[] } {
  let label = call.purpose
  if (call.purpose === 'understand') {
    label = '理解题目'
  } else if (call.purpose === 'compose') {
    label = '撰写回答'
  } else if (call.purpose === 'harness') {
    label = call.step_no !== null ? `第 ${call.step_no} 步` : '主循环'
  }
  const badges: string[] = []
  if (call.turn_retry > 0) {
    badges.push('单轮重做')
  }
  if (call.http_retry > 0) {
    badges.push(`重试 #${call.http_retry}`)
  }
  if (call.lease_epoch > 1) {
    badges.push(`接管 e${call.lease_epoch}`)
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
