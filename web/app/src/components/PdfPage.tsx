/*
 * 引用的原页：点来源卡片上的“查看原页”，在弹出的窗口里显示 PDF 的那一页，并把引文涂亮。
 *
 * 用 pdf.js 自己画，不用浏览器自带的 PDF 阅读器（<iframe src="…pdf#page=147">）：
 * 自带的只能翻到某一页，没法涂亮引文；有的浏览器还会直接下载。
 * pdf.js 有几百 KB，只有点开时才加载（Sources.tsx 里用 lazy 引入这个文件）。
 * 文件按段取（Range 请求，见 api.py 的 document_file）：几十 MB 的年报只下载要看的那几页。
 */

import * as pdfjs from 'pdfjs-dist'
import workerUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?url'
import { useEffect, useRef, useState } from 'react'
import type { Region } from '../citations'
import { locateQuote } from '../pdfText'
import { Icon } from './Icons'

pdfjs.GlobalWorkerOptions.workerSrc = workerUrl

interface Box {
  left: number
  top: number
  width: number
  height: number
}

interface Found {
  pageNo: number
  boxes: Box[]
  exact: boolean // true = 逐字找到；false = 只知道整段的大致位置
}

/** 这一页上引文在哪里：先在文字层里找；找不到就用解析时记下的整段位置 */
async function boxesOf(page: pdfjs.PDFPageProxy, viewport: pdfjs.PageViewport, quote: string,
  region: Region | undefined): Promise<Omit<Found, 'pageNo'>> {
  const content = await page.getTextContent()
  const items = content.items.filter((item) => 'str' in item)
  const { width: pageWidth, height: pageHeight } = page.getViewport({ scale: 1 })
  const hits = locateQuote(items.map((item) => item.str), quote, (item) => {
    if (!region) {
      return true
    }
    const [x, y] = viewport.convertToViewportPoint(items[item].transform[4], items[item].transform[5])
    const [left, top] = [x / viewport.scale / pageWidth, y / viewport.scale / pageHeight]
    const [x0, y0, x1, y1] = region.bbox
    return left >= x0 - 0.02 && left <= x1 + 0.02 && top >= y0 - 0.02 && top <= y1 + 0.02
  })
  if (hits) {
    const boxes = hits.map(({ item, from, to }) => {
      const { str, transform, width } = items[item]
      const [, , c, d, x, y] = pdfjs.Util.transform(viewport.transform, transform) as number[]
      const height = Math.hypot(c, d)
      const perChar = (width * viewport.scale) / str.length
      return { left: x + perChar * from, top: y - height * 0.9, width: perChar * (to - from), height: height * 1.15 }
    })
    return { boxes, exact: true }
  }
  if (!region) {
    return { boxes: [], exact: false }
  }
  const [x0, y0, x1, y1] = region.bbox
  const { width, height } = viewport
  return { boxes: [{ left: x0 * width, top: y0 * height, width: (x1 - x0) * width, height: (y1 - y0) * height }], exact: false }
}

interface Props {
  documentId: number
  title: string
  quote: string
  regions: Region[]
  onClose: () => void
}

