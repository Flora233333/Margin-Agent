/*
 * 右侧来源：每条引用一张卡片（文档、位置、原文里标出引文）。
 *
 * 简洁风宽屏时，卡片都从最近一次执行的过程区上沿（收起时那个框的上沿）开始，按编号往下排（D24）。
 * 过程区展开是往下长的，上沿不动，所以展开 / 收起过程区时卡片不动。
 * 原来是每张卡片对齐回答里的 [n]：展开过程区时回答被推下去，卡片跟着整栏下移，作者试用后改成现在这样。
 * 执行中和结束后的区别只在滚动（useMarginLayout）：
 *   执行中  卡片轨道是 sticky：先跟着页面一起往上走，到达右栏标题下方就停住（.panel-body.is-live）。
 *           页面一直在往下滚、过程区一直在变长，卡片不停住的话会滚出屏幕，执行中就看不到新来的证据；
 *   结束后  轨道就在页面里，跟着正文一起滚动。交卷后（撰写回答期间）已经算“结束后”（RunPage 的 live）。
 * 窄屏（≤1180px）时 CSS 把卡片变回普通列表，这里清掉 top。
 * 执行中每出现一张新卡片，从过程区里引用它的那一步画一条线过去，1.5 秒后收回（useAnnounce），表示“这条证据从这里来”。
 * 结束后鼠标停在回答里的 [n] 或卡片上，两边一起高亮，并从 [n] 画一条线到卡片（useLinkLine）。
 * 卡片下面是“检索命中的其他文档”（OtherDocs），可折叠，排在所有卡片之后；没有引用时右栏至少有它。
 * 整栏可以收起成一条竖排的“来源 n”标签（.app.is-sources-closed，列宽过渡见 base.css / clean.css），正文回到居中。
 * 深度调研（research）：调研框在卡片上面，下面常有几十张卡片，比初稿长得多。整栏改成固定在屏幕上、自己滚动
 * （.panel-body.is-research），点初稿里的 [n] 时只滚右栏，读到哪儿不会丢。
 * 算法来自设计稿 web/design/demo.js 第 4 部分。
 */

import { lazy, type ReactNode, type RefObject, Suspense, useEffect, useLayoutEffect, useRef, useState } from 'react'
import type { Citation, SearchedDoc } from '../citations'
import { Icon } from './Icons'

// pdf.js 很大，点开“查看原页”时才加载
const PdfPage = lazy(() => import('./PdfPage').then((m) => ({ default: m.PdfPage })))

const GAP = 16 // 两张卡片之间至少隔开的距离
const WIDE = '(min-width: 1181px)' // 与 clean.css 的窄屏断点一致

/** 元素此刻是否看得见：不在收起的过程区里，并且有尺寸 */
function isShown(el: Element): boolean {
  return !el.closest('.work:not(.is-open) .work-body-wrap') && el.getClientRects().length > 0
}

/** 结束后卡片从这里排起：右栏正在显示的那一轮（.is-shown，默认是最后一轮）最近一次执行的过程区 */
function startOf(): Element | null {
  return [...document.querySelectorAll('.round.is-shown .attempt .work')].at(-1) ?? null
}

/** 回答里的 [n]（悬停连线的起点）；撰写失败、旧题时是依据列表里的编号 */
function anchorOf(no: string): Element | null {
  const el = document.querySelector(`.round.is-shown .answer .cite[data-src="${no}"]`)
  return el && isShown(el) ? el : null
}

/*
 * 下面两个函数算“动画播完以后”的位置和高度。
 * 过程区展开 / 收起、原文展开都要播 0.5 秒动画；如果每一帧按当时量到的位置去追，目标一直在变，
 * 卡片会一顿一顿地落在后面（逐帧截图里晚了约 250ms）。所以动画一开始就算出终点，卡片直接滑过去，和内容同时到达。
 */

