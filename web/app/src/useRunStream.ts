/*
 * 订阅一道题的事件流（SSE），返回合并好的时间线。用法：const { timeline, connection } = useRunStream(runId, 已经有几次执行, ...)
 * 一个组件实例只对应一个 runId（RunPage 用 key={runId} 保证换题时整个重建）。
 *
 * EventSource 是浏览器自带的 SSE 客户端，它自己会断线重连，并在请求头 Last-Event-ID 里带上最后收到的 id。
 * 这里还要补四件它不管的事：
 *   1. 正常结束：服务端推完结束事件就关闭连接，EventSource 会把这当成“断线”，过几秒又连上来，
 *      然后服务端又立刻关闭……所以一旦最近一次执行已经结束（isSettled），就主动 close()。
 *   2. 放弃重连：重连时如果收到的不是 200 的事件流（例如 API 重启期间，Vite 代理返回 502），
 *      EventSource 会永久放弃（readyState 变成 CLOSED）。这时自己隔 2 秒新建一个，用 ?after=lastSeq 从断点接上。
 *      登录过期时事件流也是这样被放弃的（401），但 EventSource 拿不到状态码，分不清是 401 还是 502：
 *      所以放弃时问一次 GET /auth/me，是 401 就由 api.ts 的统一处理跳登录页（M3a），不是就照常重连。
 *   3. 半死的连接：API 进程被杀时，中间的代理不一定把浏览器这一侧的连接关掉（M2 联调时 Vite 代理就是这样），
 *      浏览器以为连接还在，永远等下去，也不会触发重连。服务端空闲时每 10 秒发一个心跳（event: ping），
 *      所以超过 25 秒什么都没收到，就认定连接已断，关掉重建。
 *   4. 重新打开：用户点“重新生成”时流已经关了，reopen(第几次执行) 新建一个，同样从 lastSeq 之后接收。
 *      新的执行还没出现时，时间线上最后一次执行是旧的、已经结束的：这时断线要重连，不能当成正常结束。
 * 另外返回 caughtUp：服务端补发完历史事件时发 event: caught_up，之后到的才是“正在发生”的。
 * 执行中刷新页面，历史事件一下子全部到达，界面上要区分回放和实时的地方用它（例如新来源卡片的连线）。
 */

import { useCallback, useEffect, useRef, useState } from 'react'
import { eventsUrl, getMe } from './api'
import { applyEvent, EMPTY_TIMELINE, isSettled, type StreamEvent, type Timeline } from './timeline'

const PERSISTENT = [
  'attempt_queued',
  'attempt_started',
  'run_understood',
  'step',
  'answer_written',
  'attempt_finished',
  'attempt_failed',
  'attempt_cancelled',
  'checklist_proposed',
  'attempt_waiting',
  'checklist_confirmed',
  'item_started',
  'item_finished',
] as const
const RETRY_MS = 2000
const SILENCE_MS = 25_000 // 服务端心跳间隔 10 秒（api.py 的 SSE_FALLBACK_SECONDS），留出两次多一点的余量

// connecting：正在建立；open：已连上；retrying：断了，正在重连；closed：执行结束，已主动关闭
export type Connection = 'connecting' | 'open' | 'retrying' | 'closed'

export function useRunStream(runId: number, attempts: number, onSettled: () => void) {
  const [timeline, setTimeline] = useState<Timeline>(EMPTY_TIMELINE)
  const [connection, setConnection] = useState<Connection>('connecting')
  const [generation, setGeneration] = useState(0) // 加 1 就重新打开一个 EventSource
  const [caughtUp, setCaughtUp] = useState(false)
  // 事件处理函数里要读“最新的”时间线（判断是否已结束、从哪个 seq 接上），state 在下次渲染前读不到新值，所以另存一份在 ref 里
  const timelineRef = useRef(EMPTY_TIMELINE)
  const awaited = useRef(attempts) // 在等第几次执行的事件：前面几次的结束都不算结束
  // 回调也存进 ref：每次渲染传进来的是新函数，但不应该因此关掉重开 EventSource
  const onSettledRef = useRef(onSettled)
  useEffect(() => {
    onSettledRef.current = onSettled
    awaited.current = Math.max(awaited.current, attempts)
  })

  useEffect(() => {
    let source: EventSource
    let retryTimer: ReturnType<typeof setTimeout> | undefined
    let silenceTimer: ReturnType<typeof setTimeout> | undefined

    /** 收到任何东西（持久事件、片段、心跳）都说明连接活着：重新开始计时（第 3 件事） */
    function alive() {
      clearTimeout(silenceTimer)
      silenceTimer = setTimeout(() => {
        source.close()
        setConnection('retrying')
        open()
      }, SILENCE_MS)
    }

    function apply(event: StreamEvent) {
      alive()
      timelineRef.current = applyEvent(timelineRef.current, event)
      setTimeline(timelineRef.current)
    }

    // 不在这里设 connecting：重连时状态要一直是 retrying（页面显示“正在重连”），直到 onopen 真的连上。
    // 以前这里设回 connecting：API 停机时每 2 秒重试一次，提示就跟着闪掉一次（e2e 里数到 4 次）
    function open() {
      source = new EventSource(eventsUrl(runId, timelineRef.current.lastSeq))
      alive() // 连接一直建立不起来（请求挂住）也算断了
      source.onopen = () => {
        alive()
        setConnection('open')
      }
      for (const type of PERSISTENT) {
        source.addEventListener(type, (e) => {
          // 持久事件的 SSE id 就是 seq
          apply({ type, seq: Number(e.lastEventId), data: JSON.parse(e.data) } as StreamEvent)
        })
      }
      source.addEventListener('delta', (e) => apply({ type: 'delta', data: JSON.parse(e.data) }))
      source.addEventListener('ping', alive)
      source.addEventListener('caught_up', () => {
        apply({ type: 'caught_up' })
        setCaughtUp(true)
      })
      source.onerror = () => {
        const latest = timelineRef.current.attempts.at(-1)
        if (latest && latest.no >= awaited.current && isSettled(timelineRef.current)) {
          clearTimeout(silenceTimer)
          source.close() // 第 1 件事：正常结束
          setConnection('closed')
          onSettledRef.current()
        } else if (source.readyState === EventSource.CLOSED) {
          clearTimeout(silenceTimer)
          setConnection('retrying') // 第 2 件事：浏览器放弃了，自己重建
          retryTimer = setTimeout(open, RETRY_MS)
          // 是不是登录过期了：401 时 getMe 会触发跳登录页（这个组件随之卸载、重连取消）；
          // 其他错误（API 还没起来）不用管，2 秒后照常重连
          getMe().catch(() => {})
        } else {
          setConnection('retrying') // 浏览器正在自动重连（带 Last-Event-ID）；挂住的话由心跳计时兜底
        }
      }
    }

    open()
    return () => {
      source.close()
      clearTimeout(retryTimer)
      clearTimeout(silenceTimer)
    }
  }, [runId, generation])

  const reopen = useCallback((attemptNo: number) => {
    awaited.current = attemptNo
    setConnection('connecting')
    setGeneration((g) => g + 1)
  }, [])
  return { timeline, connection, caughtUp, reopen }
}
