/*
 * 打开一道已经结束的题（从历史进入、分享链接）：全部直接显示，不播“看着它结束”的出场顺序。
 * 防的事故：补发的历史事件也经过“执行中”，被当成实时的，每次打开都重播收起、逐字打字。
 */

import { expect } from '@playwright/test'
import { collectErrors, firstAt, frames, itemCount, MOCK_API, recordFrames, replayId, test } from './support'

for (const name of ['num_short', 'pct', 'text_long', 'escalated', 'compose_failed']) {
  test(`打开已结束的题（${name}）：过程区收着，结论、正文、账目行直接显示`, async ({ page }) => {
    const errors = collectErrors(page)
    await recordFrames(page)
    await page.goto(`/runs/${await replayId(page, name)}`)
    await expect(page.locator('.answer-foot')).toBeVisible()
    await page.waitForTimeout(1500) // 数字滚完
    const list = await frames(page)

    expect(list.some((f) => f.open)).toBe(false)
    const textAt = firstAt(list, (f) => f.textLen > 0)
    if (textAt !== Infinity) {
      // 正文第一次出现就是全文，不是一个字一个字打出来的
      expect(list.find((f) => f.t === textAt)!.textLen).toBe(list.at(-1)!.textLen)
    }
    await expect(page.locator('.steps > .step')).toHaveCount(itemCount(name))
    expect(errors).toEqual([])
  })
}

test('撰写失败时，带连续文档 ID 的文本答案留在正文栏内', async ({ page }) => {
  const runId = await replayId(page, 'compose_failed')
  const submitted = `核实结果保存在提交的答案里。\n来源：${'annual_example_report_b0017_'.repeat(8)}`
  await page.route(`**/api/runs/${runId}/events?*`, async (route) => {
    const response = await route.fetch()
    // 保留原回放的引用，把数值答案换成格式校验后按文本收下的答案。
    const body = (await response.text()).replace(
      /(event: attempt_finished\ndata: )([^\n]+)/,
      (_match, prefix: string, payload: string) => {
        const data = JSON.parse(payload)
        return prefix + JSON.stringify({
          ...data, final: { ...data.final, submitted: [submitted], answer_format_fallback: 'pct' },
        })
      },
    )
    await route.fulfill({ response, body })
  })

  await page.goto(`/runs/${runId}`)
  const answer = page.locator('.answer')
  const source = page.locator('.source').first()
  await expect(answer.locator('.answer-foot')).toBeVisible()
  await expect(source).toBeVisible()
  const answerBox = (await answer.boundingBox())!
  const sourceBox = (await source.boundingBox())!
  expect(answerBox.x + answerBox.width).toBeLessThanOrEqual(sourceBox.x)
  await expect(answer.locator('.verdict-figure')).toHaveCount(0)
  await expect(answer.locator('p').filter({ hasText: 'annual_example_report_b0017' })).toHaveText(submitted)
  await expect(answer.locator('.evidence .cite').first()).toBeVisible()
  await expect(answer.locator('.answer-note')).toContainText('回答生成失败')

  await page.setViewportSize({ width: 900, height: 900 })
  await expect.poll(() => page.evaluate(() =>
    document.documentElement.scrollWidth - window.innerWidth,
  )).toBeLessThanOrEqual(1)
})

test('打开已结束的题、补发的历史分几批慢慢到达：过程区从头到尾不展开，正文整段出现（M1.6-6）', async ({ page }) => {
  // 慢网络下补发被拆成几批：中间那几批到达时，这次执行还处在“执行中”（结束事件在最后一批）。
  // 以前过程区不展开只是因为补发几乎同时到达，来不及画出中间状态；这里让中间状态停留 300 毫秒
  const errors = collectErrors(page)
  const { id } = await (await page.request.post(`${MOCK_API}/__slow?name=text_long&batches=6&gap_ms=300`)).json()
  await recordFrames(page)
  await page.goto(`/runs/${id}`)
  await expect(page.locator('.answer-foot')).toBeVisible()
  await page.waitForTimeout(1500)
  const list = await frames(page)

  expect(list.length).toBeGreaterThan(0)
  expect(list.some((f) => f.open)).toBe(false)
  expect(list.every((f) => f.label === '' || f.label.startsWith('思考与检索'))).toBe(true)
  const textAt = firstAt(list, (f) => f.textLen > 0)
  expect(list.find((f) => f.t === textAt)!.textLen).toBe(list.at(-1)!.textLen)
  await expect(page.locator('.steps > .step')).toHaveCount(itemCount('text_long'))
  expect(errors).toEqual([])
})

