/*
 * 登录页 /login。左边是三张比亚迪年报纸，一根朱线从纸上的数字连到当前的输入框；右边是登录表单。
 * 画面在 src/login/（直接操作 DOM，每秒 60 帧），这个文件只管表单和登录状态。
 * 没有注册入口：账号由管理员用 scripts/create_user.py 创建（D30）。
 *
 * 地址参数（App 跳过来时带上，见 auth.ts 的 loginPath）：
 *   next     登录后回到哪个页面（只接受本站路径，safeNext）
 *   expired  1 = 之前登录着、现在过期了，标题下面提示重新登录
 *
 * 几种状态：
 *   登录中        按钮写“登录中…”、不能再点，输入框只读，朱线接到按钮上
 *   登录成功      纸上盖章，停一下再进入页面
 *   密码不对      401：密码框标红并清空、焦点回到密码框；不区分用户名错还是密码错
 *   尝试太多      429：按 Retry-After 算出到期时刻，到点按钮自动恢复；锁的是用户名，换个账号能登录
 *   其他错误      连不上服务器、503 等：同一位置提示，密码留着，不标红（不是密码的错）
 */

import { type FormEvent, useEffect, useRef, useState } from 'react'
import { ApiError, login, type Me } from '../api'
import { lockedMessage } from '../auth'
import { type Mood, still, type Tone } from '../login/math'
import { hourNow, mountScene, type Scene, toneAt } from '../login/scene'

const STAMP_AT_MS = 200 // 登录成功后多久落章
const ENTER_AFTER_MS = still ? 0 : 900 // 看清盖章再进入页面；系统设了“减少动画”就不等

const TONE_KEY = 'margin-login-tone' // 手动选的配色记在浏览器里，下次打开还是它
const TONE_LABEL = { auto: '自动', song: '松青', mi: '米白', night: '夜间' }
type ToneChoice = keyof typeof TONE_LABEL
const TONE_CHOICES = Object.keys(TONE_LABEL) as ToneChoice[]

const LOGO = 'M11 36V13L24 26L37 13V36'

function savedTone(): ToneChoice {
  const saved = localStorage.getItem(TONE_KEY) as ToneChoice
  return TONE_CHOICES.includes(saved) ? saved : 'auto' // 用户可以改 localStorage，不认识的值当作没选
}

/** 当前配色。自动时白天松青、夜里墨蓝，页面一直开着也会跟着换 */
function useTone(): [Tone, ToneChoice, () => void] {
  const [choice, setChoice] = useState(savedTone)
  const [auto, setAuto] = useState(() => toneAt(hourNow()))
  useEffect(() => {
    const timer = setInterval(() => setAuto(toneAt(hourNow())), 60_000)
    return () => clearInterval(timer)
  }, [])
  function next() {
    const following = TONE_CHOICES[(TONE_CHOICES.indexOf(choice) + 1) % TONE_CHOICES.length]
    localStorage.setItem(TONE_KEY, following)
    setChoice(following)
  }
  return [choice === 'auto' ? auto : choice, choice, next]
}

interface Problem {
  field: 'user' | 'pass'
  text: string
  invalid: boolean // 输入框要不要标红
}