/** 锚点上方各个过程区还要变化的高度之和（展开为正，收起为负，静止时为 0）。
 *  锚点是最近一次的过程区：它自己展开不算（往下长），重新生成过的题，上面更早的过程区展开会把它推下去 */
function workShift(anchor: Element): number {
  let shift = 0
  for (const wrap of document.querySelectorAll('.work-body-wrap')) {
    if (wrap.compareDocumentPosition(anchor) & Node.DOCUMENT_POSITION_FOLLOWING) {
      const open = wrap.closest('.work')!.classList.contains('is-open')
      const finalHeight = open ? wrap.firstElementChild!.scrollHeight : 0
      shift += finalHeight - wrap.getBoundingClientRect().height
    }
  }
  return shift
}

/** 一张卡片动画播完后的高度：内容的完整高度，原文区换成最终高度（展开 = 全文，收起 = 3 行） */
function finalItemHeight(item: HTMLElement): number {
  if (item.classList.contains('group')) {
    return item.offsetHeight // “其他文档”排在最后，下面没有别的卡片要让位，用当前高度即可
  }
  let height = item.querySelector('.reveal-inner')!.scrollHeight
  const text = item.querySelector<HTMLElement>('.source-text')!
  const threeLines = parseFloat(getComputedStyle(text).fontSize) * 1.7 * 3 // 与 base.css 的 max-height 一致
  const finalText = text.closest('.is-expanded') ? text.scrollHeight : Math.min(text.scrollHeight, threeLines)
  height += finalText - text.getBoundingClientRect().height
  return height
}