test('打开重新生成过的题：两次执行都在，更早的一次只留结论', async ({ page }) => {
  const errors = collectErrors(page)
  await page.goto(`/runs/${await replayId(page, 'regenerated')}`)
  await expect(page.locator('.attempt-head')).toHaveText(['第 1 次执行', '第 2 次执行（重新生成）'])
  await expect(page.locator('.attempt:last-child .answer-foot')).toBeVisible()
  // 引用编号和右侧来源只属于最近一次执行；更早的一次没有账目行
  await expect(page.locator('.answer.is-earlier .answer-foot')).toHaveCount(0)
  await expect(page.locator('.answer.is-earlier')).toBeVisible()
  expect(errors).toEqual([])
})

test('打开已结束的题、补发很慢：内容出现前显示“加载中…”，到齐后消失（M1.6 收尾，取舍 16）', async ({ page }) => {
  // 以前这段时间是一片空白（V11：限速后 12.3 秒），看不出是在加载还是坏了
  const { id } = await (await page.request.post(`${MOCK_API}/__slow?name=num_short&batches=3&gap_ms=1500`)).json()
  await page.goto(`/runs/${id}`)
  await expect(page.locator('.thread-loading')).toHaveText('加载中…')
  await expect(page.locator('.attempt')).toHaveCount(0)
  await expect(page.locator('.answer-foot')).toBeVisible()
  await expect(page.locator('.thread-loading')).toHaveCount(0)
})

test('打开重新生成过的题、补发很慢：第 1 次执行先出现，“加载中…”留到第 2 次执行到齐', async ({ page }) => {
  const { id } = await (await page.request.post(`${MOCK_API}/__slow?name=regenerated&batches=6&gap_ms=800`)).json()
  await page.goto(`/runs/${id}`)
  await expect(page.locator('.attempt')).toHaveCount(1)
  await expect(page.locator('.thread-loading')).toBeVisible()
  await expect(page.locator('.attempt:last-child .answer-foot')).toBeVisible()
  await expect(page.locator('.attempt')).toHaveCount(2)
  await expect(page.locator('.thread-loading')).toHaveCount(0)
})

test('打开执行失败的题（一步都没做）：显示失败原因，提示只说“重新生成”，不说“步骤保留在上面”', async ({ page }) => {
  await page.goto(`/runs/${await replayId(page, 'failed')}`)
  await expect(page.locator('.failure')).toContainText('模型网关返回错误（HTTP 500）')
  await expect(page.locator('.failure-hint')).toHaveText('可以点右上角“重新生成”再试一次。')
  await expect(page.locator('.answer')).toHaveCount(0)
  await expect(page.locator('.thread-loading')).toHaveCount(0)
})

test('打开执行失败的题（做了几步后失败）：步骤留着，提示“已完成的步骤保留在上面”', async ({ page }) => {
  await page.goto(`/runs/${await replayId(page, 'failed_midway')}`)
  await expect(page.locator('.failure')).toContainText('模型网关返回错误（HTTP 429）')
  await expect(page.locator('.failure-hint')).toHaveText('已完成的步骤保留在上面。可以点右上角“重新生成”再试一次。')
  await expect(page.locator('.steps > .step')).toHaveCount(itemCount('failed_midway'))
  await expect(page.locator('.answer')).toHaveCount(0)
})

