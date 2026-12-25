import { afterEach, describe, expect, test, vi } from 'vitest'
import { bumpSession, describeError, getMe, getRun, setUnauthorizedHandler } from './api'

afterEach(() => {
  vi.unstubAllGlobals()
  setUnauthorizedHandler(() => {})
})

describe('describeError', () => {
  test('422 字段错误变成一句中文，而不是把 JSON 原样显示给用户', () => {
    // FastAPI 对超长问题 + 未知字段返回的 detail（结构与真实响应相同）
    const detail = [
      { loc: ['body', 'question'], msg: 'String should have at most 2000 characters', type: 'string_too_long' },
      { loc: ['body', 'foo'], msg: 'Extra inputs are not permitted', type: 'extra_forbidden' },
    ]
    expect(describeError(422, detail)).toBe('问题最多 2000 字；foo是多余的字段')
  })

  test('409 等业务错误直接显示后端给的说明', () => {
    expect(describeError(409, '这道题还在执行中')).toBe('这道题还在执行中')
  })

  test('转发失败时响应不是 JSON，也要给出说明而不是 undefined', () => {
    expect(describeError(502, undefined)).toBe('连不上服务器，请稍后重试')
    expect(describeError(500, undefined)).toBe('请求失败（HTTP 500）')
  })
})

describe('sessionVersion', () => {
  test('切换账号（bumpSession）后，旧会话迟到的 401 不触发全局未登录处理，新会话的 401 照常触发', async () => {
    const resolvers: Array<(res: Response) => void> = []
    vi.stubGlobal(
      'fetch',
      vi.fn(() => new Promise<Response>((resolve) => resolvers.push(resolve))),
    )
    let unauthorizedCount = 0
    setUnauthorizedHandler(() => {
      unauthorizedCount += 1
    })

    const staleReq = getMe()
    bumpSession() // 模拟在途期间用户退出并登录了新账号

    resolvers[0](
      new Response(JSON.stringify({ detail: '请先登录' }), {
        status: 401,
        headers: { 'Content-Type': 'application/json' },
      }),
    )
    await expect(staleReq).rejects.toMatchObject({ status: 401 })
    expect(unauthorizedCount).toBe(0)

    const freshReq = getMe()
    resolvers[1](
      new Response(JSON.stringify({ detail: '请先登录' }), {
        status: 401,
        headers: { 'Content-Type': 'application/json' },
      }),
    )
    await expect(freshReq).rejects.toMatchObject({ status: 401 })
    expect(unauthorizedCount).toBe(1)
  })
})

describe('getRun', () => {
  test('默认拉完整详情；传 includeSteps: false 时附带查询参数省去重复步骤载荷', async () => {
    const fetchMock = vi.fn(() =>
      Promise.resolve(
        new Response(JSON.stringify({ id: 42, attempts: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      ),
    )
    vi.stubGlobal('fetch', fetchMock)

    await getRun(42)
    await getRun(42, { includeSteps: false })

    expect(fetchMock).toHaveBeenNthCalledWith(1, '/api/runs/42', undefined)
    expect(fetchMock).toHaveBeenNthCalledWith(2, '/api/runs/42?include_steps=false', undefined)
  })
})
