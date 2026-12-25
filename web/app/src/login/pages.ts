/*
 * 三张纸上印的内容：收入（饼图）、利润（柱状图）、现金（折线图），以及点数字时小签上的年报原文。
 * 数字全部抄自比亚迪 2025 年年度报告，是固定的装饰内容，和当前用户、后端数据都没有关系。
 *
 * 每页是两段 SVG 文本：图形和文字分开，图形按两倍尺寸画再缩小，翻页时边缘才平滑。
 * 坐标系是 560 × 680。这里只有写死的内容，没有用户输入，所以可以直接拼成 HTML。
 */

import { cos, floor, min, mix, PI, sin, sqrt } from './math'

export const W = 560
export const H = 680
const LEFT = 48
const RIGHT = 512

const END = 'text-anchor="end"'
const MID = 'text-anchor="middle"'
const NUM = 'font-family="var(--font-login-serif)" style="font-variant-numeric:tabular-nums"'
const SUB = 'style="fill:var(--sub)"'

export function text(x: number, y: number, s: string, size: number, attrs = ''): string {
  return `<text x="${x}" y="${y}" font-size="${size}" ${attrs}>${s}</text>`
}

/** 一个可以点、可以被朱线圈住的数字。id 第一个字母是页（a 收入 / b 利润 / c 现金） */
function cell(id: string, x: number, y: number, s: string, size: number, attrs = END): string {
  return `<g class="cell" data-cell="${id}">${text(x, y, s, size, `${NUM} ${attrs}`)}</g>`
}

/** 翻到这一页后，过 delay 秒才浮现 */
const late = (delay: number, html: string) => `<g class="late" style="--d:${delay}s">${html}</g>`

/** 翻到这一页后，过 delay 秒开始画出来的线 */
function line(d: string, delay = 0.2, width = 1, color = 'var(--fg)'): string {
  return (
    `<path class="draw" pathLength="1" d="${d}" style="--d:${delay}s;fill:none;stroke:${color};` +
    `stroke-width:${width};stroke-linecap:round;stroke-linejoin:round"/>`
  )
}

const rule = (y: number, delay: number) => line(`M${LEFT} ${y}H${RIGHT}`, delay, 1, 'var(--rule)')
const strongRule = (y: number, delay: number) => line(`M${LEFT} ${y}H${RIGHT}`, delay, 1.25)

interface Frame {
  key: string
  title: string
  change: string
  big: string
  rows: [string, string][]
  source: string
  tip?: boolean // 页脚右边提示“点数字看原文”，只在第一页出现
}

/** 每页的骨架一样：页眉、大数字、中间一张图、三行表格、页脚 */
function frame({ key, title, change, big, rows, source, tip }: Frame): string {
  let html =
    late(0.15, text(LEFT, 54, '比亚迪 2025 年年度报告', 13.5, SUB) + text(RIGHT, 54, '单位：元', 13.5, `${SUB} ${END}`)) +
    strongRule(72, 0.1) +
    late(
      0.08,
      text(LEFT, 112, title, 16, 'font-weight="500"') +
        text(RIGHT, 112, change, 13.5, `${SUB} ${END}`) +
        cell(`${key}main`, LEFT - 2, 174, big, 48, 'font-weight="500" letter-spacing="-.4"'),
    ) +
    strongRule(442, 0.35)
  rows.forEach(([name, value], i) => {
    const y = 474 + i * 44
    html += late(0.6 + i * 0.07, text(LEFT, y, name, 14.5) + cell(`${key}row${i}`, RIGHT, y + 1, value, 17.5))
    html += i === 2 ? strongRule(y + 16, 0.52) : rule(y + 16, 0.4 + i * 0.06)
  })
  const hint = tip ? text(RIGHT - 26, 640, '点数字看原文', 12.5, `${SUB} ${END} class="tip"`) : ''
  return html + late(0.85, text(LEFT, 640, source, 12.5, SUB) + hint)
}

const QUARTERS = ['第一季度', '第二季度', '第三季度', '第四季度']
const QUARTER_X = [106, 222, 338, 454]
/** 年报里季度数据的单位是千元，补三个零变成元 */
const yuan = (thousands: number) => `${thousands.toLocaleString('en-US')},000`