test('详情接口按 include_steps=false 瘦身拉取，账目行展示 Token 汇总并可展开调用明细且窄屏不横向溢出（M5-5）', async ({ page }) => {
  const errors = collectErrors(page)
  const runId = await replayId(page, 'num_short')
  const seenIncludeSteps: (string | null)[] = []

  await page.route((url) => url.pathname === `/api/runs/${runId}`, async (route) => {
    const reqUrl = new URL(route.request().url())
    seenIncludeSteps.push(reqUrl.searchParams.get('include_steps'))
    const response = await route.fetch()
    const detail = await response.json()
    expect(detail.attempts[0].steps).toEqual([])
    detail.attempts[0].llm_calls = [
      {
        id: 101,
        item_no: 0,
        lease_epoch: 1,
        purpose: 'understand',
        step_no: null,
        turn_retry: 0,
        http_retry: 0,
        model: 'DeepSeek',
        started_at: '2026-12-12T10:00:00Z',
        wait_ms: 0,
        first_token_ms: null,
        duration_ms: 610,
        prompt_tokens: 220,
        completion_tokens: 48,
        status: 'ok',
      },
      {
        id: 102,
        item_no: 0,
        lease_epoch: 1,
        purpose: 'harness',
        step_no: 0,
        turn_retry: 0,
        http_retry: 0,
        model: 'DeepSeek',
        started_at: '2026-12-12T10:00:01Z',
        wait_ms: 145,
        first_token_ms: null,
        duration_ms: 320,
        prompt_tokens: null,
        completion_tokens: null,
        status: 'llm_http_429',
      },
      {
        id: 103,
        item_no: 0,
        lease_epoch: 1,
        purpose: 'harness',
        step_no: 0,
        turn_retry: 0,
        http_retry: 1,
        model: 'DeepSeek',
        started_at: '2026-12-12T10:00:03Z',
        wait_ms: 18,
        first_token_ms: 410,
        duration_ms: 1850,
        prompt_tokens: 1980,
        completion_tokens: 260,
        status: 'ok',
      },
      {
        id: 104,
        item_no: 0,
        lease_epoch: 1,
        purpose: 'compose',
        step_no: null,
        turn_retry: 0,
        http_retry: 0,
        model: 'DeepSeek',
        started_at: '2026-12-12T10:00:06Z',
        wait_ms: 0,
        first_token_ms: 290,
        duration_ms: 1120,
        prompt_tokens: 1300,
        completion_tokens: 192,
        status: 'ok',
      },
    ]
    await route.fulfill({ response, json: detail })
  })

  await page.goto(`/runs/${runId}`)
  await expect(page.locator('.answer-foot')).toBeVisible()
  expect(seenIncludeSteps.length).toBeGreaterThan(0)
  expect(seenIncludeSteps.every((v) => v === 'false')).toBe(true)
  await expect(page.locator('.answer-foot .ledger')).toContainText('Token 3,500 入 / 500 出（3/4 笔）')

  const toggleBtn = page.getByRole('button', { name: '调用明细 (4)' })
  const table = page.locator('.call-ledger-table')
  await expect(toggleBtn).toHaveAttribute('aria-expanded', 'false')
  await expect(table).toBeHidden()

  await toggleBtn.click()
  await expect(toggleBtn).toHaveAttribute('aria-expanded', 'true')
  await expect(table).toBeVisible()
  await expect(table.locator('tbody tr')).toHaveCount(4)
  await expect(table).toContainText('理解题目')
  await expect(table).toContainText('第 0 轮')
  await expect(table).toContainText('重试 #1')
  await expect(table).toContainText('HTTP 429')
  await expect(table).toContainText('撰写回答')

  for (const width of [900, 390]) {
    await page.setViewportSize({ width, height: 840 })
    await expect.poll(() => page.evaluate(() =>
      document.documentElement.scrollWidth - window.innerWidth,
    )).toBeLessThanOrEqual(1)
  }
  expect(errors).toEqual([])
})

