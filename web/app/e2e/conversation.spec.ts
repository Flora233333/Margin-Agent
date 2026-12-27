/*
 * 多轮问答：在一道跑完的题下面接着问，前面的内容留着；刷新后各轮还在；右栏跟着点的是哪一轮的引用走。
 */

import { expect } from '@playwright/test'
import { collectErrors, fixture, submit, test, waitSettled } from './support'

test('接着追问：前一轮留在上面，刷新后两轮都在，点前一轮的引用右栏换成它的来源', async ({ page }) => {
  const errors = collectErrors(page)
  const first = await submit(page, 'num_short')
  await expect(page.locator('textarea')).toHaveAttribute('placeholder', '等这一轮结束后再接着问')
  await waitSettled(page)

  await expect(page.locator('textarea')).toHaveAttribute('placeholder', '接着追问…')
  await page.locator('textarea').fill(fixture('tf').detail.question)
  await page.locator('.send').click()
  await expect(page.locator('.round')).toHaveCount(2)
  await expect(page).toHaveURL(new RegExp(`/runs/${first}$`)) // 地址还是这个对话
  // 前一轮一直在，没有因为换成新的一轮消失过
  await expect(page.locator('.round').first().locator('.answer-foot')).toBeVisible()
  await expect(page.locator('.round').last().locator('.answer-foot')).toBeVisible({ timeout: 60_000 })
  await expect(page.locator('.sidebar .run.is-active')).toHaveCount(1) // 左栏一个对话一行

  await page.reload()
  await expect(page.locator('.round')).toHaveCount(2)
  await expect(page.locator('.round .answer-foot')).toHaveCount(2)
  await expect(page.locator('h1')).toHaveText(fixture('num_short').detail.question)

  await expect(page.locator('.round').last()).toHaveClass(/is-shown/)
  await page.locator('.round').first().locator('.answer .cite').first().click()
  await expect(page.locator('.round').first()).toHaveClass(/is-shown/)
  await expect(page.locator('.source.is-expanded')).toBeVisible()
  expect(errors).toEqual([])
})
