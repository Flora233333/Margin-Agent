/*
 * 在 PDF 一页的文字层里找引用的原文，算出要涂亮哪几块。
 *
 * PDF 的文字层是一串碎片（items）：一行可能被拆成好几个，空格、换行和原文对不上；
 * 表格的引文还带着“| 单元格 |”的竖线。所以两边都只留下有意义的字再比，
 * 同时记住每个字来自第几个碎片的第几个字，找到以后换算回去。
 * 会改变数值的符号要留下（规则和后端的 harness/citation.py 一致）：
 * 小数点、负号、百分号去掉的话，“-12.5”会标到“125”上。
 */

export interface Hit {
  item: number // 第几个碎片
  from: number // 从这个碎片的第几个字
  to: number // 到第几个字（不含）
}

const WORD = /[\p{L}\p{N}%‰]/u
const DIGIT = /\d/
const MINUS = /[-−–－]/

/** 一个碎片里的第 i 个字要不要留下；返回留下的样子，空字符串表示不要 */
function keep(raw: string, i: number): string {
  const next = DIGIT.test(raw[i + 1]?.normalize('NFKC') ?? '')
  if (MINUS.test(raw[i])) {
    return next ? '-' : ''
  }
  const char = raw[i].normalize('NFKC').toLowerCase()
  if (char === '.') {
    return next && DIGIT.test(raw[i - 1]?.normalize('NFKC') ?? '') ? '.' : ''
  }
  return [...char].filter((c) => WORD.test(c)).join('')
}

function project(texts: string[]): { text: string; at: [number, number][] } {
  let text = ''
  const at: [number, number][] = []
  texts.forEach((raw, item) => {
    for (let i = 0; i < raw.length; i++) {
      for (const char of keep(raw, i)) {
        text += char
        at.push([item, i])
      }
    }
  })
  return { text, at }
}

type Page = ReturnType<typeof project>

/** 第 i 和 i+1 个字是不是同一个数字的一部分：引文从“35.6”中间的“5.6”开始就不算找到 */
function splitsNumber(page: Page, i: number): boolean {
  if (i < 0 || i + 1 >= page.at.length) {
    return false
  }
  const [[item, from], [nextItem, to]] = [page.at[i], page.at[i + 1]]
  return item === nextItem && to === from + 1 && /^[-\d.]\d$|^\d[.%‰]$/.test(page.text.slice(i, i + 2))
}

/** 同一页可能有好几处一样的（合并报表和母公司报表），优先取 preferred 认可的那一处 */
function find(page: Page, quote: string, preferred: (item: number) => boolean): Hit[] | null {
  const needle = project([quote]).text
  const starts: number[] = []
  for (let i = page.text.indexOf(needle); needle && i >= 0; i = page.text.indexOf(needle, i + 1)) {
    if (!splitsNumber(page, i - 1) && !splitsNumber(page, i + needle.length - 1)) {
      starts.push(i)
    }
  }
  const start = starts.find((i) => preferred(page.at[i][0])) ?? starts[0]
  if (start === undefined) {
    return null
  }
  const hits: Hit[] = []
  for (const [item, i] of page.at.slice(start, start + needle.length)) {
    const last = hits.at(-1)
    if (last?.item === item) {
      last.to = i + 1
    } else {
      hits.push({ item, from: i, to: i + 1 })
    }
  }
  return hits
}

/** 找不到返回 null（扫描页没有文字层、合并单元格被展开过），调用方改为标出整段的位置 */
export function locateQuote(items: string[], quote: string,
  preferred: (item: number) => boolean = () => true): Hit[] | null {
  const page = project(items)
  const whole = find(page, quote, preferred)
  if (whole) {
    return whole
  }
  // 引了好几行，中间可能夹着页眉或另一栏：逐行找，每一行都找到才算
  const lines = quote.split('\n').map((line) => find(page, line, preferred))
  return lines.length > 1 && lines.every((line) => line !== null) ? lines.flat() : null
}