function useMarginLayout(thread: RefObject<HTMLElement | null>,
  attemptId: number | undefined, count: number, hasGroup: boolean, live: boolean, pinned: boolean) {
  const track = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    const trackEl = track.current!
    const body = trackEl.parentElement! // .panel-body
    // 轨道前面一个不吸顶的空元素：量“轨道本来在哪里”。执行中轨道吸顶，它自己的位置会随滚动变化
    const mark = trackEl.previousElementSibling!
    const items = [...trackEl.querySelectorAll<HTMLElement>('.margin-item')]

    /*
     * 切换“执行中 / 结束后”时，整栏从吸顶的位置回到页面里的位置，轨道一下子跳到别处。
     * 先记下每张卡片此刻在屏幕上的位置，切换后把它们原地放回那里（不播过渡），再滑向新位置——
     * 这个技巧叫 FLIP（First 记下起点、Last 算终点、Invert 放回起点、Play 播放）。
     */
    function switchMode() {
      const before = items.map((item) => item.getBoundingClientRect().top)
      body.classList.toggle('is-live', live)
      const trackTop = trackEl.getBoundingClientRect().top
      items.forEach((item, i) => {
        item.classList.add('is-placing')
        item.style.top = `${before[i] - trackTop}px`
      })
      void trackEl.offsetWidth // 强制浏览器先应用上面的位置，再恢复过渡
      items.forEach((item) => item.classList.remove('is-placing'))
    }

    function layout() {
      if (!matchMedia(WIDE).matches) {
        body.classList.remove('is-live')
        items.forEach((item) => (item.style.top = ''))
        Object.assign(trackEl.style, { height: '', top: '', maxHeight: '' })
        return
      }
      if (body.classList.contains('is-live') !== live) {
        switchMode()
      }
      // 起点：最近一次过程区的上沿，换算成轨道里的位置（lead）。卡片按 DOM 顺序（编号顺序，“其他文档”在最后）往下排
      const start = pinned ? null : startOf() // 整栏自己滚动时，从轨道顶部排起
      const lead = start ? Math.max(0, start.getBoundingClientRect().top - mark.getBoundingClientRect().top + workShift(start)) : 0
      let floor = lead
      for (const item of items) {
        const top = floor
        if (!item.dataset.placed) {
          // 第一次出现：直接放到位（暂时关掉 top 的过渡），不从轨道顶部滑下来
          item.classList.add('is-placing')
          item.style.top = `${top}px`
          void item.offsetWidth
          item.classList.remove('is-placing')
          item.dataset.placed = '1'
        } else {
          item.style.top = `${top}px`
        }
        floor = top + finalItemHeight(item) + GAP
      }
      trackEl.style.height = `${floor}px` // 卡片都是绝对定位，不占高度，要自己把轨道撑开
      if (live) {
        // 吸顶位置 = 标题高度 - lead：轨道顶部可以滚到屏幕上方 lead 那么多，正好让第一张卡片停在标题下面。
        // 能看到的卡片区域是一屏减去标题；卡片多了在轨道里自己滚动
        const head = body.querySelector<HTMLElement>('.panel-head')!.offsetHeight
        trackEl.style.top = `${head - lead}px`
        trackEl.style.maxHeight = `calc(100vh - ${head - lead}px)`
      } else {
        trackEl.style.top = ''
        trackEl.style.maxHeight = ''
      }
    }

    // 同一帧里多次触发只算一次
    let frame = 0
    const schedule = () => {
      cancelAnimationFrame(frame)
      frame = requestAnimationFrame(layout)
    }
    // 正文（过程区展开收起、逐字输出、回答出现）或卡片自己（展开原文）高度变了，都要重新对齐。
    // 盯的是正文的各个子块，不是正文整体：轨道被撑高后整页一起变高，正文被拉伸，它自己的高度就不再变化了。
    // 重新生成会在正文里加一块新的，所以再用 MutationObserver 盯住“子元素增加”
    const threadEl = thread.current!
    const watcher = new ResizeObserver(schedule)
    const watchChildren = () => [...threadEl.children].forEach((child) => watcher.observe(child))
    const added = new MutationObserver(() => {
      watchChildren()
      schedule()
    })
    watchChildren()
    items.forEach((item) => watcher.observe(item))
    added.observe(threadEl, { childList: true })
    // 过程区展开 / 收起的那一刻（类名变化）就要算终点，不等它的高度开始变
    const toggled = new MutationObserver(schedule)
    toggled.observe(threadEl, { subtree: true, attributes: true, attributeFilter: ['class'] })
    window.addEventListener('resize', schedule)
    // 新卡片的首帧就要在正确位置，避免它先以 top: 0 出现、下一帧再跳过去。
    layout()
    return () => {
      cancelAnimationFrame(frame)
      watcher.disconnect()
      added.disconnect()
      toggled.disconnect()
      window.removeEventListener('resize', schedule)
    }
  }, [thread, attemptId, count, hasGroup, live, pinned])
  return track
}

const ANNOUNCE_DELAY = 550 // 等卡片入场动画（0.5 秒）基本播完再画线，线的终点才是卡片的最终位置
const ANNOUNCE_MS = 1500 // 线停留多久后收回

/**
 * 画一条连线：起点是 from 那一行、所在正文块（回答或过程区）的右边缘——线只穿过空白，不像删除线一样压在文字上；
 * 终点是卡片左上。线画在 .app 的内容坐标里（.app 是滚动容器），用户这时滚动页面，线跟着内容走。
 * pathLength=1 + stroke-dashoffset 从 1 过渡到 0，线像被画出来（clean.css 的 .connector）。
 */
function drawConnector(line: SVGPathElement, from: Element, card: Element) {
  const app = document.querySelector('.app')!
  const base = app.getBoundingClientRect()
  const a = from.getBoundingClientRect()
  const b = card.getBoundingClientRect()
  const x1 = from.closest('.answer, .work')!.getBoundingClientRect().right - base.left + 12
  const y1 = a.top + a.height / 2 - base.top + app.scrollTop
  const x2 = b.left - base.left - 4
  const y2 = b.top + 18 - base.top + app.scrollTop
  const mid = (x1 + x2) / 2
  // 先在“无过渡”状态下把线收回到长度 0，再恢复过渡画出；否则上一条线还没收完时，新线会整条直接出现
  line.style.transition = 'none'
  line.classList.remove('is-on')
  line.setAttribute('d', `M${x1} ${y1} C${mid} ${y1}, ${mid} ${y2}, ${x2} ${y2}`)
  void line.getBoundingClientRect()
  line.style.transition = ''
  line.classList.add('is-on')
}

