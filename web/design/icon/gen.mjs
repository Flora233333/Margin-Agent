/*
 * 软件图标，生成到本目录的 SVG。运行：node web/design/icon/gen.mjs
 * 每个方案两张：大图有细节；-small 给 24 像素以下用，细线加粗、去掉底纹和衬线，否则缩小后看不见。
 * 选定（2026-12-25）：软件图标用 2；页面里的标志用第一轮的朱线 v1/b-thread.svg，代码在 web/app/src/mark.ts。
 * 颜色和登录页一致。画布 512 × 512，圆角 116。第一轮的方案在 v1/。
 */
import { writeFileSync } from 'node:fs'

const PINE = '#1f4a3d', DEEP = '#183b31', PAPER = '#fffaf0', RED = '#ee5133', PEACH = '#f4b98f', CREASE = '#d99a6e', BLUSH = '#fce8d6'
const TILE = 'M116 0H396A116 116 0 0 1 512 116V396A116 116 0 0 1 396 512H116A116 116 0 0 1 0 396V116A116 116 0 0 1 116 0Z'
const save = (name, body, clip = TILE) => writeFileSync(new URL(`${name}.svg`, import.meta.url),
  `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">\n  <clipPath id="tile"><path d="${clip}"/></clipPath>\n  ${body}\n</svg>\n`)

/* ---------- 1、2：页边线 ----------
   衬线体的 M：左竖细、左斜粗、右斜细、右竖粗。左竖就是从上贯到下的红色页边线。 */
const TOP = 148, BASE = 366
/** 中间的 V：两条斜线在 tip 高度收尖。尖角不落到底，否则看着像 VI。left 藏在红线后面，接得更实 */
function vee(left, right, thick, thin, tip) {
  const vertex = (left + right + thin) / 2 + 8, a = (vertex - 5 - left) / (tip - TOP), b = (right + thin - vertex - 5) / (tip - TOP)
  const meet = (right - left - thick) / (a + b) // 两条斜线内侧在哪个高度相交
  return `M${left} ${TOP}H${left + thick}L${(left + thick + a * meet).toFixed(1)} ${(TOP + meet).toFixed(1)}L${right} ${TOP}H${right + thin}L${vertex + 5} ${tip}H${vertex - 5}Z`
}
/** 右竖，上下带衬线，和竖线的接头是弧形 */
const stem = (x, w) => `M${x} ${TOP}H${x + w + 26}V${TOP + 10}C${x + w + 8} ${TOP + 11} ${x + w} ${TOP + 17} ${x + w} ${TOP + 34}V${BASE - 34}C${x + w} ${BASE - 17} ${x + w + 8} ${BASE - 11} ${x + w + 26} ${BASE - 10}V${BASE}H${x - 26}V${BASE - 10}C${x - 8} ${BASE - 11} ${x} ${BASE - 17} ${x} ${BASE - 34}Z`
const ruled = (() => { let d = ''; for (let y = 40; y < 512; y += 54.4) d += `M0 ${y.toFixed(1)}H512`; return `<path d="${d}" stroke="${PAPER}" stroke-opacity=".11" stroke-width="3"/>` })()
const bigM = `<path d="${vee(122, 338, 74, 20, 326)}${stem(338, 56)}" fill="${PAPER}"/>
    <path d="M104 0V512" stroke="${RED}" stroke-width="5"/><path d="M131 0V512" stroke="${RED}" stroke-width="24"/>`
const smallM = `<path d="${vee(112, 332, 92, 44, 330)}M332 ${TOP}H410V${BASE}H332Z" fill="${PAPER}"/>
    <path d="M124 0V512" stroke="${RED}" stroke-width="58"/>`
save('1-margin', `<g clip-path="url(#tile)">\n    <path d="M0 0H512V512H0Z" fill="${PINE}"/>\n    ${ruled}\n    ${bigM}\n  </g>`)
save('1-margin-small', `<g clip-path="url(#tile)">\n    <path d="M0 0H512V512H0Z" fill="${PINE}"/>\n    ${smallM}\n  </g>`)

// 折角：沿 (512,384)—(384,512) 折过来，纸有弹性，所以边是弧的；折线旁压一道深色；露出下面一页
const CUT = 'M116 0H396A116 116 0 0 1 512 116V384L384 512H116A116 116 0 0 1 0 396V116A116 116 0 0 1 116 0Z'
const under = `<path d="M512 384V396A116 116 0 0 1 396 512H384Z" fill="${BLUSH}"/>`
const flap = `<path d="M512 384C478 391 446 392 416 387C397 384 384 397 387 416C392 446 391 478 384 512Z" fill="${PEACH}"/>
  <path d="M512 384L384 512C386 503 387 494 388 486L486 388C494 387 503 386 512 384Z" fill="${CREASE}"/>`
