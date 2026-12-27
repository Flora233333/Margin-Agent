/*
 * 引用：从一次执行的步骤里取出带编号的 cite 调用，给回答里的引用编号和右侧的来源旁注用。
 *
 * 编号由后端编好、随 step 事件下发（citation_no，规则见 src/margin/citations.py）：
 * 只有通过校验的引用有编号，同一处原文引用两次只有第一次有编号。前端只按编号显示，不自己编号——
 * 撰写回答（M2.5-4）写出的 [n] 和这里的卡片必须是同一套编号，规则只能有一份。
 *
 * cite 工具的结果（harness/tools/reading.py）：matched_text 是在原文里实际匹配到的那段。
 *
 * 旁注里想多显示一点上下文：模型引用之前一定读过这一块（read_section 或 find_in_block，否则校验不通过），
 * 就在那些步骤的结果里找到引文所在位置，前后各取一段。
 * 语料是 PDF 转成的 markdown，原文里夹着 <sub> 之类的标签和 ![](images/…) 图片链接，显示前去掉（readable）；
 * 只改显示，库里存的原文和引文不动（溯源仍以原文为准）。
 *
 * 另外整理“检索命中的其他文档”（searchedDocsOf）：search_docs 命中、但没有被引用的文档。
 * 模型没有引用任何原文时（例如 run 31 直接算完就交答案），右栏至少能看到它查过、读过哪些文档。
 */

import type { Attempt, StepEvent } from './timeline'

// 卡片里引文前后各带多少字。前文只带一行左右：卡片收起时只露 3 行，前文带 60 字的话
// 在右栏的宽度下就占掉两行半，高亮的引文被折叠看不见（run 95）
const BEFORE_CHARS = 24
const AFTER_CHARS = 60

/** 引用的这一段在 PDF 里的位置：第几页，占页面宽高的比例 [左, 上, 右, 下] */
export interface Region {
  page: number
  bbox: [number, number, number, number]
}

export interface Citation {
  no: number
  stepNo: number | null // 哪一步引用的；深度调研的来源是整理证据时定的，不属于某一步
  usedIn: string // 卡片上写的出处说明：“第 3 步引用”，或者深度调研里哪几项用了它
  docId: string
  title: string // 给人看的文档名；旧题没有，显示文档编号
  blockId: string
  before: string // 引文前面的原文（可能为空）
  match: string
  after: string
  quote: string // 没整理过的引文，用来在 PDF 的文字层里找
  documentId: number | null // 原文件；旧题、旧版语料没有
  regions: Region[]
}

type Json = Record<string, any>

/** 这次执行里读到过的、属于这一块的原文片段 */
function textsOf(steps: StepEvent[], docId: string, blockId: string): string[] {
  const texts: string[] = []
  for (const step of steps) {
    const data: Json = (step.result.data as Json) ?? {}
    if (data.doc_id !== docId || data.block_id !== blockId) {
      continue
    }
    if (step.tool_name === 'read_section') {
      texts.push(data.text)
    } else if (step.tool_name === 'find_in_block') {
      texts.push(...data.matches.map((m: Json) => m.text))
    }
  }
  return texts
}

const TAG = /<\/?[a-zA-Z][^>]*>/g // <sub>、</sub>、<br/> 等 HTML 标签
const TABLE_RULE = /^\|(?: *:?-+:? *\|)+\n?/gm // 表头下面的 | --- | --- |
const IMAGE = /!\[[^\]]*\]\([^)]*\)/g // markdown 图片：![说明](images/xxx.jpg)

/** 原文里给机器看的标记换成人能读的：标签和表头下的横线去掉，图片换成“〔图片〕” */
export function readable(text: string): string {
  return text.replace(IMAGE, '〔图片〕').replace(TAG, '').replace(TABLE_RULE, '')
}

