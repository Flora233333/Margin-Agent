/*
 * 对话里前面的一轮：问题、收起的过程、回答。只能看，不能停止或重新生成（后面的追问是基于它的回答问的）。
 *
 * 内容和最后一轮走同一条路：GET /runs/{id} 取题目，事件流补发全部历史（已结束的题补发完就关闭）。
 * 刚在这个页面上看着跑完的一轮，追问时由 RunPage 直接把内容传过来（finished），不重新取，页面不会闪一下。
 */

import { useEffect, useMemo, useState } from 'react'
import { type AnswerFormat, getRun, type Round, type RunDetail } from '../api'
import { secondsOf } from '../callLedger'
import { type Citation, citeNosOf, type SearchedDoc, searchedDocsOf, sourcesOf } from '../citations'
import { type Attempt, isSettled, type Timeline, understoodOf } from '../timeline'
import { useRunStream } from '../useRunStream'
import { Answer } from './Answer'
import { type Research, Work } from './Work'

/** 一轮的完整内容：题目和它的全部执行 */
export interface Finished {
  run: RunDetail
  timeline: Timeline
}

/** 右栏正在显示的是前面哪一轮的来源 */
export interface ShownSources {
  runId: number
  attempt: Attempt
  research: Research | null
  citations: Citation[]
  others: SearchedDoc[]
}

export function Ask({ question, at, first }: { question: string; at?: string; first: boolean }) {
  const Heading = first ? 'h1' : 'h2'
  return (
    <div className={first ? 'ask' : 'ask is-follow-up'}>
      <span className="ask-meta">
        {first ? '提问' : '追问'}
        {at && ` · ${new Date(at).toLocaleString('zh-CN', { hour12: false })}`}
      </span>
      <Heading className="bubble">{question}</Heading>
    </div>
  )
}

interface Props {
  round: Round
  first: boolean // 对话的第一轮
  finished?: Finished
  shown: boolean // 右栏正在显示这一轮的来源
  linked: number | null
  onCiteHover: (no: number | null) => void
  onCiteClick: (no: number, from: ShownSources) => void
}

export function EarlierRound({ finished, ...props }: Props) {
  return finished ? <RoundContent {...props} content={finished} /> : <LoadedRound {...props} />
}

function LoadedRound(props: Omit<Props, 'finished'>) {
  const { run_id } = props.round
  const [run, setRun] = useState<RunDetail>()
  const { timeline } = useRunStream(run_id, run?.attempts.length ?? 1, () => {})
  useEffect(() => {
    getRun(run_id, { includeSteps: false }).then(setRun, (e) => console.warn('前面一轮加载失败', e))
  }, [run_id])
  // 重新生成过的一轮有几次执行，要等最后一次的事件也补发到：只看“最近一次已结束”会停在前面失败的那次上
  if (!run || timeline.attempts.length < run.attempts.length || !isSettled(timeline)) {
    return (
      <section className="round">
        <Ask question={props.round.question} first={props.first} />
      </section>
    )
  }
  return <RoundContent {...props} content={{ run, timeline }} />
}

function RoundContent({
  content: { run, timeline }, first, shown, linked, onCiteHover, onCiteClick,
}: Omit<Props, 'finished'> & { content: Finished }) {
  // 能追问，说明一定有跑完的执行；重新生成过的取最后跑完的一次，追问带上的也是它
  const attempt = timeline.attempts.findLast((a) => a.status === 'completed')!
  const meta = run.attempts.find((a) => a.attempt_no === attempt.no)
  const understood = understoodOf(timeline)
  const citations = useMemo(() => sourcesOf(attempt), [attempt])
  const citeNos = useMemo(() => citeNosOf(citations), [citations])
  const format = run.answer_format ?? understood?.answer_format ?? run.guessed_format ?? 'text'
  const research = run.kind === 'research' ? timeline : null
  return (
    <section className={shown ? 'round is-shown' : 'round'}>
      <Ask question={run.question} at={run.created_at} first={first} />
      <div className="attempt">
        <Work attempt={attempt} research={research} watched={false} citeNos={citeNos} understanding={false} />
        <Answer
          attempt={attempt}
          watched={false}
          format={attempt.final?.answer_format_fallback ? 'text' : (format as AnswerFormat)}
          label={understood?.label ?? run.answer_label}
          options={run.options}
          model={attempt.model ?? run.model}
          seconds={secondsOf(meta)}
          calls={meta?.llm_calls}
          citations={citations}
          linked={shown ? linked : null}
          onCiteHover={(no) => shown && onCiteHover(no)}
          onCiteClick={(no) =>
            onCiteClick(no, {
              runId: run.id,
              attempt,
              research,
              citations,
              others: research ? [] : searchedDocsOf(attempt.steps, citations),
            })
          }
        />
      </div>
    </section>
  )
}
