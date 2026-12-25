/*
 * 左边的三张纸：翻页、右下折角、大数字遮成圆点、点数字滑出的出处小签。
 *
 * 翻页用折纸的几何：一条折线把纸切成两半，折过去的一半沿折线照镜子，就是翻起来的那一角。
 * 折线从右下角一直扫到左边外面，这一页就翻走了；然后它从最后面重新露出来。
 * pos 是连续的页码（1.3 = 从第 1 页翻向第 2 页，翻了三成），倒着走就是往回翻，所以中途换方向也不会跳。
 */

import { abs, clamp, cos, easeOut, floor, isSmall, max, min, mix, PI, sin, smooth, softer, spring, type Stage, still } from './math'
import { H, makePages, slipHtml, text, W } from './pages'

type Point = [number, number]

const SVG_NS = 'http://www.w3.org/2000/svg'
const BOX = `viewBox="0 0 ${W} ${H}"`
const BODY: Point[] = [[0, 0], [W, 0], [W, H], [0, H]]
const EAR = 30 // 右下折角平时多大，鼠标移上去变成 70
const mod3 = (n: number) => ((n % 3) + 3) % 3

/** 多边形被直线 nx·x + ny·y = d 切开，留下一侧（side = 1 或 -1） */
function halfOf(polygon: Point[], nx: number, ny: number, d: number, side: 1 | -1): Point[] {
  const kept: Point[] = []
  polygon.forEach((a, i) => {
    const b = polygon[(i + 1) % polygon.length]
    const da = (a[0] * nx + a[1] * ny - d) * side
    const db = (b[0] * nx + b[1] * ny - d) * side
    if (da <= 0) {
      kept.push(a)
    }
    if (da < 0 !== db < 0) {
      const q = da / (da - db) // 这条边和折线的交点
      kept.push([mix(a[0], b[0], q), mix(a[1], b[1], q)])
    }
  })
  return kept
}

const outline = (polygon: Point[]) =>
  polygon.length > 2 ? `M${polygon.map(([x, y]) => `${x.toFixed(1)} ${y.toFixed(1)}`).join('L')}Z` : ''

interface Pose {
  rotate: number
  turn: number // 翻过去了多少，0～1
  ear: number // 折角大小
  z: number
  drop: number // 开场时还在下面多远（百分比）
}