export function PdfPage({ documentId, title, quote, regions, onClose }: Props) {
  const dialog = useRef<HTMLDialogElement>(null)
  const canvas = useRef<HTMLCanvasElement>(null)
  const sheet = useRef<HTMLDivElement>(null)
  const [pdf, setPdf] = useState<pdfjs.PDFDocumentProxy>()
  const [pageNo, setPageNo] = useState<number>() // 还没找到引文在哪一页时是空的
  const [found, setFound] = useState<Found>()
  const [error, setError] = useState('')
  const url = `/api/documents/${documentId}/file`

  useEffect(() => {
    dialog.current!.showModal()
  }, [])

  // 打开文件，并从这一段所在的几页里找出引文在哪一页（一张表可以跨好几页）
  useEffect(() => {
    const task = pdfjs.getDocument({
      url,
      // 只取用到的部分，不在后台把整份文件下载完
      disableAutoFetch: true,
      disableStream: true,
      // 没有内嵌字体的中文 PDF 要靠这些文件才能显示（vite.config.ts 把它们放到 /pdfjs 下）
      cMapUrl: '/pdfjs/cmaps/',
      cMapPacked: true,
      standardFontDataUrl: '/pdfjs/standard_fonts/',
      wasmUrl: '/pdfjs/wasm/',
    })
    let current = true
    async function open() {
      const file = await task.promise
      let found = regions[0].page
      for (const { page: no } of regions) {
        const content = await (await file.getPage(no)).getTextContent()
        if (locateQuote(content.items.map((item) => ('str' in item ? item.str : '')), quote)) {
          found = no
          break
        }
      }
      if (current) {
        setPdf(file)
        setPageNo(found)
      }
    }
    open().catch((e: { status?: number }) => current && setError(
      e.status === 404 ? '这份文件已经到期或删除，看不了原页了' : '这份文件暂时打不开，请稍后重试'))
    return () => {
      current = false
      void task.destroy()
    }
  }, [url, regions, quote])

  useEffect(() => {
    if (!pdf || !pageNo) {
      return
    }
    let render: pdfjs.RenderTask | undefined
    let current = true
    async function draw(file: pdfjs.PDFDocumentProxy, no: number) {
      const page = await file.getPage(no)
      const scale = sheet.current!.clientWidth / page.getViewport({ scale: 1 }).width
      const viewport = page.getViewport({ scale })
      const marks = await boxesOf(page, viewport, quote, regions.find((r) => r.page === no))
      if (!current) {
        return
      }
      const el = canvas.current!
      const ratio = window.devicePixelRatio // 高分屏按实际像素画，字才清楚
      el.width = viewport.width * ratio
      el.height = viewport.height * ratio
      render = page.render({ canvas: el, viewport, transform: [ratio, 0, 0, ratio, 0, 0] })
      await render.promise
      setFound({ pageNo: no, ...marks })
    }
    draw(pdf, pageNo).catch((e: Error) => {
      // 翻得快时上一页还没画完就被取消，不算出错
      if (current && e.name !== 'RenderingCancelledException') {
        setError('这一页暂时显示不出来，请稍后重试')
      }
    })
    return () => {
      current = false
      render?.cancel()
    }
  }, [pdf, pageNo, quote, regions])

  const marks = found?.pageNo === pageNo ? found : undefined // 刚翻页时，上一页的标记先不显示

  // 引文涂亮后滚到它那里
  useEffect(() => {
    sheet.current?.querySelector('.pdf-mark')?.scrollIntoView({ block: 'center' })
  }, [marks])

  return (
    <dialog className="pdf" ref={dialog} aria-label={`${title} 原页`} onClose={onClose}
      onClick={(e) => e.target === dialog.current && dialog.current!.close()}>
      <header className="pdf-head">
        <span className="pdf-title">{title}</span>
        {pdf && pageNo && (
          <span className="pdf-nav">
            <button className="icon-btn" type="button" aria-label="上一页" disabled={pageNo <= 1} onClick={() => setPageNo(pageNo - 1)}>
              <Icon name="chev-left" />
            </button>
            <span className="num">{pageNo} / {pdf.numPages}</span>
            <button className="icon-btn" type="button" aria-label="下一页" disabled={pageNo >= pdf.numPages} onClick={() => setPageNo(pageNo + 1)}>
              <Icon name="chev" />
            </button>
          </span>
        )}
        <a className="pdf-link" href={`${url}#page=${pageNo ?? 1}`} target="_blank" rel="noreferrer">新窗口打开</a>
        <button className="icon-btn" type="button" onClick={() => dialog.current!.close()}>关闭</button>
      </header>
      <div className="pdf-body">
        {error && <p className="form-error" role="alert"><Icon name="alert" />{error}</p>}
        {!error && !pageNo && <p className="pdf-hint">正在打开原文件…</p>}
        {marks && marks.boxes.length > 0 && !marks.exact && (
          <p className="pdf-hint">这一页没能逐字对上，标出的是引文所在的大致位置。</p>
        )}
        <div className="pdf-sheet" ref={sheet}>
          <canvas ref={canvas} />
          {marks?.boxes.map((box, i) => (
            <span className={marks.exact ? 'pdf-mark' : 'pdf-mark is-rough'} key={i} style={box} />
          ))}
        </div>
      </div>
    </dialog>
  )
}