export interface Page {
  tab: string // 页边标签上的字
  tabY: number
  figure: string
  words: string
}

/** 收入：国内、境外两块的饼图 */
function incomePage(): Page {
  const cx = 138
  const cy = 312
  const r = 88
  const from = -PI / 2
  const to = from + 2 * PI * 0.3865 // 境外占 38.65%
  const at = (a: number) => `${(cx + cos(a) * r).toFixed(2)} ${(cy + sin(a) * r).toFixed(2)}`
  const abroad = `M${cx} ${cy}L${at(from)}A${r} ${r} 0 0 1 ${at(to)}Z`
  const home = `M${cx} ${cy}L${at(to)}A${r} ${r} 0 1 1 ${at(from)}Z`
  let hatch = ''
  for (let dy = -r; dy <= r; dy += 7) {
    const half = sqrt(r * r - dy * dy)
    hatch += `M${cx - half} ${cy + dy}H${cx + half}`
  }
  const figure =
    `<clipPath id="login-home"><path d="${home}"/></clipPath>` +
    '<g class="slice" data-for="ahome" data-to="-7,4">' +
    late(
      0.3,
      `<path d="${home}" fill="var(--home)"/>` +
        `<path d="${hatch}" clip-path="url(#login-home)" stroke="var(--green)" stroke-width="1.1" fill="none"/>`,
    ) +
    line(home, 0.2, 1.25) +
    '</g><g transform="translate(5 -4)"><g class="slice" data-for="aabroad" data-to="9,-7">' +
    late(0.4, `<path d="${abroad}" fill="var(--peach)"/>`) +
    line(abroad, 0.2, 1.25) +
    '</g></g>'
  const legend = (y: number, name: string, share: string, id: string, value: string, color: string) =>
    line(`M272 ${y - 30}H${RIGHT}`, 0.3, 1, 'var(--rule)') +
    late(
      0.5,
      `<rect x="272" y="${y - 11}" width="11" height="11" fill="${color}" stroke="var(--fg)"/>` +
        text(291, y, name, 14) +
        text(RIGHT, y, share, 14, `${NUM} ${END}`) +
        cell(id, RIGHT, y + 36, value, 23),
    )
  const words =
    frame({
      key: 'a',
      title: '营业收入合计',
      change: '比上年增加 3.46%',
      big: '803,964,958,000',
      rows: [
        ['汽车、汽车相关产品及其他产品', '648,645,636,000'],
        ['手机部件、组装及其他产品', '155,236,528,000'],
        ['其他', '82,794,000'],
      ],
      source: '摘自“营业收入构成”',
      tip: true,
    }) +
    legend(268, '中国（包括港澳台地区）', '61.35%', 'ahome', '493,223,970,000', 'var(--home)') +
    legend(358, '境外', '38.65%', 'aabroad', '310,740,988,000', 'var(--peach)')
  return { tab: '收入', tabY: 92, figure, words }
}

/** 利润：四个季度的柱子，第四季度涂满 */
function profitPage(): Page {
  const values = [9154985, 6355548, 7822640, 9285849]
  const base = 392
  let figure = ''
  let words = ''
  values.forEach((value, i) => {
    const height = (value / 9285849) * 138
    const x = QUARTER_X[i] - 37
    const y = base - height
    let hatch = ''
    for (let k = y + 7; k < base; k += 7) {
      hatch += `M${x} ${k.toFixed(1)}h74`
    }
    const last = i === 3
    figure +=
      `<g class="grow" style="--d:${0.2 + i * 0.08}s">` +
      `<path d="M${x} ${base}V${y}h74V${base}Z" fill="${last ? 'var(--deep)' : 'var(--sheet)'}" ` +
      'stroke="var(--fg)" stroke-width="1.25" stroke-linejoin="round"/>' +
      (last ? '' : `<path d="${hatch}" stroke="var(--hatch)" stroke-width="1.1"/>`) +
      '</g>'
    words += late(
      0.55 + i * 0.07,
      cell(`bq${i}`, QUARTER_X[i], y - 11, yuan(value), 14.5, MID) + text(QUARTER_X[i], base + 24, QUARTERS[i], 13.5, MID),
    )
  })
  const page = frame({
    key: 'b',
    title: '归属于上市公司股东的净利润',
    change: '比上年减少 18.97%',
    big: '32,619,022,000',
    rows: [
      ['扣除非经常性损益的净利润', '29,445,703,000'],
      ['2024 年净利润', '40,254,346,000'],
      ['2023 年净利润', '30,040,811,000'],
    ],
    source: '摘自“主要会计数据和财务指标”“分季度主要财务指标”',
  })
  return { tab: '利润', tabY: 246, figure: figure + strongRule(base, 0.15), words: page + words }
}

