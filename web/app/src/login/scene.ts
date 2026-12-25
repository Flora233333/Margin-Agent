/*
 * 登录页的动态画面：左边三张年报纸（paper.ts）、背景天空（sky.ts）、连到输入框的朱线（thread.ts）。
 *
 * 分工：LoginPage.tsx 用 React 管表单和登录状态；这里直接操作 DOM，每帧更新一次，不经过 React
 * （每秒 60 次 setState 会让整个表单跟着重画）。两边只通过 mountScene 返回的几个函数联系。
 *
 * 纯装饰：对读屏软件隐藏，画面出不来也不影响登录。
 */

import { type Mood, type Stage, spring, still, type Tone } from './math'
import { createPaper } from './paper'
import { createSky } from './sky'
import { createThread, type Targets } from './thread'

const MARK = 'M11 36V13L24 26L37 13V36' // 印章里的 M

const ART_HTML =
  '<svg class="sun-layer" preserveAspectRatio="none"></svg><canvas class="sky-left"></canvas>' +
  '<svg class="star-layer"></svg><svg class="hill-layer" preserveAspectRatio="none"></svg>' +
  '<div class="rig"><div class="corner"></div><svg class="slip" viewBox="0 0 560 680"></svg>' +
  '<svg class="seal" viewBox="0 0 48 48"><rect width="48" height="48" rx="7" fill="var(--red)"/>' +
  `<path d="${MARK}" fill="none" stroke="#fffefa" stroke-width="4.6" stroke-linejoin="round" stroke-linecap="round"/></svg></div>`

const FRONT_HTML =
  '<svg class="pen"><g transform="scale(2)"><g class="ink"></g>' +
  '<circle class="ring" fill="none" stroke="var(--red)" stroke-width="1.3" opacity="0"/>' +
  '<circle class="dot" r="0" fill="var(--red)"/></g></svg><canvas class="sparks"></canvas>'

/** 现在几点，带小数：18:30 = 18.5 */
export function hourNow(): number {
  const now = new Date()
  return now.getHours() + now.getMinutes() / 60
}

/** 自动配色：6 点到 18 点松青，其余夜间 */
export const toneAt = (hour: number): Tone => (hour >= 18 || hour < 6 ? 'night' : 'song')

/** 画面上的钟点：配色和真实时间对得上就用真实时间；手动选了别的，就取那种配色的代表时刻 */
function hourFor(tone: Tone): number {
  const now = hourNow()
  const isNight = tone === 'night'
  if (isNight === (toneAt(now) === 'night')) {
    return now
  }
  return isNight ? 21 : 12
}

export interface SceneView {
  mood: Mood
  tone: Tone
  focus: 'user' | 'pass'
  hidden: number // 有几位数字要遮成圆点
}

export function mountScene(root: HTMLElement, targets: Targets, view: SceneView) {
  const art = root.querySelector<HTMLElement>('.login-art-canvas')!
  const front = root.querySelector<HTMLElement>('.login-front')!
  art.innerHTML = ART_HTML
  front.innerHTML = FRONT_HTML
  // 所有监听都带这个 signal，离开页面时 abort 一次就全部取消
  const cleanup = new AbortController()
  const { signal } = cleanup
  const stage: Stage = {
    root,
    mood: view.mood,
    tone: view.tone,
    born: performance.now() - (still ? 9999 : 0),
    hover: null,
    pin: null,
    mouse: null,
    sway: { x: spring(0, 40, 11), y: spring(0, 40, 11) },
  }
  const paper = createPaper(stage, signal)
  const sky = createSky(stage)
  const thread = createThread(stage, targets, paper, sky)
  let shown = view
  sky.setHour(hourFor(view.tone), true)

  function resize() {
    sky.resize()
    thread.resize()
  }
  resize()

  addEventListener('resize', resize, { signal })
  addEventListener(
    'pointermove',
    (e) => {
      if (e.pointerType !== 'mouse') {
        return // 手指滑动页面时画面不跟着晃
      }
      stage.sway.x.to = e.clientX / innerWidth - 0.5
      stage.sway.y.to = e.clientY / innerHeight - 0.5
      const before = stage.mouse
      stage.mouse = [e.clientX, e.clientY]
      if (before) {
        thread.strum(before, stage.mouse)
      }
    },
    { signal },
  )
  // 点别处、按 Esc 收起出处小签
  addEventListener(
    'pointerdown',
    (e) => {
      if (!(e.target as Element).closest('.cell')) {
        paper.showSource(null)
      }
    },
    { signal },
  )
  addEventListener('keydown', (e) => e.key === 'Escape' && paper.showSource(null), { signal })
  art.addEventListener('mousedown', (e) => e.preventDefault(), { signal }) // 点左边的纸，不抢走输入框的光标

  // 页面一直开着时，太阳跟着时间走
  const clock = setInterval(() => sky.setHour(hourFor(stage.tone)), 60_000)

  let last = performance.now()
  let raf = requestAnimationFrame(function tick(t) {
    const dt = Math.min(0.033, Math.max(0.001, (t - last) / 1000)) // 切到别的标签页再回来，不会一步跳很远
    last = t
    stage.sway.x.step(dt)
    stage.sway.y.step(dt)
    paper.frame(t, dt)
    thread.frame(t, dt)
    sky.frame(t, dt)
    raf = requestAnimationFrame(tick)
  })

  return {
    /** React 那边的状态变了 */
    update(next: SceneView) {
      stage.mood = next.mood
      stage.tone = next.tone
      if (next.tone !== shown.tone) {
        sky.setHour(hourFor(next.tone))
      }
      if (next.focus !== shown.focus) {
        thread.setFocus(next.focus)
        paper.look(next.focus === 'user' ? 0 : 1) // 填用户名看收入页，填密码翻到利润页
      }
      if (next.mood === 'busy' && shown.mood !== 'busy') {
        stage.hover = null
        paper.showSource(null)
      }
      paper.hideDigits(next.hidden)
      shown = next
    },
    /** 打了一个字：线轻轻荡一下 */
    typed() {
      thread.pluck(0.9, Math.random() < 0.5 ? -95 : 95, 0.05)
      paper.showSource(null)
    },
    /** 登录成功，盖章落下 */
    stamp() {
      paper.stamp()
      thread.pluck(0.1, 160)
      const seal = root.querySelector('.seal')!.getBoundingClientRect()
      sky.burst(seal.left + seal.width / 2, seal.top + seal.height / 2, 60, 170, seal.width)
    },
    destroy() {
      cleanup.abort()
      clearInterval(clock)
      cancelAnimationFrame(raf)
      thread.destroy()
      art.innerHTML = ''
      front.innerHTML = ''
    },
  }
}

export type Scene = ReturnType<typeof mountScene>
