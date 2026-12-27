/*
 * 点引用打开 PDF 原页。防的事故：引文跨页时翻到错的一页、涂亮的位置不对、
 * 打包时漏了中文编码表（页面能打开，但文字层是乱码，永远对不上）。
 */

import { expect } from '@playwright/test'
import { collectErrors, replayId, test } from './support'

test('来源卡片“查看原页”：翻到引文所在的那一页并涂亮，关掉后回到原来的页面', async ({ page }) => {
  const errors = collectErrors(page)
  await page.goto(`/runs/${await replayId(page, 'num_short')}`)
  await expect(page.locator('.source-loc')).toContainText('第 1–2 页')
  await page.getByRole('button', { name: '查看原页' }).click()

  const dialog = page.getByRole('dialog')
  await expect(dialog.locator('.pdf-nav')).toContainText('2 / 2') // 这一段从第 1 页开始，引文在第 2 页
  const marks = dialog.locator('.pdf-mark')
  await expect(marks).toHaveCount(3) // 前两格各一块；三个数字挨得近，pdf.js 合成一块
  await expect(marks.first()).not.toHaveClass(/is-rough/)
  const sheet = (await dialog.locator('.pdf-sheet').boundingBox())!
  const first = (await marks.first().boundingBox())!
  expect((first.x - sheet.x) / sheet.width).toBeCloseTo(60 / 595, 1)
  expect((first.y - sheet.y) / sheet.height).toBeCloseTo((842 - 710) / 842, 1)

  await dialog.getByRole('button', { name: '上一页' }).click()
  await expect(dialog.locator('.pdf-nav')).toContainText('1 / 2')
  await expect(dialog.locator('.pdf-mark.is-rough')).toHaveCount(1) // 这一页没有引文，只框出整段

  await dialog.getByRole('button', { name: '关闭' }).click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  expect(errors).toEqual([])
})
