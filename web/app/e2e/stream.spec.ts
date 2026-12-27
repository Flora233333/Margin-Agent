/*
 * 执行过程中的交互：思考逐字出现、刷新页面、连接“半死”、重新生成。
 * 每个测试防一个出过的事故（括号里是当时的修订，见 review/02_代码导读/）。
 */

import { expect, type Page } from '@playwright/test'
import { collectErrors, frames, itemCount, MOCK_API, recordFrames, replayId, submit, test, waitSettled } from './support'

/** 等过程区里至少有 n 项（一轮会同时多出思考和工具两项，“恰好 n 项”可能被跳过） */
async function atLeast(page: Page, n: number): Promise<void> {
  await page.waitForFunction((count) => document.querySelectorAll('.steps > .step').length >= count, n, { timeout: 15_000 })
}

test('思考流式输出完、这一步的结果到达时，同一个条目原地换文字，不整段重播（M2.5-5 修订一）', async ({ page }) => {
  await submit(page, 'text_long')
  const live = page.locator('.steps > .step.is-current').filter({ has: page.locator('.thought-text') }).first()
  await expect(live).toBeVisible()
  const item = await live.elementHandle()
  // 等这一轮的 step 到达：条目不再是“正在进行”。记下到达的时刻
  const arrived = await page.waitForFunction((el) => !el!.classList.contains('is-current') && performance.now(),
    item, { timeout: 15_000 })
  const kept = await item!.evaluate((el, at) => ({
    connected: el.isConnected, // 还是原来那个元素，没有被删掉重建
    // 到达之后没有重新开始的入场动画（最初插入时那一次可能还没播完，不算）
    replayed: el.getAnimations().some((a) => (a as CSSAnimation).animationName === 'step-in'
      && (a.startTime as number) >= at),
  }), await arrived.jsonValue() as number)
  expect(kept).toEqual({ connected: true, replayed: false })
})

test('worker 领取后、第一步之前：过程区标题是“正在准备资料…”，不是“已完成 0 步”（M1.6-2）', async ({ page }) => {
  await recordFrames(page)
  await submit(page, 'num_short')
  await waitSettled(page)
  const labels = (await frames(page)).map((f) => f.label)
  const preparing = labels.indexOf('正在准备资料…')
  // 领取前是排队中；领取后先显示准备资料，之后才是思考 / 执行的步数
  expect(preparing).toBeGreaterThan(-1)
  expect(labels.slice(0, preparing).every((l) => l === '' || l.startsWith('排队中'))).toBe(true)
  expect(labels).not.toContain('正在执行 · 已完成 0 步')
  expect(labels.at(-1)).toMatch(/^思考与检索 · \d+ 步$/)
})

test('理解题目从“正在理解”换成标题，这一项高度不变，下面的条目不被顶一下（M2.5-5 修订四）', async ({ page }) => {
  await recordFrames(page)
  await submit(page, 'num_multi')
  await waitSettled(page)
  const list = await frames(page)
  // 理解结果到达前的最后一刻（这时出现动画早已播完，高度长到位了）和之后的每一刻比
  const pending = list.filter((f) => f.understand === '正在理解题目…').at(-1)!
  const done = list.filter((f) => f.t > pending.t)
  expect(pending.understandH).toBeGreaterThan(0)
  expect(done.every((f) => f.understandH === pending.understandH)).toBe(true)
})

test('窗口很矮、过程区很长：回答写完收起后，结论在屏幕里，不是满屏空白（M2.5-5 修订四）', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 600 })
  await submit(page, 'num_multi')
  await waitSettled(page)
  await page.waitForTimeout(1500)
  const verdict = (await page.locator('.attempt:last-child .verdict').boundingBox())!
  expect(verdict.y).toBeGreaterThanOrEqual(0)
  expect(verdict.y).toBeLessThan(600)
  // 页面能滚动的高度跟着内容变矮了（连线的 SVG 不再撑住页面）
  const extra = await page.evaluate(() => {
    const app = document.querySelector('.app')!
    const bottom = document.querySelector('.composer')!.getBoundingClientRect().bottom + app.scrollTop
    return app.scrollHeight - bottom
  })
  expect(extra).toBeLessThan(100)
})

