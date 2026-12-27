/*
 * 一个对话的页面：/runs/:id，id 是第一轮的编号。大多数对话只有一轮，就是一道题。
 * 最后一轮由 RunView 显示，能重新生成、停止、追问；前面的各轮由 EarlierRound 显示（EarlierRound.tsx），只能看。
 * 下面两步说的是最后一轮：
 *   1. 先用 GET /runs/{id} 取题目本身（问题、模型、提交时间）。run 不存在（或不是自己的）时后端返回 404，显示“找不到”。
 *   2. 再由 RunView 订阅 SSE（useRunStream），从 seq 0 开始收：已经发生过的事件服务端一次补发完，
 *      之后的边发生边推。所以刷新页面、从历史列表点进来、正在执行中，都是同一条代码路径。
 * 标题和答案格式（M2.5 理解题目）：执行中由 run_understood 事件送来，之前的先用 GET 的结果，
 * 都没有时标题用问题原句、格式按文本。
 */

import { type RefObject, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  type AnswerFormat,
  ApiError,
  cancelRun,
  getRun,
  getSessionVersion,
  regenerate,
  type RunDetail,
  type RunSummary,
} from '../api'
import { secondsOf } from '../callLedger'
import { citeNosOf, searchedDocsOf, sourcesOf } from '../citations'
import { Answer } from '../components/Answer'
import { StandaloneCallLedger } from '../components/CallLedger'
import { Composer } from '../components/Composer'
import { Ask, EarlierRound, type Finished, type ShownSources } from '../components/EarlierRound'
import { Cancelled, Failure } from '../components/Failure'
import { Icon } from '../components/Icons'
import { ResearchHint } from '../components/ResearchHint'
import { ResearchPanel } from '../components/ResearchPanel'
import { Sources } from '../components/Sources'
import { type Research, Work } from '../components/Work'
import { FOLD_DELAY_MS, FOLD_MS } from '../motion'
import { navigate } from '../router'
import { type Attempt, understoodOf, USER_ACTIVE_LIMIT } from '../timeline'
import { useRunStream } from '../useRunStream'
import { NotFound } from './NotFound'

// run 是最后一轮；finished 是在这个页面上看着跑完的前几轮，追问后直接接着显示，不用重新取
type Loaded = { run: RunDetail; finished: Map<number, Finished> } | { error: ApiError }

const NONE_FINISHED = new Map<number, Finished>()

interface Props {
  runId: number
  runs: RunSummary[]
  onCreated: (runId: number) => void
  onRunsChanged: () => void
  onQuotaChanged: () => void
}

export function RunPage({ runId, runs, onCreated, onRunsChanged, onQuotaChanged }: Props) {
  // App 按 runId 给 RunPage 加了 key：换一道题时整个重建，下面的状态都从头开始，旧题的结果不会被当成新题显示
  const [loaded, setLoaded] = useState<Loaded>()
  const [openedAt] = useState(() => performance.now()) // 打开这道题的时刻：“加载中…”从这一刻算起才淡入（Loading）

  useEffect(() => {
    let current = true // 请求返回前用户已经切到别的题，就丢弃这次结果
    // 步骤全部由下方 SSE 事件流补发，这里传 includeSteps: false 省去几百 KB 重复步骤 JSON
    async function load() {
      let run = await getRun(runId, { includeSteps: false })
      if (run.turn_no > 1) {
        // 打开的是中间某一轮的地址：统一换成第一轮的，和左栏的条目对得上
        if (current) {
          navigate(`/runs/${run.rounds[0].run_id}`, { replace: true })
        }
        return
      }
      if (run.rounds.length > 1) {
        run = await getRun(run.rounds.at(-1)!.run_id, { includeSteps: false })
      }
      if (current) {
        setLoaded({ run, finished: NONE_FINISHED })
      }
    }
    load().catch((error: ApiError) => current && setLoaded({ error }))
    return () => {
      current = false
    }
  }, [runId])

  /** 追问提交成功：取新的一轮，刚跑完的这一轮接着显示在它上面 */
  async function onFollowedUp(newRunId: number, last: Finished) {
    const version = getSessionVersion()
    onRunsChanged()
    onQuotaChanged()
    const run = await getRun(newRunId, { includeSteps: false }).catch((error: ApiError) => error)
    if (getSessionVersion() !== version) {
      return
    }
    setLoaded((prev) => {
      if (run instanceof ApiError) {
        return { error: run }
      }
      const before = prev && 'finished' in prev ? prev.finished : NONE_FINISHED
      return { run, finished: new Map(before).set(last.run.id, last) }
    })
  }

  if (!loaded) {
    // 题目本身还没取到（GET /runs/{id} 带着全部步骤，慢网络下要好几秒，V11 实测 7 秒）
    return (
      <main className="main" aria-busy="true">
        <div className="thread">
          <Loading since={openedAt} />
        </div>
      </main>
    )
  }
  if ('error' in loaded) {
    return loaded.error.status === 404 ? (
      <NotFound message="这道题不存在，或者不属于当前账号。" />
    ) : (
      <main className="main">
        <div className="thread">
          <p className="form-error" role="alert">{loaded.error.message}</p>
        </div>
      </main>
    )
  }
  return (
    <RunView
      key={loaded.run.id} // 追问后换成新的一轮：事件流、出场动画都从头开始
      run={loaded.run}
      finished={loaded.finished}
      runs={runs}
      openedAt={openedAt}
      onCreated={onCreated}
      onFollowedUp={(newRunId, last) => void onFollowedUp(newRunId, last)}
      onRunsChanged={onRunsChanged}
      onQuotaChanged={onQuotaChanged}
    />
  )
}

