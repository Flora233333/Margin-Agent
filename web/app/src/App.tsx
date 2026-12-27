/*
 * 整个应用的骨架：左侧栏（历史提问、账号）+ 按地址显示的页面；没登录时只有登录页。
 *
 * 登录（M3a）：
 *   - 打开页面先问一次 GET /auth/me“我是谁”，问到之前什么都不画（不然没登录的人会先看到页面闪一下再跳走）；
 *   - 任何请求收到 401 → 跳登录页，带上现在的地址（登录后回来）。之前是登录着的，就是“登录过期”，登录页顶上说一声；
 *   - 登录成功回到原来的页面；退出后回登录页。换了人，历史列表清空重取，不会看到上一个人的题。
 *
 * 历史列表和侧栏底部的本小时提交配额只在“可能变了”的时候重新取一次：登录后、提交了新题、点重新生成、
 * 收到 429 超限提示，或某道题执行结束（RunPage 通知）。不定时轮询——对小规模工作台足够直接易懂。
 */

import { useCallback, useEffect, useRef, useState } from 'react'
import {
  bumpSession,
  getMe,
  getSessionVersion,
  listRuns,
  logout,
  type Me,
  type RunSummary,
  setUnauthorizedHandler,
} from './api'
import { LOGIN_PATH, loginPath, safeNext } from './auth'
import { Composer } from './components/Composer'
import { IconSprite } from './components/Icons'
import { type Quota, Sidebar } from './components/Sidebar'
import { LoginPage } from './pages/LoginPage'
import { NotFound } from './pages/NotFound'
import { RunPage } from './pages/RunPage'
import { matchRoute, navigate, usePath } from './router'

function NewRunPage({
  onCreated,
  onQuotaChanged,
}: {
  onCreated: (runId: number) => void
  onQuotaChanged: () => void
}) {
  return (
    <main className="main">
      <div className="thread">
        <div className="empty">
          <h1 className="empty-title">问一个关于债券募集说明书的问题</h1>
          <p>Margin 会检索原文、逐步核对，并给出可以点回原文的引用。</p>
        </div>
      </div>
      <Composer onCreated={onCreated} onQuotaChanged={onQuotaChanged} />
    </main>
  )
}

// 当前用户：undefined = 正在问后端；null = 没登录；字符串 = 用户名
// （空串 = 打开页面时 API 连不上、不知道是谁：照常显示页面，各个请求自己报“连不上服务器”）
type Who = undefined | null | string

function quotaOf(me: Me): Quota {
  return { used: me.quota_used, limit: me.quota_limit, tokens: me.tokens_today, tokenLimit: me.daily_token_limit }
}

/** 登录后该去的页面：地址栏里的 next，没有就是首页 */
function nextPage(): string {
  return safeNext(new URLSearchParams(window.location.search).get('next'))
}

