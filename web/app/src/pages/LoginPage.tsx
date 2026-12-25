/*
 * 登录页 /login（方案 B 精修定稿版：1:1.618 黄金比例跨页、三层压印棉纸雕、9 节点弹簧真丝与装裱卡片）。
 * 没有注册入口：账号由管理员用 scripts/create_user.py 创建（D30）。
 *
 * 地址参数（App 跳过来时带上，见 auth.ts 的 loginPath）：
 *   next     登录后回到哪个页面（只接受本站路径，safeNext）
 *   expired  1 = 之前登录着、现在过期了，卡片内提示重新登录
 *
 * 几种状态：
 *   登录中        按钮转圈“登录中…”、不能再点，输入框只读，朱丝锚定至纸雕右角朱印
 *   密码不对      401：密码框标红并清空、焦点回到密码框；不区分用户名错还是密码错
 *   尝试太多      429：按 Retry-After 倒计时，按钮不能点，到点自动恢复
 *   其他错误      连不上服务器、503 等：同一位置显示提示（统一去掉句末句号）
 */

import { type FormEvent, useCallback, useEffect, useRef, useState } from 'react'
import { ApiError, login, type Me } from '../api'
import { lockedMessage } from '../auth'
import { Icon } from '../components/Icons'

type SilkMode = 'user' | 'pass' | 'submit' | 'wrong' | 'locked' | 'expired'

interface Point {
  x: number
  y: number
}

interface SilkNode extends Point {
  vx: number
  vy: number
}

interface Spark {
  u: number
  speed: number
  el: SVGCircleElement
}

interface StarSeed {
  nx: number
  ny: number
  r: number
  phase: number
  freq: number
  tone: 0 | 1 | 2
  glint: boolean
}

interface FloatingMote {
  nx: number
  ny: number
  vx: number
  vy: number
  bvx: number
  bvy: number
  r: number
  phase: number
  sway: number
  tone: 0 | 1 | 2
  prism: boolean
}

interface BurstEmber {
  x: number
  y: number
  vx: number
  vy: number
  r: number
  tone: 0 | 1
  life: number
  maxLife: number
}

const MODE_ANCHORS: Record<SilkMode, { left: string; right: string; row: string }> = {
  user: { left: 'login-pt-user', right: 'login-pin-user', row: 'login-row-user' },
  pass: { left: 'login-pt-pass', right: 'login-pin-pass', row: 'login-row-pass' },
  submit: { left: 'login-pt-seal', right: 'login-pin-submit', row: 'login-row-submit' },
  wrong: { left: 'login-pt-seal', right: 'login-pin-alert', row: 'login-row-alert' },
  locked: { left: 'login-pt-seal', right: 'login-pin-alert', row: 'login-row-alert' },
  expired: { left: 'login-pt-expired', right: 'login-pin-expired', row: 'login-row-expired' },
}

const VS_SOURCE = `
  attribute vec2 a_pos;
  void main() { gl_Position = vec4(a_pos, 0.0, 1.0); }
`

// 在 32-bit 浮点光照写入 8-bit 帧缓冲前注入 Jimenez IGN 三角蓝噪抖动，物理消除深色渐变色阶条纹
const FS_SOURCE = `
  precision highp float;
  uniform vec2 u_res;
  uniform float u_time;
  uniform float u_dark;
  uniform float u_seamX;
  uniform vec2 u_candle;

  float ign(vec2 p) {
    return fract(52.9829189 * fract(dot(p, vec2(0.06711056, 0.00583715))));
  }

  void main() {
    vec2 px = vec2(gl_FragCoord.x, u_res.y - gl_FragCoord.y);
    vec2 uv = px / u_res;
    float aspect = u_res.x / max(u_res.y, 1.0);

    float s = smoothstep(u_seamX - 0.22, u_seamX + 0.20, uv.x);

    vec3 lLeft  = vec3(0.9255, 0.9216, 0.9020);
    vec3 lRight = vec3(0.9647, 0.9647, 0.9529);
    vec3 lightCol = mix(lLeft, lRight, s);
    float dSun = length((uv - vec2(0.30, 0.42)) * vec2(aspect * 0.72, 1.0));
    lightCol += vec3(0.014, 0.013, 0.010) * exp(-dSun * dSun * 2.6);
    float dSlate = length((uv - vec2(0.76, 0.50)) * vec2(aspect * 0.75, 1.0));
    lightCol += vec3(-0.006, -0.002, 0.005) * exp(-dSlate * dSlate * 2.4);

    vec3 dLeft  = vec3(0.096, 0.093, 0.090);
    vec3 dRight = vec3(0.075, 0.077, 0.085);
    vec3 darkCol = mix(dLeft, dRight, s);

    float breath = 1.0 + 0.032 * sin(u_time * 0.95) + 0.018 * cos(u_time * 1.63);
    vec2 cUv = u_candle + vec2(0.0018 * sin(u_time * 0.8), 0.0015 * cos(u_time * 1.15));
    vec2 dVec = (uv - cUv) * vec2(aspect * 0.78, 1.0);
    float r2 = dot(dVec, dVec);

    float nearGlow = exp(-r2 * 5.2);
    float wideGlow = 1.0 / pow(1.0 + r2 * 2.35, 1.45);
    vec3 candleLight = (
      vec3(0.044, 0.024, 0.009) * nearGlow +
      vec3(0.034, 0.018, 0.007) * wideGlow
    ) * breath;

    float dMoon = length((uv - vec2(0.78, 0.48)) * vec2(aspect * 0.8, 1.0));
    vec3 coolBalance = vec3(0.005, 0.009, 0.016) * exp(-dMoon * dMoon * 2.1);
    darkCol += candleLight + coolBalance;

    vec3 col = mix(lightCol, darkCol, u_dark);
    vec3 dither = vec3(
      ign(gl_FragCoord.xy) - ign(gl_FragCoord.xy + vec2(19.1, 7.7)),
      ign(gl_FragCoord.xy + vec2(5.3, 13.9)) - ign(gl_FragCoord.xy + vec2(23.7, 3.1)),
      ign(gl_FragCoord.xy + vec2(11.7, 29.3)) - ign(gl_FragCoord.xy + vec2(31.1, 17.5))
    ) * (1.25 / 255.0);

    gl_FragColor = vec4(clamp(col + dither, 0.0, 1.0), 1.0);
  }
`

function isDocumentDark(): boolean {
  const theme = document.documentElement.dataset.theme
  if (theme === 'dark') {
    return true
  }
  if (theme === 'light') {
    return false
  }
  return window.matchMedia('(prefers-color-scheme: dark)').matches
}

function catmullRomToSvg(pts: Point[]): string {
  if (pts.length < 2) {
    return ''
  }
  let d = `M ${pts[0].x.toFixed(1)} ${pts[0].y.toFixed(1)}`
  for (let i = 0; i < pts.length - 1; i++) {
    const p0 = pts[Math.max(0, i - 1)]
    const p1 = pts[i]
    const p2 = pts[i + 1]
    const p3 = pts[Math.min(pts.length - 1, i + 2)]
    const c1x = p1.x + (p2.x - p0.x) / 6
    const c1y = p1.y + (p2.y - p0.y) / 6
    const c2x = p2.x - (p3.x - p1.x) / 6
    const c2y = p2.y - (p3.y - p1.y) / 6
    d += ` C ${c1x.toFixed(1)} ${c1y.toFixed(1)}, ${c2x.toFixed(1)} ${c2y.toFixed(1)}, ${p2.x.toFixed(1)} ${p2.y.toFixed(1)}`
  }
  return d
}