const LOADING_DELAY_MS = 300

/**
 * “加载中…”：打开这道题 0.3 秒后才淡入（app.css），网络快时内容几毫秒就到，不闪一下。
 * 题目取到之前、补发到齐之前各显示一次，是两个不同的元素；延迟从打开的时刻算，
 * 换成第二个时不会重新等 0.3 秒、消失一下再出现（已经过了 0.3 秒就是负的延迟，直接显示）。
 */
function Loading({ since }: { since: number }) {
  const [delay] = useState(() => LOADING_DELAY_MS - (performance.now() - since))
  return (
    <p className="thread-loading" style={{ animationDelay: `${delay}ms` }}>
      加载中…
    </p>
  )
}

interface ViewProps {
  run: RunDetail
  finished: Map<number, Finished>
  runs: RunSummary[]
  openedAt: number // 打开这道题的时刻（performance.now），给“加载中…”算延迟
  onCreated: (runId: number) => void
  onFollowedUp: (newRunId: number, last: Finished) => void
  onRunsChanged: () => void
  onQuotaChanged: () => void
}

function RunView({
  run, finished, runs, openedAt, onCreated, onFollowedUp, onRunsChanged, onQuotaChanged,
}: ViewProps) {
  const conversationId = run.rounds[0].run_id
  const [actionError, setActionError] = useState('') // 重新生成 / 停止失败（409 等）的提示
  const [cancelling, setCancelling] = useState(false)
  // 打开页面时题目还在执行：等它结束要刷新左侧列表的状态点。打开时已结束的题不用（列表本来就是对的）
  const watching = useRef(run.status === 'queued' || run.status === 'running' || run.status === 'waiting')
  // 每次执行的起止时间与模型调用账单（llm_calls）：事件流里不带它们，走瘦身版 GET /runs/{id}?include_steps=false。
  // 用已成功应用的请求序号防止旧响应倒灌覆盖新结果（后发补刷失败时不丢弃先发成功响应），
  // 并在刚进入终态时延迟 650ms 补刷一次，兜住取消/失败后 worker 迟到落库的最后一笔账单。
  const [times, setTimes] = useState(run.attempts)
  const [canFollowUp, setCanFollowUp] = useState(run.can_follow_up)
  const metaReqSeq = useRef(0)
  const appliedMetaSeq = useRef(0)
  const lastAutoRefreshAt = useRef(-Infinity)
  const lateRefreshTimer = useRef<number | undefined>(undefined)
  const refreshMeta = useCallback(() => {
    const seq = ++metaReqSeq.current
    const version = getSessionVersion()
    getRun(run.id, { includeSteps: false }).then(
      (r) => {
        if (seq > appliedMetaSeq.current && getSessionVersion() === version) {
          appliedMetaSeq.current = seq
          setTimes(r.attempts)
          setCanFollowUp(r.can_follow_up)
        }
      },
      () => {},
    )
  }, [run.id])
  const refreshMetaWithLateFollowUp = useCallback(() => {
    // 同一轮结束时 SSE onSettled 与下方终态监听可能在几毫秒内先后触发，100ms 内合并成一次请求
    const now = performance.now()
    if (now - lastAutoRefreshAt.current < 100) {
      return
    }
    lastAutoRefreshAt.current = now
    refreshMeta()
    if (lateRefreshTimer.current !== undefined) {
      window.clearTimeout(lateRefreshTimer.current)
    }
    lateRefreshTimer.current = window.setTimeout(() => {
      refreshMeta()
      onQuotaChanged() // 今天用了多少 token：最后一笔账单也可能晚到
    }, 650)
  }, [refreshMeta, onQuotaChanged])
  useEffect(() => {
    return () => {
      if (lateRefreshTimer.current !== undefined) {
        window.clearTimeout(lateRefreshTimer.current)
      }
    }
  }, [])
  const { timeline, connection, caughtUp, reopen } = useRunStream(run.id, run.attempts.length, () => {
    // 执行中点重新生成得到的 409“还在执行中”在执行结束后过时清掉；429 配额提示仍然有效，予以保留
    setActionError((prev) => (prev.includes('还在执行中') ? '' : prev))
    if (watching.current) {
      watching.current = false
      onRunsChanged()
      onQuotaChanged()
      refreshMetaWithLateFollowUp()
    }
  })
  const thread = useRef<HTMLDivElement>(null)
  const [sourceAttemptId, setSourceAttemptId] = useState<number>()
  const [linked, setLinked] = useState<number | null>(null) // 鼠标停在哪个引用上：[n] 和旁注一起高亮
  const [flash, setFlash] = useState({ no: 0, count: 0 }) // 点了哪个 [n]：对应旁注展开并闪一下
  const [earlier, setEarlier] = useState<ShownSources | null>(null) // 右栏显示前面某一轮的来源；空 = 最后一轮

  /** 点了某一轮回答里的 [n]：右栏换成那一轮的来源，对应卡片展开并闪一下 */
  function onCiteClick(no: number, from: ShownSources | null) {
    setEarlier(from)
    setLinked(null)
    setFlash((f) => ({ no, count: f.count + 1 }))
  }

  /**
   * 重新生成：后端新建一次执行（旧的执行和步骤都保留），前端重新打开事件流，从已收到的最后一个 seq 之后接着收。
   * 按钮一直可以点，执行中点了由后端返回 409“这道题还在执行中”：是否允许以后端为准，
   * 前端的状态可能是旧的（例如另一个标签页刚点过重新生成）。
   */
  async function onRegenerate() {
    const version = getSessionVersion()
    setActionError('')
    let attemptNo: number
    try {
      attemptNo = (await regenerate(run.id)).attempt_no
    } catch (e) {
      if (getSessionVersion() !== version) {
        return
      }
      if (e instanceof ApiError && e.status === 429) {
        onQuotaChanged()
      }
      setActionError(e instanceof ApiError ? e.message : String(e))
      return
    }
    if (getSessionVersion() !== version) {
      return
    }
    watching.current = true // 这次执行结束时要刷新左侧列表
    onRunsChanged() // 列表里这道题变回“执行中”
    onQuotaChanged()
    reopen(attemptNo)
  }

  /**
   * 停止当前正在排队或执行中的题目（M4-5）：传入当前看到的 attempt_no 防多标签页旧请求误伤新重新生成；
   * 后端同事务写 attempt_cancelled 并经 Redis 立即打断流式调用、归还模型名额，已用配额不退还。
   */
  async function onCancel() {
    const version = getSessionVersion()
    const targetNo =
      timeline.attempts.length >= run.attempts.length
        ? timeline.attempts.at(-1)?.no
        : run.attempts.at(-1)?.attempt_no
    setCancelling(true)
    setActionError('')
    let res: { status: string; cancelled: boolean }
    try {
      res = await cancelRun(run.id, targetNo)
    } catch (e) {
      if (getSessionVersion() === version) {
        setActionError(e instanceof ApiError ? e.message : String(e))
      }
      return
    } finally {
      if (getSessionVersion() === version) {
        setCancelling(false)
      }
    }
    if (getSessionVersion() !== version) {
      return
    }
    onRunsChanged()
    // 若另一标签页已开启了新一轮手动重新生成，当前页已关闭的事件流顺带重连跟上最新一轮
    if (!res.cancelled && (res.status === 'queued' || res.status === 'running')) {
      watching.current = true
      refreshMeta()
      reopen((targetNo ?? 0) + 1)
    }
  }

  // 打开页面时已经结束的执行（按 attempt_no 记）：打开时就结束的，回答直接显示；
  // 其余的是看着它结束的，过程区停一下再收起、回答按“结论 → 正文”出场（Work.tsx、Answer.tsx）。
  // 不能用“渲染时见过它在执行”判断：打开一道已结束的题，补发的历史事件也会经过“执行中”。
  //   题目已结束（completed / failed / cancelled，M1.6-6 & M4-5）：GET /runs/{id} 返回的就是全部执行，一开始就定下来；
  //   还在执行的题：等补发完（caught_up）那一刻，已经结束的就是打开时就结束的
  const [settledEarly, setSettledEarly] = useState<Set<number> | null>(() =>
    run.status === 'completed' || run.status === 'failed' || run.status === 'cancelled'
      ? new Set(run.attempts.map((a) => a.attempt_no))
      : null,
  )
  if (caughtUp && settledEarly === null) {
    const done = timeline.attempts.filter(
      (a) => a.status === 'completed' || a.status === 'failed' || a.status === 'cancelled',
    )
    setSettledEarly(new Set(done.map((a) => a.no)))
  }
  const watched = (attempt: Attempt) => settledEarly !== null && !settledEarly.has(attempt.no)
  // 首次 GET 时就已经处于终态的执行（它们的耗时和账单已在初始 run.attempts 里）；
  // 与上面管动画的 settledEarly 分开：哪怕第 1 次执行在首次 GET 之后、SSE caught_up 之前失败并切备用模型重试，
  // 也能立即触发一次账单拉取，不必等第 2 次执行跑完才能看第 1 次的调用明细
  const [initialSettled] = useState(
    () =>
      new Set(
        run.attempts
          .filter((a) => a.status === 'completed' || a.status === 'failed' || a.status === 'cancelled')
          .map((a) => a.attempt_no),
      ),
  )
  const watchedSettledKey = timeline.attempts
    .filter(
      (a) =>
        !initialSettled.has(a.no) &&
        (a.status === 'completed' || a.status === 'failed' || a.status === 'cancelled'),
    )
    .map((a) => `${a.no}:${a.status}`)
    .join(',')
  useEffect(() => {
    if (watchedSettledKey) {
      refreshMetaWithLateFollowUp()
    }
  }, [watchedSettledKey, refreshMetaWithLateFollowUp])
  // 打开时就已结束、补发还没到它的结束事件的执行，先不显示：这时它处在“执行中”，显示出来过程区会展开、
  // 标题会转圈、页面会跟着往下滚。以前看不出来，只是因为补发几乎同时到达、浏览器来不及画；
  // 网络慢、补发分几批到达时会闪一下（M2 review Q11）。等它的结束事件到了再整个显示，一开始就是收着的
  const attempts = useMemo(
    () => timeline.attempts.filter((a) => !(settledEarly?.has(a.no) && isUnfinished(a.status))),
    [timeline.attempts, settledEarly],
  )
  // 有执行被上面藏着（补发还没到它的结束事件）：显示一行“加载中…”，慢网络下不是一片空白（M1.6 收尾，取舍 16）
  const loading = settledEarly !== null && [...settledEarly].some((no) => !attempts.some((a) => a.no === no))

  // 来源只显示最近一次执行的引用；更早的执行只保留过程和结论，不再标引用编号
  const latest = attempts.at(-1)
  if (latest?.id !== sourceAttemptId) {
    // 每次执行的引用都从 [1] 开始编号，换轮时同时清掉上一轮的悬停和点击状态。
    setSourceAttemptId(latest?.id)
    setEarlier(null)
    setLinked(null)
    setFlash({ no: 0, count: 0 })
  }
  // 排在当前这次执行前面的“本人未结束提问”数：
  // 已在 running 的其他题一定占着名额；同为 queued 时，手动重新生成排在队尾，
  // 新提交按 run.id 先来后到，自动重试无法单凭 run.id 断定与新 queued 题的先后则不贸然算在前面
  const aheadActive = runs.filter(
    (r) =>
      r.id !== conversationId &&
      (r.status === 'running' ||
        (r.status === 'queued' &&
          (latest?.trigger === 'regenerate' || (latest?.trigger !== 'retry' && r.id < run.id)))),
  ).length
  const atUserLimit = aheadActive >= USER_ACTIVE_LIMIT
  const citations = useMemo(() => (latest ? sourcesOf(latest) : []), [latest])
  const others = useMemo(
    // 深度调研只在选定的文档里查，不用再列“命中的其他文档”
    () => (run.kind === 'research' ? [] : searchedDocsOf(latest?.steps ?? [], citations)),
    [run.kind, latest?.steps, citations],
  )
  const citeNos = useMemo(() => citeNosOf(citations), [citations])
  useFollowBottom(latest?.status === 'running', thread)

  const understood = understoodOf(timeline)
  const title = understood?.title ?? timeline.checklist?.title ?? run.title ?? run.question
  // 给定的格式优先（评测回放）；页面上提交的题用理解题目猜的
  const format = (run.answer_format ?? understood?.answer_format ?? run.guessed_format ?? 'text') as AnswerFormat
  const label = understood?.label ?? run.answer_label
  // 打开页面时还没理解完：理解结果一到，刷新左侧列表，那里也换成标题
  const knownTitle = useRef(run.title !== null)
  useEffect(() => {
    if (understood && !knownTitle.current) {
      knownTitle.current = true
      onRunsChanged()
    }
  }, [understood, onRunsChanged])
  // 清单列好了：左栏换成标题和“等你确认”的标记，用户去看别的题时也知道这里在等他
  const waiting = latest?.status === 'waiting' && caughtUp && run.status !== 'waiting'
  useEffect(() => {
    if (waiting) {
      onRunsChanged()
    }
  }, [waiting, onRunsChanged])

  const currentModel =
    (timeline.attempts.length >= run.attempts.length
      ? timeline.attempts.at(-1)?.model
      : undefined) ??
    run.attempts.at(-1)?.model ??
    run.model
  const tailAttempt =
    timeline.attempts.length >= run.attempts.length ? timeline.attempts.at(-1) : undefined
  const isActive =
    tailAttempt && !settledEarly?.has(tailAttempt.no)
      ? isUnfinished(tailAttempt.status)
      : isUnfinished(run.status)
  // 刚结束时，能不能追问要等上面的 refreshMeta 取回来才知道。这一小会儿先不让提交，
  // 否则用户提前打好的“那母公司呢”会当成一道新题发出去
  const unknown = tailAttempt !== undefined &&
    times.find((t) => t.attempt_no === tailAttempt.no)?.status !== tailAttempt.status

  const research: Research | null = run.kind === 'research' ? timeline : null
  const shownAttempt = earlier?.attempt ?? latest
  const shownResearch = earlier ? earlier.research : research

  // 输入框：这一轮跑完了是追问；还在跑就先等着；自训模型、第一轮就没跑完的，只能另问一道新题
  // 历史事件还没补发完时也先等着：追问会把这一轮的内容直接留在上面，不能是半截的
  const replaying = !tailAttempt || isUnfinished(tailAttempt.status)
  const followUp = canFollowUp && !run.documents_gone && !isActive && !unknown && !replaying
  const composer = canFollowUp && !run.documents_gone && !isActive
    ? { conversationId, placeholder: '接着追问…', disabled: !followUp }
    : isActive || unknown
      ? { disabled: true, placeholder: latest?.status === 'waiting' ? '先确认清单；查完后可以接着问' : '等这一轮结束后再接着问' }
      : run.documents_gone
        ? { placeholder: '这里查的文件已经到期、删除或换了新版，不能接着追问，可以问一道新题' }
      : run.rounds.length > 1
        ? { disabled: true, placeholder: '这一轮没有跑完，重新生成后可以接着追问' }
        : {}

  return (
    <>
      <main className="main">
        <header className="main-head">
          <span className="main-title">{title}</span>
          {connection === 'retrying' && <span className="main-meta is-warn">连接中断，正在重连…</span>}
          <span className="main-meta">{currentModel}</span>
          {isActive && (
            <button
              className="icon-btn is-stop"
              type="button"
              disabled={cancelling}
              onClick={() => void onCancel()}
            >
              <Icon name="stop" />
              停止
            </button>
          )}
          <button className="icon-btn" type="button" onClick={() => void onRegenerate()}>
            <Icon name="redo" />
            重新生成
          </button>
        </header>
        <div className="thread" ref={thread}>
          {run.rounds.slice(0, -1).map((round, i) => (
            <EarlierRound
              key={round.run_id}
              round={round}
              first={i === 0}
              finished={finished.get(round.run_id)}
              shown={earlier?.runId === round.run_id}
              linked={linked}
              onCiteHover={setLinked}
              onCiteClick={onCiteClick}
            />
          ))}
          <section className={earlier ? 'round' : 'round is-shown'}>
            <Ask question={run.question} at={run.created_at} first={run.turn_no === 1} />
            {understood?.research && run.turn_no === 1 && run.kind === 'qa' && (
              <ResearchHint question={run.question} documentIds={run.document_ids} onCreated={onCreated} />
            )}
            {attempts.map((attempt) => {
              const isLatest = attempt === latest
              const meta = times.find((t) => t.attempt_no === attempt.no)
              const attemptModel = attempt.model ?? meta?.model ?? run.model
              const retryTag =
                attempt.trigger === 'regenerate'
                  ? '（重新生成）'
                  : attempt.trigger === 'retry'
                    ? attemptModel !== run.model
                      ? `（自动重试 · ${attemptModel}）`
                      : '（自动重试）'
                    : ''
              return (
                <div className="attempt" key={attempt.id}>
                  {attempts.length > 1 && (
                    <div className="attempt-head">
                      第 {attempt.no} 次执行{retryTag}
                    </div>
                  )}
                  <Work
                    attempt={attempt}
                    research={research}
                    watched={watched(attempt)}
                    citeNos={isLatest ? citeNos : NO_CITES}
                    understanding={isLatest && attempt.status === 'running' && !understood && run.title === null && !research}
                    atUserLimit={isLatest && atUserLimit}
                  />
                  {attempt.status === 'failed' && (
                    <>
                      <Failure
                        error={attempt.error}
                        steps={attempt.steps.length}
                        retrying={attempt.willRetry}
                      />
                      <StandaloneCallLedger
                        calls={meta?.llm_calls ?? []}
                        steps={attempt.steps}
                        onExpand={refreshMeta}
                      />
                    </>
                  )}
                  {attempt.status === 'cancelled' && (
                    <>
                      <Cancelled steps={attempt.steps.length} error={attempt.error} />
                      <StandaloneCallLedger
                        calls={meta?.llm_calls ?? []}
                        steps={attempt.steps}
                        onExpand={refreshMeta}
                      />
                    </>
                  )}
                  {/* 撰写完（执行结束）才显示回答：先结论、再逐字出现的正文（Answer.tsx） */}
                  {attempt.status === 'completed' && (
                    <Answer
                      attempt={attempt}
                      watched={watched(attempt)}
                      // 交的答案和猜的格式对不上、按文本收下了（worker.py）：这次的回答也按文本显示
                      format={attempt.final?.answer_format_fallback ? 'text' : format}
                      label={label}
                      options={run.options}
                      model={attemptModel}
                      seconds={secondsOf(meta)}
                      calls={meta?.llm_calls}
                      onExpandCalls={refreshMeta}
                      citations={isLatest ? citations : null}
                      linked={earlier ? null : linked}
                      onCiteHover={(no) => !earlier && setLinked(no)}
                      onCiteClick={(no) => onCiteClick(no, null)}
                    />
                  )}
                </div>
              )
            })}
            {loading && <Loading since={openedAt} />}
            {actionError && (
              <p className="form-error" role="alert">
                <Icon name="alert" />
                {actionError}
              </p>
            )}
          </section>
        </div>
        <Composer
          {...composer}
          onCreated={(id) =>
            followUp ? onFollowedUp(id, { run: { ...run, attempts: times }, timeline }) : onCreated(id)
          }
          onQuotaChanged={onQuotaChanged}
        />
      </main>
      <Sources
        research={shownResearch && shownAttempt && (
          <ResearchPanel
            key={shownAttempt.id}
            runId={earlier?.runId ?? run.id}
            attempt={shownAttempt}
            checklist={shownResearch.checklist}
            confirmed={shownResearch.confirmed}
            onConfirmed={() => {
              onRunsChanged()
              onQuotaChanged()
            }}
          />
        )}
        attemptId={shownAttempt?.id}
        citations={earlier?.citations ?? citations}
        others={earlier?.others ?? others}
        live={!earlier && (latest?.status === 'running' || latest?.status === 'queued')}
        waiting={latest === undefined}
        caughtUp={caughtUp}
        thread={thread}
        linked={linked}
        flash={flash}
        onHover={setLinked}
      />
    </>
  )
}

