/*
 * 我的文件：上传 PDF、看解析到第几页、拿它提问、删除。
 * 解析在后台做（src/margin/ingest/parser.py），有没做完的就每 3 秒问一次进度。
 */

import { useCallback, useEffect, useState } from 'react'
import { ApiError, deleteDocument, type DocumentInfo, isUsable, listDocuments, uploadDocument } from '../api'
import { Icon } from '../components/Icons'
import { navigate } from '../router'

const POLL_MS = 3000
const MAX_MB = 50

const FAILED: Record<string, string> = {
  scanned: '一半以上的页是扫描的图片，暂不支持',
  too_many_pages: '超过 600 页，不能解析',
  unreadable: '文件损坏，或者需要密码才能打开',
  empty: '没有读到文字',
  timeout: '30 分钟还没解析完，已停止',
}

function statusText(file: DocumentInfo): string {
  if (file.status === 'failed') {
    return FAILED[file.error ?? ''] ?? '解析失败'
  }
  if (file.error === 'service_unavailable' && file.status !== 'embedding') {
    return '解析服务暂时连不上，恢复后自动继续'
  }
  if (file.status === 'pending') {
    return '排队等待解析'
  }
  if (file.status === 'parsing') {
    return file.pages ? `正在解析，${file.parsed_pages} / ${file.pages} 页` : '正在解析'
  }
  return file.status === 'embedding' ? '可以提问了，正在补充语义搜索' : '可以提问'
}

/** “还有 6 天到期”；不到 1 天写小时，免得显示“还有 0 天” */
function timeLeft(iso: string): string {
  const hours = Math.max(1, Math.ceil((new Date(iso).getTime() - Date.now()) / 3_600_000))
  return hours >= 24 ? `${Math.floor(hours / 24)} 天后到期` : `${hours} 小时后到期`
}

export function FilesPage() {
  const [files, setFiles] = useState<DocumentInfo[] | null>(null) // null = 还没取到
  const [uploading, setUploading] = useState(false)
  const [dragging, setDragging] = useState(false)
  const [error, setError] = useState('')

  const reload = useCallback(
    () => listDocuments().then((all) => setFiles(all.filter((d) => d.mine).sort((a, b) => b.id - a.id))),
    [])

  useEffect(() => {
    reload().catch((e) => setError(e instanceof ApiError ? e.message : String(e)))
  }, [reload])

  const working = files?.some((f) => f.status !== 'ready' && f.status !== 'failed') ?? false
  useEffect(() => {
    if (!working) {
      return
    }
    const timer = setInterval(() => void reload().catch(() => {}), POLL_MS) // 这一次没问到，3 秒后再问
    return () => clearInterval(timer)
  }, [working, reload])

  async function upload(file: File) {
    if (file.size > MAX_MB * 1024 * 1024) {
      setError(`文件超过 ${MAX_MB} MB`) // 后端也会拒绝，这里先拦下，不用白等上传
      return
    }
    await act(async () => {
      setUploading(true)
      await uploadDocument(file).finally(() => setUploading(false))
    })
  }

  async function act(action: () => Promise<void>) {
    setError('')
    try {
      await action()
      await reload()
    } catch (e) {
      setError(e instanceof ApiError ? e.message : String(e))
    }
  }

  return (
    <main className="main">
      <div className="thread files">
        <h1 className="empty-title">我的文件</h1>
        <label
          className={dragging ? 'files-drop is-over' : 'files-drop'}
          onDragOver={(e) => {
            e.preventDefault() // 不拦下的话，浏览器会直接打开拖进来的文件
            setDragging(true)
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={(e) => {
            e.preventDefault()
            setDragging(false)
            const file = e.dataTransfer.files[0]
            if (file && !uploading) {
              void upload(file)
            }
          }}
        >
          <input
            type="file"
            accept="application/pdf,.pdf"
            aria-label="上传 PDF"
            disabled={uploading}
            onChange={(e) => {
              const file = e.target.files?.[0]
              e.target.value = '' // 清空，同一个文件改过以后能再选一次
              if (file) {
                void upload(file)
              }
            }}
          />
          <Icon name="up" />
          <span>{uploading ? '正在上传…' : '选一份 PDF，或者拖到这里'}</span>
          <small>每份最多 {MAX_MB} MB、600 页，最多留 20 份，7 天后自动删除</small>
        </label>
        <p className="files-notice">
          拿文件提问时，读到的内容会发给 DeepSeek 的模型接口。删除后，文件和解析出的原文都会清除；
          已经生成的回答和它引用的短句会保留。只有你自己看得到这些文件。
        </p>
        {error && <p className="form-error" role="alert"><Icon name="alert" />{error}</p>}
        {files?.length === 0 && <p className="files-empty">还没有上传过文件。</p>}
        <ul className="files-list">
          {files?.map((file) => (
            <li key={file.id} data-state={file.status}>
              <Icon name="read" />
              <div>
                <b>{file.title}</b>
                <span className={file.status === 'failed' ? 'is-error' : undefined}>{statusText(file)}</span>
                {file.expires_at && <span>{timeLeft(file.expires_at)}</span>}
                {file.status === 'parsing' && file.pages && (
                  <i className="files-bar" style={{ width: `${(file.parsed_pages / file.pages) * 100}%` }} />
                )}
              </div>
              {isUsable(file) && (
                <button className="chip" type="button" onClick={() => navigate(`/?file=${file.id}`)}>
                  拿它提问
                </button>
              )}
              <button
                className="icon-btn"
                type="button"
                aria-label={`删除 ${file.title}`}
                onClick={() =>
                  window.confirm(`删除“${file.title}”？删除后不能恢复。`) && void act(() => deleteDocument(file.id))}
              >
                删除
              </button>
            </li>
          ))}
        </ul>
      </div>
    </main>
  )
}
