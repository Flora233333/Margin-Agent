/*
 * 背景：太阳按现在几点钟升落、夜里换成月牙和星星、两层起伏的山；夜里还有漂动的星尘、流星和朱线溅出的星屑。
 *
 * 太阳、山、大颗的星用 SVG（形状少、要跟配色变），上千颗星尘用 Canvas（SVG 一颗一个元素会卡）。
 * 三张画布：左边的画、右边的表单各一张（左右是同一片天，右边淡一些，不干扰填表），最上面一张只画星屑。
 */

import { atan2, clamp, cos, hypot, isSmall, max, min, mix, PI, sin, smooth, spring, sqrt, type Stage, still } from './math'

const between = (a: number, b: number) => a + (b - a) * Math.random()

/** 小工具：一次设好几个属性 */
function setAttrs(el: Element, attrs: Record<string, string | number>) {
  for (const [name, value] of Object.entries(attrs)) {
    el.setAttribute(name, String(value))
  }
}

/** 四角星 */
function fourPoint(x: number, y: number, k: number): string {
  const c = `Q${x} ${y} `
  return `M${x} ${y - k}${c}${x + k} ${y}${c}${x} ${y + k}${c}${x - k} ${y}${c}${x} ${y - k}Z`
}

/** 一颗柔和的光点，先画好一张小图，用的时候直接贴：比每颗都现算渐变快得多 */
function glowDot(rgb: string): HTMLCanvasElement {
  const canvas = document.createElement('canvas')
  canvas.width = canvas.height = 64
  const g = canvas.getContext('2d')!
  const fill = g.createRadialGradient(32, 32, 0, 32, 32, 32)
  for (const [at, alpha] of [[0, 1], [0.13, 0.95], [0.24, 0.3], [0.5, 0.08], [1, 0]]) {
    fill.addColorStop(at, `rgba(${rgb},${alpha})`)
  }
  g.fillStyle = fill
  g.fillRect(0, 0, 64, 64)
  return canvas
}

interface Layer {
  canvas: HTMLCanvasElement
  g: CanvasRenderingContext2D
  host: HTMLElement
  alpha: number
  x: number
  y: number
  w: number
  h: number
}

interface Dust {
  along: number // 沿银河的位置
  aside: number // 离银河中线多远
  near: number // 0 远 ～ 1 近：近的大、亮、漂得快
  r: number
  speed: number
  phase: number
  twinkle: number
  dot: HTMLCanvasElement
  pushX: number // 被鼠标推开了多少
  pushY: number
  x: number
  y: number
  layer: Layer
}

interface Meteor {
  x: number
  y: number
  dx: number
  dy: number
  run: number // 一共走多远
  near: number
  tail: number
  width: number
  age: number // 0～1 在飞，1～1.5 熄灭
  span: number // 飞几秒
  bend: number
}

interface Speck {
  x: number
  y: number
  vx: number
  vy: number
  r: number
  life: number
  span: number
}