export function App() {
  const route = matchRoute(usePath())
  const [who, setWho] = useState<Who>()
  const [quota, setQuota] = useState<Quota | null>(null)
  const [runs, setRuns] = useState<RunSummary[]>([])
  // 401 的处理函数只在启动时设置一次，要从它里面读“最新的”当前用户，所以另存一份在 ref 里
  const whoRef = useRef<Who>(undefined)
  // 同一个会话里连续两次刷新配额时，只采用最后发出的那一次，防早发晚到的旧响应把刚增长的数字盖回去
  const quotaSeqRef = useRef(0)
  const changeWho = useCallback((next: Who, nextQuota: Quota | null = null) => {
    bumpSession() // 退出后即使用同一个用户名重新登录，也是一轮新会话
    quotaSeqRef.current += 1
    whoRef.current = next
    setWho(next)
    setQuota(nextQuota)
  }, [])

  const reloadRuns = useCallback(() => {
    const version = getSessionVersion()
    // 列表取失败不影响主流程（左栏暂时是旧的），只在控制台留个记录；
    // 若请求途中切换了账号，丢弃上一会话晚到的结果，避免写进当前侧栏
    listRuns().then(
      (items) => {
        if (getSessionVersion() === version) {
          setRuns(items)
        }
      },
      (e) => console.warn('历史列表加载失败', e),
    )
  }, [])

  const refreshQuota = useCallback(() => {
    const version = getSessionVersion()
    const seq = ++quotaSeqRef.current
    getMe().then(
      (me) => {
        if (getSessionVersion() !== version || quotaSeqRef.current !== seq) {
          return
        }
        // 另一个同源标签页若刚切换过登录账号，cookie 已变成新用户：同步切过去并重取历史，不把别人的配额挂在旧名字下
        if (me.username !== whoRef.current) {
          changeWho(me.username, quotaOf(me))
          setRuns([])
          reloadRuns()
          return
        }
        setQuota(quotaOf(me))
      },
      (e) => console.warn('配额刷新失败', e),
    )
  }, [changeWho, reloadRuns])

  useEffect(() => {
    setUnauthorizedHandler(() => {
      const expired = !!whoRef.current // 之前确实登录着（知道用户名）= 这次是过期了
      changeWho(null)
      setRuns([])
      // 已经在登录页（登录页自己打开时问 /auth/me 也会 401）就不动，免得把地址里的 next 弄丢
      if (window.location.pathname !== LOGIN_PATH) {
        navigate(loginPath(window.location.pathname, expired), { replace: true })
      }
    })
    const version = getSessionVersion()
    getMe().then(
      (me) => {
        if (getSessionVersion() !== version) {
          return
        }
        changeWho(me.username, quotaOf(me))
        reloadRuns()
        // 已经登录着又打开登录页（收藏的地址、别人发的链接）：不用再登一次，直接去该去的页面
        if (window.location.pathname === LOGIN_PATH) {
          navigate(nextPage(), { replace: true })
        }
      },
      (e) => getSessionVersion() === version && e.status !== 401 && changeWho(''), // 401 已经由上面的处理函数接手
    )
  }, [changeWho, reloadRuns])

  const onLoggedIn = useCallback(
    (me: Me) => {
      changeWho(me.username, quotaOf(me))
      setRuns([])
      reloadRuns()
      navigate(nextPage(), { replace: true })
    },
    [changeWho, reloadRuns],
  )

  const onLogout = useCallback(() => {
    // 点退出的瞬间先作废当前会话在途的请求；等退出请求返回后再跳登录页，确保服务端 session 已清掉
    // （断网失败也照样回登录页：本地当作已退出，cookie 留在浏览器里，下次退出或过期时清掉）
    bumpSession()
    quotaSeqRef.current += 1
    void logout()
      .catch(() => {})
      .finally(() => {
        changeWho(null)
        setRuns([])
        navigate(LOGIN_PATH, { replace: true })
      })
  }, [changeWho])

  const onCreated = useCallback(
    (runId: number) => {
      navigate(`/runs/${runId}`)
      reloadRuns()
      refreshQuota()
    },
    [reloadRuns, refreshQuota],
  )

  if (who === undefined) {
    return null // 正在确认是谁（登录页也等：已经登录的人不该先看到登录框闪一下）
  }
  if (route.page === 'login') {
    return (
      <>
        <IconSprite />
        <LoginPage onLoggedIn={onLoggedIn} />
      </>
    )
  }
  if (who === null) {
    return null // 没登录，正在跳登录页
  }
  return (
    <div className="app">
      <IconSprite />
      <Sidebar
        runs={runs}
        activeId={route.page === 'run' ? route.runId : null}
        username={who}
        quota={quota}
        onLogout={onLogout}
      />
      {route.page === 'new' && <NewRunPage onCreated={onCreated} onQuotaChanged={refreshQuota} />}
      {route.page === 'run' && (
        // key：换一道题或换账号时 RunPage 整个重建，题目、事件流（useRunStream）、“加载中…”的计时都从头开始
        <RunPage
          key={`${who}:${route.runId}`}
          runId={route.runId}
          runs={runs}
          onCreated={onCreated}
          onRunsChanged={reloadRuns}
          onQuotaChanged={refreshQuota}
        />
      )}
      {route.page === 'not-found' && <NotFound />}
    </div>
  )
}