/**
 * 执行中新卡片出现时，从过程区里“引用”那一步的标题行画一条线过去，1.5 秒后收回，表示“这条证据从这里来”。
 * 只给实时出现的卡片画：执行中刷新页面时，历史事件一下子补发完，卡片数从 0 涨上去，
 * 那些不算“新出现”（那时引用那一步多半已经滚出屏幕，线会从屏幕上方斜着画下来）。
 * caughtUp（服务端补发完历史的标记）变成 true 的那一次只记下当时的卡片数，之后增加的才画。
 */
function useAnnounce(path: RefObject<SVGPathElement | null>, attemptId: number | undefined,
  count: number, live: boolean, caughtUp: boolean) {
  const seen = useRef({ attemptId, count })
  const ready = useRef(false)
  useEffect(() => {
    const before = seen.current.attemptId === attemptId ? seen.current.count : 0
    seen.current = { attemptId, count }
    const baseline = !ready.current // 追上之后的第一次：可能和最后一批历史事件同一次渲染，当成起点不画
    ready.current = caughtUp
    if (!caughtUp || baseline || !live || count <= before || !matchMedia(WIDE).matches) {
      return
    }
    const line = path.current!
    const no = String(count) // 编号按出现顺序，最新的卡片就是编号最大的那张
    const draw = setTimeout(() => {
      const step = document.querySelector(`.step[data-cite="${no}"]`)
      const card = document.querySelector(`.source[data-src="${no}"]`)
      if (!step || !isShown(step) || !card) {
        return // 用户把过程区收起来了：起点看不见，就不画
      }
      drawConnector(line, step.querySelector('.step-row') ?? step, card)
    }, ANNOUNCE_DELAY)
    const hide = setTimeout(() => line.classList.remove('is-on'), ANNOUNCE_DELAY + ANNOUNCE_MS)
    return () => {
      // 1.5 秒内又来了新卡片、或执行结束：收回这条线，由下一次重新画
      clearTimeout(draw)
      clearTimeout(hide)
      line.classList.remove('is-on')
    }
  }, [path, attemptId, count, live, caughtUp])
}

/**
 * 结束后鼠标停在回答里的 [n] 或右侧卡片上：从这个 [n] 画一条线到对应卡片，移开就收回（设计稿的 showConnector）。
 * 卡片已经和 [n] 对齐在同一高度，线大多是一小段横线；同一个编号在回答里出现多次时，从第一处画。
 */
function useLinkLine(path: RefObject<SVGPathElement | null>, linked: number | null, live: boolean) {
  useEffect(() => {
    if (live || linked === null || !matchMedia(WIDE).matches) {
      return
    }
    const cite = anchorOf(String(linked))
    const card = document.querySelector(`.source[data-src="${linked}"]`)
    if (!cite || !card || !isShown(card)) {
      return // 整栏收起时卡片看不见，不画
    }
    const panel = card.closest('.panel-body')!.getBoundingClientRect()
    const { top } = card.getBoundingClientRect()
    if (top < panel.top || top > panel.bottom) {
      return // 右栏自己滚动时，这张卡片滚到了外面
    }
    const line = path.current!
    drawConnector(line, cite, card)
    return () => line.classList.remove('is-on')
  }, [path, linked, live])
}