test('失败卡片下方展示独立调用明细，点开时重新拉取兜住迟到落库的账单（M5-5）', async ({ page }) => {
  const errors = collectErrors(page)
  const runId = await replayId(page, 'failed_midway')
  let lateRowCommitted = false

  await page.route((url) => url.pathname === `/api/runs/${runId}`, async (route) => {
    const response = await route.fetch()
    const detail = await response.json()
    const calls = [
      {
        id: 201,
        item_no: 0,
        lease_epoch: 1,
        purpose: 'understand',
        step_no: null,
        turn_retry: 0,
        http_retry: 0,
        model: 'DeepSeek',
        started_at: '2026-12-12T10:05:00Z',
        wait_ms: 0,
        first_token_ms: null,
        duration_ms: 540,
        prompt_tokens: 200,
        completion_tokens: 40,
        status: 'ok',
      },
    ]
    if (lateRowCommitted) {
      calls.push({
        id: 202,
        item_no: 0,
        lease_epoch: 1,
        purpose: 'harness',
        step_no: 2,
        turn_retry: 0,
        http_retry: 2,
        model: 'DeepSeek',
        started_at: '2026-12-12T10:05:04Z',
        wait_ms: 85,
        first_token_ms: null,
        duration_ms: 410,
        prompt_tokens: null,
        completion_tokens: null,
        status: 'llm_http_429',
      })
    }
    detail.attempts[0].llm_calls = calls
    await route.fulfill({ response, json: detail })
  })

  await page.goto(`/runs/${runId}`)
  await expect(page.locator('.failure')).toBeVisible()
  const standalone = page.locator('.standalone-ledger')
  await expect(standalone).toContainText('Token 200 入 / 40 出')
  lateRowCommitted = true
  await standalone.getByRole('button', { name: '调用明细 (1)' }).click()

  await expect(standalone.getByRole('button', { name: '调用明细 (2)' })).toBeVisible()
  await expect(standalone.locator('.call-ledger-table tbody tr')).toHaveCount(2)
  await expect(standalone.locator('.call-ledger-table')).toContainText('HTTP 429')
  await expect(standalone).toContainText('Token 200 入 / 40 出（1/2 笔）')
  expect(errors).toEqual([])
})

test('调用明细在写笔记压缩那一步展示 Write Note 特殊角标（M5-5）', async ({ page }) => {
  const errors = collectErrors(page)
  const runId = await replayId(page, 'text_long')

  await page.route((url) => url.pathname === `/api/runs/${runId}`, async (route) => {
    const response = await route.fetch()
    const detail = await response.json()
    detail.attempts[0].llm_calls = [
      {
        id: 201,
        item_no: 0,
        lease_epoch: 1,
        purpose: 'harness',
        step_no: 7,
        turn_retry: 0,
        http_retry: 0,
        model: 'DeepSeek',
        started_at: '2026-12-12T10:00:10Z',
        wait_ms: 0,
        first_token_ms: null,
        duration_ms: 300,
        prompt_tokens: null,
        completion_tokens: null,
        status: 'RemoteProtocolError',
      },
      {
        id: 202,
        item_no: 0,
        lease_epoch: 1,
        purpose: 'harness',
        step_no: 7,
        turn_retry: 0,
        http_retry: 1,
        model: 'DeepSeek',
        started_at: '2026-12-12T10:00:12Z',
        wait_ms: 0,
        first_token_ms: 420,
        duration_ms: 1900,
        prompt_tokens: 26711,
        completion_tokens: 229,
        status: 'ok',
      },
      {
        id: 203,
        item_no: 0,
        lease_epoch: 1,
        purpose: 'harness',
        step_no: 8,
        turn_retry: 0,
        http_retry: 0,
        model: 'DeepSeek',
        started_at: '2026-12-12T10:00:15Z',
        wait_ms: 0,
        first_token_ms: 310,
        duration_ms: 1200,
        prompt_tokens: 4595,
        completion_tokens: 165,
        status: 'ok',
      },
    ]
    await route.fulfill({ response, json: detail })
  })

  await page.goto(`/runs/${runId}`)
  await page.getByRole('button', { name: '调用明细 (3)' }).click()
  const rows = page.locator('.call-ledger-table tbody tr')
  await expect(rows).toHaveCount(3)
  await expect(rows.nth(0).locator('.call-badge.is-note')).toHaveCount(0)
  await expect(rows.nth(1).locator('.call-badge.is-note')).toHaveText('Write Note')
  await expect(rows.nth(1)).toContainText('重试 #1')
  await expect(rows.nth(2).locator('.call-badge.is-note')).toHaveCount(0)
  expect(errors).toEqual([])
})
