/*
 * 朱线：绕住纸上一个数字，拐一个松松的弯，接到右边当前的输入框（登录中接到按钮）。
 *
 *   形状  像套绳一样绕住数字，从右下角出来，水平地接进输入框；整条线重新均匀取点再抹平，没有折角。
 *   笔迹  不是等粗的线，而是按走向有粗细、两头收尖的一笔，所以画的是一圈轮廓（填充），不是描边。
 *   动作  弯处慢、直处快；换目标时旧线从尾巴开始被抽进输入框，新线同时画出来，不倒退。
 *   质感  接上以后这段线是一根绷着的弦，落点、打字、鼠标划过都会让它荡一下（见 createString）。
 */

import { abs, atan2, clamp, cos, easeOut, floor, hypot, isSmall, max, min, mix, PI, sin, smooth, spring, type Stage, still } from './math'
import { W } from './pages'
import type { Paper } from './paper'
import type { Sky } from './sky'

type Point = [number, number]

/** 从输入框左边中点出发、上下各绕半圈的边框，线接上时画出来 */
function drawBorder(box: HTMLElement) {
  const w = box.offsetWidth - 1
  const h = box.offsetHeight - 1
  const r = 11.5
  const m = h / 2
  const arc = `A${r} ${r} 0 0`
  const up = `M1 ${m}V${r + 1}${arc} 1 ${r + 1} 1H${w - r}${arc} 1 ${w} ${r + 1}V${m + 2}`
  const down = `M1 ${m}V${h - r}${arc} 0 ${r + 1} ${h}H${w - r}${arc} 0 ${w} ${h - r}V${m - 2}`
  box.querySelector('.login-border')!.innerHTML = `<path pathLength="1" d="${up}"/><path pathLength="1" d="${down}"/>`
}

/**
 * 一根两头固定的弦（一维波动方程）：56 小段，每段记偏移 u 和速度 v，
 * 每段被左右邻居拉回去，再乘一点阻力，拨一下就会来回荡、慢慢停。
 */
function createString() {
  const N = 56
  const u = new Float32Array(N + 1)
  const v = new Float32Array(N + 1)
  return {
    /** 在 at（0～1）处拨一下 */
    pluck(at: number, force: number, width = 0.07) {
      if (!still) {
        for (let i = 1; i < N; i++) {
          v[i] += force * Math.exp(-(((i / N - at) / width) ** 2))
        }
      }
    },
    /** 登录中：一串小波从数字往按钮走 */
    hum(t: number, dt: number) {
      if (!still) {
        v[2] += sin(t * 0.021) * 900 * dt
      }
    },
    step(dt: number) {
      const h = dt / 4 // 一帧分四小步算，步子太大会算飞
      const stiffness = (N * 1.5) ** 2
      for (let k = 0; k < 4; k++) {
        for (let i = 1; i < N; i++) {
          v[i] += (stiffness * (u[i - 1] - 2 * u[i] + u[i + 1]) - 4.2 * v[i]) * h
        }
        for (let i = 1; i < N; i++) {
          u[i] = max(-26, min(26, u[i] + v[i] * h))
        }
      }
    },
    /** q（0～1）处现在偏了多少 */
    offset(q: number) {
      const s = q * N
      const i = floor(s)
      return mix(u[i], u[min(N, i + 1)], s - i)
    },
  }
}

/** 一条线的中心线：均匀的点，joint 之前绕着数字，之后通向输入框 */
interface Route {
  points: Point[]
  joint: number
}

/** 三次贝塞尔曲线上的一点 */
function bezier(p: Point[], q: number): Point {
  const n = 1 - q
  const at = (j: 0 | 1) => n ** 3 * p[0][j] + 3 * n * n * q * p[1][j] + 3 * n * q * q * p[2][j] + q ** 3 * p[3][j]
  return [at(0), at(1)]
}

