/*
 * 轻量开发者视图（M5-5）：底部可折叠「调用明细」按钮、表格面板与失败/取消卡片下方的独立账目栏。
 *
 * 为什么单独展示每次模型 HTTP 调用（而不是直接复用上面的工具步骤列表）：
 *   一次执行里除了成功调工具的步骤，还有后台并行的“理解题目”、收尾的“撰写回答”、
 *   没调工具的协议修复轮、网关 429 退避重试、流式断流原地重做、以及旧 worker 失权前跑过的调用。
 *   默认折叠不打扰普通阅读；点开后能逐笔核对等牌耗时、流式首字延迟（TTFT）、请求耗时和 Token。
 */

import { useState } from 'react'
import type { LLMCallOut } from '../api'
import {
  findWriteNoteCallIds,
  formatCallMs,
  formatCallStage,
  formatCallStatus,
  formatCallTokens,
  formatTokenSummary,
  WRITE_NOTE_BADGE,
} from '../callLedger'
import type { StepEvent } from '../timeline'
import { Icon } from './Icons'

export function CallLedgerButton({
  count,
  open,
  onToggle,
}: {
  count: number
  open: boolean
  onToggle: () => void
}) {
  return (
    <button
      className={open ? 'icon-btn call-ledger-btn is-open' : 'icon-btn call-ledger-btn'}
      type="button"
      aria-expanded={open}
      onClick={onToggle}
    >
      <Icon name="chev" className="icon chev" />
      <span>调用明细 ({count})</span>
    </button>
  )
}

export function CallLedgerPanel({
  calls,
  steps,
  open,
}: {
  calls: LLMCallOut[]
  steps?: readonly StepEvent[]
  open: boolean
}) {
  const noteCallIds = findWriteNoteCallIds(calls, steps)
  return (
    <div className={open ? 'collapsible call-ledger-collapse' : 'collapsible is-closed call-ledger-collapse'}>
      <div>
        <div className="call-ledger-wrap">
          <table className="call-ledger-table">
            <thead>
              <tr>
                <th className="num">#</th>
                <th>阶段</th>
                <th>模型</th>
                <th className="num">等牌</th>
                <th className="num">首字 TTFT</th>
                <th className="num">耗时</th>
                <th className="num">Token (入 / 出)</th>
                <th>状态</th>
              </tr>
            </thead>
            <tbody>
              {calls.map((call, idx) => {
                const stage = formatCallStage(call, { wroteNote: noteCallIds.has(call.id) })
                const st = formatCallStatus(call.status)
                return (
                  <tr key={call.id}>
                    <td className="num">{idx + 1}</td>
                    <td>
                      <span>{stage.label}</span>
                      {stage.badges.map((b) => (
                        <span
                          key={b}
                          className={b === WRITE_NOTE_BADGE ? 'call-badge is-note' : 'call-badge'}
                        >
                          {b}
                        </span>
                      ))}
                    </td>
                    <td className="mono">{call.model}</td>
                    <td className="num">{formatCallMs(call.wait_ms)}</td>
                    <td className="num">{formatCallMs(call.first_token_ms)}</td>
                    <td className="num">{formatCallMs(call.duration_ms)}</td>
                    <td className="num">{formatCallTokens(call)}</td>
                    <td>
                      <span className={st.ok ? 'call-status is-ok' : 'call-status is-err'}>
                        {st.text}
                      </span>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  )
}

/** 失败或手动取消卡片下方独立挂载的调用账目行 + 可折叠明细表 */
export function StandaloneCallLedger({
  calls,
  steps,
  onExpand,
}: {
  calls: LLMCallOut[]
  steps?: readonly StepEvent[]
  onExpand?: () => void
}) {
  const [open, setOpen] = useState(false)
  if (calls.length === 0) {
    return null
  }
  const tokenText = formatTokenSummary(calls)
  const toggle = () => {
    const next = !open
    setOpen(next)
    if (next) {
      onExpand?.()
    }
  }
  return (
    <div className="standalone-ledger">
      <div className="standalone-ledger-bar">
        {tokenText && <span className="ledger"><span>{tokenText}</span></span>}
        <CallLedgerButton count={calls.length} open={open} onToggle={toggle} />
      </div>
      <CallLedgerPanel calls={calls} steps={steps} open={open} />
    </div>
  )
}