test('自动滚动的通知晚于长思考撑高正文时，仍跟到最新一步并在结束后收起', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 600 })
  await submit(page, 'num_multi')
  await page.waitForFunction(() => {
    const app = document.querySelector('.app')!
    return app.scrollTop > 100 && app.scrollHeight - app.clientHeight - app.scrollTop < 1
  })
  await page.evaluate(() => {
    const app = document.querySelector('.app')!
    const steps = document.querySelector<HTMLElement>('.work.is-running .steps')!
    // 模拟同一帧先提交长思考，再派发上一次自动滚动的通知。
    steps.style.minHeight = `${steps.offsetHeight + 1200}px`
    app.dispatchEvent(new Event('scroll'))
  })
  await expect.poll(() => page.locator('.app').evaluate(
    (app) => app.scrollHeight - app.clientHeight - app.scrollTop,
  )).toBeLessThan(80)

  await waitSettled(page)
  await expect(page.locator('.work-head')).toHaveAttribute('aria-expanded', 'false')
  await expect(page.locator('.attempt:last-child .verdict')).toBeInViewport()
})

test('执行中刷新页面：补发的历史卡片不画连线，之后的步骤照常到达（M2.5-5 修订二）', async ({ page }) => {
  const errors = collectErrors(page)
  await submit(page, 'text_long')
  await atLeast(page, 5)
  await page.reload()
  // 刷新后 2 秒内（补发历史的时候）连线一次都没出现
  const drawn = await page.evaluate(() => new Promise<boolean>((resolve) => {
    const started = performance.now()
    const timer = setInterval(() => {
      if (document.querySelector('.connector path.is-on')) {
        clearInterval(timer)
        resolve(true)
      } else if (performance.now() - started > 2000) {
        clearInterval(timer)
        resolve(false)
      }
    }, 20)
  }))
  expect(drawn).toBe(false)
  await waitSettled(page)
  await expect(page.locator('.steps > .step')).toHaveCount(itemCount('text_long'))
  expect(errors).toEqual([])
})

test('连接“半死”、API 重启中：25 秒后显示“正在重连”，恢复前一直显示不闪，恢复后续上，步骤不重复、不缺（M2-8）', async ({ page }) => {
  // 数“正在重连”被插进页面几次：一直显示是 1 次；每次重试都闪掉再出现就是好几次
  await page.addInitScript(() => {
    const w = window as unknown as { hintShown: number }
    w.hintShown = 0
    new MutationObserver((records) => {
      for (const record of records) {
        for (const node of record.addedNodes) {
          if (node.textContent?.includes('正在重连')) {
            w.hintShown += 1
          }
        }
      }
    }).observe(document, { childList: true, subtree: true })
  })
  const streams: string[] = []
  page.on('request', (r) => r.url().includes('/events') && streams.push(new URL(r.url()).search))
  const id = await submit(page, 'text_long')
  await atLeast(page, 4)
  // 现有连接卡住；之后 32 秒内新连接都返回 502
  await page.request.post(`${MOCK_API}/__stall/${id}?down_ms=32000`)
  const stuckAt = await page.locator('.steps > .step').count()
  await page.waitForTimeout(5000)
  // 连接卡住了：这段时间页面上什么都没多（假 API 那边其实还在往下执行）
  await expect(page.locator('.steps > .step')).toHaveCount(stuckAt)

  // 25 秒没收到任何数据，前端认定连接已断，开始重连，页面提示
  const hint = page.getByText('连接中断，正在重连…')
  await expect(hint).toBeVisible({ timeout: 30_000 })
  await page.waitForTimeout(2500)
  await expect(hint).toBeVisible()

  // API 恢复：从最后收到的 seq 之后接上，提示消失
  await waitSettled(page)
  await expect(hint).toBeHidden()
  // 重连失败了好几次（每 2 秒一次），提示从出现到恢复一直在，中间没有闪掉（M2.5-8 之前每次重试闪一下）
  expect(streams.length).toBeGreaterThanOrEqual(4)
  expect(await page.evaluate(() => (window as unknown as { hintShown: number }).hintShown)).toBe(1)
  expect(Number(new URLSearchParams(streams.at(-1)).get('after'))).toBeGreaterThan(0)
  await expect(page.locator('.steps > .step')).toHaveCount(itemCount('text_long'))
})