/** 现金：四个季度的折线 */
function cashPage(): Page {
  const values = [8580961, 23252510, 9012027, 18290046]
  const base = 372
  const ys = values.map((value) => base - (value / 23252510) * 150)
  let hatch = ''
  for (let x = QUARTER_X[0] + 6; x < QUARTER_X[3]; x += 7) {
    const i = min(2, floor((x - QUARTER_X[0]) / 116))
    hatch += `M${x} ${base}V${mix(ys[i], ys[i + 1], (x - QUARTER_X[i]) / 116).toFixed(1)}`
  }
  let figure = ''
  for (const up of [0, 50, 100, 150]) {
    figure += line(`M${LEFT} ${base - up}H${RIGHT}`, 0.1, 1, up ? 'var(--rule)' : 'var(--fg)')
  }
  const points = values.map((_, i) => `${QUARTER_X[i]} ${ys[i].toFixed(1)}`).join('L')
  figure +=
    late(0.75, `<path d="${hatch}" stroke="var(--hatch2)" stroke-width="1.1"/>`) +
    line(`M${points}`, 0.3, 2.2, 'var(--peach)')
  let words = ''
  values.forEach((value, i) => {
    figure += late(
      0.5 + i * 0.12,
      `<circle cx="${QUARTER_X[i]}" cy="${ys[i]}" r="5" fill="var(--dark)" stroke="var(--peach)" stroke-width="2.2"/>`,
    )
    words += late(
      0.55 + i * 0.07,
      text(QUARTER_X[i], base + 22, QUARTERS[i], 13.5, MID) + cell(`cq${i}`, QUARTER_X[i], base + 43, yuan(value), 14.5, MID),
    )
  })
  const page = frame({
    key: 'c',
    title: '经营活动产生的现金流量净额',
    change: '比上年减少 55.69%',
    big: '59,135,544,000',
    rows: [
      ['经营活动现金流入小计', '861,740,107,000'],
      ['经营活动现金流出小计', '802,604,563,000'],
      ['2024 年净额', '133,453,873,000'],
    ],
    source: '摘自“现金流”“分季度主要财务指标”',
  })
  return { tab: '现金', tabY: 400, figure, words: page + words }
}

export const makePages = () => [incomePage(), profitPage(), cashPage()]

/* ---------- 点数字看出处 ---------- */

interface Source {
  section: string // 年报的哪一节
  row: string // 表格里的行名
  columns: [string, string][] // [列名, 原文]
  hit: number // 第几列是被点的那个数
}

const BUSINESS = '营业收入构成'
const KEY_FIGURES = '六、主要会计数据和财务指标'
const BY_QUARTER = '八、分季度主要财务指标'
const CASH_FLOW = '5、现金流'

/** 2025 年、2024 年、变化三列 */
function yearly(section: string, row: string, now: string, before: string, change: string, label = '同比增减'): Source {
  return { section, row, hit: 0, columns: [['2025 年', now], ['2024 年', before], [label, change]] }
}

const PROFIT_ROW = '归属于上市公司股东的净利润(元)'
const PROFIT: [string, string][] = [
  ['2025 年', '32,619,022,000.00'],
  ['2024 年', '40,254,346,000.00'],
  ['2023 年', '30,040,811,000.00'],
]
const CASH = yearly(CASH_FLOW, '经营活动产生的现金流量净额', '59,135,544,000.00', '133,453,873,000.00', '-55.69%')

