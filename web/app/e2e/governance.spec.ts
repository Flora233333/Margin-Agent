/*
 * 多用户资源治理前端交互（M3b-6）：
 *   1. 登录后侧栏立刻显示“本小时已用 X / Y 次”及进度条；
 *   2. 提交新题、重新生成后配额实时更新，超限（429）时重新生成和底部输入框都给出清晰提示且不新建执行；
 *   3. worker 领题后若模型并发槽已满，过程区标题平滑切为“排队等模型…”，拿到槽位后继续正常思考与回答。
 */

import { expect, test } from '@playwright/test'
import { collectErrors, fixture, frames, loginAs, MOCK_API, PASSWORD, recordFrames, submit, waitSettled } from './support'

test('登录后侧栏显示本小时配额，提交与重新生成实时更新，满额后 429 清晰拦截', async ({ page }) => {
  await page.request.post(`${MOCK_API}/__reset_quota?username=test_quota`)

  await page.goto('/login')
  await page.getByLabel('用户名').fill('test_quota')
  await page.getByLabel('密码').fill(PASSWORD)
  await page.getByRole('button', { name: '登录' }).click()
  await expect(page).toHaveURL('/')
  const errors = collectErrors(page)

  // 简洁风侧栏平时收成窄图标栏，悬停展开后露出“本小时已用 0 / 2 次”
  await page.locator('.sidebar').hover()
  const quotaText = page.locator('.account-quota')
  const quotaBar = page.getByRole('progressbar', { name: '本小时提交配额' })
  await expect(quotaText).toContainText('本小时已用')
  await expect(quotaText).toContainText('0 / 2 次')
  await expect(quotaBar).toHaveAttribute('aria-valuenow', '0')
  await expect(quotaBar).toHaveAttribute('aria-valuemax', '2')
  await expect(quotaBar).not.toHaveClass(/is-full/)

  // 第 1 次：提交新题 -> 侧栏变成 1 / 2 次
  const runId = await submit(page, 'regenerated')
  await page.locator('.sidebar').hover()
  await expect(quotaText).toContainText('1 / 2 次')
  await expect(quotaBar).toHaveAttribute('aria-valuenow', '1')
  await waitSettled(page)

  // 第 2 次：点“重新生成” -> 同样扣配额，侧栏变成 2 / 2 次，进度条变满（is-full）
  // 先等第 2 次执行卡片出现在 DOM 里，再等它结束，避免 waitSettled 误匹配第 1 次执行的账目行
  await page.getByRole('button', { name: '重新生成' }).click()
  await page.locator('.sidebar').hover()
  await expect(quotaText).toContainText('2 / 2 次')
  await expect(quotaBar).toHaveAttribute('aria-valuenow', '2')
  await expect(quotaBar).toHaveClass(/is-full/)
  await expect(page.locator('.attempt')).toHaveCount(2)
  await waitSettled(page)

  // 第 3 次：配额已满再点“重新生成” -> 429 提示，不新增第 3 次执行
  await page.getByRole('button', { name: '重新生成' }).click()
  await expect(page.locator('.thread > .form-error')).toContainText('本小时提交次数已达上限，请 60 分钟后再试')
  await expect(page.locator('.attempt')).toHaveCount(2)

  // 底部输入框继续提新题也同样收到 429 提示，留在当前题目页，历史列表不增加新题
  await page.locator('textarea').fill(fixture('num_short').detail.question)
  await page.locator('.send').click()
  await expect(page.locator('.composer-wrap .form-error')).toContainText('本小时提交次数已达上限，请 60 分钟后再试')
  await expect(page).toHaveURL(`/runs/${runId}`)
  await page.locator('.sidebar').hover()
  await expect(page.locator('.history .run')).toHaveCount(1)
  // 浏览器网络层对 429 会记一条 Failed to load resource 的 console.error，排除它之后不应有任何页面异常
  expect(errors.filter((e) => !e.includes('429'))).toEqual([])
})

test('模型并发槽满时：过程区标题显示“排队等模型…”，拿到槽位后平滑切入思考与回答', async ({ page }) => {
  await page.request.post(`${MOCK_API}/__reset_quota?username=test_wait`)
  await loginAs(page, 'test_wait')
  await page.request.post(`${MOCK_API}/__next_wait_slot?username=test_wait&ms=650`)

  await recordFrames(page)
  await submit(page, 'num_short')
  await waitSettled(page)

  const labels = (await frames(page)).map((f) => f.label)
  const waitingIdx = labels.indexOf('排队等模型…')
  expect(waitingIdx).toBeGreaterThan(-1)
  // 等完模型槽位后进入后续思考步骤，最终正常收口
  const thinkingAfterWait = labels.findIndex((l, i) => i > waitingIdx && l.startsWith('正在思考'))
  expect(thinkingAfterWait).toBeGreaterThan(waitingIdx)
  expect(labels.at(-1)).toMatch(/^思考与检索 · \d+ 步$/)
})
