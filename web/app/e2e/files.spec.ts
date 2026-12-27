/*
 * 我的文件：上传 → 看解析进度 → 拿它提问 → 删除。
 */

import { expect } from '@playwright/test'
import { collectErrors, fixture, loginAs, MOCK_API, test, waitSettled } from './support'

const pdf = (name: string) => ({ name, mimeType: 'application/pdf', buffer: Buffer.from('%PDF-1.4') })

test('上传后自动显示解析进度，解析完能拿它提问，而且只查这一份', async ({ page }) => {
  const errors = collectErrors(page)
  await page.goto('/')
  await page.getByRole('button', { name: '我的文件' }).click()
  await page.getByLabel('上传 PDF').setInputFiles(pdf('星海科技募集说明书.pdf'))

  const row = page.locator('.files-list li').first()
  await expect(row).toContainText(/正在解析，\d+ \/ 120 页/)
  await expect(row.getByRole('button', { name: '拿它提问' })).toBeHidden()
  await row.getByRole('button', { name: '拿它提问' }).click({ timeout: 15_000 }) // 不用刷新页面

  await expect(page.locator('.composer-file')).toContainText('星海科技募集说明书')
  await page.reload()
  await expect(page.locator('.composer-file')).toContainText('星海科技募集说明书')
  await page.locator('textarea').fill(fixture('tf').detail.question)
  await page.locator('.send').click()
  await page.waitForURL(/\/runs\/\d+$/)
  const id = page.url().split('/').pop()
  const sent = await (await page.request.get(`${MOCK_API}/__document_ids/${id}`)).json()
  expect(sent).toHaveLength(1)
  expect(sent[0]).toBeGreaterThanOrEqual(900)

  // 查完以后文件删掉了：再输入的问题会是一道新题、查的是公共文档，要先说明白
  await waitSettled(page)
  await expect(page.locator('textarea')).toHaveAttribute('placeholder', '接着追问…')
  await page.request.delete(`/api/documents/${sent[0]}`)
  await page.reload()
  await expect(page.locator('textarea')).toHaveAttribute('placeholder', /已经到期、删除.*问一道新题/)
  expect(errors).toEqual([])
})

test('不是 PDF 说明原因；整份扫描件显示不能用；删除要先确认', async ({ page }) => {
  await loginAs(page, 'test_b')
  await page.goto('/files')
  await expect(page.getByText('还没有上传过文件。')).toBeVisible()
  await page.getByLabel('上传 PDF').setInputFiles({ ...pdf('报告.docx') })
  await expect(page.getByRole('alert')).toHaveText('只能上传 PDF 文件')

  await page.getByLabel('上传 PDF').setInputFiles(pdf('扫描合同.pdf'))
  const row = page.locator('.files-list li')
  await expect(row).toContainText('一半以上的页是扫描的图片')
  await expect(page.getByRole('alert')).toBeHidden()
  await expect(row.getByRole('button', { name: '拿它提问' })).toBeHidden()

  page.once('dialog', (dialog) => void dialog.dismiss())
  await row.getByRole('button', { name: /^删除/ }).click()
  await expect(row).toBeVisible()
  page.once('dialog', (dialog) => void dialog.accept())
  await row.getByRole('button', { name: /^删除/ }).click()
  await expect(row).toBeHidden()

  // 收藏的地址里那份文件已经没了：不能悄悄改成去查全部公共文档
  await page.goto('/?file=12345')
  await expect(page.getByRole('alert')).toContainText('已经到期或删除')
  await page.locator('textarea').fill('营业收入是多少？')
  await expect(page.locator('.send')).toBeDisabled()
  await page.goto('/')
  await page.locator('textarea').fill('营业收入是多少？')
  await expect(page.locator('.send')).toBeEnabled()
})
