/*
 * 深度调研：按钮启动 → 右栏确认清单 → 看进度 → 初稿和来源。回放的是一次真实运行（fixtures/research.json），
 * 只在清单里手工加了一项“研发投入”：录的时候清单还是固定的六项，没有模型自己写的。
 */

import { expect } from '@playwright/test'
import { collectErrors, fixture, MOCK_API, submit, test } from './support'

test.setTimeout(150_000)

test('改清单、换文档后确认，等确认时刷新不丢；写完后点引用只滚右栏，刷新后初稿还在', async ({ page }) => {
  const errors = collectErrors(page)
  await page.goto('/')
  await page.getByRole('button', { name: '深度调研' }).click()
  await page.locator('textarea').fill(fixture('research').detail.question)
  await page.locator('.send').click()
  await page.waitForURL(/\/runs\/\d+$/)
  const id = Number(page.url().split('/').pop())

  const box = page.locator('.research')
  await expect(box.getByRole('button', { name: /^开始查/ })).toBeVisible()
  await page.reload() // 清单在库里，等确认时刷新、换电脑都能接着确认
  await expect(page.locator('.work-label')).toHaveText('清单列好了，等你确认')

  // 模型自己写的项要看得到查哪几个指标；确认时只传名字，多传后端会拒绝
  await expect(box.getByText('2025 年 1-9 月的研发费用、2024 年度的研发费用')).toBeVisible()

  // 去掉一项、勾上一项、自己加一项、多加一份文档
  await box.getByLabel('现金流').uncheck()
  await box.getByLabel('募集资金用途').check()
  await box.getByLabel('再加一项').fill('应收账款的变化')
  await box.getByLabel('再加一项').press('Enter')
  await box.getByLabel('找文档').fill('广晟 2026')
  await box.getByRole('button', { name: /^广晟控股/ }).click()
  await box.getByRole('button', { name: /^开始查/ }).click()

  await expect(box.locator('[data-state="running"]').first()).toBeVisible()
  const sent = await (await page.request.get(`${MOCK_API}/__checklist/${id}`)).json()
  const names = sent.items.map((item: { name: string }) => item.name)
  expect(names).not.toContain('现金流')
  expect(names).toEqual(expect.arrayContaining(['盈利能力', '募集资金用途', '应收账款的变化']))
  expect(sent.items).toContainEqual({ name: '研发投入' })
  expect(sent.document_ids).toEqual([626, 635])

  await expect(page.locator('.answer-foot')).toBeVisible({ timeout: 120_000 })
  await expect(page.locator('.answer h2').first()).toHaveText('盈利能力')

  // 初稿写完以后的审核：提了意见、逐条改过，都看得到
  await page.locator('.work-head').last().click()
  await expect(page.locator('.work-body').getByText(/^审核第 1 轮，提了 \d+ 条意见$/)).toBeVisible()
  await expect(page.locator('.work-body').getByText('处理审核意见').first()).toBeVisible()
  await expect(page.locator('.work-body').getByText(/^审核第 \d 轮，没有发现问题$/)).toBeVisible()

  // 几十张来源卡片比初稿长得多：点引用时正文不能跟着滚走
  const cite = page.locator('.answer .cite').last()
  await cite.scrollIntoViewIfNeeded()
  const scrolled = () => page.locator('.app').evaluate((app) => app.scrollTop)
  const before = await scrolled()
  await cite.click()
  await expect(page.locator('.source.is-expanded')).toBeInViewport()
  expect(Math.abs((await scrolled()) - before)).toBeLessThan(5)

  await page.reload()
  await expect(page.locator('.answer h2').first()).toHaveText('盈利能力')
  await expect(box.locator('[data-state="ok"]').first()).toBeVisible()
  expect(errors).toEqual([])
})

test('等确认时可以停止：停下以后不能再确认', async ({ page }) => {
  await page.goto('/')
  await page.getByRole('button', { name: '深度调研' }).click()
  await page.locator('textarea').fill(fixture('research').detail.question)
  await page.locator('.send').click()
  await expect(page.getByRole('button', { name: /^开始查/ })).toBeVisible()
  await page.getByRole('button', { name: '停止' }).click()
  await expect(page.locator('.cancelled-note')).toBeVisible()
  await expect(page.getByRole('button', { name: /^开始查/ })).toBeHidden()
})

test('普通提问适合做深度调研时只问一句，点了才启动', async ({ page }) => {
  // escalated 这份录制的“理解题目”结果标了 research: true
  const first = await submit(page, 'escalated')
  await page.locator('.research-offer').getByRole('button', { name: '开始深度调研' }).click()
  await page.waitForURL((url) => /\/runs\/\d+$/.test(url.pathname) && !url.pathname.endsWith(`/${first}`))
  await expect(page.locator('.research').getByRole('button', { name: /^开始查/ })).toBeVisible()
})

test('选了自己的文件提问，转成深度调研后也只查这份文件', async ({ page }) => {
  const { question } = fixture('escalated').detail
  const created = await page.request.post('/api/runs', {
    data: { question, document_ids: [900] }, headers: { 'Idempotency-Key': crypto.randomUUID() },
  })
  const { run_id: first } = await created.json()
  await page.goto(`/runs/${first}`)
  await page.locator('.research-offer').getByRole('button', { name: '开始深度调研' }).click()
  await page.waitForURL((url) => /\/runs\/\d+$/.test(url.pathname) && !url.pathname.endsWith(`/${first}`))
  const id = page.url().split('/').pop()
  expect(await (await page.request.get(`${MOCK_API}/__document_ids/${id}`)).json()).toEqual([900])
})