interface Target {
  x: number
  y: number
  slack: number // 0 绷着，1 松下来（没登上时）
  loop: number // 中间那个小弯，0 没有 ～ 1 完整一圈
  breeze: number // 平时轻轻上下飘
}

/** 从数字到输入框的路线。box 是数字在纸上的位置，target 是屏幕上的终点 */
function planRoute(rig: DOMRect, box: DOMRect, { x: tx, y: ty, slack, loop, breeze }: Target): Route {
  const k = rig.width / W
  const cx = rig.left + (box.x + box.width / 2) * k
  const cy = rig.top + (box.y + box.height * 0.5) * k
  const rx = (box.width / 2 + 12 + box.height * 0.18) * k
  const ry = (box.height * 0.36 + 7) * k
  const raw: Point[] = []
  // 绕数字一圈：比椭圆方一点，起笔处张开一点，像手画的圈
  const squarish = (n: number) => Math.sign(n) * abs(n) ** 0.72
  for (let i = 0; i <= 120; i++) {
    const q = i / 120
    const a = 0.55 - q * (2 * PI - 0.32)
    const open = 1 + 0.13 * (1 - clamp(q / 0.16)) ** 2
    raw.push([cx + squarish(cos(a)) * rx * open, cy + squarish(sin(a)) * ry * open - squarish(cos(a)) * 2.2])
  }
  if (!isSmall()) {
    const end = raw[120]
    const before = raw[114]
    const length = hypot(end[0] - before[0], end[1] - before[1]) || 1
    const ux = (end[0] - before[0]) / length // 圈画完时的方向，接下去的线要顺着它
    const uy = (end[1] - before[1]) / length
    const dx = tx - end[0]
    const dy = ty - end[1]
    const span = max(50, hypot(dx, dy))
    const drop = slack * min(170, span * 0.36)
    const down = clamp(dy / 120) // 往下连时先平着走出纸面再落，不压到下面的数字
    const plain: Point[] = [
      end,
      [
        mix(end[0] + ux * span * 0.36, end[0] + dx * 0.78, down),
        end[1] + uy * span * 0.2 * (1 - down * 0.6) + breeze + drop * 0.35,
      ],
      [mix(tx - span * 0.4, tx - dx * 0.3, down), ty + breeze * 0.6 + drop],
      [tx, ty],
    ]
    // 带小弯的走法分三段：先平着出纸面，绕一个圆环，再落向输入框；三段在接头处方向一致
    const looped = loop * smooth((span - 300) / 40) * smooth((dy + 60) / 80)
    const radius = min(27, span * 0.062)
    const px = end[0] + dx * 0.69
    const py = end[1] + min(34, max(-10, dy * 0.28)) + breeze
    const turn = 2 * PI - 0.95 * clamp(dy / 210)
    const ring = (c: number): Point => {
      const r = radius * (1.2 - (0.3 * c) / turn)
      const y = (1 - cos(c)) * r
      return [px + sin(c) * r * 1.15 + (radius * 1.15 * c) / turn + y * 0.16, py - y]
    }
    const out = ring(turn)
    const outAngle = 2 * PI - turn
    const rest = hypot(tx - out[0], ty - out[1])
    const lead: Point[] = [
      end,
      [end[0] + ux * (px - end[0]) * 0.4, end[1] + uy * (px - end[0]) * 0.3],
      [px - (px - end[0]) * 0.45, py],
      [px, py],
    ]
    const land: Point[] = [
      out,
      [out[0] + cos(outAngle) * rest * 0.46, out[1] + sin(outAngle) * rest * 0.46],
      [tx - rest * 0.45, ty + breeze * 0.2],
      [tx, ty],
    ]
    for (let i = 1; i <= 240; i++) {
      const q = i / 240
      const straight = bezier(plain, q)
      const curly =
        q < 0.35 ? bezier(lead, q / 0.35) : q < 0.68 ? ring(((q - 0.35) / 0.33) * turn) : bezier(land, (q - 0.68) / 0.32)
      raw.push([mix(straight[0], curly[0], looped), mix(straight[1], curly[1], looped)])
    }
  }
  return resample(raw)
}

