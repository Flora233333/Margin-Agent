/*
 * 右栏的调研框，在来源卡片上面。按进度显示三种内容：
 *   正在列清单 → 等用户确认（ChecklistForm）→ 每一项查到哪儿了（Progress，写完以后也留着，点一项跳到初稿的那一节）。
 * 清单和进度都来自事件流（timeline.ts），刷新页面、换一个标签页打开都一样。
 */

import { useEffect, useMemo, useState } from 'react'
import {
  ApiError, type ChecklistBody, confirmChecklist, getChecklistTemplate, getSessionVersion, isUsable, listDocuments,
} from '../api'
import {
  type Attempt, type Checklist, type ChecklistItem, type Confirmed, type DocumentRef, isDrafting, type ItemProgress,
} from '../timeline'
import { Icon } from './Icons'

const MAX_ITEMS = 10 // 和后端 ChecklistBody 的上限一致
const MAX_DOCUMENTS = 20
const NAME_CHARS = 30
const MATCHES = 6 // 搜文档时最多列几份

interface PanelProps {
  runId: number
  attempt: Attempt
  checklist: Checklist | null
  confirmed: Confirmed | null
  onConfirmed: () => void
}

export function ResearchPanel({ runId, attempt, checklist, confirmed, onConfirmed }: PanelProps) {
  if (attempt.status === 'waiting' && checklist) {
    return <ChecklistForm runId={runId} attemptNo={attempt.no} checklist={checklist} onConfirmed={onConfirmed} />
  }
  if (confirmed) {
    return <Progress attempt={attempt} confirmed={confirmed} />
  }
  const ended = attempt.status === 'failed' || attempt.status === 'cancelled'
  return (
    <div className="research">
      <p className="research-hint">
        {ended ? '清单还没有确认，这次调研就结束了。' : '正在找要查的文档、列出要查哪几项。列好后请你确认，再开始查。'}
      </p>
      {!ended && <span className="skeleton" />}
    </div>
  )
}

// ---------------------------------------------------------------- 确认清单

interface FormProps {
  runId: number
  attemptNo: number
  checklist: Checklist
  onConfirmed: () => void
}

