import { expect, test } from 'vitest'
import { locateQuote } from './pdfText'

test('表格引文带竖线、PDF 把一行拆成几块：仍然找到对应的字', () => {
  const items = ['项目', '2025年末', '货币', '资金 ', '35.6', '总资产']
  expect(locateQuote(items, '| 货币资金 | 35.6 |')).toEqual([
    { item: 2, from: 0, to: 2 },
    { item: 3, from: 0, to: 2 },
    { item: 4, from: 0, to: 4 },
  ])
})

test('只涂亮碎片里引用的那几个字', () => {
  expect(locateQuote(['2025年实现营业收入 120.5 亿元，同比增长'], '营业收入120.5亿元')).toEqual([
    { item: 0, from: 7, to: 20 },
  ])
})

test('有一行对不上就不乱标，返回 null', () => {
  expect(locateQuote(['货币资金 35.6'], '| 货币资金 | 35.6 |\n| 总资产 | 410.2 |')).toBeNull()
})

test('只差小数点、负号或者只是数字的一截，都不算找到', () => {
  expect(locateQuote(['净利润 125 万元'], '净利润 -12.5 万元')).toBeNull()
  expect(locateQuote(['净利润 -12.5 万元'], '净利润 12.5 万元')).toBeNull()
  expect(locateQuote(['占比 35.65%'], '占比 35.6')).toBeNull()
})

test('同一页有两张一样的表：标引用的那一张', () => {
  const items = ['货币资金', '35.6', '母公司', '货币资金', '35.6']
  expect(locateQuote(items, '货币资金 | 35.6', (item) => item >= 2)?.[0].item).toBe(3)
})