export const SOURCES: Record<string, Source> = {
  amain: yearly(BUSINESS, '营业收入合计', '803,964,958,000.00', '777,102,455,000.00', '3.46%'),
  ahome: yearly(BUSINESS, '中国（包括港澳台地区）', '493,223,970,000.00', '555,217,682,000.00', '-11.17%'),
  aabroad: yearly(BUSINESS, '境外', '310,740,988,000.00', '221,884,773,000.00', '40.05%'),
  arow0: yearly(BUSINESS, '汽车、汽车相关产品及其他产品', '648,645,636,000.00', '617,381,935,000.00', '5.06%'),
  arow1: yearly(BUSINESS, '手机部件、组装及其他产品', '155,236,528,000.00', '159,608,576,000.00', '-2.74%'),
  arow2: yearly(BUSINESS, '其他', '82,794,000.00', '111,944,000.00', '-26.04%'),
  bmain: { section: KEY_FIGURES, row: PROFIT_ROW, columns: PROFIT, hit: 0 },
  brow0: yearly(
    KEY_FIGURES,
    '…扣除非经常性损益的净利润(元)',
    '29,445,703,000.00',
    '36,982,887,000.00',
    '-20.38%',
    '本年比上年增减',
  ),
  brow1: { section: KEY_FIGURES, row: PROFIT_ROW, columns: PROFIT, hit: 1 },
  brow2: { section: KEY_FIGURES, row: PROFIT_ROW, columns: PROFIT, hit: 2 },
  cmain: CASH,
  crow0: yearly(CASH_FLOW, '经营活动现金流入小计', '861,740,107,000.00', '814,817,630,000.00', '5.76%'),
  crow1: yearly(CASH_FLOW, '经营活动现金流出小计', '802,604,563,000.00', '681,363,757,000.00', '17.79%'),
  crow2: { ...CASH, hit: 1 },
}

/** 四个季度的原文；小签只放得下三列，前两个季度显示一到三，后两个显示二到四 */
function addQuarters(key: string, row: string, values: string[]) {
  values.forEach((_, i) => {
    const start = i > 1 ? 1 : 0
    const columns = values.map((value, k): [string, string] => [QUARTERS[k], value]).slice(start, start + 3)
    SOURCES[`${key}${i}`] = { section: BY_QUARTER, row, columns, hit: i - start }
  })
}
addQuarters('bq', '归属于上市公司股东的净利润', ['9,154,985,000.00', '6,355,548,000.00', '7,822,640,000.00', '9,285,849,000.00'])
addQuarters('cq', '经营活动产生的现金流量净额', ['8,580,961,000.00', '23,252,510,000.00', '9,012,027,000.00', '18,290,046,000.00'])

/** 小签的内容，贴在被点的数字（box）下面 */
export function slipHtml(id: string, box: DOMRect, fill: string): string {
  const { section, row, columns, hit } = SOURCES[id]
  const width = 282
  const x = min(W + 58 - width, Math.max(-30, box.x + box.width - 60))
  const y = box.y + box.height + 20
  const lines = columns.map(([name, value], i) => {
    const color = `fill="${i === hit ? 'var(--warn)' : 'var(--ink)'}"`
    return text(x + 18, y + 83 + i * 22, name, 13, color) + text(x + width - 18, y + 83 + i * 22, value, 14.5, `${NUM} ${END} ${color}`)
  })
  return (
    `<g><rect x="${x}" y="${y}" width="${width}" height="142" rx="3" fill="${fill}" stroke="var(--ink)" stroke-width="1.25"/>` +
    text(x + 18, y + 27, `年报原文 · ${section}`, 12.5, 'fill="var(--soft)"') +
    text(x + 18, y + 51, row, 14, 'font-weight="500" fill="var(--ink)"') +
    `<path d="M${x + 18} ${y + 62}h${width - 36}" stroke="var(--ink)" stroke-width="1"/>${lines.join('')}</g>`
  )
}
