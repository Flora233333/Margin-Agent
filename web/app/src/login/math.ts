/*
 * 登录页动画共用的小工具：缓动函数、弹簧，以及“现在处在什么状态”的共享数据。
 */

export const { sin, cos, PI, min, max, hypot, abs, atan2, floor, sqrt } = Math

/** 夹到 0～1 */
export const clamp = (x: number) => min(1, max(0, x))
/** a 到 b 之间按比例 q 取值 */
export const mix = (a: number, b: number, q: number) => a + (b - a) * q
/** 两头慢、中间快 */
export function smooth(x: number): number {
  const q = clamp(x)
  return q * q * (3 - 2 * q)
}
/** 同上，起步和收尾更柔 */
export function softer(x: number): number {
  const q = clamp(x)
  return q ** 3 * (q * (6 * q - 15) + 10)
}
/** 先快后慢 */
export const easeOut = (x: number) => 1 - (1 - clamp(x)) ** 4

/** 系统设置了“减少动画”：所有动画一步到位，不画粒子 */
export const still = matchMedia('(prefers-reduced-motion: reduce)').matches
/** 窄屏上下排：左边的画缩成顶上一条，不画连到输入框的线。和 login.css 的断点一致 */
export const isSmall = () => innerWidth <= 860

/**
 * 弹簧：值 x 被拉向目标 to，k 是拉力，c 是阻力。
 * 跟着鼠标或状态变的量都用它：目标随时可以改，速度是连续的，不会突然停住或跳一下。
 */
export interface Spring {
  x: number
  v: number
  to: number
  step(dt: number): void
}

export function spring(x: number, k: number, c: number): Spring {
  return {
    x,
    v: 0,
    to: x,
    step(dt) {
      if (still) {
        this.x = this.to
        return
      }
      this.v += ((this.to - this.x) * k - this.v * c) * dt
      this.x += this.v * dt
    },
  }
}

/** idle 平时；busy 登录中；in 登录成功；slack 没登上（密码不对、被锁、连不上），朱线松下来 */
export type Mood = 'idle' | 'busy' | 'in' | 'slack'
export type Tone = 'song' | 'mi' | 'night'

/** 纸、天空、朱线三部分都要读的状态，由 scene.ts 建一份传给它们 */
export interface Stage {
  root: HTMLElement
  mood: Mood
  tone: Tone
  born: number // 开场时刻，几张纸从这时开始滑上来
  hover: string | null // 鼠标停在哪个数字上
  pin: string | null // 点开了哪个数字的出处小签
  mouse: [number, number] | null
  sway: { x: Spring; y: Spring } // 整个画面跟着鼠标轻轻错开，-0.5～0.5
}