/** 重新均匀取点（约 3 像素一个），再抹平十遍 */
function resample(raw: Point[]): Route {
  let total = 0
  let jointAt = 0
  const travelled = raw.map((p, i) => {
    if (i > 0) {
      total += hypot(p[0] - raw[i - 1][0], p[1] - raw[i - 1][1])
    }
    if (i === 120) {
      jointAt = total
    }
    return total
  })
  const count = max(60, Math.round(total / 3))
  let points: Point[] = []
  let j = 0
  for (let i = 0; i <= count; i++) {
    const s = (total * i) / count
    while (j < raw.length - 2 && travelled[j + 1] < s) {
      j++
    }
    const q = clamp((s - travelled[j]) / (travelled[j + 1] - travelled[j] || 1))
    points.push([mix(raw[j][0], raw[j + 1][0], q), mix(raw[j][1], raw[j + 1][1], q)])
  }
  for (let round = 0; round < 10; round++) {
    points = points.map((_, i) => {
      const reach = min(3, i, count - i) // 两头不动，中间每个点取左右几个的平均
      let x = 0
      let y = 0
      for (let n = -reach; n <= reach; n++) {
        x += points[i + n][0]
        y += points[i + n][1]
      }
      return [x / (2 * reach + 1), y / (2 * reach + 1)]
    })
  }
  return { points, joint: Math.round((jointAt / total) * count) }
}

/** 手画线的节奏：给每一小段分时间，弯处多、直处少。返回走到每个点时用掉的时间比例 */
function rhythm({ points, joint }: Route): number[] {
  const last = points.length - 1
  const times = [0]
  let sum = 0
  for (let i = 1; i <= last; i++) {
    const a = points[max(0, i - 3)]
    const b = points[i]
    const c = points[min(last, i + 3)]
    let bend = abs(atan2(c[1] - b[1], c[0] - b[0]) - atan2(b[1] - a[1], b[0] - a[0]))
    if (bend > PI) {
      bend = 2 * PI - bend
    }
    sum += (0.62 + min(1.6, bend * 2.6)) * (i < joint ? 0.72 : 1)
    times.push(sum)
  }
  return times.map((x) => x / sum)
}

/** 过了 q（0～1）的时间，画到全长的哪里 */
function progressAt(times: number[], q: number): number {
  if (q <= 0 || q >= 1) {
    return clamp(q)
  }
  const i = times.findIndex((x) => x > q) - 1
  return (i + (q - times[i]) / (times[i + 1] - times[i])) / (times.length - 1)
}

/** 把中心线上 from～to 这一段变成有粗细的笔迹轮廓；open = 还没画到头，前端也收尖 */
function brush({ points }: Route, from: number, to: number, width: number, open: boolean): string {
  const last = points.length - 1
  const start = from * last
  const length = to * last - start
  if (length < 1) {
    return ''
  }
  const at = (s: number): Point => {
    const i = min(last - 1, floor(s))
    return [mix(points[i][0], points[i + 1][0], s - i), mix(points[i][1], points[i + 1][1], s - i)]
  }
  const steps = Math.ceil(length)
  const one: string[] = []
  const other: string[] = []
  let thickness = 0
  for (let k = 0; k <= steps; k++) {
    const s = start + (length * k) / steps
    const p = at(s)
    const before = at(max(0, s - 1))
    const after = at(min(last, s + 1))
    const angle = atan2(after[1] - before[1], after[0] - before[0])
    const wanted = width * (0.72 + 0.62 * abs(sin(angle - 0.35))) // 斜着拿笔：不同方向粗细不同
    thickness = k === 0 ? wanted : mix(thickness, wanted, 0.12)
    const tailTip = min(1, 0.22 + 0.78 * (k / 16))
    const headTip = open ? min(1, 0.2 + 0.8 * ((steps - k) / 12)) : 1
    const half = (thickness * tailTip * headTip) / 2
    const x = -sin(angle) * half
    const y = cos(angle) * half
    one.push(`${(p[0] + x).toFixed(2)} ${(p[1] + y).toFixed(2)}`)
    other.push(`${(p[0] - x).toFixed(2)} ${(p[1] - y).toFixed(2)}`)
  }
  return `M${one.join('L')}L${other.reverse().join('L')}Z`
}