/** 检索命中、但没有被引用的文档：读过的标“读过 n 块”，没读过的标检索排名 */
function OtherDocs({ docs }: { docs: SearchedDoc[] }) {
  const [open, setOpen] = useState(true)
  return (
    <section className="margin-item group">
      <div className="reveal-inner">
        <button className="group-head" type="button" aria-expanded={open} onClick={() => setOpen(!open)}>
          检索命中的其他文档 <span className="num">{docs.length}</span>
          <Icon name="chev" />
        </button>
        <div className={open ? 'collapsible' : 'collapsible is-closed'}>
          <div>
            <ul className="also">
              {docs.map((doc) => (
                <li key={doc.docId}>
                  <span>{doc.docId}</span>
                  <span className="num">{doc.read > 0 ? `读过 ${doc.read} 块` : `#${doc.rank}`}</span>
                </li>
              ))}
            </ul>
          </div>
        </div>
      </div>
    </section>
  )
}

interface CardProps {
  citation: Citation
  linked: boolean
  flash: number // 每次点 [n] 加 1，卡片据此闪一下并展开
  onHover: (no: number | null) => void
  onOpen: () => void
}

function SourceCard({ citation, linked, flash, onHover, onOpen }: CardProps) {
  // 用户最后一次手动展开 / 收起，以及当时的 flash 值。之后又点了 [n]（flash 变大）就展开，否则按用户的来
  const [toggled, setToggled] = useState({ open: false, flash: 0 })
  const expanded = flash > toggled.flash || toggled.open
  const card = useRef<HTMLElement>(null)
  const text = useRef<HTMLDivElement>(null)

  // 原文展开的目标高度 = 原文实际高度（scrollHeight）。CSS 的 max-height 过渡需要具体的数，
  // 写一个“足够大”的值（之前是 40em）的话，短原文会在动画开头几十毫秒内就展开完，看起来是跳的
  useLayoutEffect(() => {
    const el = text.current!
    el.style.maxHeight = expanded ? `${el.scrollHeight}px` : ''
  }, [expanded])

  useEffect(() => {
    if (flash === 0) {
      return
    }
    // 重新触发 CSS 动画：先去掉类，强制浏览器读一次布局，再加回去
    const el = card.current!
    el.classList.remove('is-flash')
    void el.offsetWidth
    el.classList.add('is-flash')
    el.scrollIntoView({ block: 'nearest', behavior: 'smooth' })
  }, [flash])

  const classes = ['source', expanded && 'is-expanded', linked && 'is-linked'].filter(Boolean).join(' ')
  return (
    <article
      ref={card}
      className={classes}
      id={`src-${citation.no}`}
      data-src={citation.no}
      onMouseEnter={() => onHover(citation.no)}
      onMouseLeave={() => onHover(null)}
    >
      <button className="source-head" type="button" aria-expanded={expanded} onClick={() => setToggled({ open: !expanded, flash })}>
        <span className="source-no">{citation.no}</span>
        <span className="source-doc">{citation.title}</span>
        <Icon name="chev" className="source-chev" />
      </button>
      <div className="source-loc">
        {citation.regions.length > 0 ? pagesOf(citation) : citation.blockId} · {citation.usedIn}
      </div>
      {/* 收起时只露 3 行（base.css 的 max-height），展开时的高度由上面的 effect 量出来 */}
      <div className="source-text" ref={text}>
        <p className="source-line">
          {/* 收起时只有 3 行：引用的是表格里的一行时不显示前面的表头，不然看不到这一行 */}
          {(expanded || !citation.match.startsWith('|')) && citation.before}
          <mark>{citation.match}</mark>
          {citation.after}
        </p>
      </div>
      {citation.regions.length > 0 && (
        <button className="source-open" type="button" onClick={onOpen}>
          查看原页
        </button>
      )}
    </article>
  )
}

/** 例如“第 147 页”“第 147–148 页” */
function pagesOf(citation: Citation): string {
  const first = citation.regions[0].page
  const last = citation.regions.at(-1)!.page
  return first === last ? `第 ${first} 页` : `第 ${first}–${last} 页`
}