/** 一张纸：由正面、内容、翻起来的背面三层组成 */
function createSheet(index: number, page: ReturnType<typeof makePages>[number]) {
  const el = document.createElement('div')
  el.className = `sheet s${index}`
  el.innerHTML =
    `<svg class="face" ${BOX}><g fill="var(--bg)" stroke="var(--line)" stroke-width="1.25" stroke-linejoin="round">` +
    '<path class="tab"/><path class="body"/></g>' +
    text(586, page.tabY + 20.5, page.tab, 13.5, 'text-anchor="middle" class="name" font-weight="500" style="fill:var(--fg)"') +
    `</svg><div class="printed"><svg class="figure" ${BOX}>${page.figure}</svg><svg class="words" ${BOX}>${page.words}</svg></div>` +
    `<svg class="flap" ${BOX}><path fill="var(--backside)" stroke="var(--line)" stroke-width="1.25" stroke-linejoin="round"/></svg>`
  const pick = <T extends Element>(selector: string) => el.querySelector<T>(selector)!
  const tab = pick<SVGPathElement>('.tab')
  const body = pick<SVGPathElement>('.body')
  const name = pick<SVGTextElement>('.name')
  const printed = pick<HTMLElement>('.printed')
  const flap = pick<SVGPathElement>('.flap path')
  const { tabY } = page
  const tabShape: Point[] = [[W - 1, tabY], [W + 50, tabY], [W + 50, tabY + 31], [W - 1, tabY + 31]]
  let last = ''

  function pose({ rotate, turn, ear, z, drop }: Pose) {
    const now = [rotate.toFixed(3), turn.toFixed(4), ear.toFixed(2), z, drop.toFixed(1)].join()
    if (now === last) {
      return // 没动就不碰 DOM：大多数帧里纸是静止的
    }
    last = now
    el.style.transform = `translateY(${drop.toFixed(1)}%) rotate(${rotate.toFixed(3)}deg)`
    el.style.zIndex = String(z)
    // 折线的方向（法线角度）：刚翻时是 45° 的折角，越翻越竖直
    const angle = mix(PI / 4, 0, easeOut(turn * 0.8))
    const nx = cos(angle)
    const ny = sin(angle)
    const d = mix(W - ear, -100, turn) * nx + H * ny
    const mirror = (polygon: Point[]) =>
      polygon.map(([x, y]): Point => {
        const k = 2 * (x * nx + y * ny - d)
        return [x - k * nx, y - k * ny]
      })
    const left = halfOf(BODY, nx, ny, d, 1)
    const leftTab = halfOf(tabShape, nx, ny, d, 1)
    body.setAttribute('d', outline(left))
    tab.setAttribute('d', outline(leftTab))
    name.style.opacity = turn > 0 && leftTab.length !== 4 ? '0' : '1'
    const folded = ear > 0.5 || turn > 0
    flap.setAttribute(
      'd',
      folded ? outline(mirror(halfOf(tabShape, nx, ny, d, -1))) + outline(mirror(halfOf(BODY, nx, ny, d, -1))) : '',
    )
    const visible = left.length > 2 ? left : [[0, 0], [0, 0], [0, 0]]
    printed.style.clipPath =
      turn > 0
        ? `polygon(${visible.map(([x, y]) => `${((x / W) * 100).toFixed(2)}% ${((y / H) * 100).toFixed(2)}%`).join()})`
        : 'none'
  }
  return { el, tab, pose, solidTimer: 0 }
}

/** 大数字拆成一位一位，每位背后藏一个圆点；返回每一位的元素（逗号不算） */
function splitDigits(sheet: HTMLElement): SVGGElement[] {
  const whole = sheet.querySelector<SVGTextElement>('.cell text')!
  const y = Number(whole.getAttribute('y'))
  const digits: SVGGElement[] = []
  ;[...whole.textContent!].forEach((char, i) => {
    const start = whole.getStartPositionOfChar(i).x
    const end = whole.getEndPositionOfChar(i).x
    const group = document.createElementNS(SVG_NS, 'g')
    const digit = whole.cloneNode() as SVGTextElement
    digit.textContent = char
    digit.setAttribute('x', String(start))
    group.append(digit)
    if (char !== ',') {
      const dot = document.createElementNS(SVG_NS, 'circle')
      dot.setAttribute('cx', String((start + end) / 2))
      dot.setAttribute('cy', String(y - 16))
      dot.setAttribute('r', '6')
      group.append(dot)
      group.setAttribute('class', 'digit')
      digits.push(group)
    }
    whole.parentNode!.append(group)
  })
  whole.classList.add('ghost') // 原来的整段文字留着占位置（朱线按它的大小来圈），只是看不见
  return digits
}

