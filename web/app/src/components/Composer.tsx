/*
 * 输入框：只有问题，提交到 POST /runs。答案格式由后端理解题目后判断（PLAN §5.8 ①），用户不用选。
 *
 * 幂等键（Idempotency-Key）：一次“想提交这道题”对应一个键，保存在 keyRef 里。
 *   - 请求失败（断网、API 重启）后用户再点发送：还是同一个键，后端最多只建一个 run；
 *   - 提交成功后才换新键，下一道题是新的提交。
 * 提交过程中按钮禁用，连点两下也只发一次请求。
 *
 * 在一道题的页面里默认是追问（conversationId）：后端把前面几轮的上下文一起交给模型。
 * 提新问题时，框里有一个“深度调研”按钮，按下去这次提交就是一次深度调研；追问没有这个按钮。
 * 从“我的文件”页点“拿它提问”过来时，框里先放着这份文件（file），这道题只查它；可以去掉。
 */

import { useRef, useState } from 'react'
import { ApiError, createRun, getSessionVersion } from '../api'
import type { DocumentRef } from '../timeline'
import { Icon } from './Icons'

export function Composer({
  onCreated,
  onQuotaChanged,
  conversationId,
  file,
  onRemoveFile,
  placeholder = '输入一个关于债券募集说明书的问题…',
  disabled = false,
}: {
  onCreated: (runId: number) => void
  onQuotaChanged?: () => void
  conversationId?: number // 有它就是追问，没有就是一道新题
  file?: DocumentRef
  onRemoveFile?: () => void
  placeholder?: string
  disabled?: boolean // 现在不能提交（这一轮还没结束），可以先把问题打好
}) {
  const [question, setQuestion] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')
  const [research, setResearch] = useState(false)
  const canResearch = conversationId === undefined && !disabled
  const keyRef = useRef(crypto.randomUUID())

  const canSubmit = question.trim() !== '' && !submitting && !disabled

  async function submit() {
    if (!canSubmit) {
      return
    }
    const version = getSessionVersion()
    setSubmitting(true)
    setError('')
    try {
      const { run_id } = await createRun(
        {
          question: question.trim(),
          kind: canResearch && research ? 'research' : undefined,
          conversation_id: conversationId,
          document_ids: file && [file.id],
        },
        keyRef.current,
      )
      if (getSessionVersion() !== version) {
        return
      }
      keyRef.current = crypto.randomUUID()
      setQuestion('')
      onCreated(run_id)
    } catch (e) {
      if (getSessionVersion() !== version) {
        return
      }
      if (e instanceof ApiError && e.status === 429) {
        onQuotaChanged?.()
      }
      setError(e instanceof ApiError ? e.message : String(e))
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div className="composer-wrap">
      {error && (
        <p className="form-error" role="alert">
          <Icon name="alert" />
          {error}
        </p>
      )}
      <div className={canResearch ? 'composer has-tools' : 'composer'}>
        <textarea
          rows={1}
          placeholder={canResearch && research ? '要调研哪家公司、哪份文件？例如：鼎捷数智这期可转债的偿债风险' : placeholder}
          aria-label="输入问题"
          value={question}
          onChange={(e) => setQuestion(e.target.value)}
          onKeyDown={(e) => {
            // Enter 发送、Shift+Enter 换行。isComposing：中文输入法正在拼字时按的 Enter 是“上屏”，不能当发送
            if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault()
              void submit()
            }
          }}
        />
        {canResearch && (
          <div className="composer-bar">
            <button className="chip" type="button" aria-pressed={research} onClick={() => setResearch(!research)}>
              <Icon name="research" />
              深度调研
            </button>
            {file && (
              <span className="chip composer-file" title={file.title}>
                <Icon name="read" />
                <span>{file.title}</span>
                <button type="button" aria-label={`去掉 ${file.title}`} onClick={onRemoveFile}>×</button>
              </span>
            )}
            {research && !file && <span className="composer-note">先列清单给你确认，再逐项查原文、写初稿</span>}
          </div>
        )}
        <button
          className="send"
          type="button"
          aria-label="发送"
          disabled={!canSubmit}
          onClick={() => void submit()}
        >
          <Icon name="up" />
        </button>
      </div>
    </div>
  )
}