export function createSky(stage: Stage) {
  const find = <T extends Element>(selector: string) => stage.root.querySelector<T>(selector)!
  const art = find<HTMLElement>('.login-art')
  const rig = find<HTMLElement>('.rig')
  const sun = find<SVGSVGElement>('.sun-layer')
  const hills = find<SVGSVGElement>('.hill-layer')
  const stars = find<SVGSVGElement>('.star-layer')
  sun.innerHTML =
    '<circle class="sun" fill="var(--shape)"/><circle class="sun glow" fill="var(--glow)"/>' +
    `<g class="rings" fill="none" stroke="var(--contour)">${'<circle/>'.repeat(4)}</g>` +
    '<path class="moon" fill="var(--moon)" stroke="var(--contour)" stroke-width="1"/>'
  const suns = sun.querySelectorAll('.sun')
  const sunGlow = sun.querySelector('.glow')!
  const rings = sun.querySelectorAll('.rings circle')
  const moon = sun.querySelector('.moon')!

  const makeLayer = (canvas: HTMLCanvasElement, host: HTMLElement, alpha: number): Layer => ({
    canvas, g: canvas.getContext('2d')!, host, alpha, x: 0, y: 0, w: 0, h: 0,
  })
  const left = makeLayer(find('.sky-left'), art, 1)
  const right = makeLayer(find('.sky-right'), find('.login-main'), 0.5)
  const layers = [left, right]
  const sparkCanvas = find<HTMLCanvasElement>('.sparks')
  const sparkG = sparkCanvas.getContext('2d')!

  /* ---------- 太阳、月亮、山、大颗的星 ---------- */

  const hour = spring(12, 5.5, 4.4) // 画面上是几点；改目标时太阳会滑过去
  let night = 0 // 夜色有多深，0 是白天
  let width = 0
  let height = 0
  let drawnHour = ''

  /** 6 点从左边升起，中午最高，18 点落到右边山后面；之后月牙和星星出来 */
  function drawSun() {
    if (drawnHour === hour.x.toFixed(3)) {
      return
    }
    drawnHour = hour.x.toFixed(3)
    const day = clamp((hour.x - 6) / 12)
    night = max(smooth((hour.x - 17.7) / 1.4), 1 - smooth((hour.x - 4.6) / 1.4))
    const lift = sin(PI * day)
    const r = min(width * 0.46, height * 0.42) * (1 - night * 0.25)
    const x = width * mix(0.13, 0.87, smooth(day * 0.8 + 0.1))
    const y = height * (0.64 - 0.38 * lift + night * 0.3)
    suns.forEach((el) => setAttrs(el, { cx: x, cy: y, r, opacity: 1 - night }))
    setAttrs(sunGlow, { opacity: 0.9 * (1 - smooth(lift * 1.25)) * (1 - night) }) // 早晚暖一些
    rings.forEach((el, i) =>
      setAttrs(el, { cx: x + 16, cy: y - 12, r: r + 6 + i * 15, opacity: (0.34 - i * 0.075) * (1 - night) }),
    )
    setAttrs(moon, { d: crescent(), opacity: night })
    stars.style.opacity = String(night)
  }

  /** 月牙：大圆减去偏右上的小圆 */
  function crescent(): string {
    const big = height * 0.056
    const small = big * 0.8
    const off = big * 0.46
    const cx = width * 0.875
    const cy = height * (0.105 + (1 - night) * 0.1)
    const k = (off * off + big * big - small * small) / (2 * off)
    const z = sqrt(big * big - k * k)
    const at = (u: number, v: number) =>
      `${(cx + u * cos(-0.6) - v * sin(-0.6)).toFixed(2)} ${(cy + u * sin(-0.6) + v * cos(-0.6)).toFixed(2)}`
    return `M${at(k, -z)}A${big} ${big} 0 1 0 ${at(k, z)}A${small} ${small} 0 1 1 ${at(k, -z)}Z`
  }

  /** 几颗会闪的四角星，避开月亮、品牌名和纸；宽屏时纸上方另有五颗连成 M */
  function drawStars() {
    let seed = 11 // 固定的种子：每次打开星星都在同样的位置
    const random = () => (seed = (seed * 16807) % 2147483647) / 2147483647
    const wide = width > 500
    const M = [[0, 1], [0.16, 0], [0.5, 0.72], [0.86, 0.04], [1, 1]].map(([u, v]) => [
      width * 0.47 + u * 66,
      height * 0.036 + v * 40,
    ])
    const placed: [number, number][] = []
    let html = ''
    for (let i = 0; i < 1500 && placed.length < (wide ? 9 : 3); i++) {
      const x = width * random()
      const y = 12 + height * 0.62 * random() ** 1.3
      const taken =
        (x < 190 && y < 84) ||
        hypot(x - width * 0.875, y - height * 0.105) < height * 0.085 ||
        (x > width * 0.13 && x < width * 0.79 && y > height * 0.115) ||
        (wide && M.some((m) => hypot(m[0] - x, m[1] - y) < 26)) ||
        placed.some((p) => hypot(p[0] - x, p[1] - y) < 70)
      if (!taken) {
        placed.push([x, y])
        const timing = `--t:${(2.6 + random() * 3.4).toFixed(1)}s;--l:-${(random() * 6).toFixed(1)}s`
        html += `<path class="twinkle" style="${timing}" d="${fourPoint(x, y, 4 + random() * 4)}"/>`
      }
    }
    if (wide) {
      const path = M.map((p) => p.join(' ')).join('L')
      html += `<path d="M${path}" fill="none" stroke="var(--moon)" stroke-width=".9" opacity=".38"/>`
      html += M.map(([x, y], i) =>
        i === 1 || i === 3
          ? `<path class="twinkle" style="--t:4s;--l:-${i}s" d="${fourPoint(x, y, 7)}"/>`
          : `<circle cx="${x}" cy="${y}" r="1.9"/>`,
      ).join('')
    }
    stars.setAttribute('viewBox', `0 0 ${width} ${height}`)
    stars.innerHTML = html
  }

  function drawHills() {
    type Ridge = (x: number) => number
    const ridge = (base: number, amp: number, phase: number): Ridge => (x) =>
      base - amp * (sin((x / width) * 4.2 + phase) + 0.35 * sin((x / width) * 9.1 + phase * 2.3))
    const trace = (f: Ridge, dy: number, flat = 1) => {
      let d = ''
      for (let x = -40; x <= width + 40; x += 8) {
        d += `${d ? 'L' : 'M'}${x} ${(mix(height, f(x), flat) + dy).toFixed(1)}`
      }
      return d
    }
    const land = (f: Ridge, color: string) => `<path d="${trace(f, 0)}V${height + 60}H-40Z" fill="${color}"/>`
    const far = ridge(height * 0.785, height * 0.04, 2.5)
    const near = ridge(height * 0.905, height * 0.034, 0.2)
    let contours = ''
    for (let i = 1; i <= 9; i++) {
      contours += trace(far, i * 9, 1 - i * 0.055)
    }
    hills.innerHTML =
      land(far, 'var(--hill1)') +
      `<path d="${contours}" fill="none" stroke="var(--contour)" stroke-width="1" opacity=".2"/>` +
      land(near, 'var(--hill2)') +
      `<path d="${trace(near, 0)}" fill="none" stroke="var(--contour)" stroke-width="1" opacity=".45"/>`
  }

  /* ---------- 星尘 ---------- */

  const WARM = glowDot('255,236,190')
  const COOL = glowDot('214,226,246')
  const RED = glowDot('244,186,150')
  let dust: Dust[] = []
  let scale = 1 // 画布像素 / 页面像素
  let river = { x: 0, y: 0, dx: 1, dy: 0, length: 1 } // 银河：斜斜的一条带子

  function seedDust() {
    const w = innerWidth
    const h = stage.root.offsetHeight
    scale = min(2, devicePixelRatio || 1)
    for (const layer of layers) {
      const box = layer.host.getBoundingClientRect()
      const rootBox = stage.root.getBoundingClientRect()
      Object.assign(layer, { x: box.left, y: box.top - rootBox.top, w: box.width, h: box.height })
      layer.canvas.width = box.width * scale
      layer.canvas.height = box.height * scale
    }
    sparkCanvas.width = innerWidth * scale
    sparkCanvas.height = innerHeight * scale
    const angle = atan2(-h * 0.62, w * 1.1)
    river = { x: -w * 0.08, y: h * 0.84, dx: cos(angle), dy: sin(angle), length: hypot(w * 1.2, h * 0.75) }
    const middle = () => (Math.random() + Math.random() + Math.random() - 1.5) / 1.5 // 三次平均：靠近 0 的多
    dust = Array.from({ length: Math.round(min(1300, (w * h) / 1050)) }, (_, i) => {
      const near = Math.random() ** 3.2 // 大多数是远处的小星
      return {
        along: Math.random() * river.length,
        aside: i % 5 < 3 ? middle() * h * 0.24 : (Math.random() - 0.5) * h * 2, // 六成在银河里
        near,
        r: 0.42 + near * 1.25,
        speed: 2.5 + near * 9,
        phase: Math.random() * 6.3,
        twinkle: 0.6 + Math.random() * 1.6,
        dot: [WARM, COOL, COOL, RED][i % 4],
        pushX: 0,
        pushY: 0,
        x: 0,
        y: 0,
        layer: left,
      }
    })
  }

  function drawDust(t: number, dt: number) {
    const nearMouse: Dust[] = []
    const top = stage.root.getBoundingClientRect().top
    const mouse = stage.mouse && [stage.mouse[0], stage.mouse[1] - top]
    for (const p of dust) {
      if (!still) {
        p.along = (p.along + p.speed * dt) % river.length
      }
      const bob = still ? 0 : sin(t * 0.0004 + p.phase) * 4
      const x = river.x + river.dx * p.along - river.dy * p.aside - stage.sway.x.x * (6 + p.near * 26)
      const y = river.y + river.dy * p.along + river.dx * p.aside - stage.sway.y.x * (4 + p.near * 18) + bob
      let wantX = 0
      let wantY = 0
      if (mouse) {
        const dx = x - mouse[0]
        const dy = y - mouse[1]
        const distance = hypot(dx, dy)
        if (distance < 130) {
          // 鼠标附近的星绕开一点
          const force = ((1 - distance / 130) ** 2 * 34) / (distance + 1)
          wantX = (dx - dy * 0.7) * force
          wantY = (dy + dx * 0.7) * force
          if (nearMouse.length < 40) {
            nearMouse.push(p)
          }
        }
      }
      p.pushX += (wantX - p.pushX) * min(1, dt * 5)
      p.pushY += (wantY - p.pushY) * min(1, dt * 5)
      p.x = x + p.pushX
      p.y = y + p.pushY
      const inArt = p.x < left.x + left.w && (!isSmall() || p.y < left.y + left.h)
      p.layer = inArt ? left : right
      const { g, alpha } = p.layer
      const size = p.r * 7
      g.globalAlpha = (0.42 + 0.58 * p.near) * (0.62 + 0.38 * sin(t * 0.001 * p.twinkle + p.phase)) * alpha
      g.drawImage(p.dot, p.x - size, p.y - size, size * 2, size * 2)
    }
    linkUp(nearMouse)
  }

  /** 鼠标附近的星两两连线，像星座 */
  function linkUp(near: Dust[]) {
    near.forEach((a, i) => {
      for (const b of near.slice(i + 1)) {
        const distance = hypot(a.x - b.x, a.y - b.y)
        if (distance <= 62 && a.layer === b.layer) {
          const { g, alpha } = a.layer
          g.globalAlpha = alpha
          g.strokeStyle = `rgba(255,233,179,${(0.4 * (1 - distance / 62)).toFixed(3)})`
          g.lineWidth = 0.8
          g.beginPath()
          g.moveTo(a.x, a.y)
          g.lineTo(b.x, b.y)
          g.stroke()
        }
      }
    })
  }

  /* ---------- 流星：每隔几秒从页面顶上随机的位置落下，从纸后面经过，避开月亮 ---------- */

  let meteors: Meteor[] = []
  let ash: (Speck & { dot: HTMLCanvasElement })[] = [] // 流星一路掉下的星屑
  let nextMeteor = 0

  function launch() {
    const w = innerWidth
    const h = left.h + left.y * 2
    const wide = !isSmall()
    const overArt = wide && Math.random() < 0.48
    const paper = rig.getBoundingClientRect()
    // 随机挑一条路线，看得见的部分够长、又不撞月亮才用；90 次都挑不到就等下一颗
    for (let i = 0; i < 90; i++) {
      const angle = between(2.12, 2.48)
      const run = between(520, 900) * max(0.55, min(1, w / 1300))
      const x = (overArt ? between(0.08, 0.72) : between(0.66, 1.2)) * w
      const y = between(-0.07, 0.02) * h
      const dx = cos(angle)
      const dy = sin(angle)
      let visible = 0
      let hitsMoon = false
      for (let k = 0; k <= 20; k++) {
        const px = x + (dx * run * k) / 20
        const py = y + (dy * run * k) / 20
        const hidden = px > paper.left && px < paper.right && py > paper.top && py < paper.bottom
        if (!hidden && px > 0 && px < w && py > 0 && py < h) {
          visible++
        }
        hitsMoon ||= hypot(px - left.x - left.w * 0.875, py - left.y - left.h * 0.105) < left.h * 0.075
      }
      if (!hitsMoon && visible >= (wide && !overArt ? 14 : 8)) {
        const near = Math.random()
        meteors.push({
          x, y, dx, dy, run, near,
          tail: run * between(0.55, 0.78),
          width: 1.5 + near * 1.4,
          age: 0,
          span: between(1.25, 2) - near * 0.25,
          bend: between(-14, 14),
        })
        return
      }
    }
  }

  /** 一颗流星 = 前粗后细、渐渐透明的尾巴 + 发亮的头；快到头时亮一下，然后熄灭，尾巴慢慢收短 */
  function drawMeteor(m: Meteor, dt: number) {
    const q = min(1, m.age)
    const dying = clamp((m.age - 1) / 0.5)
    const at = (d: number): [number, number] => {
      const curve = m.bend * (d / m.run) ** 2
      return [m.x + m.dx * d - m.dy * curve, m.y + m.dy * d + m.dx * curve]
    }
    const head = m.run * q * (1.25 - 0.25 * q)
    const length = min(head, m.tail * smooth(q * 2)) * (1 - dying)
    const flash = 1 + 0.5 * Math.exp(-(((q - 0.86) / 0.07) ** 2))
    const light = smooth(q * 5) * (1 - dying) * (0.74 + 0.26 * m.near) * flash
    const [hx, hy] = at(head)
    const [tx, ty] = at(head - length)
    const ribbon = (wide: number, power: number) => {
      const shape = new Path2D()
      const back: [number, number][] = []
      for (let k = 0; k <= 16; k++) {
        const u = k / 16
        const [x, y] = at(head - length * (1 - u))
        const half = (wide * u ** power) / 2
        shape.lineTo(x - m.dy * half, y + m.dx * half)
        back.unshift([x + m.dy * half, y - m.dx * half])
      }
      for (const [x, y] of back) {
        shape.lineTo(x, y)
      }
      shape.closePath()
      return shape
    }
    const core = ribbon(m.width, 0.9)
    const halo = ribbon(m.width * 4.2, 1.5)
    const size = (6 + m.near * 6) * (0.75 + 0.4 * light) * (1 - dying * 0.6)
    for (const { g } of layers) {
      const fill = g.createLinearGradient(tx, ty, hx + 0.01, hy)
      fill.addColorStop(0, 'rgba(150,180,235,0)')
      fill.addColorStop(0.35, 'rgba(170,198,244,0.2)')
      fill.addColorStop(0.7, 'rgba(222,228,240,0.55)')
      fill.addColorStop(1, 'rgba(255,247,226,1)')
      g.fillStyle = fill
      g.globalAlpha = min(1, light) * 0.16
      g.fill(halo)
      g.globalAlpha = min(1, light)
      g.fill(core)
      g.drawImage(WARM, hx - size, hy - size, size * 2, size * 2)
    }
    if (m.age < 1 && Math.random() < dt * (34 + m.near * 46)) {
      const [x, y] = at(max(0, head - Math.random() * 16))
      ash.push({
        x, y,
        vx: m.dx * 46 + between(-8, 8),
        vy: m.dy * 46 + between(-8, 8),
        r: between(1.6, 4.2),
        life: 1,
        span: between(0.5, 1.4),
        dot: Math.random() < 0.3 ? RED : WARM,
      })
    }
  }

  /** 星屑走一步：受阻力变慢，往下掉，寿命减少 */
  function fall(p: Speck, dt: number, drag: number, gravity: number) {
    p.vx *= 1 - drag * dt
    p.vy = p.vy * (1 - drag * dt) + gravity * dt
    p.x += p.vx * dt
    p.y += p.vy * dt
    p.life -= dt / p.span
  }

  function drawMeteors(t: number, dt: number) {
    if (still) {
      return
    }
    if (nextMeteor === 0) {
      nextMeteor = t + 1800
    }
    if (t > nextMeteor) {
      launch()
      nextMeteor = t + (Math.random() < 0.18 ? 260 : between(2600, 7800)) // 偶尔接连落两颗
    }
    for (const m of meteors) {
      m.age += dt / m.span
      drawMeteor(m, dt)
    }
    meteors = meteors.filter((m) => m.age < 1.5)
    for (const p of ash) {
      fall(p, dt, 1.8, 12)
      const size = p.r * (0.5 + 0.7 * p.life)
      for (const { g, alpha } of layers) {
        g.globalAlpha = max(0, p.life) * 0.9 * alpha
        g.drawImage(p.dot, p.x - size, p.y - size, size * 2, size * 2)
      }
    }
    ash = ash.filter((p) => p.life > 0)
  }

  /* ---------- 朱线画过、接上输入框、盖章时溅出来的光点 ---------- */

  let sparks: (Speck & { color: string })[] = []
  let sparksInked = false // 上一帧画过，要擦掉

  function burst(x: number, y: number, count: number, speed: number, spread = 0) {
    if (still || stage.tone !== 'night' || night < 0.5) {
      return
    }
    for (let i = 0; i < count; i++) {
      const angle = Math.random() * 2 * PI
      const v = speed * between(0.25, 1.25)
      sparks.push({
        x: x + between(-spread, spread) / 2,
        y: y + between(-spread, spread) / 2,
        vx: cos(angle) * v,
        vy: sin(angle) * v,
        r: between(0.6, 1.9),
        life: 1,
        span: between(0.5, 1.4),
        color: i % 3 === 0 ? '244,120,84' : Math.random() < 0.5 ? '255,214,140' : '255,236,190',
      })
    }
  }

  function drawSparks(dt: number) {
    if (sparks.length === 0 && !sparksInked) {
      return
    }
    sparkG.setTransform(scale, 0, 0, scale, 0, 0)
    sparkG.clearRect(0, 0, innerWidth, innerHeight)
    for (const p of sparks) {
      fall(p, dt, 1.6, 26)
      const life = max(0, p.life)
      sparkG.fillStyle = `rgba(${p.color},${(life ** 1.4).toFixed(3)})`
      sparkG.beginPath()
      sparkG.arc(p.x, p.y, p.r * (0.4 + 0.6 * life), 0, 6.3)
      sparkG.fill()
    }
    sparksInked = sparks.length > 0
    sparks = sparks.filter((p) => p.life > 0)
  }

  /* ---------- 每一帧 ---------- */

  function frame(t: number, dt: number) {
    hour.step(dt)
    drawSun()
    const x = stage.sway.x.x * 7
    const y = stage.sway.y.x * 5
    const move = (el: SVGSVGElement, kx: number, ky: number, end = '') => {
      el.style.transform = `translate(${(x * kx).toFixed(2)}px,${(y * ky).toFixed(2)}px)${end}`
    }
    move(sun, -1.6, -1.6, ' scale(.5)') // 按两倍尺寸画再缩小，曲线边缘才平滑
    move(stars, -0.7, -0.7)
    move(hills, 2, 0.8, ' scale(.5)')
    const shown = stage.tone === 'night' ? night : 0
    for (const { canvas, g, x, y, w, h } of layers) {
      canvas.style.opacity = String(shown)
      if (shown > 0.01) {
        g.setTransform(scale, 0, 0, scale, -x * scale, -y * scale) // 两张画布共用整页的坐标
        g.clearRect(x, y, w, h)
      }
    }
    if (shown > 0.01) {
      drawDust(t, dt)
    }
    if (shown > 0.6) {
      drawMeteors(t, dt)
    } else {
      meteors = []
      ash = []
      nextMeteor = 0
    }
    drawSparks(dt)
  }

  function resize() {
    width = art.clientWidth
    height = art.clientHeight
    drawnHour = ''
    for (const el of [sun, hills]) {
      el.setAttribute('viewBox', `0 0 ${width} ${height}`)
    }
    drawStars()
    drawHills()
    seedDust()
  }

  return {
    frame,
    resize,
    burst,
    /** 太阳滑到这个钟点；rise 表示开场，从几小时前升上来 */
    setHour(to: number, rise = false) {
      hour.to = to
      if (rise) {
        hour.x = max(5, to - 4)
      }
    },
  }
}

export type Sky = ReturnType<typeof createSky>