const foldShadow = `<path d="M384 512C380 480 382 446 377 414C373 390 390 373 414 377C446 382 480 380 512 384Z" fill="${DEEP}"/>`
save('2-fold', `${under}\n  <g clip-path="url(#tile)">\n    <path d="M0 0H512V512H0Z" fill="${PINE}"/>\n    ${ruled}\n    ${foldShadow}\n    ${bigM}\n  </g>\n  ${flap}`, CUT)
save('2-fold-small', `<g clip-path="url(#tile)">\n    <path d="M0 0H512V512H0Z" fill="${PINE}"/>\n    ${smallM.replaceAll(String(BASE), String(BASE))}\n  </g>\n  <path d="M512 384H384V512Z" fill="${PEACH}"/>`, CUT)

/* ---------- 3：朱线 ----------
   笔触的算法和登录页的线一样（web/app/src/login/thread.ts 的 brush）：斜着拿笔，走向不同粗细不同，起笔收尖。 */
const CURVE = [
  [[92, 380], [104, 292], [122, 134], [174, 134]], [[174, 134], [222, 134], [226, 226], [264, 268]],
  [[264, 268], [292, 298], [308, 312], [308, 338]], [[308, 338], [308, 366], [284, 384], [256, 384]],
  [[256, 384], [228, 384], [204, 366], [204, 338]], [[204, 338], [204, 312], [220, 298], [248, 268]],
  [[248, 268], [286, 226], [290, 134], [338, 134]], [[338, 134], [390, 134], [406, 278], [416, 362]],
]
const points = CURVE.flatMap((p, k) => Array.from({ length: 40 }, (_, i) => {
  const q = i / 40, n = 1 - q
  return [0, 1].map((j) => n ** 3 * p[0][j] + 3 * n * n * q * p[1][j] + 3 * n * q * q * p[2][j] + q ** 3 * p[3][j])
})).concat([[416, 362]])
const last = points.length - 1
/** 每个点的笔画宽度：先算整条，分段画时接头处才一样宽 */
function widths(width, contrast, taper) {
  let w = 0
  return points.map((_, i) => {
    const a = points[Math.max(0, i - 1)], b = points[Math.min(last, i + 1)]
    const want = width * (1 - contrast + contrast * 1.6 * Math.abs(Math.sin(Math.atan2(b[1] - a[1], b[0] - a[0]) - 0.35)))
    w = i ? w + (want - w) * 0.07 : want
    const q = Math.min(1, i / 60)
    return w * (taper ? 0.38 + 0.62 * q * (2 - q) : 1)
  })
}
/** 从第 from 个点画到第 to 个点的轮廓；grow 是两边各加宽多少 */
function brush(w, from, to, grow = 0) {
  const one = [], other = []
  for (let i = from; i <= to; i++) {
    const a = points[Math.max(0, i - 1)], b = points[Math.min(last, i + 1)], angle = Math.atan2(b[1] - a[1], b[0] - a[0])
    const half = w[i] / 2 + grow, x = -Math.sin(angle) * half, y = Math.cos(angle) * half
    one.push(`${(points[i][0] + x).toFixed(1)} ${(points[i][1] + y).toFixed(1)}`); other.push(`${(points[i][0] - x).toFixed(1)} ${(points[i][1] - y).toFixed(1)}`)
  }
  return `M${one.join('L')}L${other.reverse().join('L')}Z`
}
// 交叉处后画的一段压在上面：先用底色描宽一圈，下面那段就断开一点，看得出谁在上
const nib = widths(34, 0.36, true)
const bold = widths(46, 0.15, false)
for (const [name, ground, ink] of [['3-thread', PAPER, RED], ['3-thread-pine', PINE, PAPER]]) {
  save(name, `<path d="${TILE}" fill="${ground}"/>
  <path d="${brush(nib, 0, 200)}" fill="${ink}"/>
  <path d="${brush(nib, 224, 256, 8)}" fill="${ground}"/>
  <path d="${brush(nib, 196, last)}" fill="${ink}"/>
  <circle cx="416" cy="374" r="27" fill="${RED}"/>`)
  save(name + '-small', `<path d="${TILE}" fill="${ground}"/>
  <path d="${brush(bold, 0, last)}" fill="${ink}"/>
  <circle cx="416" cy="372" r="42" fill="${RED}"/>`)
}

/* ---------- 手机桌面 ----------
   选定的软件图标是 2。手机系统自己裁形状，所以底铺满不留圆角：
   苹果只裁圆角，折角留得住；安卓可能裁成圆形，折角会被切掉，就用不带折角的。 */
const ground = `<path d="M0 0H512V512H0Z" fill="${PINE}"/>\n  ${ruled}\n  `
save('phone-apple', `${ground}${foldShadow}\n  ${bigM}\n  <path d="M512 384V512H384Z" fill="${BLUSH}"/>\n  ${flap}`)
save('phone-round', ground + bigM)
