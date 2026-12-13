import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState, type RefObject } from 'react'
import { useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { Icon } from '@/components/Icon'
import { CopyButton } from '@/components/CopyButton'
import { FileReferenceLocation } from '@/components/fileReferenceContext'
import { Markdown } from '@/components/Markdown'
import { fetchArtifactConfig } from '@/features/artifacts/api'
import { WorkspaceClient, WorkspaceError, type WorkspaceResource } from '@/lib/api/workspace'
import { useWorkbench } from '@/state/workbench'
import { WorkspaceBreadcrumbs } from './WorkspaceBreadcrumbs'
import { readBlob, readPreview, type FileTab, type TextCursor } from './contents'

const WorkspaceMedia = lazy(() => import('./WorkspaceMedia'))
const HtmlFilePreview = lazy(() => import('@/features/artifacts/HtmlFilePreview').then(module => ({ default: module.HtmlFilePreview })))

function Download({ file, resource }: { file: FileTab; resource: WorkspaceResource }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const request = useRef<AbortController | null>(null)
  useEffect(() => () => request.current?.abort(), [])
  const download = async () => {
    const controller = new AbortController()
    request.current = controller
    const { signal } = controller
    setError('')
    setBusy(true)
    let client: WorkspaceClient | undefined
    try {
      client = await WorkspaceClient.connect(file.threadId, signal)
      const info = await client.stat(resource, signal)
      if (info.type & 2) throw new Error('This path is a folder.')
      const blob = await readBlob(client, resource, info.size, 'application/octet-stream', signal)
      if (blob.size !== info.size) throw new Error('File size changed during download. Please retry.')
      const link = document.createElement('a')
      link.href = URL.createObjectURL(blob)
      link.download = file.name
      link.click()
      window.setTimeout(() => URL.revokeObjectURL(link.href), 30000)
    } catch (reason) {
      if (!signal.aborted) setError(reason instanceof Error ? reason.message : 'Download failed')
    } finally {
      client?.close()
      setBusy(false)
    }
  }
  return <>
    {error && <span role="alert" title={error}>Download failed · {error}</span>}
    <button type="button" aria-label="Download file" disabled={busy} onClick={() => void download()}>
      {busy ? '…' : <Icon name="download" size={12} />}
    </button>
  </>
}

function Source({ rows, name, line, loadMore, root, onPosition }: {
  rows: string[]; name: string; line?: number; loadMore?: () => void
  root: RefObject<HTMLDivElement | null>; onPosition: (line: number) => void
}) {
  const initialLine = useRef(line)
  const [viewport, setViewport] = useState({ top: 0, height: 600 })
  const count = rows.length
  const nearEnd = viewport.top + viewport.height >= (count - 24) * 19
  const first = count <= 300 ? 0 : Math.min(count - 1, Math.max(0, Math.floor(viewport.top / 19) - 24))
  const end = count <= 300 ? count : Math.min(count, Math.ceil((viewport.top + viewport.height) / 19) + 24)
  const text = rows.slice(first, end).join('\n')
  const language = name.split('.').at(-1)?.toLowerCase() ?? ''
  useEffect(() => {
    const element = root.current!
    const observer = new ResizeObserver(() => setViewport({ top: element.scrollTop, height: element.clientHeight }))
    observer.observe(element)
    return () => observer.disconnect()
  }, [root])
  useEffect(() => {
    const element = root.current!
    const target = initialLine.current
    if (target && (target <= count || line !== target)) {
      element.scrollTop = (target - 1) * 19
      initialLine.current = undefined
    }
    if (nearEnd || (target && target > count)) loadMore?.()
  }, [count, line, nearEnd, loadMore, root])
  useEffect(() => {
    let active = true
    const element = root.current!
    const code = element.querySelector('code')!
    code.textContent = text
    void import('@/components/highlight').then(({ highlightCode }) => { if (active) highlightCode(element) })
    return () => { active = false }
  }, [text, root])
  return <div ref={root} className="trk-workbench-source" role="region" aria-label={`${name} source`} tabIndex={0} data-language={language}
    onScroll={event => {
      const { scrollTop, clientHeight } = event.currentTarget
      setViewport({ top: scrollTop, height: clientHeight })
      const top = Math.floor(scrollTop / 19) + 1
      onPosition(line && line >= top && line < top + clientHeight / 19 ? line : top)
    }}
    onClick={event => {
      const rect = event.currentTarget.firstElementChild!.getBoundingClientRect()
      const row = Math.floor((event.clientY - rect.top) * count / rect.height) + 1
      if (row > 0 && row <= count) onPosition(row)
    }}
    onKeyDown={event => {
      if (event.key !== 'Home' && event.key !== 'End') return
      event.preventDefault()
      event.currentTarget.scrollTop = event.key === 'Home' ? 0 : event.currentTarget.scrollHeight
    }}>
    <div className="trk-workbench-source-lines" style={{ height: count * 19, paddingTop: first * 19, boxSizing: 'border-box' }}>
      {line && line <= count && <span className="trk-workbench-source-selection" style={{ top: (line - 1) * 19 }} aria-hidden="true" />}
      <pre className="trk-workbench-source-gutter" aria-hidden="true">{Array.from({ length: end - first }, (_, index) => first + index + 1).join('\n')}</pre>
      <pre><code>{text}</code></pre>
    </div>
  </div>
}

export function WorkspaceFile({ file }: { file: FileTab }) {
  const [source, setSource] = useState(Boolean(file.line))
  const sourceRoot = useRef<HTMLDivElement>(null)
  const [position, setPosition] = useState<number>()
  const [target, setTarget] = useState(file.line)
  const jump = useCallback((row: number) => {
    setPosition(row)
    setTarget(row)
    sourceRoot.current!.scrollTop = (row - 1) * 19
    sourceRoot.current!.focus({ preventScroll: true })
  }, [])
  const markdown = /\.(?:md|markdown)$/i.test(file.name)
  const query = useInfiniteQuery({
    queryKey: ['workspace-file', file.threadId, file.path, file.reference ?? false, file.base ?? null],
    staleTime: Infinity,
    retry: false,
    initialPageParam: null as TextCursor | null,
    queryFn: ({ pageParam, signal }) => readPreview(file, pageParam, signal),
    getNextPageParam: page => page.kind === 'text' ? page.next : undefined,
  })
  const pages = query.data?.pages
  const contents = pages?.at(-1)
  const rows = useMemo(() => pages?.flatMap(page => page.kind === 'text' ? page.rows : []) ?? [], [pages])
  useEffect(() => {
    if (contents) useWorkbench.getState().resolveFile(file.id, contents.resource.path)
  }, [file.id, contents])
  const html = /\.x?html?$/i.test(file.name)
  const config = useQuery({ queryKey: ['artifact-config'], queryFn: fetchArtifactConfig, staleTime: Infinity, retry: false, enabled: html })
  const messages: Record<string, string> = { NoPermissions: 'This file is outside the authorized workspace or access was denied.',
    EntryNotFound: contents ? 'File deleted. Showing the last loaded contents.' : 'This file no longer exists.', EntryTooLarge: 'The file exceeds the preview limit.',
    Unavailable: 'Couldn’t read this file from the workspace. Select Refresh to try again.', Closed: 'Lost connection to the workspace. Select Refresh to reconnect.' }
  const error = query.error
  const message = error instanceof WorkspaceError ? messages[error.code] ?? error.message : error?.message
  const detail = error ? `${error instanceof WorkspaceError ? error.code : 'Error'}: ${error.message}\nFile: ${file.path}\nThread: ${file.threadId}` : ''
  const pin = () => useWorkbench.getState().pin(file.id)
  const text = useMemo(() => (markdown || html) && contents?.kind === 'text' && !contents.next && contents.size <= 1024 * 1024
    ? rows.join('\n') : undefined, [markdown, html, contents, rows])
  const lines = rows.length
  const line = lines && target ? (query.hasNextPage ? target : Math.min(target, lines)) : undefined
  const path = contents?.resource.path ?? file.resourcePath ?? (!file.reference ? file.path : null)
  return <div className="trk-workbench-viewer" aria-busy={query.isFetching}
    onFocusCapture={() => { if (useWorkbench.getState().activeFile !== file.id) useWorkbench.setState({ activeFile: file.id }) }}
    onCopyCapture={pin} onClickCapture={event => { if (event.target instanceof Element && !event.target.closest('.trk-workbench-breadcrumb') && event.target.closest('button, a, [role="button"]')) pin() }}>
    <div className="trk-workbench-breadcrumb-bar">
      {path ? <WorkspaceBreadcrumbs file={file} path={path} source={contents?.kind === 'text' ? {
        rows, line: Math.min(position ?? line ?? 1, lines), partial: query.hasNextPage, jump,
      } : undefined} /> : <span className="trk-workbench-breadcrumb">{file.name}</span>}
      {text && <button type="button" aria-pressed={!source} onClick={() => setSource(value => !value)}>{source ? 'Preview' : 'Source'}</button>}
      {html && text && contents && !error && config.data?.sandbox_origin && <a
        href={`/threads/${encodeURIComponent(file.threadId)}/workspace/preview#${new URLSearchParams({ path: contents.resource.path })}`}
        target="_blank" rel="noopener noreferrer" aria-label="Open HTML preview in new tab">
        <Icon name="externalLink" size={12} />
      </a>}
      {contents?.workspacePath && <CopyButton hideTitle text={contents.workspacePath} label="Copy file path" />}
      {contents && !error && <Download file={file} resource={contents.resource} />}
      {error && <CopyButton hideTitle text={detail} label="Copy file error" />}
      <button type="button" aria-label="Refresh file" disabled={query.isFetching} onClick={() => void query.refetch()}>
        <Icon name="refresh" size={12} />
      </button>
    </div>
    {error && <div className="trk-workbench-empty trk-workbench-file-failure">
      <p role="alert">{message}</p>
      <details><summary>Error details</summary><pre className="trk-workbench-file-error">{detail}</pre></details>
    </div>}
    {contents ? <>
      <Suspense fallback={<FileSkeleton />}>
        {contents.kind === 'unsupported' ? <p className="trk-workbench-empty" role="alert">{contents.message} Download the file to open it locally.</p>
          : !contents.size ? <p className="trk-workbench-empty" role="status">This file is empty.</p>
          : contents.kind === 'media' ? <div className="trk-file-preview-body"><WorkspaceMedia key={query.dataUpdatedAt} name={file.name} blob={contents.blob} /></div>
          : html && text && !source ? <div className="trk-file-preview-body"><HtmlFilePreview key={query.dataUpdatedAt} name={file.name} html={text} /></div>
          : markdown && text && !source ? <div className="trk-workbench-markdown" role="region" aria-label={`${file.name} preview`} tabIndex={0}>
            <FileReferenceLocation value={{ threadId: file.threadId, directory: contents.resource.path.slice(0, contents.resource.path.lastIndexOf('/')) }}>
              <Markdown text={text} />
            </FileReferenceLocation>
          </div>
          : <Source rows={rows} name={file.name} line={line} root={sourceRoot} onPosition={setPosition}
            loadMore={query.hasNextPage && !query.isFetching && !error ? () => void query.fetchNextPage() : undefined} />}
      </Suspense>
      <div className="trk-workbench-file-footer"><span>{contents.size.toLocaleString()} bytes{lines > 0 && ` · ${lines.toLocaleString()}${query.hasNextPage ? '+' : ''} ${lines === 1 && !query.hasNextPage ? 'line' : 'lines'}`}</span>
        {query.isFetchingNextPage && <span role="status" aria-label="Loading more lines" className="lt-skeleton" style={{ width: 48 }} />}
        <span>{line ? `Ln ${line} · ` : ''}{contents.kind === 'text' ? 'UTF-8 · ' : contents.kind === 'media' ? `${contents.blob.type} · ` : ''}Read only</span></div>
    </> : query.isPending ? <FileSkeleton /> : null}
  </div>
}

export function FileSkeleton() {
  return <div className="trk-workbench-file-skeleton" role="status" aria-label="Loading file">
    {[58, 36, 0, 72, 48, 64, 0, 42, 56, 32].map((width, index) => <div key={index} aria-hidden="true">
      <span className="lt-skeleton" />
      <span className="lt-skeleton" style={{ width: `${width}%`, marginLeft: index === 4 || index === 5 ? 24 : 12 }} />
    </div>)}
  </div>
}