export function createPaper(stage: Stage, signal: AbortSignal) {
  const rig = stage.root.querySelector<HTMLElement>('.rig')!
  const corner = rig.querySelector<HTMLElement>('.corner')!
  const slip = rig.querySelector<SVGSVGElement>('.slip')!
  const sheets = makePages().map((page, i) => {
    const sheet = createSheet(i, page)
    rig.insertBefore(sheet.el, corner)
    sheet.tab.addEventListener('click', () => look(i), { signal })
    return sheet
  })
  const cells = [...rig.querySelectorAll<SVGGElement>('.cell')]
  const slices = [...rig.querySelectorAll<SVGGElement>('.slice')]

  let digits: SVGGElement[][] = []
  let hiddenCount = 0
  // 每一位的位置要按真正的字体量，所以等衬线字体下载好再拆；下载失败就按替代字体量
  void document.fonts
    .load('500 48px "Noto Serif SC Variable"', '0123456789,')
    .catch(() => {})
    .then(() => {
      if (!signal.aborted) {
        digits = sheets.map((sheet) => splitDigits(sheet.el))
        hideDigits(hiddenCount)
      }
    })

  let view = 0 // 想看哪一页，0～2
  let goal = 0 // 同一页，但一直往前翻会变成 3、4……，这样翻的方向才不会反
  let pos = 0
  let speed = 0
  let turning: { from: number; speed: number; start: number; duration: number } | null = null
  const fan = spring(0, 55, 8.5) // 后面两张纸扇开多少
  const ear = spring(EAR, 160, 15)
  const press = spring(0, 420, 20) // 盖章时整叠纸被按一下

  /** 把第 i 页翻到最前面 */
  function look(i: number) {
    view = i
    stage.hover = null
    showSource(null)
    const steps = mod3(i - goal)
    if (steps === 0) {
      return
    }
    goal += steps === 2 ? -1 : steps
    const duration = still ? 1 : 1150 * max(0.55, abs(goal - pos))
    turning = { from: pos, speed: max(-3, min(3, speed)), start: 0, duration }
  }

  /** 密码输了几个字符，三页的大数字就各有几位变成圆点 */
  function hideDigits(count: number) {
    hiddenCount = count
    for (const row of digits) {
      let changed = 0
      row.forEach((digit, i) => {
        const hide = i < count
        if (digit.classList.contains('is-dot') !== hide) {
          digit.style.setProperty('--w', `${changed++ * 0.026}s`) // 一次变好几位时依次来
          digit.classList.toggle('is-dot', hide)
        }
      })
    }
  }

  /** 点开（或收起）一个数字的出处小签 */
  function showSource(id: string | null) {
    stage.pin = id
    slip.classList.toggle('is-shown', id !== null)
    if (id !== null) {
      const paperish = id[0] === 'a' || stage.tone === 'night' ? 'var(--slip)' : 'var(--sheet)'
      slip.innerHTML = slipHtml(id, boxOf(id), paperish)
    }
  }

  const boxOf = (id: string) => rig.querySelector<SVGTextElement>(`[data-cell="${id}"] text`)!.getBBox()

  /** 被朱线圈住的数字变红；如果它对应饼图的一块，那一块往外挪一点 */
  function mark(id: string | null) {
    for (const cell of cells) {
      cell.classList.toggle('is-on', cell.dataset.cell === id)
    }
    for (const slice of slices) {
      const [x, y] = slice.dataset.to!.split(',')
      slice.style.transform = slice.dataset.for === id ? `translate(${x}px,${y}px)` : 'none'
    }
  }

  const settled = () => stage.mood !== 'busy' && stage.mood !== 'in' && !turning

  for (const cell of cells) {
    const id = cell.dataset.cell!
    let wait = 0
    cell.addEventListener(
      'pointerenter',
      () => {
        if (settled()) {
          wait = setTimeout(() => (stage.hover = id), 110) // 只是路过就不换线
        }
      },
      { signal },
    )
    cell.addEventListener(
      'pointerleave',
      () => {
        clearTimeout(wait)
        stage.hover = null
      },
      { signal },
    )
    cell.addEventListener(
      'click',
      () => {
        if (!isSmall() && settled()) {
          showSource(stage.pin === id ? null : id)
        }
      },
      { signal },
    )
  }
  corner.addEventListener('pointerenter', () => (ear.to = 70), { signal })
  corner.addEventListener('pointerleave', () => (ear.to = EAR), { signal })
  corner.addEventListener(
    'click',
    () => {
      ear.to = EAR
      look(mod3(view + 1))
    },
    { signal },
  )

  /** 翻页中：从现在的位置和速度出发，平滑地走到 goal（三次曲线，两头的速度接得上） */
  function advance(t: number, dt: number) {
    if (!turning) {
      return
    }
    turning.start ||= t
    const q = clamp((t - turning.start) / turning.duration)
    const q2 = q * q
    const q3 = q2 * q
    const before = pos
    pos =
      (2 * q3 - 3 * q2 + 1) * turning.from +
      ((q3 - 2 * q2 + q) * turning.speed * turning.duration) / 1000 +
      (3 * q2 - 2 * q3) * goal
    speed = (pos - before) / dt
    if (q === 1) {
      pos = goal
      speed = 0
      turning = null
    }
  }

  function frame(t: number, dt: number) {
    advance(t, dt)
    fan.to = stage.mood === 'busy' || stage.mood === 'in' ? 0 : t > stage.born + 520 ? 1 : 0
    for (const s of [fan, ear, press]) {
      s.step(dt)
    }
    const page = floor(pos + 1e-6)
    const part = clamp(pos - page)
    const LIFTED = 0.76 // 翻页的前 76% 是纸翻走，剩下的时间它从最后面露出来
    const second = 3.2 * fan.x * (1 + stage.sway.x.x * 0.8) // 第二张、第三张歪多少度
    const third = 6.8 * fan.x * (1 + stage.sway.x.x * 0.7)
    sheets.forEach((sheet, i) => {
      const depth = mod3(i - page) // 0 最前面
      const drop = still ? 0 : (1 - easeOut((t - stage.born - (2 - depth) * 110) / 1000)) * 135
      if (depth === 0 && part < LIFTED) {
        sheet.pose({ rotate: 0, turn: part / LIFTED, ear: ear.x, z: 6, drop })
      } else if (depth === 0) {
        sheet.pose({ rotate: third * softer((part - LIFTED) / (1 - LIFTED)), turn: 0, ear: 0, z: 1, drop })
      } else if (depth === 1) {
        const rotate = second * (1 - smooth(part * 1.15))
        sheet.pose({ rotate, turn: 0, ear: ear.x * smooth((part - 0.7) / 0.3), z: 4, drop })
      } else {
        sheet.pose({ rotate: mix(third, second, smooth(part)), turn: 0, ear: 0, z: 3, drop })
      }
      printWhenFront(i, t)
    })
    const { x, y } = stage.sway
    const shift = `translate(${(x.x * 7).toFixed(2)}px,${(y.x * 5).toFixed(2)}px)`
    rig.style.transform = `${shift} scale(${(1 - press.x * 0.02).toFixed(4)})`
  }

  /** 快翻到时才画这一页的内容；完全翻走后清空，下次翻回来再画一遍 */
  function printWhenFront(i: number, t: number) {
    const sheet = sheets[i]
    const wanted = i === mod3(goal)
    const shown = sheet.el.classList.contains('is-shown')
    if (wanted && !shown && abs(goal - pos) < 0.62 && t > stage.born + 620) {
      sheet.el.classList.add('is-shown')
      sheet.solidTimer = setTimeout(() => sheet.el.classList.add('is-solid'), 1900) // 线画完了，去掉虚线效果
    }
    if (!wanted && !turning && shown) {
      sheet.el.classList.remove('is-shown', 'is-solid')
      clearTimeout(sheet.solidTimer)
    }
  }

  return {
    rig,
    look,
    hideDigits,
    showSource,
    mark,
    boxOf,
    frame,
    stamp: () => (press.v = 26),
    /** 现在该圈住哪个数字：点开的 > 鼠标停着的 > 这一页的大数字 */
    wish: () => stage.pin ?? stage.hover ?? `${'abc'[view]}main`,
    /** 这个数字所在的页正在翻走 */
    isLeaving: (id: string) => turning !== null && id[0] !== 'abc'[mod3(goal)],
    isNearlyFlat: () => abs(goal - pos) < 0.2,
  }
}

export type Paper = ReturnType<typeof createPaper>