interface Props {
  research: ReactNode // 深度调研的调研框（ResearchPanel）；普通问答为空
  attemptId: number | undefined
  citations: Citation[]
  others: SearchedDoc[]
  live: boolean // 最近一次执行还没结束
  // 还没有可显示的执行（刚打开，或者已结束的题补发还没到齐，见 RunPage）：不说“没有引用原文”，还不知道
  waiting: boolean
  caughtUp: boolean // 事件流已补发完历史（useRunStream）
  thread: RefObject<HTMLElement | null>
  linked: number | null
  flash: { no: number; count: number }
  onHover: (no: number | null) => void
}

export function Sources({ research, attemptId, citations, others, live, waiting, caughtUp, thread, linked, flash, onHover }: Props) {
  const line = useRef<SVGPathElement>(null)
  const [closed, setClosed] = useState(false)
  const [opened, setOpened] = useState<Citation | null>(null) // 正在看哪条引用的原页
  // 收起状态是整个三栏布局的类（.app 在 App.tsx 里），这里直接加在 .app 上；离开这道题（组件卸载）时去掉
  useEffect(() => {
    const app = document.querySelector('.app')!
    app.classList.toggle('is-sources-closed', closed)
    return () => app.classList.remove('is-sources-closed')
  }, [closed])
  const track = useMarginLayout(thread, attemptId, citations.length, others.length > 0, live && !research, !!research)
  useAnnounce(line, attemptId, citations.length, live, caughtUp)
  useLinkLine(line, linked, live)
  return (
    <>
      <aside className="side-panel" aria-label="来源">
        <button className="panel-tab" type="button" aria-label="展开来源" onClick={() => setClosed(false)}>
          <Icon name="chev-left" />
          {research && '深度调研 · '}来源 <span className="num">{citations.length}</span>
        </button>
        {/* is-live 类由 useMarginLayout 切换（要和卡片位置的调整在同一时刻发生），这里不写 */}
        <div className={research ? 'panel-body is-research' : 'panel-body'}>
          <div className="panel-head">
            <h2 className="panel-title">
              {research ? '深度调研' : <>来源 <span className="num">{citations.length}</span></>}
            </h2>
            <button className="icon-btn panel-toggle" type="button" aria-expanded={!closed} onClick={() => setClosed(true)}>
              <Icon name="panel" />
              收起
            </button>
          </div>
          {research}
          {research && citations.length > 0 && (
            <h2 className="panel-title is-sources">来源 <span className="num">{citations.length}</span></h2>
          )}
          {/* 放在轨道外面：轨道里的卡片绝对定位、从顶部排起，放在里面会和“其他文档”叠在一起 */}
          {citations.length === 0 && !waiting && !research && (
            <p className="sources-empty">{live ? '模型引用原文后，来源会出现在这里。' : '这次执行没有引用原文。'}</p>
          )}
          <div className="margin-track-mark" />
          <div className="margin-track" ref={track}>
            {citations.map((c) => (
              <div className="reveal margin-item" key={`${attemptId}:${c.no}`} data-src={c.no}>
                <div className="reveal-inner">
                  <SourceCard
                    citation={c}
                    linked={linked === c.no}
                    flash={flash.no === c.no ? flash.count : 0}
                    onHover={onHover}
                    onOpen={() => setOpened(c)}
                  />
                </div>
              </div>
            ))}
            {others.length > 0 && <OtherDocs key={attemptId} docs={others} />}
          </div>
        </div>
      </aside>
      {/* 连线画在整个 .app 上（绝对定位，跨过正文和右栏），只在简洁风宽屏显示 */}
      <svg className="connector" aria-hidden="true">
        <path pathLength={1} ref={line} />
      </svg>
      {opened && (
        <Suspense>
          <PdfPage
            documentId={opened.documentId!}
            title={opened.title}
            quote={opened.quote}
            regions={opened.regions}
            onClose={() => setOpened(null)}
          />
        </Suspense>
      )}
    </>
  )
}
