/*
 * 后端接口的封装：每个函数对应 src/margin/api.py 里的一个路由，类型和那边的 Pydantic 模型一一对应。
 * 组件里不直接写 fetch，出错统一变成 ApiError（带 HTTP 状态码和一句能给用户看的中文说明）。
 *
 * 地址都以 /api 开头：开发时由 Vite 转发到 API（见 vite.config.ts），上线后由 Nginx 转发。
 *
 * 登录（M3a）：登录状态在 HttpOnly cookie 里，这里的代码读不到、也不用管——同源请求浏览器自动带上。
 * 任何接口返回 401（没登录 / 登录过期）都交给 App 设置的处理函数（跳登录页），见 setUnauthorizedHandler。
 */

import type { ChecklistItem, DocumentRef } from './timeline'

export type AnswerFormat = 'num' | 'pct' | 'tf' | 'mcq' | 'multi' | 'date' | 'rank' | 'text'

export const FORMAT_LABEL: Record<AnswerFormat, string> = {
  num: '数值', pct: '百分比', tf: '判断', mcq: '单选', multi: '多选', date: '日期', rank: '排序', text: '文本',
}
// waiting：深度调研列好了清单，等用户确认
export type RunStatus = 'queued' | 'running' | 'waiting' | 'completed' | 'failed' | 'cancelled'
export type RunKind = 'qa' | 'research' // 普通问答 / 深度调研

/** 页面只提交问题：答案格式由后端理解题目后判断，选项只给评测回放用（PLAN §5.8） */
export interface RunCreate {
  question: string
  kind?: RunKind
  conversation_id?: number // 追问：这个对话第一轮的编号
  document_ids?: number[] // 只查这几份；不带就是全部公共文档
}

/** 确认深度调研的清单 */
export interface ChecklistBody {
  attempt_no: number // 页面上看到的是第几次执行，防止旧标签页确认到新的执行上
  items: ChecklistItem[]
  document_ids: number[]
}

/** 左栏的一行是一个对话：编号、问题、标题是第一轮的，状态是最后一轮的 */
export interface RunSummary {
  id: number
  kind: RunKind
  question: string
  title: string | null // 理解题目后的标题；还没理解完时为空，显示问题原句
  status: RunStatus
  created_at: string
}

export interface StepOut {
  item_no: number
  step_no: number
  turn: number // 第几轮模型调用，对应 LLMCallOut.step_no
  tool_name: string
  arguments: string
  result: Record<string, unknown>
  reasoning: string | null
  llm_ms: number
}

export interface LLMCallOut {
  id: number
  item_no: number
  lease_epoch: number
  taken_over: boolean // 上一个 Worker 中断了，由这次领取接着跑的
  purpose: string
  step_no: number | null
  turn_retry: number
  http_retry: number
  model: string
  started_at: string
  wait_ms: number
  first_token_ms: number | null
  duration_ms: number | null // 还没有结果时为空
  prompt_tokens: number | null
  completion_tokens: number | null
  status: string
}

export interface AttemptOut {
  attempt_no: number
  trigger: string
  model?: string
  status: string
  final: Record<string, unknown> | null
  violation: string | null
  error: string | null
  created_at?: string
  started_at: string | null
  finished_at: string | null
  takeover_count?: number
  steps: StepOut[]
  llm_calls?: LLMCallOut[]
}

export interface Round {
  run_id: number
  question: string
  status: RunStatus
}

export interface RunDetail {
  id: number
  kind: RunKind
  question: string
  title: string | null
  answer_label: string | null // 结论旁边的一行说明
  options: Record<string, string> | null
  answer_format: AnswerFormat | null // 调用方给定的格式（评测回放）；页面上提交的题为空
  guessed_format: AnswerFormat | null // 理解题目猜的格式
  model: string
  turn_no: number // 这是对话的第几轮
  document_ids: number[] | null // 只查这些文档；空 = 全部公共文档
  rounds: Round[] // 这个对话的全部轮次，按先后排
  can_follow_up: boolean // 这一轮跑完了，可以接着追问（自训模型不支持）
  documents_gone: boolean // 选的文件到期、删除或换了新版，不能追问
  status: RunStatus
  created_at: string
  attempts: AttemptOut[]
}

export interface Me {
  username: string
  quota_used: number
  quota_limit: number
  tokens_today: number // 今天用了多少 token，含没做完的深度调研还留着的预算
  daily_token_limit: number
}

export class ApiError extends Error {
  status: number
  retryAfter: number // 429 时还要等几秒（响应头 Retry-After），其余为 0

  constructor(status: number, message: string, retryAfter = 0) {
    super(message)
    this.status = status
    this.retryAfter = retryAfter
  }
}

// 422 时 FastAPI 返回的 detail：每个不合格的字段一条，loc 是字段路径，例如 ["body", "question"]
interface FieldError {
  loc: (string | number)[]
  msg: string
  type: string
}

const FIELD_NAMES: Record<string, string> = {
  username: '用户名',
  password: '密码',
  question: '问题',
  items: '清单',
  document_ids: '文档',
  options: '选项',
  answer_format: '答案格式',
  'idempotency-key': '幂等键',
}

const ERROR_TYPES: Record<string, string> = {
  missing: '不能为空',
  string_too_short: '不能为空',
  string_too_long: '太长了',
  literal_error: '取值不在允许的范围内',
  extra_forbidden: '是多余的字段',
  string_pattern_mismatch: '里有无法识别的特殊字符',
  string_unicode: '里有无法识别的特殊字符',
}

