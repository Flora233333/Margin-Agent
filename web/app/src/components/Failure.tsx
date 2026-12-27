/*
 * 执行失败时的说明（attempt_failed 事件的 error）。错误码的来源：
 *   llm_http_502 等   worker 调模型网关时收到的 HTTP 错误（worker._describe）
 *   ReadTimeout 等    worker 调模型时的其他异常，记的是异常类名（不记 str(exc)，里面有网关地址）
 *   lease_expired     worker 没有按时续租（崩溃或卡死），dispatcher 巡检判为失败（lease.expire_leases）
 *   delivery_lost     重发 3 次后仍没有 worker 领取（dispatcher.resend_lost，M1.6）
 */

import { Icon } from './Icons'

const CANCELLED: Record<string, string> = {
  not_confirmed: '清单超过 24 小时没有确认，已经自动取消。',
  documents_gone: '等你确认时，要查的文件到期删除了，已经自动取消。',
}

function failureMessage(error: string | null): string {
  if (error === 'worker_lost') {
    return '执行连续中断：多次尝试从断点接管恢复后仍未能完成，这次执行已停止。'
  }
  if (error === 'deadline_exceeded') {
    return '执行超时：超过了一次执行的时间上限，已经停止。'
  }
  if (error === 'lease_expired') {
    return '执行中断：负责这道题的 worker 没有按时报告进度（可能已崩溃），这次执行判为失败。'
  }
  if (error === 'delivery_lost') {
    return '任务没能交给 worker：多次重新投递后仍没有 worker 领取。'
  }
  if (error === 'documents_updated') {
    return '文档已更新：执行到一半时文档换成了新版，前面读到的内容可能已经不对，这次执行已停止。'
  }
  if (error === 'documents_gone') {
    return '选中的文档已经不能用了：上传的文件到期或已删除，或者公共文档换了新版。请重新选择文档再提问。'
  }
  const http = /^llm_http_(\d+)$/.exec(error ?? '')
  if (http) {
    return `模型网关返回错误（HTTP ${http[1]}），这次执行没有完成。`
  }
  return `执行出错（${error}），这次执行没有完成。`
}

/** steps：这次执行完成了几步；retrying：是否已自动发起第 2 层重试（进行中不引导用户再手动点重新生成） */
export function Failure({
  error,
  steps,
  retrying = false,
}: {
  error: string | null
  steps: number
  retrying?: boolean
}) {
  return (
    <div className="failure" role="alert">
      <Icon name="alert" />
      <div>
        <p>{failureMessage(error)}</p>
        <p className="failure-hint">
          {steps > 0 && '已完成的步骤保留在上面。'}
          {retrying ? '已自动发起重试。' : '可以点右上角“重新生成”再试一次。'}
        </p>
      </div>
    </div>
  )
}

/** 用户手动点击“停止”后的温和说明卡片（中性灰边框，不标成红色故障） */
export function Cancelled({ steps, error }: { steps: number; error: string | null }) {
  return (
    <div className="cancelled-note" role="status">
      <Icon name="stop" />
      <div>
        <p>{CANCELLED[error ?? ''] ?? '已停止这次执行。'}</p>
        <p className="failure-hint">
          {steps > 0 && '已完成的步骤保留在上面。'}可以点右上角“重新生成”从头再试一次。
        </p>
      </div>
    </div>
  )
}