test('执行中点“重新生成”被拒绝并提示；结束后再点，第 2 次执行按顺序出场（M2-7）', async ({ page }) => {
  await submit(page, 'regenerated')
  await atLeast(page, 3)
  await page.getByRole('button', { name: '重新生成' }).click()
  await expect(page.locator('.form-error')).toContainText('这道题还在执行中')

  await waitSettled(page)
  await page.getByRole('button', { name: '重新生成' }).click()
  await expect(page.locator('.attempt-head')).toHaveText(['第 1 次执行', '第 2 次执行（重新生成）'])
  await waitSettled(page)
  await expect(page.locator('.attempt:last-child .steps > .step')).toHaveCount(itemCount('regenerated'))
  // 第 1 次执行只留结论；来源和账目行属于最近一次
  await expect(page.locator('.answer.is-earlier .answer-foot')).toHaveCount(0)
})

test('点“重新生成”后第一次连接就断了：接着重连，看得到第 2 次执行，不停在旧结果上', async ({ page }) => {
  await submit(page, 'regenerated')
  await waitSettled(page)
  let failed = false
  await page.route('**/api/runs/*/events**', (route) => {
    if (failed) {
      return route.continue()
    }
    failed = true
    return route.fulfill({ status: 502 })
  })
  await page.getByRole('button', { name: '重新生成' }).click()
  await expect(page.locator('.attempt')).toHaveCount(2, { timeout: 15_000 })
  expect(failed).toBe(true)
})

test('执行失败：显示原因，不显示回答区', async ({ page }) => {
  await submit(page, 'failed')
  await expect(page.locator('.failure')).toContainText('模型网关返回错误（HTTP 500）', { timeout: 15_000 })
  await expect(page.locator('.answer')).toHaveCount(0)
})

test('执行结束后的首次账单拉取慢速成功、650ms 补刷失败时，仍保留首次成功返回的账单（M5-5）', async ({ page }) => {
  let settledFetchCount = 0
  await page.route((url) => /^\/api\/runs\/\d+$/.test(url.pathname), async (route) => {
    const response = await route.fetch()
    const detail = await response.json()
    if (detail.status !== 'failed') {
      await route.fulfill({ response, json: detail })
      return
    }
    settledFetchCount += 1
    if (settledFetchCount === 1) {
      // 模拟首次终态拉取耗时 850ms（晚于 650ms 补刷发出之后才成功返回）
      await new Promise((resolve) => setTimeout(resolve, 850))
      detail.attempts[0].llm_calls = [
        {
          id: 301,
          lease_epoch: 1,
          purpose: 'harness',
          step_no: 0,
          turn_retry: 0,
          http_retry: 0,
          model: 'DeepSeek',
          started_at: '2026-12-12T10:10:00Z',
          wait_ms: 0,
          first_token_ms: null,
          duration_ms: 490,
          prompt_tokens: 310,
          completion_tokens: 25,
          status: 'llm_http_500',
        },
      ]
      await route.fulfill({ response, json: detail })
      return
    }
    // 650ms 补刷请求遇到网络抖动 502，不能把前面慢速成功的请求作废
    await route.fulfill({
      status: 502,
      contentType: 'application/json',
      body: JSON.stringify({ detail: '网关瞬断' }),
    })
  })

  await submit(page, 'failed')
  await expect(page.locator('.failure')).toContainText('模型网关返回错误（HTTP 500）', { timeout: 15_000 })
  await expect(page.locator('.standalone-ledger')).toContainText('Token 310 入 / 25 出')
  await expect(page.locator('.standalone-ledger').getByRole('button', { name: '调用明细 (1)' })).toBeVisible()
  expect(settledFetchCount).toBeGreaterThanOrEqual(2)
})