/** 把后端返回的错误变成一句中文。422 的 detail 是字段错误列表，其余是一句话（见 api.py 的异常处理）。 */
export function describeError(status: number, detail: unknown): string {
  if (status === 422 && Array.isArray(detail)) {
    return (detail as FieldError[])
      .map((e) => {
        const field = String(e.loc[e.loc.length - 1])
        const name = FIELD_NAMES[field] ?? field
        let reason = ERROR_TYPES[e.type] ?? e.msg
        if (e.type === 'string_too_long' && field === 'question') {
          reason = '最多 2000 字'
        }
        return `${name}${reason}`
      })
      .join('；')
  }
  if (typeof detail === 'string') {
    return detail
  }
  if (status === 502 || status === 504) {
    return '连不上服务器，请稍后重试' // 网关（Nginx / Vite）还在，后面的 API 没起来或没回应
  }
  return `请求失败（HTTP ${status}）`
}

let onUnauthorized = () => {}
// 登录会话的版本号：每次身份变化（登录、退出、登录失效）时加 1。
// 请求发出前记下当时的版本号；响应晚到时若版本号已变，说明用户已退出或切到别的账号，不能再触发全局 401 或覆盖新账号的数据。
let sessionVersion = 0

export function getSessionVersion(): number {
  return sessionVersion
}

export function bumpSession(): number {
  sessionVersion += 1
  return sessionVersion
}

/** App 启动时设置：当前会话的请求返回 401 时调用它（清掉当前用户、跳登录页） */
export function setUnauthorizedHandler(handler: () => void): void {
  onUnauthorized = handler
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const sentVersion = sessionVersion
  let response: Response
  try {
    response = await fetch(`/api${path}`, init)
  } catch {
    // fetch 只在“请求根本没发出去或没收到响应”时抛异常（断网、API 没启动）；4xx/5xx 不会抛
    throw new ApiError(0, '连不上服务器，请稍后重试')
  }
  if (!response.ok) {
    // Vite 转发失败（API 没启动）时返回的 502/504 不是 JSON，读不出 detail 就用通用说明
    const body = await response.json().catch(() => null)
    // 登录接口自己的 401 是“用户名或密码不对”，由登录页显示，不算“登录过期”；
    // 旧会话在途请求晚到 401 时，当前可能已经登上了新账号，不能把新账号踢走
    if (response.status === 401 && path !== '/auth/login' && sentVersion === sessionVersion) {
      onUnauthorized()
    }
    const retryAfter = Number(response.headers.get('Retry-After') ?? 0)
    throw new ApiError(response.status, describeError(response.status, body?.detail), retryAfter)
  }
  if (response.status === 204) {
    return undefined as T // 退出接口没有响应体
  }
  return response.json() as Promise<T>
}

/**
 * 提交一道题。idempotencyKey 由调用方生成并保管：网络出错后用户再点一次，用的还是同一个键，
 * 后端只会建一个 run（runs.create_run 的 ON CONFLICT）；提交成功后调用方再换一个新键。
 */
export function createRun(body: RunCreate, idempotencyKey: string): Promise<{ run_id: number }> {
  return request('/runs', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'Idempotency-Key': idempotencyKey },
    body: JSON.stringify(body),
  })
}

export function login(username: string, password: string): Promise<Me> {
  return request('/auth/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username, password }),
  })
}

export function logout(): Promise<void> {
  return request('/auth/logout', { method: 'POST' })
}

export function getMe(): Promise<Me> {
  return request('/auth/me')
}

export function listRuns(): Promise<RunSummary[]> {
  return request('/runs')
}

export function getRun(runId: number, options?: { includeSteps?: boolean }): Promise<RunDetail> {
  const query = options?.includeSteps === false ? '?include_steps=false' : ''
  return request(`/runs/${runId}${query}`)
}

/** 公共文档，或者自己上传的文件（mine）。字段见 src/margin/api.py 的 DocumentOut */
export interface DocumentInfo extends DocumentRef {
  pages: number | null
  mine: boolean
  status: 'pending' | 'parsing' | 'embedding' | 'ready' | 'failed'
  parsed_pages: number
  error: string | null
  expires_at: string | null
}

/** 解析到能提问了没有：补向量时关键词已经能搜 */
export function isUsable(document: DocumentInfo): boolean {
  return document.status === 'ready' || document.status === 'embedding'
}

/** 深度调研可以选的公共文档，和自己上传的全部文件 */
export function listDocuments(): Promise<DocumentInfo[]> {
  return request('/documents')
}

export function uploadDocument(file: File): Promise<{ id: number }> {
  const body = new FormData()
  body.append('file', file)
  return request('/documents', { method: 'POST', body })
}

export function deleteDocument(id: number): Promise<void> {
  return request(`/documents/${id}`, { method: 'DELETE' })
}

/** 清单模板：有哪些项可以选 */
export function getChecklistTemplate(): Promise<{ name: string; default: boolean }[]> {
  return request('/research/checklist')
}

export function confirmChecklist(runId: number, body: ChecklistBody): Promise<void> {
  return request(`/runs/${runId}/checklist`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
}

export function regenerate(runId: number): Promise<{ attempt_no: number }> {
  return request(`/runs/${runId}/regenerate`, { method: 'POST' })
}

export function cancelRun(
  runId: number,
  attemptNo?: number,
): Promise<{ status: RunStatus; cancelled: boolean }> {
  return request(`/runs/${runId}/cancel`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(attemptNo !== undefined ? { attempt_no: attemptNo } : {}),
  })
}

/** SSE 地址。after 是已经收到的最后一个 seq，服务端从它之后补发（EventSource 不能自己设请求头）。 */
export function eventsUrl(runId: number, after: number): string {
  return `/api/runs/${runId}/events?after=${after}`
}