function ChecklistForm({ runId, attemptNo, checklist, onConfirmed }: FormProps) {
  const [documents, setDocuments] = useState(checklist.documents)
  const [added, setAdded] = useState<ChecklistItem[]>([]) // 用户自己加的
  const [optional, setOptional] = useState<ChecklistItem[]>([]) // 模板里有、系统没选的
  const [picked, setPicked] = useState(() => new Set(checklist.proposed.map((item) => item.name)))
  const [own, setOwn] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')

  // 模板里没被选上的项也列出来，不勾。取不到模板时只是少几个可选项，不影响确认
  useEffect(() => {
    getChecklistTemplate().then(
      (template) => {
        const names = template.map((t) => t.name).filter((name) => !checklist.proposed.some((p) => p.name === name))
        setOptional(names.map((name) => ({ name })))
      },
      (e) => console.warn('清单模板加载失败', e),
    )
  }, [checklist])

  const items = [...checklist.proposed, ...optional, ...added]
  const chosen = items.filter((item) => picked.has(item.name))

  function toggle(name: string) {
    setPicked((now) => {
      const next = new Set(now)
      if (!next.delete(name)) {
        next.add(name)
      }
      return next
    })
  }

  /** 自己加一项：长的当成问题，前 30 个字当名字 */
  function addOwn() {
    const text = own.trim()
    const name = text.slice(0, NAME_CHARS)
    if (!text || items.some((item) => item.name === name)) {
      return
    }
    setAdded([...added, text.length > NAME_CHARS ? { name, question: text } : { name }])
    setPicked(new Set([...picked, name]))
    setOwn('')
  }

  async function submit() {
    const version = getSessionVersion()
    const body: ChecklistBody = {
      attempt_no: attemptNo,
      items: chosen.map((item) => ownQuestion(item, checklist)),
      document_ids: documents.map((d) => d.id),
    }
    setSubmitting(true)
    setError('')
    try {
      await confirmChecklist(runId, body)
      onConfirmed() // 之后等 checklist_confirmed 事件换成进度；在那之前按钮一直是禁用的
    } catch (e) {
      if (getSessionVersion() === version) {
        setError(e instanceof ApiError ? e.message : String(e))
        setSubmitting(false)
      }
    }
  }

  const problem = documents.length === 0 ? '至少选一份文档'
    : chosen.length === 0 ? '至少选一项'
      : chosen.length > MAX_ITEMS ? `最多选 ${MAX_ITEMS} 项` : ''
  return (
    <div className="research">
      <DocumentPicker chosen={documents} candidates={checklist.candidates} onChange={setDocuments} />
      <fieldset className="research-group">
        <legend>查哪几项 <span className="num">{chosen.length}</span></legend>
        {items.map((item) => (
          <label className="research-choice" key={item.name}>
            <input type="checkbox" checked={picked.has(item.name)} onChange={() => toggle(item.name)} />
            <span>
              {item.name}
              {(item.metrics || item.question) && <small>{item.metrics?.join('、') ?? item.question}</small>}
            </span>
          </label>
        ))}
        <div className="research-add">
          <input
            className="research-input"
            placeholder="再加一项，例如：应收账款的变化"
            aria-label="再加一项"
            maxLength={300}
            value={own}
            onChange={(e) => setOwn(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                e.preventDefault()
                addOwn()
              }
            }}
          />
          <button className="icon-btn" type="button" disabled={!own.trim()} onClick={addOwn}>
            <Icon name="plus" />
            添加
          </button>
        </div>
      </fieldset>
      {error && <p className="form-error" role="alert"><Icon name="alert" />{error}</p>}
      <button className="research-start" type="button" disabled={submitting || !!problem} onClick={() => void submit()}>
        {submitting ? '马上开始…' : problem || `开始查这 ${chosen.length} 项`}
      </button>
      <p className="research-hint">只在选中的文档里查，一般 3 到 5 分钟。24 小时内不确认会自动取消。</p>
    </div>
  )
}

/** 系统列的项，要查什么存在清单里，只传名字；用户自己加的要把问题带上 */
function ownQuestion(item: ChecklistItem, checklist: Checklist): ChecklistItem {
  return checklist.proposed.includes(item) ? { name: item.name } : item
}

interface PickerProps {
  chosen: DocumentRef[]
  candidates: DocumentRef[]
  onChange: (documents: DocumentRef[]) => void
}

/** 选文档：已选的可以去掉；点输入框先列出搜到的候选，打字后在全部文档里按名字找 */
function DocumentPicker({ chosen, candidates, onChange }: PickerProps) {
  const [all, setAll] = useState<DocumentRef[]>(candidates)
  const [query, setQuery] = useState('')
  const [open, setOpen] = useState(false)
  useEffect(() => {
    listDocuments().then((found) => setAll(found.filter(isUsable)), (e) => console.warn('文档列表加载失败', e))
  }, [])

  const matches = useMemo(() => {
    // 空格隔开的几个词都要在名字里：“广晟 2026”
    const words = query.trim().toLowerCase().split(/\s+/).filter(Boolean)
    return (words.length > 0 ? all : candidates)
      .filter((d) => !chosen.some((c) => c.id === d.id))
      .filter((d) => words.every((word) => d.title.toLowerCase().includes(word)))
      .slice(0, MATCHES)
  }, [all, candidates, chosen, query])

  return (
    <fieldset className="research-group" onBlur={(e) => !e.currentTarget.contains(e.relatedTarget) && setOpen(false)}>
      <legend>在哪些文档里查 <span className="num">{chosen.length}</span></legend>
      <ul className="research-docs">
        {chosen.map((d) => (
          <li key={d.id}>
            <Icon name="read" />
            <span>{d.title}</span>
            <button type="button" aria-label={`去掉 ${d.title}`} onClick={() => onChange(chosen.filter((c) => c.id !== d.id))}>
              ×
            </button>
          </li>
        ))}
      </ul>
      {chosen.length < MAX_DOCUMENTS && (
        <input
          className="research-input"
          placeholder={chosen.length > 0 ? '换一份或再加一份：输入公司名、年份' : '输入公司名、年份找文档'}
          aria-label="找文档"
          value={query}
          onFocus={() => setOpen(true)}
          onChange={(e) => {
            setQuery(e.target.value)
            setOpen(true)
          }}
        />
      )}
      {open && (
        <ul className="research-matches">
          {matches.map((d) => (
            <li key={d.id}>
              <button
                type="button"
                onClick={() => {
                  onChange([...chosen, d])
                  setQuery('')
                  setOpen(false)
                }}
              >
                <Icon name="plus" />
                {d.title}
              </button>
            </li>
          ))}
          {matches.length === 0 && <li className="research-hint">没有找到这样的文档</li>}
        </ul>
      )}
    </fieldset>
  )
}