function withContext(texts: string[], rawMatch: string): Pick<Citation, 'before' | 'match' | 'after'> {
  // 先整理整段原文再截前后文：先截再整理的话，截断处可能留下半个标签（例如 “<su”）
  const match = readable(rawMatch)
  for (const text of texts.map(readable)) {
    const at = text.indexOf(match)
    if (at >= 0) {
      const start = Math.max(0, at - BEFORE_CHARS)
      const end = Math.min(text.length, at + match.length + AFTER_CHARS)
      return {
        before: (start > 0 ? '…' : '') + text.slice(start, at),
        match,
        after: text.slice(at + match.length, end) + (end < text.length ? '…' : ''),
      }
    }
  }
  return { before: '', match, after: '' }
}

export function citationsOf(steps: StepEvent[]): Citation[] {
  const citations: Citation[] = []
  for (const step of steps) {
    if (step.citation_no === null) {
      continue
    }
    const data: Json = step.result.data as Json
    const source = step.result.source as Json | undefined // worker 写库时附上的出处
    citations.push({
      no: step.citation_no,
      stepNo: step.step_no,
      usedIn: `第 ${step.step_no} 步引用`,
      docId: data.doc_id,
      title: source?.name ?? data.doc_id,
      blockId: data.block_id,
      quote: data.matched_text,
      documentId: source?.document_id ?? null,
      regions: source?.regions ?? [],
      ...withContext(textsOf(steps, data.doc_id, data.block_id), data.matched_text),
    })
  }
  return citations
}

/** 深度调研的来源：后端已经编好号、带着前后文，放在最终结果里（src/margin/research/write.py） */
function draftSources(final: Json): Citation[] {
  return final.sources.map((s: Json) => ({
    no: s.no,
    stepNo: null,
    usedIn: final.items
      .filter((item: Json) => item.evidence.some((e: Json) => e.no === s.no))
      .map((item: Json) => item.name)
      .join('、'),
    docId: s.doc_id,
    title: s.source.name ?? s.doc_id,
    blockId: s.block_id,
    before: readable(s.before),
    match: readable(s.match),
    after: readable(s.after),
    quote: s.match,
    documentId: s.source.document_id,
    regions: s.source.regions ?? [],
  }))
}

/** 一次执行的全部来源，普通问答和深度调研都用它 */
export function sourcesOf(attempt: Pick<Attempt, 'steps' | 'final'>): Citation[] {
  return attempt.final?.name === 'research' ? draftSources(attempt.final) : citationsOf(attempt.steps)
}

export interface SearchedDoc {
  docId: string
  rank: number // 在各次 search_docs 里最好的排名（1 最相关）
  read: number // 读过其中几块（read_section 的不同 block_id 数）
}

/** search_docs 命中、但没有被引用的文档，按第一次命中的先后排列 */
export function searchedDocsOf(steps: StepEvent[], citations: Citation[]): SearchedDoc[] {
  const docs = new Map<string, SearchedDoc>()
  for (const step of steps) {
    const data: Json = (step.result.data as Json) ?? {}
    if (step.tool_name !== 'search_docs') {
      continue
    }
    for (const hit of data.results ?? []) {
      const doc = docs.get(hit.doc_id)
      if (doc) {
        doc.rank = Math.min(doc.rank, hit.rank)
      } else {
        docs.set(hit.doc_id, { docId: hit.doc_id, rank: hit.rank, read: 0 })
      }
    }
  }
  const blocks = new Set<string>()
  for (const step of steps) {
    const data: Json = (step.result.data as Json) ?? {}
    const doc = docs.get(data.doc_id)
    const key = `${data.doc_id}/${data.block_id}`
    if (step.tool_name === 'read_section' && doc && !blocks.has(key)) {
      blocks.add(key)
      doc.read += 1
    }
  }
  const cited = new Set(citations.map((c) => c.docId))
  return [...docs.values()].filter((doc) => !cited.has(doc.docId))
}

/** 步骤号 -> 引用编号，给过程区标出“这一步是 [n]” */
export function citeNosOf(citations: Citation[]): Map<number, number> {
  return new Map(citations.flatMap((c) => (c.stepNo === null ? [] : [[c.stepNo, c.no] as const])))
}