function isUnfinished(status: string): boolean {
  return status === 'queued' || status === 'running' || status === 'waiting'
}

const NO_CITES = new Map<number, number>()

/** 当前负责滚动的元素：简洁风宽屏时是 .app，窄屏时 .app 不滚动，滚的是整个页面 */
function scroller(): Element {
  const app = document.querySelector('.app')!
  return getComputedStyle(app).overflowY === 'auto' ? app : document.scrollingElement!
}

/**
 * 执行中自动滚到最新一步，像终端输出一样；用户往上翻看时不打扰（离底部超过 80px 就不再跟随，滚回底部又恢复）。
 * 盯的是正文的高度（ResizeObserver），不是事件：新的一步要用 0.5 秒长出来，只在收到事件时滚一次会停在半路。
 * 执行结束时过程区自动收起、页面一下子矮了几千像素：结束后把这次执行（收起后的过程区标题 + 回答）滚到屏幕顶部，
 * 从结论开始读（用户没往上翻的话）。只滚到底部的话，回答长一点结论就在屏幕外。
 */
function useFollowBottom(running: boolean, thread: RefObject<HTMLElement | null>) {
  const stick = useRef(true)
  const lastScrollTop = useRef<number | undefined>(undefined)
  // 执行结束时的布局变化不能说明用户的意图，记住执行中最后的跟随状态。
  const following = useRef(false)

  useEffect(() => {
    const onScroll = (event: Event) => {
      const el = scroller()
      if (event.target !== (el === document.scrollingElement ? document : el)) {
        return
      }
      const top = el.scrollTop
      // 自动滚动的通知可能晚于下一批文字撑高正文。同一位置的通知不能算作用户往上翻。
      if (lastScrollTop.current === top) {
        return
      }
      lastScrollTop.current = top
      stick.current = el.scrollHeight - top - el.clientHeight < 80
      if (running) {
        following.current = stick.current
      }
    }
    // 滚动事件不冒泡，用捕获阶段在 document 上统一监听 .app 和整页的滚动
    document.addEventListener('scroll', onScroll, true)
    return () => document.removeEventListener('scroll', onScroll, true)
  }, [running])

  useEffect(() => {
    if (!running) {
      return
    }
    const follow = () => {
      following.current = stick.current
      if (stick.current) {
        const el = scroller()
        el.scrollTop = el.scrollHeight
        lastScrollTop.current = el.scrollTop
      }
    }
    // .thread 的高度随内容增长（.app 的行高取正文实际高度，见 app.css）；内容不满一屏时它被撑满、不变化，本来也不用滚
    const watcher = new ResizeObserver(follow)
    watcher.observe(thread.current!)
    follow()
    return () => watcher.disconnect()
  }, [running, thread])

  useEffect(() => {
    if (running || !following.current) {
      return
    }
    following.current = false
    // 等过程区停留、收起的动画播完（motion.ts），位置才是最终的
    const timer = setTimeout(() => {
      const last = [...document.querySelectorAll('.attempt')].at(-1)
      last?.querySelector('.work')?.scrollIntoView({ block: 'start', behavior: 'smooth' })
    }, FOLD_DELAY_MS + FOLD_MS + 50)
    return () => clearTimeout(timer)
  }, [running])
}
