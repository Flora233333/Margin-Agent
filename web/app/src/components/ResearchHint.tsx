/*
 * “这个问题适合做深度调研”：理解题目时判断出来的（src/margin/prompts/understand.txt），只问一句，用户点了才启动。
 * 普通回答照常进行，不受影响。
 */

import { useEffect, useRef, useState } from 'react'
import { ApiError, createRun, getSessionVersion } from '../api'
import { Icon } from './Icons'

interface Props {
  question: string
  documentIds: number[] | null // 原来那道题选了自己上传的文件，转成调研后也只查它
  onCreated: (runId: number) => void
}

export function ResearchHint({ question, documentIds, onCreated }: Props) {
  const [hidden, setHidden] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')
  const key = useRef(crypto.randomUUID()) // 断网后再点一次，后端也只建一个（同 Composer）

  // 请求还没回来用户就去看别的题了：调研照常建好（在左栏里），不把人拉走
  const mounted = useRef(true)
  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
    }
  }, [])

  if (hidden) {
    return null
  }

  async function start() {
    const version = getSessionVersion()
    setSubmitting(true)
    setError('')
    try {
      const { run_id } = await createRun(
        { question, kind: 'research', document_ids: documentIds ?? undefined }, key.current)
      if (getSessionVersion() === version && mounted.current) {
        onCreated(run_id)
      }
    } catch (e) {
      if (getSessionVersion() === version) {
        setError(e instanceof ApiError ? e.message : String(e))
        setSubmitting(false)
      }
    }
  }

  return (
    <div className="research-offer" role="note">
      <p>
        这个问题要看好几个方面，可以做一次深度调研：先列出要查的几项给你确认，再逐项查原文，写成一份带引用的初稿。
      </p>
      {error && <p className="form-error" role="alert"><Icon name="alert" />{error}</p>}
      <div>
        <button className="research-start" type="button" disabled={submitting} onClick={() => void start()}>
          开始深度调研
        </button>
        <button className="icon-btn" type="button" disabled={submitting} onClick={() => setHidden(true)}>不用了</button>
      </div>
    </div>
  )
}