test('重新生成后的新来源首帧已定位，且不会继承上一轮引用的展开和闪烁', async ({ page }) => {
  await submit(page, 'regenerated')
  await waitSettled(page)
  await page.locator('.answer .cite[data-src="1"]').first().click()
  await expect(page.locator('.source[data-src="1"] .source-head')).toHaveAttribute('aria-expanded', 'true')

  await page.getByRole('button', { name: '重新生成' }).click()
  await expect(page.locator('.attempt')).toHaveCount(2)
  const firstFrame = await page.waitForFunction(() => {
    const card = document.querySelector('.source[data-src="1"]')
    const heading = document.querySelector('.panel-head')!
    return card && {
      belowHeading: card.getBoundingClientRect().top >= heading.getBoundingClientRect().bottom - 1,
      expanded: card.classList.contains('is-expanded'),
    }
  }, undefined, { timeout: 20_000 })
  expect(await firstFrame.jsonValue()).toEqual({ belowHeading: true, expanded: false })
  await expect(page.locator('.source[data-src="1"]')).not.toHaveClass(/is-flash/)
})

test('执行中点击顶栏“停止”立即收起为已取消，刷新后历史保持，再点“重新生成”完整跑通（M4-5）', async ({ page }) => {
  await submit(page, 'regenerated')
  await atLeast(page, 3)
  const stopBtn = page.getByRole('button', { name: '停止' })
  await expect(stopBtn).toBeVisible()
  await stopBtn.click()

  await expect(stopBtn).toHaveCount(0)
  await expect(page.locator('.cancelled-note')).toContainText('已停止这次执行。')
  await expect(page.locator('.work-head')).toContainText('已取消')
  await expect(page.locator('.sidebar .run.is-active .dot.cancelled')).toHaveCount(1)

  // 刷新页面：打开已取消的历史题，过程区默认收起，已取消提示与已完成步骤保留
  await page.reload()
  await expect(page.locator('.cancelled-note')).toContainText('已停止这次执行。')
  await expect(page.locator('.work')).not.toHaveClass(/is-open/)

  // 取消后随时可点“重新生成”发起第 2 次执行并顺利完成
  await page.getByRole('button', { name: '重新生成' }).click()
  await expect(page.locator('.attempt-head')).toHaveText(['第 1 次执行', '第 2 次执行（重新生成）'])
  await waitSettled(page)
  await expect(page.locator('.attempt:last-child .answer')).toBeVisible()
})

test('服务端非终态断开 200 事件流：浏览器原生 EventSource 带 Last-Event-ID 自动续上，步骤不重不漏（M6-1）', async ({ page }) => {
  const errors = collectErrors(page)
  const id = await submit(page, 'text_long')
  await atLeast(page, 4)

  // 主动关闭当前 200 SSE 连接，但服务端仍立即可连（不返 502）：
  // 此时 EventSource 不会进入 CLOSED，而是由浏览器原生重连原地址（?after=0）并附带 Last-Event-ID 请求头
  await page.request.post(`${MOCK_API}/__drop/${id}`)

  await waitSettled(page)
  await expect(page.locator('.steps > .step')).toHaveCount(itemCount('text_long'))
  const liveStepTexts = await page.locator('.steps > .step').allTextContents()
  expect(errors).toEqual([])

  const reqResp = await page.request.get(`${MOCK_API}/__event_requests/${id}`)
  const eventRequests = (await reqResp.json()) as Array<{ after: string | null; lastEventId: string | null }>
  expect(eventRequests.length).toBeGreaterThanOrEqual(2)
  expect(eventRequests[0]).toEqual({ after: '0', lastEventId: null })
  const resumed = eventRequests.find((r) => r.lastEventId !== null)
  expect(resumed).toBeDefined()
  expect(resumed!.after).toBe('0')
  expect(Number(resumed!.lastEventId)).toBeGreaterThan(0)

  // 与完整静态回放题逐项比对文本顺序（首项实时态保留“正在理解题目…”叠层防高度跳变，第 2 项起逐字相等）
  const refId = await replayId(page, 'text_long')
  await page.goto(`/runs/${refId}`)
  await waitSettled(page)
  const refStepTexts = await page.locator('.steps > .step').allTextContents()
  expect(liveStepTexts[0]).toContain(refStepTexts[0])
  expect(liveStepTexts.slice(1)).toEqual(refStepTexts.slice(1))
})
