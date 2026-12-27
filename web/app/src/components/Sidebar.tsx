/*
 * 左侧栏：新提问、我的文件两个按钮 + 历史提问（GET /runs）+ 底部的账号和“退出”（M3a）。
 * 简洁风下平时收成 56px 的图标栏，鼠标移上去展开（纯 CSS，见 styles/clean.css）。
 * 鼠标在历史条目之间移动时，一块底色滑到当前条目（.history-indicator），而不是每条各自变色。
 */

import { useRef } from 'react'

import type { RunStatus, RunSummary } from '../api'
import { navigate } from '../router'
import { Icon } from './Icons'
import { Logo } from './Logo'

// 状态点的样式（base.css 的 .dot）：排队和执行中都显示成“正在跑”的呼吸点
const DOT: Record<RunStatus, string> = {
  queued: 'running',
  running: 'running',
  waiting: 'waiting', // 等用户确认清单
  completed: 'ok',
  failed: 'failed',
  cancelled: 'cancelled',
}

/** 12345678 → “1,234.6 万”；不到 1 万的照样按万显示，单位不变才好和上限比 */
function inWan(tokens: number): string {
  return `${(tokens / 10_000).toLocaleString('en-US', { maximumFractionDigits: 1 })} 万`
}

function isToday(iso: string): boolean {
  return new Date(iso).toDateString() === new Date().toDateString()
}

interface LinkProps {
  run: RunSummary
  active: boolean
  onHover: (el: HTMLElement) => void
}

function RunLink({ run, active, onHover }: LinkProps) {
  const href = `/runs/${run.id}`
  return (
    <a
      className={active ? 'run is-active' : 'run'}
      href={href}
      onMouseEnter={(e) => onHover(e.currentTarget)}
      onClick={(e) => {
        // 拦下浏览器默认的整页跳转，改成前端路由切换；按住 Ctrl 等点击仍交给浏览器（新标签页打开）
        if (e.button === 0 && !e.ctrlKey && !e.metaKey && !e.shiftKey) {
          e.preventDefault()
          navigate(href)
        }
      }}
    >
      <i className={`dot ${DOT[run.status]}`} title={run.status === 'waiting' ? '等你确认清单' : undefined} />
      <span className="run-text">{run.title ?? run.question}</span>
    </a>
  )
}

export interface Quota {
  used: number
  limit: number
  tokens: number // 今天已用的 token
  tokenLimit: number
}

interface Props {
  runs: RunSummary[]
  activeId: number | null
  onFiles: boolean // 现在就在“我的文件”页
  username: string // 空串 = 还不知道是谁（打开页面时 API 连不上），不显示账号
  quota: Quota | null
  onLogout: () => void
}

export function Sidebar({ runs, activeId, onFiles, username, quota, onLogout }: Props) {
  const today = runs.filter((r) => isToday(r.created_at))
  const earlier = runs.filter((r) => !isToday(r.created_at))
  const indicator = useRef<HTMLDivElement>(null)

  // 滑块移到这一条：位置、高度跟着条目走（CSS 过渡 0.3 秒）。刚移进列表时直接到位，不从列表顶部滑下来
  function slideTo(el: HTMLElement) {
    const bar = indicator.current!
    const first = !bar.classList.contains('is-on')
    if (first) {
      bar.style.transition = 'none'
    }
    bar.style.transform = `translateY(${el.offsetTop}px)`
    bar.style.height = `${el.offsetHeight}px`
    if (first) {
      void bar.offsetWidth // 强制浏览器先应用上面的位置，再恢复过渡
      bar.style.transition = ''
    }
    bar.classList.add('is-on')
  }

  return (
    <nav className="sidebar" aria-label="历史提问">
      <div className="brand">
        <Logo className="brand-mark" />
        <span className="brand-rest">Margin</span>
      </div>
      <button className="btn-new" type="button" onClick={() => navigate('/')}>
        <Icon name="plus" />
        <span className="label">新提问</span>
      </button>
      <button
        className={onFiles ? 'btn-new btn-files is-active' : 'btn-new btn-files'}
        type="button"
        onClick={() => navigate('/files')}
      >
        <Icon name="read" />
        <span className="label">我的文件</span>
      </button>
      <span className="rail-only rail-history" aria-hidden="true">
        <Icon name="clock" />
      </span>
      <div className="history" onMouseLeave={() => indicator.current!.classList.remove('is-on')}>
        <div className="history-indicator" ref={indicator} aria-hidden="true" />
        {today.length > 0 && <div className="history-label">今天</div>}
        {today.map((run) => (
          <RunLink key={run.id} run={run} active={run.id === activeId} onHover={slideTo} />
        ))}
        {earlier.length > 0 && <div className="history-label">更早</div>}
        {earlier.map((run) => (
          <RunLink key={run.id} run={run} active={run.id === activeId} onHover={slideTo} />
        ))}
      </div>
      {username && (
        <div className="account">
          <span className="account-name">
            <span className="avatar" aria-hidden="true">{username[0].toUpperCase()}</span>
            <span className="label">{username}</span>
          </span>
          <button className="icon-btn account-logout label" type="button" onClick={onLogout}>
            退出
          </button>
          {quota && (
            <>
              <div className="account-quota label">
                <span>本小时已用</span>
                <span>{quota.used} / {quota.limit} 次</span>
              </div>
              <div
                className={quota.used >= quota.limit ? 'quota is-full' : 'quota'}
                role="progressbar"
                aria-label="本小时提交配额"
                aria-valuemin={0}
                aria-valuemax={quota.limit}
                aria-valuenow={quota.used}
              >
                <i
                  style={{
                    width: `${quota.limit > 0 ? Math.min(100, (quota.used / quota.limit) * 100) : 100}%`,
                  }}
                />
              </div>
              <div className="account-tokens label" title="深度调研开始时会先留出整份预算，做完退回没用掉的">
                <span>今天已用 token</span>
                <span>{inWan(quota.tokens)} / {inWan(quota.tokenLimit)}</span>
              </div>
            </>
          )}
        </div>
      )}
    </nav>
  )
}