// ---------------------------------------------------------------- 进度

type ItemState = 'todo' | 'running' | 'ok' | 'partial'

function stateOf(progress: ItemProgress | undefined, active: boolean): ItemState {
  if (!progress) {
    return 'todo'
  }
  if (progress.running) {
    return active ? 'running' : 'partial' // 执行已经停了，这一项停在半路
  }
  // 没有缺项就算查完，不管子 Agent 是不是用完轮数才停的（后端 write.py 的 summarize 也这样算）
  return progress.missing.length > 0 ? 'partial' : 'ok'
}

function describeItem(progress: ItemProgress | undefined, active: boolean): string {
  if (!progress) {
    return active ? '等待中' : '没有查'
  }
  if (progress.running) {
    return !active ? '没有查完' : progress.round === 2 ? '按审核意见补查' : '正在查'
  }
  const found = `${progress.evidence} 条证据${progress.recheckStopped ? '，按审核意见补查时没有查完' : ''}`
  if (progress.violation && progress.missing.length > 0) { // 没查完的不能说成没找到
    return `${found}，${progress.violation === 'out_of_budget' ? '额度用完，' : ''}没有查完`
  }
  // 审核时补查找到的，不知道补上了哪个指标：写明这是第一次查找的结果，免得和正文对不上
  const missed = progress.round === 2 ? '第一次没找到' : '没找到'
  return progress.missing.length > 0 ? `${found}，${missed}：${progress.missing.join('、')}` : found
}

/** 跳到初稿里这一项的小标题 */
function scrollToSection(name: string) {
  const headings = [...document.querySelectorAll('.round.is-shown .answer h2')]
  headings.find((h) => h.textContent === name)?.scrollIntoView({ block: 'start', behavior: 'smooth' })
}

function Progress({ attempt, confirmed }: { attempt: Attempt; confirmed: Confirmed }) {
  const active = attempt.status === 'queued' || attempt.status === 'running'
  const drafted = attempt.status === 'completed' && !!attempt.written?.text
  return (
    <div className="research">
      <ol className="research-items">
        {confirmed.items.map((item, i) => {
          const progress = attempt.items[i + 1]
          return (
            <li key={item.name} data-state={stateOf(progress, active)}>
              <button type="button" disabled={!drafted} onClick={() => scrollToSection(item.name)}>
                <i className="research-mark" aria-hidden="true">
                  <Icon name="ok" />
                </i>
                <span>
                  {item.name}
                  <small>{describeItem(progress, active)}</small>
                </span>
              </button>
            </li>
          )
        })}
      </ol>
      {isDrafting(attempt, confirmed.items.length) && <p className="research-hint">资料查完了，正在写初稿。</p>}
    </div>
  )
}