/** 画面上的一条线。换目标时旧的那条记下 leaving 开始收走，同时新建一条 */
interface Stroke {
  id: string // 圈住哪个数字
  box: DOMRect
  el: SVGPathElement
  start: number
  duration: number
  times: number[]
  head: number // 画到哪了，1 = 接上了
  route: Route | null
  leaving: { at: number; x: number; y: number } | null
}

export interface Targets {
  user: HTMLElement
  pass: HTMLElement
  button: HTMLElement
}

export function createThread(stage: Stage, targets: Targets, paper: Paper, sky: Sky) {
  const find = <T extends Element>(selector: string) => stage.root.querySelector<T>(selector)!
  const layer = find<SVGSVGElement>('.pen')
  const ink = find<SVGGElement>('.ink')
  const ring = find<SVGCircleElement>('.ring')
  const dot = find<SVGCircleElement>('.dot')
  const string = createString()
  const slack = spring(0, 55, 6)
  const loop = spring(1, 30, 11)
  const endX = spring(0, 105, 15)
  const endY = spring(0, 105, 15)
  const pop = spring(0, 420, 17) // 接上时圆点弹出来
  let focus: 'user' | 'pass' = 'user'
  let strokes: Stroke[] = []
  let tied: HTMLElement | null = null // 线正接着（或正要接）的框
  let landedAt = 0 // 接上的时刻，0 = 还没接上

  const current = () => strokes.find((s) => s.leaving === null)
  const targetBox = () => (stage.mood === 'busy' || stage.mood === 'in' ? targets.button : targets[focus])

  function startStroke(id: string, t: number) {
    const el = document.createElementNS('http://www.w3.org/2000/svg', 'path')
    el.setAttribute('fill', 'var(--red)')
    ink.append(el)
    strokes.push({
      id, el, box: paper.boxOf(id), start: t, duration: 0, times: [], head: 0, route: null, leaving: null,
    })
    paper.mark(id)
  }

  /** 画一条线这一帧的样子；返回 false = 已经收完，可以删掉 */
  function drawStroke(s: Stroke, t: number): boolean {
    const breeze = still ? 0 : sin(t * 0.0011) * 3 + sin(t * 0.0017) * 1.5
    const { x, y } = s.leaving ?? { x: endX.x, y: endY.x }
    const route = planRoute(paper.rig.getBoundingClientRect(), s.box, { x, y, slack: slack.x, loop: loop.x, breeze })
    const last = route.points.length - 1
    for (let i = route.joint; i <= last; i++) {
      route.points[i][1] += string.offset((i - route.joint) / max(1, last - route.joint))
    }
    s.route = route
    if (s.times.length === 0) {
      s.times = rhythm(route)
      s.duration = still ? 1 : isSmall() ? 700 : 760 + last * 1.15
    }
    let tail = 0
    let head: number
    let gone = 0
    if (s.leaving) {
      gone = clamp((t - s.leaving.at) / (still ? 1 : 520))
      tail = gone * gone * (1.6 - 0.6 * gone)
      head = min(1, s.head + gone * 1.4)
      if (tail < 0.97) {
        sprinkle(route, tail)
      }
    } else {
      const q = clamp((t - s.start) / s.duration)
      s.head = progressAt(s.times, mix(q, smooth(q), 0.75))
      head = s.head
      if (head > 0.004 && head < 1) {
        sprinkle(route, head)
      }
    }
    s.el.setAttribute('d', brush(route, min(tail, head), head, isSmall() ? 1.9 : 2.7, head < 1))
    return gone < 1
  }

  /** 笔尖掉下的星屑（只在夜里，sky.burst 自己判断） */
  function sprinkle(route: Route, at: number) {
    const [x, y] = route.points[Math.round(at * (route.points.length - 1))]
    sky.burst(x, y, 2, 30, 4)
  }

  function frame(t: number, dt: number) {
    const box = targetBox()
    const rect = box.getBoundingClientRect()
    const goalX = rect.left
    const goalY = rect.top + rect.height / 2
    endX.to = goalX
    endY.to = goalY
    if (box !== tied) {
      tied?.classList.remove('is-tied')
      tied = box
      landedAt = 0
    }
    slack.to = stage.mood === 'slack' ? 1 : 0
    loop.to = stage.mood === 'idle' ? 1 : 0

    const old = current()
    if (old && (old.id !== paper.wish() || paper.isLeaving(old.id))) {
      old.leaving = { at: t, x: endX.x, y: endY.x }
      landedAt = 0
      paper.mark(null)
    }
    // 开场等纸落定、内容浮现，再开始画线
    if (!current() && (still || t > stage.born + 1850) && paper.isNearlyFlat()) {
      startStroke(paper.wish(), t)
      Object.assign(endX, { x: goalX, v: 0 })
      Object.assign(endY, { x: goalY, v: 0 })
    }

    for (const s of [slack, loop, endX, endY, pop]) {
      s.step(dt)
    }
    if (stage.mood === 'busy') {
      string.hum(t, dt)
    }
    string.step(dt)
    strokes = strokes.filter((s) => {
      const alive = drawStroke(s, t)
      if (!alive) {
        s.el.remove()
      }
      return alive
    })
    const arrived = current()?.head === 1 && hypot(endX.x - goalX, endY.x - goalY) < 3
    if (arrived && landedAt === 0) {
      land(box, t)
    }
    drawKnot(t)
  }

  /** 接上的那一下：圆点弹出来、一圈细环散开、边框从接触点画过去、线荡一下 */
  function land(box: HTMLElement, t: number) {
    landedAt = t
    box.classList.add('is-tied')
    pop.v = 9
    string.pluck(0.86, -150)
    if (!isSmall()) {
      sky.burst(endX.x, endY.x, 30, 95)
    }
  }

  function drawKnot(t: number) {
    pop.to = landedAt ? 1 : 0
    const spreading = landedAt && !still ? clamp((t - landedAt) / 650) : 1
    for (const el of [dot, ring]) {
      el.setAttribute('cx', String(endX.x))
      el.setAttribute('cy', String(endY.x))
    }
    dot.setAttribute('r', String(isSmall() ? 0 : max(0, pop.x) * 4.4))
    ring.setAttribute('r', String(4 + easeOut(spreading) * 17))
    ring.setAttribute('opacity', String(isSmall() ? 0 : 1 - spreading))
  }

  /** 鼠标从 before 移到 after，划过了线：像手指拨弦 */
  function strum(before: [number, number], after: [number, number]) {
    const route = current()?.route
    if (!landedAt || !route) {
      return
    }
    const last = route.points.length - 1
    for (let i = route.joint + 8; i < last - 8; i += 2) {
      const [x, y] = route.points[i]
      if (abs(x - after[0]) < 4 && (before[1] - y) * (after[1] - y) < 0) {
        const force = max(-420, min(420, (after[1] - before[1]) * 16))
        string.pluck((i - route.joint) / (last - route.joint), force, 0.09)
        return
      }
    }
  }

  return {
    frame,
    strum,
    pluck: string.pluck,
    layer,
    setFocus: (next: 'user' | 'pass') => (focus = next),
    resize() {
      drawBorder(targets.user)
      drawBorder(targets.pass)
    },
    destroy: () => tied?.classList.remove('is-tied'),
  }
}