function samplePolyline(pts: Point[], u: number): Point {
  const scaled = Math.max(0, Math.min(1, u)) * (pts.length - 1)
  const idx = Math.min(pts.length - 2, Math.floor(scaled))
  const f = scaled - idx
  return {
    x: pts[idx].x + (pts[idx + 1].x - pts[idx].x) * f,
    y: pts[idx].y + (pts[idx + 1].y - pts[idx].y) * f,
  }
}

function restPointAt(u: number, s: Point, t: Point, tSec: number): Point {
  const dx = t.x - s.x
  const dy = t.y - s.y
  const dist = Math.hypot(dx, dy)
  const catenary = Math.min(34, dist * 0.068) * Math.sin(Math.PI * u)
  const gentleS = Math.sin(Math.PI * 2 * u) * (-6.5 + dy * 0.045)
  const breeze = Math.sin(Math.PI * u) * (Math.sin(u * 4.4 - tSec * 1.75) * 4.2 + Math.cos(u * 2.3 - tSec * 1.1) * 2.2)
  return {
    x: s.x + dx * u,
    y: s.y + dy * u + catenary + gentleS + breeze,
  }
}

export function LoginPage({ onLoggedIn }: { onLoggedIn: (me: Me) => void }) {
  const [expired] = useState(() => new URLSearchParams(window.location.search).get('expired') === '1')
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [showPassword, setShowPassword] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [wrong, setWrong] = useState(false)
  const [error, setError] = useState('')
  // 用户名 → 锁到什么时刻。后端按用户名锁，所以这里也分开记：a 被锁住，换成 b 照样能登录，换回 a 还是锁着
  const [locks, setLocks] = useState<ReadonlyMap<string, number>>(new Map())
  const [now, setNow] = useState(() => Date.now())
  const [activeFocus, setActiveFocus] = useState<'user' | 'pass'>('user')
  const [interacted, setInteracted] = useState(false)
  const [hoverSubmit, setHoverSubmit] = useState(false)

  const stageRef = useRef<HTMLDivElement>(null)
  const glCanvasRef = useRef<HTMLCanvasElement>(null)
  const dustCanvasRef = useRef<HTMLCanvasElement>(null)
  const seamRef = useRef<HTMLDivElement>(null)
  const cardSheetRef = useRef<HTMLDivElement>(null)
  const bookmarkRef = useRef<HTMLSpanElement>(null)
  const folioHaloRef = useRef<SVGSVGElement>(null)
  const folioPhotosRef = useRef<HTMLDivElement>(null)
  const folioOverlayRef = useRef<SVGSVGElement>(null)
  const pathMainRef = useRef<SVGPathElement>(null)
  const pathWispARef = useRef<SVGPathElement>(null)
  const pathWispBRef = useRef<SVGPathElement>(null)
  const pathEchoRef = useRef<SVGPathElement>(null)
  const originHaloRef = useRef<SVGCircleElement>(null)
  const originDotRef = useRef<SVGCircleElement>(null)
  const sparksGroupRef = useRef<SVGGElement>(null)
  const passwordRef = useRef<HTMLInputElement>(null)

  const secondsLeft = Math.max(0, Math.ceil(((locks.get(username.trim()) ?? 0) - now) / 1000))
  const locked = secondsLeft > 0
  const hasAlert = wrong || locked || error !== ''

  const mode: SilkMode = submitting
    ? 'submit'
    : locked
      ? 'locked'
      : wrong || error !== ''
        ? 'wrong'
        : hoverSubmit
          ? 'submit'
          : expired && !interacted
            ? 'expired'
            : activeFocus

  const modeRef = useRef<SilkMode>(mode)

  // 动效控制句柄存入 ref，方便输入框事件触发微拨弦与星尘而不打断动画循环
  const fxRef = useRef<{
    pluck: (strength: number) => void
    spark: (speed: number) => void
    burst: (count: number) => void
    switchWave: (nextMode: SilkMode) => void
  }>({
    pluck: () => {},
    spark: () => {},
    burst: () => {},
    switchWave: () => {},
  })

  // 被锁住时每秒走一次表：提示里的分钟数跟着变，到点后按钮自动恢复
  useEffect(() => {
    if (!locked) {
      return
    }
    const timer = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [locked])

  const updateBookmarkPosition = useCallback((targetMode: SilkMode) => {
    const sheet = cardSheetRef.current
    const bookmark = bookmarkRef.current
    if (!sheet || !bookmark) {
      return
    }
    const rowEl = document.getElementById(MODE_ANCHORS[targetMode].row)
    if (!rowEl) {
      return
    }
    const targetBox = rowEl.querySelector('.login-input-box, .login-submit, .login-notice, .login-error') ?? rowEl
    const cr = sheet.getBoundingClientRect()
    const tr = targetBox.getBoundingClientRect()
    if (tr.height === 0) {
      return
    }
    const centerOffset = tr.top + tr.height / 2 - cr.top
    const barH = targetMode === 'submit' ? 26 : 22
    bookmark.style.height = `${barH}px`
    bookmark.style.transform = `translateY(${(centerOffset - barH / 2).toFixed(1)}px)`
  }, [])

  // 目标行变化时：等新提示挂载完后移动左缘朱签，并给朱丝注入空气飘拂波浪脉冲
  const prevModeRef = useRef<SilkMode>(mode)
  useEffect(() => {
    modeRef.current = mode
    const raf = requestAnimationFrame(() => {
      updateBookmarkPosition(mode)
      if (prevModeRef.current !== mode) {
        fxRef.current.switchWave(mode)
        fxRef.current.spark(0.82)
        fxRef.current.burst(2)
        prevModeRef.current = mode
      }
    })
    return () => cancelAnimationFrame(raf)
  }, [mode, hasAlert, expired, updateBookmarkPosition])

  // WebGL 连续光照 + 微星尘 + 9 节点欠阻尼真丝物理主循环，离开登录页时完整释放
  useEffect(() => {
    const stage = stageRef.current
    const glCanvas = glCanvasRef.current
    const dustCanvas = dustCanvasRef.current
    if (!stage || !glCanvas || !dustCanvas) {
      return
    }

    let isDark = isDocumentDark()
    let themeBlend = isDark ? 1 : 0
    let glDirty = true
    const mql = window.matchMedia('(prefers-color-scheme: dark)')
    const syncTheme = () => {
      isDark = isDocumentDark()
      glDirty = true
    }
    const onVisibility = () => {
      if (!document.hidden) {
        glDirty = true
      }
    }
    const observer = new MutationObserver(syncTheme)
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] })
    mql.addEventListener('change', syncTheme)
    document.addEventListener('visibilitychange', onVisibility)

    // 1. 初始化 WebGL 连续光照着色器：无硬件 GPU 时（如 CI 的 SwiftShader 软算或关了硬件加速）
    //    主动退回 CSS 渐变，避免 CPU 逐像素软算拖慢页面交互；preserveDrawingBuffer 让浅色静态帧无需每帧重绘
    const gl = glCanvas.getContext('webgl', {
      alpha: false,
      antialias: false,
      depth: false,
      stencil: false,
      failIfMajorPerformanceCaveat: true,
      preserveDrawingBuffer: true,
    })
    if (!gl) {
      glCanvas.style.display = 'none'
    }
    let glProg: WebGLProgram | null = null
    let glBuf: WebGLBuffer | null = null
    let vs: WebGLShader | null = null
    let fs: WebGLShader | null = null
    let uRes: WebGLUniformLocation | null = null
    let uTime: WebGLUniformLocation | null = null
    let uDark: WebGLUniformLocation | null = null
    let uSeamX: WebGLUniformLocation | null = null
    let uCandle: WebGLUniformLocation | null = null

    if (gl) {
      vs = gl.createShader(gl.VERTEX_SHADER)
      fs = gl.createShader(gl.FRAGMENT_SHADER)
      glProg = gl.createProgram()
      if (vs && fs && glProg) {
        gl.shaderSource(vs, VS_SOURCE)
        gl.compileShader(vs)
        gl.shaderSource(fs, FS_SOURCE)
        gl.compileShader(fs)
        gl.attachShader(glProg, vs)
        gl.attachShader(glProg, fs)
        gl.linkProgram(glProg)
        gl.useProgram(glProg)

        glBuf = gl.createBuffer()
        gl.bindBuffer(gl.ARRAY_BUFFER, glBuf)
        gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), gl.STATIC_DRAW)
        const loc = gl.getAttribLocation(glProg, 'a_pos')
        gl.enableVertexAttribArray(loc)
        gl.vertexAttribPointer(loc, 2, gl.FLOAT, false, 0, 0)

        uRes = gl.getUniformLocation(glProg, 'u_res')
        uTime = gl.getUniformLocation(glProg, 'u_time')
        uDark = gl.getUniformLocation(glProg, 'u_dark')
        uSeamX = gl.getUniformLocation(glProg, 'u_seamX')
        uCandle = gl.getUniformLocation(glProg, 'u_candle')
      }
    }

    const dustCtx = dustCanvas.getContext('2d')
    let dustW = 0
    let dustH = 0

    const resizeCanvases = () => {
      const r = stage.getBoundingClientRect()
      const dpr = Math.min(window.devicePixelRatio || 1, 2)
      dustW = r.width
      dustH = r.height
      const pw = Math.max(1, Math.round(r.width * dpr))
      const ph = Math.max(1, Math.round(r.height * dpr))

      if (dustCanvas.width !== pw || dustCanvas.height !== ph) {
        dustCanvas.width = pw
        dustCanvas.height = ph
        dustCtx?.setTransform(dpr, 0, 0, dpr, 0, 0)
      }
      if (gl && (glCanvas.width !== pw || glCanvas.height !== ph)) {
        glCanvas.width = pw
        glCanvas.height = ph
        gl.viewport(0, 0, pw, ph)
        glDirty = true
      }
    }
    resizeCanvases()

    // 2. 初始化克制留白的微星尘粒子（20 颗呼吸微星 + 14 粒慢浮微尘）
    const starSeeds: StarSeed[] = Array.from({ length: 20 }, (_, idx) => {
      const inFocalZone = idx < 13
      const roll = Math.random()
      return {
        nx: inFocalZone ? 0.14 + Math.random() * 0.52 : 0.06 + Math.random() * 0.86,
        ny: inFocalZone ? 0.14 + Math.random() * 0.72 : 0.09 + Math.random() * 0.82,
        r: 0.55 + Math.random() * 0.85,
        phase: Math.random() * Math.PI * 2,
        freq: 0.55 + Math.random() * 1.1,
        tone: roll < 0.45 ? 0 : roll < 0.78 ? 1 : 2,
        glint: idx < 3,
      }
    })

    const floatingMotes: FloatingMote[] = Array.from({ length: 14 }, (_, idx) => {
      const roll = Math.random()
      return {
        nx: 0.14 + Math.random() * 0.54,
        ny: 0.14 + Math.random() * 0.74,
        vx: (2.2 + Math.random() * 4.5) / 1000,
        vy: -(3.0 + Math.random() * 6.5) / 1000,
        bvx: 0,
        bvy: 0,
        r: 0.72 + Math.random() * 1.05,
        phase: Math.random() * Math.PI * 2,
        sway: 0.7 + Math.random() * 1.1,
        tone: roll < 0.46 ? 0 : roll < 0.8 ? 1 : 2,
        prism: idx % 3 === 0,
      }
    })

    const burstEmbers: BurstEmber[] = []
    let silkAmbientTimer = 0

    // 3. 9 节点欠阻尼弹簧真丝状态
    const numNodes = 9
    const nodes: SilkNode[] = Array.from({ length: numNodes }, () => ({ x: 0, y: 0, vx: 0, vy: 0 }))
    let silkInitialized = false
    const sparks: Spark[] = []
    const pointer = { x: -9999, y: -9999, vx: 0, vy: 0, active: false }

    const ptOf = (id: string, sr: DOMRect): Point | null => {
      const el = document.getElementById(id)
      if (!el) {
        return null
      }
      const r = el.getBoundingClientRect()
      if (r.width === 0 && r.height === 0) {
        return null
      }
      return { x: r.left + r.width / 2 - sr.left, y: r.top + r.height / 2 - sr.top }
    }

    const spawnSpark = (speed: number) => {
      const group = sparksGroupRef.current
      if (!group || sparks.length > 4) {
        return
      }
      const c = document.createElementNS('http://www.w3.org/2000/svg', 'circle')
      c.setAttribute('r', '2.1')
      c.setAttribute('fill', 'var(--login-cite)')
      group.appendChild(c)
      sparks.push({ u: 0, speed, el: c })
    }

    const emitBurst = (count: number, gentle = false) => {
      if (!silkInitialized || dustW <= 780) {
        return
      }
      for (let k = 0; k < count; k++) {
        if (burstEmbers.length > 8) {
          break
        }
        const u = 0.16 + Math.random() * 0.68
        const p = samplePolyline(nodes, u)
        const sp = gentle ? 0.45 : 0.85
        burstEmbers.push({
          x: p.x + (Math.random() - 0.5) * 6,
          y: p.y + (Math.random() - 0.5) * 6,
          vx: (Math.random() - 0.32) * 14 * sp,
          vy: -(7 + Math.random() * 15) * sp,
          r: 0.7 + Math.random() * 0.85,
          tone: Math.random() < 0.6 ? 0 : 1,
          life: 0,
          maxLife: (gentle ? 1.7 : 1.2) + Math.random() * 0.8,
        })
      }
    }

    const pluckSilk = (strength: number) => {
      if (!silkInitialized) {
        return
      }
      const dir = Math.random() > 0.5 ? 1 : -1
      for (let i = 1; i < numNodes - 1; i++) {
        const u = i / (numNodes - 1)
        nodes[i].vy += dir * strength * 14 * Math.sin(Math.PI * 2 * u) * Math.sin(Math.PI * u)
      }
    }

    const triggerSwitchWave = (nextMode: SilkMode) => {
      if (!silkInitialized) {
        return
      }
      const sr = stage.getBoundingClientRect()
      const cfg = MODE_ANCHORS[nextMode]
      const nextS = ptOf(cfg.left, sr)
      const nextT = ptOf(cfg.right, sr)
      if (!nextS || !nextT) {
        return
      }
      const dyR = nextT.y - nodes[numNodes - 1].y
      const dyL = nextS.y - nodes[0].y
      const dxL = nextS.x - nodes[0].x
      const swing = Math.max(-130, Math.min(130, dyR + dyL * 0.5))

      for (let i = 1; i < numNodes - 1; i++) {
        const u = i / (numNodes - 1)
        const bell = Math.sin(Math.PI * u)
        const sWave = Math.sin(Math.PI * 2 * u)
        nodes[i].vy += -swing * 1.65 * bell + swing * 0.85 * sWave
        nodes[i].vx += -dxL * 0.65 * bell
      }
    }

    fxRef.current = {
      pluck: pluckSilk,
      spark: spawnSpark,
      burst: (c) => emitBurst(c, false),
      switchWave: triggerSwitchWave,
    }

    const onMouseMove = (e: MouseEvent) => {
      const r = stage.getBoundingClientRect()
      const mx = e.clientX - r.left
      const my = e.clientY - r.top
      if (pointer.active) {
        pointer.vx = mx - pointer.x
        pointer.vy = my - pointer.y
      }
      pointer.x = mx
      pointer.y = my
      pointer.active = true

      const nx = mx / Math.max(r.width, 1) - 0.5
      const ny = my / Math.max(r.height, 1) - 0.5
      const tx = (nx * 8).toFixed(1)
      const ty = (ny * 6).toFixed(1)
      if (folioHaloRef.current) {
        folioHaloRef.current.style.transform = `translate(${(nx * 3.5).toFixed(1)}px, ${(ny * 2.5).toFixed(1)}px)`
      }
      if (folioPhotosRef.current) {
        folioPhotosRef.current.style.transform = `translate(${tx}px, ${ty}px)`
      }
      if (folioOverlayRef.current) {
        folioOverlayRef.current.style.transform = `translate(${tx}px, ${ty}px)`
      }
    }

    const onMouseLeave = () => {
      pointer.active = false
      if (folioHaloRef.current) {
        folioHaloRef.current.style.transform = 'translate(0,0)'
      }
      if (folioPhotosRef.current) {
        folioPhotosRef.current.style.transform = 'translate(0,0)'
      }
      if (folioOverlayRef.current) {
        folioOverlayRef.current.style.transform = 'translate(0,0)'
      }
    }

    const onResize = () => {
      resizeCanvases()
      updateBookmarkPosition(modeRef.current)
    }
    const resizeObserver = new ResizeObserver(onResize)
    resizeObserver.observe(stage)

    stage.addEventListener('mousemove', onMouseMove)
    stage.addEventListener('mouseleave', onMouseLeave)
    window.addEventListener('resize', onResize)

    const drawStardust = (dt: number, tSec: number) => {
      if (!dustCtx || dustW <= 0 || dustH <= 0) {
        return
      }
      dustCtx.clearRect(0, 0, dustW, dustH)

      silkAmbientTimer += dt
      if (silkAmbientTimer >= (isDark ? 3.2 : 2.5)) {
        silkAmbientTimer = 0
        emitBurst(1, true)
      }

      for (const s of starSeeds) {
        const x = s.nx * dustW
        const y = s.ny * dustH
        const tw = 0.5 + 0.5 * Math.sin(tSec * s.freq + s.phase)

        if (isDark) {
          const alpha = 0.11 + tw * 0.38
          dustCtx.fillStyle =
            s.tone !== 2
              ? `rgba(255, 214, 156, ${alpha.toFixed(3)})`
              : `rgba(226, 234, 246, ${(alpha * 0.82).toFixed(3)})`
          dustCtx.beginPath()
          dustCtx.arc(x, y, s.r, 0, Math.PI * 2)
          dustCtx.fill()

          if (s.glint && tw > 0.6) {
            const ga = (tw - 0.6) * 0.48
            const arm = s.r * 3.1
            dustCtx.strokeStyle = `rgba(255, 222, 173, ${ga.toFixed(3)})`
            dustCtx.lineWidth = 0.6
            dustCtx.beginPath()
            dustCtx.moveTo(x - arm, y)
            dustCtx.lineTo(x + arm, y)
            dustCtx.moveTo(x, y - arm)
            dustCtx.lineTo(x, y + arm)
            dustCtx.stroke()
          }
        } else {
          const alpha = 0.12 + tw * 0.28
          const rgb = s.tone === 0 ? '181, 56, 31' : s.tone === 1 ? '158, 102, 34' : '58, 79, 99'
          dustCtx.fillStyle = `rgba(${rgb}, ${alpha.toFixed(3)})`
          dustCtx.beginPath()
          dustCtx.arc(x, y, s.r, 0, Math.PI * 2)
          dustCtx.fill()

          if (s.glint && tw > 0.6) {
            const ga = (tw - 0.6) * 0.52
            const arm = s.r * 3.1
            dustCtx.strokeStyle = `rgba(${rgb}, ${ga.toFixed(3)})`
            dustCtx.lineWidth = 0.6
            dustCtx.beginPath()
            dustCtx.moveTo(x - arm, y)
            dustCtx.lineTo(x + arm, y)
            dustCtx.moveTo(x, y - arm)
            dustCtx.lineTo(x, y + arm)
            dustCtx.stroke()
          }
        }
      }

      for (const m of floatingMotes) {
        if (pointer.active) {
          const mx = m.nx * dustW
          const my = m.ny * dustH
          const dp = Math.hypot(mx - pointer.x, my - pointer.y)
          if (dp < 105 && dp > 1) {
            const push = Math.pow(1 - dp / 105, 2) * 0.012
            m.bvx += (pointer.vx * 0.01 + ((mx - pointer.x) / dp) * 0.3) * push
            m.bvy += (pointer.vy * 0.01 + ((my - pointer.y) / dp) * 0.3) * push
          }
        }
        m.bvx *= 0.94
        m.bvy *= 0.94

        m.nx += (m.vx + m.bvx) * dt + Math.sin(tSec * m.sway + m.phase) * 0.00008
        m.ny += (m.vy + m.bvy) * dt
        if (m.ny < 0.06 || m.ny > 0.94 || m.nx > 0.85 || m.nx < 0.03) {
          m.nx = 0.15 + Math.random() * 0.45
          m.ny = 0.74 + Math.random() * 0.18
          m.bvx = 0
          m.bvy = 0
        }

        const x = m.nx * dustW
        const y = m.ny * dustH
        const distFocal = Math.hypot(m.nx - 0.42, m.ny - 0.46)
        const focalBoost = Math.max(0.35, 1.0 - distFocal * 1.5)
        const pulse = 0.66 + 0.34 * Math.sin(tSec * 1.35 + m.phase)

        if (isDark) {
          const a = 0.46 * focalBoost * pulse
          if (m.tone !== 2 && a > 0.12) {
            const g = dustCtx.createRadialGradient(x, y, 0, x, y, m.r * 3.0)
            g.addColorStop(0, `rgba(255, 206, 138, ${a.toFixed(3)})`)
            g.addColorStop(0.45, `rgba(240, 142, 84, ${(a * 0.35).toFixed(3)})`)
            g.addColorStop(1, 'rgba(240, 142, 84, 0)')
            dustCtx.fillStyle = g
            dustCtx.beginPath()
            dustCtx.arc(x, y, m.r * 3.0, 0, Math.PI * 2)
            dustCtx.fill()
          } else {
            dustCtx.fillStyle = `rgba(235, 225, 210, ${a.toFixed(3)})`
            dustCtx.beginPath()
            dustCtx.arc(x, y, m.r * 0.88, 0, Math.PI * 2)
            dustCtx.fill()
          }
        } else {
          const a = 0.38 * focalBoost * pulse
          const rgb = m.tone === 0 ? '181, 56, 31' : m.tone === 1 ? '162, 106, 36' : '58, 79, 99'
          const g = dustCtx.createRadialGradient(x, y, 0, x, y, m.r * 2.8)
          g.addColorStop(0, `rgba(${rgb}, ${(a * 0.34).toFixed(3)})`)
          g.addColorStop(1, `rgba(${rgb}, 0)`)
          dustCtx.fillStyle = g
          dustCtx.beginPath()
          dustCtx.arc(x, y, m.r * 2.8, 0, Math.PI * 2)
          dustCtx.fill()

          dustCtx.fillStyle = `rgba(${rgb}, ${Math.min(0.52, a * 1.1).toFixed(3)})`
          dustCtx.beginPath()
          dustCtx.arc(x, y, m.r * 0.82, 0, Math.PI * 2)
          dustCtx.fill()

          if (m.prism) {
            dustCtx.fillStyle = `rgba(255, 255, 255, ${Math.min(0.75, a * 1.3).toFixed(3)})`
            dustCtx.beginPath()
            dustCtx.arc(x - m.r * 0.28, y - m.r * 0.28, Math.max(0.4, m.r * 0.38), 0, Math.PI * 2)
            dustCtx.fill()
          }
        }
      }

      for (let i = burstEmbers.length - 1; i >= 0; i--) {
        const b = burstEmbers[i]
        b.life += dt
        if (b.life >= b.maxLife) {
          burstEmbers.splice(i, 1)
          continue
        }
        b.x += b.vx * dt
        b.y += b.vy * dt
        b.vx *= 0.975
        const prog = b.life / b.maxLife
        const a = Math.sin(prog * Math.PI) * (isDark ? 0.68 : 0.56)
        const rad = b.r * (1 - prog * 0.32)

        if (!isDark) {
          const rgb = b.tone === 0 ? '181, 56, 31' : '162, 106, 36'
          dustCtx.fillStyle = `rgba(${rgb}, ${(a * 0.22).toFixed(3)})`
          dustCtx.beginPath()
          dustCtx.arc(b.x, b.y, rad * 2.4, 0, Math.PI * 2)
          dustCtx.fill()
          dustCtx.fillStyle = `rgba(${rgb}, ${a.toFixed(3)})`
        } else {
          dustCtx.fillStyle = `rgba(255, 196, 132, ${a.toFixed(3)})`
        }
        dustCtx.beginPath()
        dustCtx.arc(b.x, b.y, rad, 0, Math.PI * 2)
        dustCtx.fill()
      }
    }

    let lastFrame = performance.now()
    let rafId = 0

    const tick = (frameNow: number) => {
      const dt = Math.min(0.032, Math.max(0.001, (frameNow - lastFrame) / 1000))
      lastFrame = frameNow
      const tSec = frameNow * 0.001
      const sr = stage.getBoundingClientRect()

      if (gl && glProg && sr.width > 0 && sr.height > 0) {
        const goalDark = isDark ? 1 : 0
        if (Math.abs(goalDark - themeBlend) < 0.001) {
          if (themeBlend !== goalDark) {
            themeBlend = goalDark
            glDirty = true
          }
        } else {
          themeBlend += (goalDark - themeBlend) * Math.min(1, dt * 8.5)
          glDirty = true
        }
        // 浅色背景不随时间变化，只在首次/缩放/切换主题时重绘一帧；深色烛光有缓慢呼吸才逐帧重绘
        if (themeBlend > 0) {
          glDirty = true
        }

        if (glDirty) {
          let seamUvX = 0.56
          const seamEl = seamRef.current
          if (seamEl) {
            const smr = seamEl.getBoundingClientRect()
            if (smr.width > 0 || smr.height > 0) {
              seamUvX = (smr.left - sr.left) / sr.width
            }
          }
          const candlePt = ptOf('login-pt-candle', sr)
          const cx = candlePt ? candlePt.x / sr.width : 0.44
          const cy = candlePt ? candlePt.y / sr.height : 0.45

          gl.useProgram(glProg)
          gl.uniform2f(uRes, glCanvas.width, glCanvas.height)
          gl.uniform1f(uTime, tSec)
          gl.uniform1f(uDark, themeBlend)
          gl.uniform1f(uSeamX, seamUvX)
          gl.uniform2f(uCandle, cx, cy)
          gl.drawArrays(gl.TRIANGLES, 0, 3)
          glDirty = false
        }
      }

      drawStardust(dt, tSec)

      if (sr.width > 780) {
        const curMode = modeRef.current
        const cfg = MODE_ANCHORS[curMode]
        const targetS = ptOf(cfg.left, sr) ?? ptOf('login-pt-user', sr)
        const targetT = ptOf(cfg.right, sr) ?? ptOf('login-pin-user', sr)
        const sealPt = ptOf('login-pt-seal', sr)

        if (targetS && targetT) {
          if (!silkInitialized) {
            for (let i = 0; i < numNodes; i++) {
              const rp = restPointAt(i / (numNodes - 1), targetS, targetT, tSec)
              nodes[i].x = rp.x
              nodes[i].y = rp.y
              nodes[i].vx = 0
              nodes[i].vy = 0
            }
            silkInitialized = true
          } else {
            for (const [idx, goal] of [
              [0, targetS],
              [numNodes - 1, targetT],
            ] as const) {
              const n = nodes[idx]
              const w = 16.5
              const z = 0.86
              const ax = w * w * (goal.x - n.x) - 2 * z * w * n.vx
              const ay = w * w * (goal.y - n.y) - 2 * z * w * n.vy
              n.vx += ax * dt
              n.vy += ay * dt
              n.x += n.vx * dt
              n.y += n.vy * dt
            }

            const curS = nodes[0]
            const curT = nodes[numNodes - 1]

            for (let i = 1; i < numNodes - 1; i++) {
              const u = i / (numNodes - 1)
              const n = nodes[i]
              const bell = Math.sin(Math.PI * u)
              const rp = restPointAt(u, curS, curT, tSec)

              const w = 15.2 - 7.0 * bell
              const z = 0.64
              let ax = w * w * (rp.x - n.x) - 2 * z * w * n.vx
              let ay = w * w * (rp.y - n.y) - 2 * z * w * n.vy

              if (pointer.active) {
                const dxp = n.x - pointer.x
                const dyp = n.y - pointer.y
                const dp = Math.hypot(dxp, dyp)
                if (dp < 96 && dp > 1) {
                  const falloff = Math.pow(1 - dp / 96, 2) * bell
                  ax += ((dxp / dp) * 950 + pointer.vx * 26) * falloff
                  ay += ((dyp / dp) * 950 + pointer.vy * 26) * falloff
                }
              }

              n.vx += ax * dt
              n.vy += ay * dt
              n.x += n.vx * dt
              n.y += n.vy * dt
            }
            pointer.vx *= 0.85
            pointer.vy *= 0.85
          }

          let midSpeed = 0
          for (let i = 2; i <= 6; i++) {
            midSpeed += Math.hypot(nodes[i].vx, nodes[i].vy)
          }
          midSpeed /= 5
          const motionBloom = 1 + Math.min(1.35, midSpeed / 240)
          const submitTight = curMode === 'submit' ? 0.55 : 1

          const wispAPts: Point[] = []
          const wispBPts: Point[] = []
          const chordDx = nodes[numNodes - 1].x - nodes[0].x
          const chordDy = nodes[numNodes - 1].y - nodes[0].y
          const chordLen = Math.hypot(chordDx, chordDy) || 1
          const nx = -chordDy / chordLen
          const ny = chordDx / chordLen

          for (let i = 0; i < numNodes; i++) {
            const u = i / (numNodes - 1)
            const pinch = Math.sin(Math.PI * u)
            const braidA = pinch * Math.sin(u * 5.8 - tSec * 2.1 + 0.6) * 5.6 * motionBloom * submitTight
            const braidB = pinch * Math.cos(u * 4.6 - tSec * 1.65 + 2.1) * 8.2 * motionBloom * submitTight
            wispAPts.push({ x: nodes[i].x + nx * braidA, y: nodes[i].y + ny * braidA })
            wispBPts.push({ x: nodes[i].x + nx * braidB, y: nodes[i].y + ny * braidB })
          }

          pathMainRef.current?.setAttribute('d', catmullRomToSvg(nodes))
          pathWispARef.current?.setAttribute('d', catmullRomToSvg(wispAPts))
          pathWispBRef.current?.setAttribute('d', catmullRomToSvg(wispBPts))

          if (sealPt && cardSheetRef.current) {
            const cr = cardSheetRef.current.getBoundingClientRect()
            const echoEnd = { x: cr.left - sr.left, y: cr.top - sr.top + cr.height * 0.78 }
            const mx = (sealPt.x + echoEnd.x) * 0.5
            const my = Math.max(sealPt.y, echoEnd.y) + 34 + Math.sin(tSec * 0.9) * 3
            pathEchoRef.current?.setAttribute(
              'd',
              `M ${sealPt.x.toFixed(1)} ${sealPt.y.toFixed(1)} Q ${mx.toFixed(1)} ${my.toFixed(1)}, ${echoEnd.x.toFixed(1)} ${echoEnd.y.toFixed(1)}`,
            )
          }

          const ox = nodes[0].x.toFixed(1)
          const oy = nodes[0].y.toFixed(1)
          originDotRef.current?.setAttribute('cx', ox)
          originDotRef.current?.setAttribute('cy', oy)
          originHaloRef.current?.setAttribute('cx', ox)
          originHaloRef.current?.setAttribute('cy', oy)
          originHaloRef.current?.setAttribute('transform', `rotate(${(tSec * 18) % 360} ${ox} ${oy})`)

          for (let i = sparks.length - 1; i >= 0; i--) {
            const sp = sparks[i]
            sp.u += sp.speed * dt
            if (sp.u >= 1) {
              sp.el.remove()
              sparks.splice(i, 1)
              continue
            }
            const pt = samplePolyline(nodes, sp.u)
            sp.el.setAttribute('cx', pt.x.toFixed(1))
            sp.el.setAttribute('cy', pt.y.toFixed(1))
            sp.el.setAttribute('opacity', (Math.sin(sp.u * Math.PI) * 0.92).toFixed(2))
          }
        }
      }

      rafId = requestAnimationFrame(tick)
    }

    const sparkTimer = setInterval(() => {
      if (modeRef.current === 'user' || modeRef.current === 'pass') {
        spawnSpark(0.42)
      }
    }, 3800)

    updateBookmarkPosition(modeRef.current)
    rafId = requestAnimationFrame(tick)

    return () => {
      cancelAnimationFrame(rafId)
      clearInterval(sparkTimer)
      observer.disconnect()
      resizeObserver.disconnect()
      mql.removeEventListener('change', syncTheme)
      document.removeEventListener('visibilitychange', onVisibility)
      stage.removeEventListener('mousemove', onMouseMove)
      stage.removeEventListener('mouseleave', onMouseLeave)
      window.removeEventListener('resize', onResize)
      for (const sp of sparks) {
        sp.el.remove()
      }
      if (gl) {
        if (glBuf) gl.deleteBuffer(glBuf)
        if (glProg) gl.deleteProgram(glProg)
        if (vs) gl.deleteShader(vs)
        if (fs) gl.deleteShader(fs)
      }
    }
  }, [updateBookmarkPosition])

  const canSubmit = username.trim() !== '' && password !== '' && !submitting && !locked

  /** 用户开始改输入，上一次的“密码不对”“连不上服务器”就过时了 */
  function clearAlert() {
    setWrong(false)
    setError('')
  }

  async function submit(e: FormEvent) {
    e.preventDefault()
    if (!canSubmit) {
      return
    }
    setSubmitting(true)
    clearAlert()
    fxRef.current.spark(0.9)
    fxRef.current.burst(2)
    try {
      const me = await login(username.trim(), password)
      onLoggedIn(me)
    } catch (e) {
      const err = e as ApiError
      if (err.status === 401) {
        setWrong(true)
        setPassword('')
        passwordRef.current?.focus()
      } else if (err.status === 429) {
        setLocks(new Map(locks).set(username.trim(), Date.now() + err.retryAfter * 1000))
        setNow(Date.now())
      } else {
        setError(err.message.replace(/。$/, ''))
      }
    } finally {
      setSubmitting(false)
    }
  }

  const sealActive = mode === 'submit' || mode === 'wrong' || mode === 'locked'

  return (
    <div className="login-page" ref={stageRef}>
      <div className="login-bg" aria-hidden="true">
        <div className="login-wash-fallback" />
        <canvas className="login-gl-canvas" ref={glCanvasRef} />

        <svg className="login-sketch-svg" viewBox="0 0 1440 900" preserveAspectRatio="xMidYMid slice">
          <defs>
            <linearGradient id="login-sketch-fade" x1="0" y1="0" x2="1" y2="0">
              <stop offset="0%" stopColor="var(--login-ink-faint)" stopOpacity="0" />
              <stop offset="28%" stopColor="var(--login-ink-faint)" stopOpacity="0.17" />
              <stop offset="72%" stopColor="var(--login-ink-faint)" stopOpacity="0.13" />
              <stop offset="100%" stopColor="var(--login-ink-faint)" stopOpacity="0" />
            </linearGradient>
            <linearGradient id="login-sketch-cite" x1="0" y1="0" x2="1" y2="1">
              <stop offset="0%" stopColor="var(--login-cite)" stopOpacity="0" />
              <stop offset="50%" stopColor="var(--login-cite)" stopOpacity="0.2" />
              <stop offset="100%" stopColor="var(--login-ink-faint)" stopOpacity="0" />
            </linearGradient>
          </defs>

          <path d="M 190 165 A 420 420 0 0 1 685 730" fill="none" stroke="url(#login-sketch-fade)" strokeWidth="0.9" />
          <path
            d="M 520 130 A 390 390 0 0 0 980 770"
            fill="none"
            stroke="url(#login-sketch-fade)"
            strokeWidth="0.8"
            strokeDasharray="3 6"
          />
          <path
            d="M 305 725 C 560 660, 820 260, 1185 215"
            fill="none"
            stroke="url(#login-sketch-cite)"
            strokeWidth="0.85"
            strokeDasharray="2 5"
          />
          <line x1="96" y1="452" x2="1344" y2="452" stroke="url(#login-sketch-fade)" strokeWidth="0.7" strokeDasharray="2 7" />
          <g stroke="var(--login-ink-faint)" strokeOpacity="0.26" strokeWidth="0.85">
            <path d="M 184 268 h 10 M 189 263 v 10" />
            <path d="M 656 226 h 10 M 661 221 v 10" />
            <path d="M 884 684 h 10 M 889 679 v 10" />
          </g>
        </svg>

        <div className="login-folio-frame">
          <div className="login-rule-top" />
          <div className="login-rule-bot" />
          <span className="login-corner is-tl" />
          <span className="login-corner is-tr" />
          <span className="login-corner is-bl" />
          <span className="login-corner is-br" />
        </div>

        <canvas className="login-dust-canvas" ref={dustCanvasRef} />
      </div>

      <svg className="login-silk-svg" aria-hidden="true">
        <defs>
          <linearGradient id="login-silk-main" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="var(--login-cite)" stopOpacity="0.88" />
            <stop offset="50%" stopColor="var(--login-cite)" stopOpacity="0.78" />
            <stop offset="100%" stopColor="var(--login-cite)" stopOpacity="0.96" />
          </linearGradient>
          <linearGradient id="login-silk-wisp-a" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="var(--login-cite)" stopOpacity="0.34" />
            <stop offset="50%" stopColor="var(--login-cite-soft)" stopOpacity="0.44" />
            <stop offset="100%" stopColor="var(--login-cite)" stopOpacity="0.38" />
          </linearGradient>
          <linearGradient id="login-silk-wisp-b" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stopColor="var(--login-cite-soft)" stopOpacity="0.18" />
            <stop offset="50%" stopColor="var(--login-cite)" stopOpacity="0.28" />
            <stop offset="100%" stopColor="var(--login-cite-soft)" stopOpacity="0.22" />
          </linearGradient>
          <filter id="login-silk-glow" x="-30%" y="-30%" width="160%" height="160%">
            <feGaussianBlur stdDeviation="2" result="b" />
            <feMerge>
              <feMergeNode in="b" />
              <feMergeNode in="SourceGraphic" />
            </feMerge>
          </filter>
        </defs>

        <path
          ref={pathEchoRef}
          fill="none"
          stroke="var(--login-ink-faint)"
          strokeOpacity="0.16"
          strokeWidth="0.75"
          strokeDasharray="2.5 4.5"
          strokeLinecap="round"
        />
        <path ref={pathWispBRef} fill="none" stroke="url(#login-silk-wisp-b)" strokeWidth="0.6" strokeLinecap="round" />
        <path ref={pathWispARef} fill="none" stroke="url(#login-silk-wisp-a)" strokeWidth="0.82" strokeLinecap="round" />
        <path ref={pathMainRef} fill="none" stroke="url(#login-silk-main)" strokeWidth="1.32" strokeLinecap="round" />

        <circle
          ref={originHaloRef}
          r="6.5"
          fill="none"
          stroke="var(--login-cite)"
          strokeWidth="0.9"
          strokeDasharray="2 2.2"
          opacity="0.55"
        />
        <circle ref={originDotRef} r="2.5" fill="var(--login-cite)" />
        <g ref={sparksGroupRef} filter="url(#login-silk-glow)" />
      </svg>

      <div className="login-spread">
        <div className="login-seam" ref={seamRef} aria-hidden="true" />

        <section className="login-visual" aria-hidden="true">
          <header>
            <div className="login-brand">
              <span className="login-brand-mark">M</span>argin
            </div>
          </header>

          <div className="login-folio-stage">
            <div className="login-folio-rig">
              <svg ref={folioHaloRef} className="login-folio-halo" viewBox="0 0 1000 1000">
                <defs>
                  <linearGradient id="login-iso-a" x1="0" y1="1" x2="1" y2="0">
                    <stop offset="0%" stopColor="var(--login-ink-faint)" stopOpacity="0" />
                    <stop offset="22%" stopColor="var(--login-ink-faint)" stopOpacity="0.26" />
                    <stop offset="78%" stopColor="var(--login-ink-faint)" stopOpacity="0.26" />
                    <stop offset="100%" stopColor="var(--login-ink-faint)" stopOpacity="0" />
                  </linearGradient>
                  <linearGradient id="login-iso-b" x1="0" y1="0" x2="1" y2="1">
                    <stop offset="0%" stopColor="var(--login-ink-faint)" stopOpacity="0" />
                    <stop offset="22%" stopColor="var(--login-ink-faint)" stopOpacity="0.22" />
                    <stop offset="78%" stopColor="var(--login-cite)" stopOpacity="0.22" />
                    <stop offset="100%" stopColor="var(--login-cite)" stopOpacity="0" />
                  </linearGradient>
                </defs>

                <circle cx="508" cy="495" r="392" fill="none" stroke="var(--login-ink-faint)" strokeOpacity="0.13" strokeWidth="1" />
                <circle
                  cx="508"
                  cy="495"
                  r="356"
                  fill="none"
                  stroke="var(--login-ink-faint)"
                  strokeOpacity="0.11"
                  strokeWidth="0.9"
                  strokeDasharray="3 7"
                />
                <line x1="-15" y1="478" x2="585" y2="152" stroke="url(#login-iso-a)" strokeWidth="1" />
                <line x1="402" y1="154" x2="1018" y2="498" stroke="url(#login-iso-b)" strokeWidth="1" />
                <line x1="418" y1="875" x2="1015" y2="518" stroke="url(#login-iso-a)" strokeWidth="0.95" strokeDasharray="3 5" />
                <circle cx="481" cy="208" r="2.2" fill="none" stroke="var(--login-ink-faint)" strokeOpacity="0.36" strokeWidth="1" />
                <circle cx="942" cy="456" r="2" fill="var(--login-cite)" fillOpacity="0.45" />
              </svg>

              <div ref={folioPhotosRef} className="login-folio-photos">
                <img className="login-folio-img is-light" src="/folio-light.webp" alt="" />
                <img className="login-folio-img is-dark" src="/folio-dark.webp" alt="" />
              </div>

              <svg ref={folioOverlayRef} className="login-folio-overlay" viewBox="0 0 1000 1000">
                <defs>
                  <linearGradient id="login-groove-grad" x1="0" y1="0" x2="1" y2="1">
                    <stop offset="0%" stopColor="var(--login-cite)" stopOpacity="0" />
                    <stop offset="22%" stopColor="var(--login-cite)" stopOpacity="0.74" />
                    <stop offset="78%" stopColor="var(--login-cite)" stopOpacity="0.74" />
                    <stop offset="100%" stopColor="var(--login-cite)" stopOpacity="0" />
                  </linearGradient>
                </defs>

                <line className={`login-groove ${mode === 'user' ? 'is-active' : ''}`} x1="378" y1="364" x2="568" y2="481" />
                <circle id="login-pt-user" cx="476" cy="424" r="1" opacity="0" />

                <line className={`login-groove ${mode === 'pass' ? 'is-active' : ''}`} x1="450" y1="355" x2="640" y2="472" />
                <circle id="login-pt-pass" cx="552" cy="418" r="1" opacity="0" />

                <line className={`login-groove ${mode === 'expired' ? 'is-active' : ''}`} x1="316" y1="400" x2="504" y2="516" />
                <circle id="login-pt-expired" cx="414" cy="460" r="1" opacity="0" />

                <polygon
                  className={`login-seal-frame ${sealActive ? 'is-active' : ''}`}
                  points="828.8,424 858,444.8 828.2,465.5 799,444.6"
                />
                <circle id="login-pt-seal" cx="828.5" cy="444.8" r="1" opacity="0" />
                <circle id="login-pt-candle" cx="935" cy="415" r="1" opacity="0" />
              </svg>
            </div>
          </div>

          <footer>
            <p className="login-motto">朱丝系卷 · 落墨有据</p>
          </footer>
        </section>

        <main className="login-auth">
          <div className="login-auth-wrap">
            <div className="login-brand login-mobile-brand">
              <span className="login-brand-mark">M</span>argin
            </div>

            <div className="login-card-mat">
              <div className="login-card-sheet" ref={cardSheetRef}>
                <span className="login-filigree-tr" aria-hidden="true" />
                <span className="login-filigree-br" aria-hidden="true" />
                <span className="login-bookmark" ref={bookmarkRef} aria-hidden="true" />

                <form className="login-form" onSubmit={submit} noValidate>
                  <div className="login-head">
                    <div className="login-title-group">
                      <h1 className="login-title">登录</h1>
                      <span className="login-title-rule" aria-hidden="true" />
                    </div>
                    <span className="login-emblem" aria-hidden="true">
                      <svg viewBox="0 0 24 24" fill="none">
                        <path
                          d="M12 4.2L20.5 9L12 13.8L3.5 9L12 4.2Z"
                          stroke="currentColor"
                          strokeWidth="1.15"
                          strokeLinejoin="round"
                        />
                        <path
                          d="M3.5 12.2L12 17L20.5 12.2"
                          stroke="currentColor"
                          strokeOpacity="0.55"
                          strokeWidth="1.1"
                          strokeLinecap="round"
                          strokeLinejoin="round"
                        />
                        <path
                          d="M3.5 15.3L12 20.1L20.5 15.3"
                          stroke="currentColor"
                          strokeOpacity="0.32"
                          strokeWidth="1.05"
                          strokeLinecap="round"
                          strokeLinejoin="round"
                        />
                        <circle cx="17.3" cy="9" r="1.25" fill="var(--login-cite)" />
                      </svg>
                    </span>
                  </div>

                  {expired && (
                    <div className={`login-msg-box ${mode === 'expired' ? 'is-threaded' : ''}`} id="login-row-expired">
                      <span className="login-silk-pin" id="login-pin-expired" aria-hidden="true" />
                      <p className="login-notice">
                        <Icon name="clock" />
                        <span>登录已过期，请重新登录</span>
                      </p>
                    </div>
                  )}

                  <label className={`login-field ${mode === 'user' ? 'is-threaded' : ''}`} id="login-row-user">
                    <span className="login-label">用户名</span>
                    <span className="login-input-box">
                      <span className="login-silk-pin" id="login-pin-user" aria-hidden="true" />
                      <span className="login-icon-cell" aria-hidden="true">
                        <Icon name="user" className="login-field-icon" />
                      </span>
                      <input
                        className="login-input"
                        name="username"
                        autoComplete="username"
                        autoFocus
                        readOnly={submitting}
                        value={username}
                        onMouseDown={() => setInteracted(true)}
                        onFocus={() => setActiveFocus('user')}
                        onChange={(e) => {
                          setInteracted(true)
                          setUsername(e.target.value)
                          clearAlert()
                          setNow(Date.now()) // 没锁住时不走表，换回被锁的用户名要按现在的时刻算剩余时间
                          fxRef.current.pluck(5)
                          fxRef.current.spark(0.75)
                          fxRef.current.burst(1)
                        }}
                      />
                      <span className="login-ink-glide" aria-hidden="true" />
                    </span>
                  </label>

                  <div
                    className={`login-field ${mode === 'pass' ? 'is-threaded' : ''} ${wrong ? 'is-invalid' : ''}`}
                    id="login-row-pass"
                  >
                    <label className="login-label" htmlFor="login-password">
                      密码
                    </label>
                    <div className="login-input-box">
                      <span className="login-silk-pin" id="login-pin-pass" aria-hidden="true" />
                      <span className="login-icon-cell" aria-hidden="true">
                        <Icon name="lock" className="login-field-icon" />
                      </span>
                      <input
                        ref={passwordRef}
                        id="login-password"
                        className="login-input"
                        name="password"
                        type={showPassword ? 'text' : 'password'}
                        autoComplete="current-password"
                        readOnly={submitting}
                        aria-invalid={wrong}
                        value={password}
                        onFocus={() => {
                          setInteracted(true)
                          setActiveFocus('pass')
                        }}
                        onChange={(e) => {
                          setInteracted(true)
                          setPassword(e.target.value)
                          clearAlert()
                          fxRef.current.pluck(5)
                          fxRef.current.spark(0.75)
                          fxRef.current.burst(1)
                        }}
                      />
                      {/* aria-label 不含“密码”二字，避免与密码框的 label 撞名导致测试按标签定位到两个元素 */}
                      <button
                        className="login-eye-btn"
                        type="button"
                        tabIndex={-1}
                        aria-label={showPassword ? '隐藏明文' : '显示明文'}
                        onClick={() => {
                          setShowPassword((s) => !s)
                          fxRef.current.pluck(6)
                          fxRef.current.spark(0.68)
                          fxRef.current.burst(1)
                        }}
                      >
                        <Icon name={showPassword ? 'eye-off' : 'eye'} />
                      </button>
                      <span className="login-ink-glide" aria-hidden="true" />
                    </div>
                  </div>

                  {hasAlert && (
                    <div
                      className={`login-msg-box ${mode === 'wrong' || mode === 'locked' ? 'is-threaded' : ''}`}
                      id="login-row-alert"
                    >
                      <span className="login-silk-pin" id="login-pin-alert" aria-hidden="true" />
                      <p className="login-error" role="alert">
                        <Icon name="alert" />
                        <span>{locked ? lockedMessage(secondsLeft) : wrong ? '用户名或密码不对' : error}</span>
                      </p>
                    </div>
                  )}

                  <div
                    className={`login-submit-wrap ${mode === 'submit' ? 'is-threaded' : ''}`}
                    id="login-row-submit"
                    onMouseEnter={() => setHoverSubmit(true)}
                    onMouseLeave={() => setHoverSubmit(false)}
                  >
                    <span className="login-silk-pin" id="login-pin-submit" aria-hidden="true" />
                    <button className="login-submit" type="submit" disabled={!canSubmit} aria-busy={submitting}>
                      {submitting ? (
                        <>
                          <span className="login-spinner" aria-hidden="true" />
                          <span>登录中…</span>
                        </>
                      ) : (
                        <>
                          <span>登录</span>
                          <span className="login-arrow-badge" aria-hidden="true">
                            →
                          </span>
                        </>
                      )}
                    </button>
                  </div>
                </form>

                <div className="login-colophon">
                  <div className="login-divider" aria-hidden="true">
                    <span className="login-diamond" />
                  </div>
                  <p className="login-foot">账号由管理员创建</p>
                </div>
              </div>
            </div>
          </div>
        </main>
      </div>
    </div>
  )
}