export function LoginPage({ onLoggedIn }: { onLoggedIn: (me: Me) => void }) {
  const [expired] = useState(() => new URLSearchParams(window.location.search).get('expired') === '1')
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [showPassword, setShowPassword] = useState(false)
  const [capsLock, setCapsLock] = useState(false)
  const [focus, setFocus] = useState<'user' | 'pass'>('user')
  const [stage, setStage] = useState<'form' | 'busy' | 'in'>('form')
  const [problem, setProblem] = useState<Problem | null>(null)
  // 用户名 → 锁到什么时刻。后端按用户名锁，所以这里也分开记：a 被锁住，换成 b 照样能登录，换回 a 还是锁着
  const [locks, setLocks] = useState<ReadonlyMap<string, number>>(new Map())
  const [now, setNow] = useState(() => Date.now())
  const [tone, toneChoice, nextTone] = useTone()

  const rootRef = useRef<HTMLDivElement>(null)
  const userBoxRef = useRef<HTMLDivElement>(null)
  const passBoxRef = useRef<HTMLDivElement>(null)
  const buttonRef = useRef<HTMLButtonElement>(null)
  const userRef = useRef<HTMLInputElement>(null)
  const passRef = useRef<HTMLInputElement>(null)
  const sceneRef = useRef<Scene | null>(null)

  const secondsLeft = Math.max(0, Math.ceil(((locks.get(username.trim()) ?? 0) - now) / 1000))
  const locked = secondsLeft > 0
  const shownProblem: Problem | null = locked
    ? { field: 'pass', text: lockedMessage(secondsLeft), invalid: false }
    : problem
  const mood: Mood = stage !== 'form' ? stage : shownProblem ? 'slack' : 'idle'
  // 输密码时纸上的大数字跟着一位位变成圆点；点小眼睛就一起显示出来
  const hidden = focus === 'pass' && !showPassword ? password.length : 0

  // 画面只在进入页面时搭一次，离开时拆掉；之后的变化由下面的 update 告诉它
  const viewRef = useRef({ mood, tone, focus, hidden })
  useEffect(() => {
    const targets = { user: userBoxRef.current!, pass: passBoxRef.current!, button: buttonRef.current! }
    const scene = mountScene(rootRef.current!, targets, viewRef.current)
    sceneRef.current = scene
    return () => scene.destroy()
  }, [])
  useEffect(() => {
    sceneRef.current!.update({ mood, tone, focus, hidden })
  }, [mood, tone, focus, hidden])

  // 被锁住时每秒看一次表：提示里的分钟数跟着变，到点后按钮自动恢复
  useEffect(() => {
    if (!locked) {
      return
    }
    const timer = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [locked])

  // 大写锁定没有单独的事件，只能在按键、点击时顺便看一眼
  useEffect(() => {
    const check = (e: KeyboardEvent | PointerEvent) => {
      // 浏览器自动填充密码时也会发 keydown，但那是个普通事件，没有 getModifierState
      if ('getModifierState' in e) {
        setCapsLock(e.getModifierState('CapsLock'))
      }
    }
    addEventListener('keydown', check)
    addEventListener('keyup', check)
    addEventListener('pointerdown', check)
    return () => {
      removeEventListener('keydown', check)
      removeEventListener('keyup', check)
      removeEventListener('pointerdown', check)
    }
  }, [])

  /** 用户开始改输入：上一次的“密码不对”“连不上服务器”就过时了 */
  function typed() {
    setProblem(null)
    setNow(Date.now()) // 没锁住时不走表，换回被锁的用户名要按现在的时刻算剩余时间
    sceneRef.current!.typed()
  }

  async function submit(e: FormEvent) {
    e.preventDefault()
    const name = username.trim()
    if (stage !== 'form' || locked) {
      return
    }
    if (!name) {
      setProblem({ field: 'user', text: '请输入用户名', invalid: true })
      userRef.current!.focus()
      return
    }
    if (!password) {
      setProblem({ field: 'pass', text: '请输入密码', invalid: true })
      passRef.current!.focus()
      return
    }
    setStage('busy')
    setProblem(null)
    try {
      const me = await login(name, password)
      setStage('in')
      setTimeout(() => sceneRef.current!.stamp(), Math.min(STAMP_AT_MS, ENTER_AFTER_MS))
      setTimeout(() => onLoggedIn(me), ENTER_AFTER_MS)
    } catch (e) {
      const err = e as ApiError
      setStage('form')
      passRef.current!.focus()
      if (err.status === 401) {
        setPassword('')
        setProblem({ field: 'pass', text: '用户名或密码不对', invalid: true })
      } else if (err.status === 429) {
        setPassword('')
        setLocks(new Map(locks).set(name, Date.now() + err.retryAfter * 1000))
        setNow(Date.now())
      } else {
        setProblem({ field: 'pass', text: err.message.replace(/。$/, ''), invalid: false })
      }
    }
  }

  /** 输入框下面固定留一行的位置，出现提示时按钮不会跳 */
  function message(field: Problem['field']) {
    return (
      <div className="login-message">
        {shownProblem?.field === field && <p role="alert">{shownProblem.text}</p>}
      </div>
    )
  }
  const invalid = (field: Problem['field']) => shownProblem?.field === field && shownProblem.invalid
  const busy = stage !== 'form'

  return (
    <div className={`login-page ${stage === 'in' ? 'is-in' : ''}`} data-tone={tone} ref={rootRef}>
      <section className="login-art" aria-hidden="true">
        <div className="login-art-canvas" />
        <div className="login-brand">
          <svg viewBox="0 0 48 48" fill="none" stroke="currentColor">
            <rect x="1.5" y="1.5" width="45" height="45" rx="9" strokeWidth="3" />
            <path d={LOGO} strokeWidth="4" strokeLinejoin="round" strokeLinecap="round" />
          </svg>
          Margin
        </div>
        <p className="login-motto">朱丝系卷 · 落墨有据</p>
      </section>

      <main className="login-main">
        <canvas className="sky-right" aria-hidden="true" />
        <form className="login-form" onSubmit={submit} noValidate>
          <h1>登录</h1>
          {expired && <p className="login-expired">登录已过期，请重新登录</p>}

          <div className={invalid('user') ? 'login-field is-invalid' : 'login-field'}>
            <label htmlFor="login-username">用户名</label>
            {/* is-tied（朱线接上了）由 thread.ts 加在 .login-box 上，所以它的 className 不能随状态变，否则 React 会冲掉 */}
            <div className="login-box" ref={userBoxRef}>
              <input
                ref={userRef}
                id="login-username"
                name="username"
                autoComplete="username"
                autoCapitalize="none"
                spellCheck={false}
                autoFocus
                readOnly={busy}
                aria-invalid={invalid('user')}
                value={username}
                onFocus={() => setFocus('user')}
                onChange={(e) => {
                  setUsername(e.target.value)
                  typed()
                }}
              />
              <svg className="login-border" aria-hidden="true" />
            </div>
            {message('user')}
          </div>

          <div className={invalid('pass') ? 'login-field is-invalid' : 'login-field'}>
            <label htmlFor="login-password">密码</label>
            <span className={capsLock ? 'login-caps is-on' : 'login-caps'} role="status">
              {capsLock && '大写已开'}
            </span>
            <div className="login-box" ref={passBoxRef}>
              <input
                ref={passRef}
                id="login-password"
                name="password"
                type={showPassword ? 'text' : 'password'}
                autoComplete="current-password"
                readOnly={busy}
                aria-invalid={invalid('pass')}
                value={password}
                onFocus={() => setFocus('pass')}
                onChange={(e) => {
                  setPassword(e.target.value)
                  typed()
                }}
              />
              {/* aria-label 不含“密码”二字，免得测试按标签找密码框时找到两个 */}
              <button
                className={showPassword ? 'login-eye is-open' : 'login-eye'}
                type="button"
                aria-label={showPassword ? '隐藏明文' : '显示明文'}
                onClick={() => {
                  setShowPassword(!showPassword)
                  passRef.current!.focus()
                }}
              >
                <svg viewBox="0 0 24 24" aria-hidden="true">
                  <path d="M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12Z" />
                  <circle cx="12" cy="12" r="2.8" />
                  <path className="login-eye-slash" pathLength="1" d="M4.5 19.5 19.5 4.5" />
                </svg>
              </button>
              <svg className="login-border" aria-hidden="true" />
            </div>
            {message('pass')}
          </div>

          <button className="login-submit" ref={buttonRef} type="submit" disabled={busy || locked} aria-busy={busy}>
            {stage === 'busy' ? '登录中…' : '登录'}
          </button>
          <p className="login-foot">账号由管理员创建</p>
        </form>
        <button className="login-tone" type="button" onClick={nextTone}>
          配色：{TONE_LABEL[toneChoice]}
        </button>
      </main>
      <div className="login-front" aria-hidden="true" />
    </div>
  )
}
