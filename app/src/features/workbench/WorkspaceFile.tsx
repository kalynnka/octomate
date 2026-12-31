import { Fragment, lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState, type RefObject } from 'react'
import { useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { Icon } from '@/components/Icon'
import { CopyButton } from '@/components/CopyButton'
import { FileReferenceLocation } from '@/components/fileReferenceContext'
import { Markdown } from '@/components/Markdown'
import { fetchArtifactConfig } from '@/features/artifacts/api'
import { WorkspaceClient, WorkspaceError, workspacePath, type SearchMatch, type WorkspaceResource } from '@/lib/api/workspace'
import { useWorkbench } from '@/state/workbench'
import { useReview } from './changes/useReview'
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

function sourceTop(root: HTMLElement, line: number) {
  for (const block of root.querySelectorAll<HTMLElement>('[data-source-end]')) {
    if (line <= Number(block.dataset.sourceEnd)) return block.offsetTop + (line - 1 - Number(block.dataset.sourceStart)) * 19
  }
  return root.scrollHeight
}

function sourceRow(root: HTMLElement) {
  let row = 0
  for (const block of root.querySelectorAll<HTMLElement>('[data-source-end]')) {
    if (block.offsetTop > root.scrollTop) break
    row = Math.min(Number(block.dataset.sourceEnd), Number(block.dataset.sourceStart) + Math.floor((root.scrollTop - block.offsetTop) / 19))
  }
  return row
}

function markMatch(code: HTMLElement, match: SearchMatch, from: number) {
  // Syntax highlighting can split one match across several text nodes.
  const prefix = code.textContent.split('\n', match.line - from - 1).reduce((size, row) => size + row.length + 1, 0)
  const nodes = document.createTreeWalker(code, NodeFilter.SHOW_TEXT)
  const range = document.createRange()
  let offset = -prefix
  for (let node = nodes.nextNode(); node; node = nodes.nextNode()) {
    const next = offset + node.textContent!.length
    if (offset <= match.start && match.start < next) range.setStart(node, match.start - offset)
    if (match.end <= next) {
      range.setEnd(node, match.end - offset)
      const mark = document.createElement('mark')
      mark.append(range.extractContents())
      range.insertNode(mark)
      return mark
    }
    offset = next
  }
}

function SourceCode({ text, language, match, from }: { text: string; language: string; match?: SearchMatch; from: number }) {
  const ref = useRef<HTMLPreElement>(null)
  const revealed = useRef<SearchMatch | undefined>(undefined)
  useEffect(() => {
    let active = true
    const element = ref.current!
    const code = element.querySelector('code')!
    code.textContent = text
    void import('@/components/highlight').then(({ highlightCode }) => {
      if (!active) return
      highlightCode(element)
      if (!match) return
      const mark = markMatch(code, match, from)
      if (mark && revealed.current !== match) {
        revealed.current = match
        mark.scrollIntoView({ block: 'nearest', inline: 'center' })
      }
    })
    return () => { active = false }
  }, [text, language, match, from])
  return <pre ref={ref} data-language={language}><code>{text}</code></pre>
}

export function Source({ rows, name, line, match, loadMore, root, onPosition, review }: {
  review?: ReturnType<typeof useReview>
  match?: SearchMatch
  rows: string[]; name: string; line?: number; loadMore?: () => void
  root: RefObject<HTMLDivElement | null>; onPosition?: (line: number) => void
}) {
  const initialLine = useRef(review?.range ? undefined : line)
  const [viewport, setViewport] = useState({ first: 0, height: 600 })
  const count = rows.length
  const nearEnd = viewport.first + viewport.height / 19 >= count - 24
  const first = count <= 300 ? 0 : Math.min(count - 1, Math.max(0, viewport.first - 24))
  const end = count <= 300 ? count : Math.min(count, viewport.first + Math.ceil(viewport.height / 19) + 24)
  const breaks = review ? [...review.inline.file.keys()].sort((a, b) => a - b) : []
  if (breaks.at(-1) !== count) breaks.push(count)
  const language = name.split('.').at(-1)?.toLowerCase() ?? ''
  useEffect(() => {
    const element = root.current!
    const observer = new ResizeObserver(() => setViewport({ first: sourceRow(element), height: element.clientHeight }))
    observer.observe(element)
    observer.observe(element.firstElementChild!)
    return () => observer.disconnect()
  }, [root])
  useEffect(() => {
    const element = root.current!
    const target = initialLine.current
    if (target && (target <= count || line !== target)) {
      element.scrollTop = sourceTop(element, target)
      initialLine.current = undefined
    }
    if (nearEnd || (target && target > count)) loadMore?.()
  }, [count, line, nearEnd, loadMore, root])
  return <div ref={root} className="trk-workbench-source" role="region" aria-label={`${name} source`} tabIndex={0} data-language={language}
    onScroll={event => {
      const top = sourceRow(event.currentTarget)
      const height = event.currentTarget.clientHeight
      setViewport({ first: top, height })
      onPosition?.(line && line > top && line <= top + height / 19 ? line : top + 1)
    }}
    onKeyDown={event => {
      if (event.target instanceof HTMLTextAreaElement || (event.key !== 'Home' && event.key !== 'End')) return
      event.preventDefault()
      event.currentTarget.scrollTop = event.key === 'Home' ? 0 : event.currentTarget.scrollHeight
    }}>
    <div className="trk-workbench-source-lines">
      {breaks.map((stop, index) => {
        const start = breaks[index - 1] ?? 0
        const from = Math.max(start, first)
        const to = Math.min(stop, end)
        const selected = review?.range
        const low = Math.max(selected?.start ?? 1, start + 1)
        const high = Math.min(selected?.end ?? 0, stop)
        return <Fragment key={start}>
          <div className="trk-source-block" data-source-start={start} data-source-end={stop}
            style={{ height: (stop - start) * 19, paddingTop: Math.min(stop - start, from - start) * 19 }}
            onClick={event => {
              if (!onPosition) return
              const rect = event.currentTarget.getBoundingClientRect()
              onPosition(start + Math.floor((event.clientY - rect.top) * (stop - start) / rect.height) + 1)
            }}>
            {line && line > start && line <= stop && <span className="trk-workbench-source-selection" style={{ top: (line - start - 1) * 19 }} aria-hidden="true" />}
            {high >= low && <span className="trk-workbench-source-selection" style={{ top: (low - start - 1) * 19, height: (high - low + 1) * 19 }} aria-hidden="true" />}
            {to > from && <>
              <pre className="trk-workbench-source-gutter">{Array.from({ length: to - from }, (_, i) =>
                <span key={from + i}>{review ? review.gutter('file', from + i + 1) : from + i + 1}</span>)}</pre>
              <SourceCode text={rows.slice(from, to).join('\n')} language={language} from={from}
                match={match && match.line > from && match.line <= to ? match : undefined} />
            </>}
          </div>
          {review?.inline.file.get(stop)}
        </Fragment>
      })}
    </div>
  </div>
}

export function WorkspaceFile({ file, watchFailed }: { file: FileTab; watchFailed: boolean }) {
  const { match } = file
  const [source, setSource] = useState(Boolean(match || file.line || file.review?.note.range))
  const sourceRoot = useRef<HTMLDivElement>(null)
  const [position, setPosition] = useState<number>()
  const [target, setTarget] = useState(match?.line ?? file.line)
  const jump = useCallback((row: number) => {
    setPosition(row)
    setTarget(row)
    sourceRoot.current!.scrollTop = sourceTop(sourceRoot.current!, row)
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
    if (!match || !query.isPending) return
    setSource(true)
    setTarget(match.line)
    setPosition(undefined)
  }, [match, query.isPending])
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
  const details = error ? [
    ['Error', error instanceof WorkspaceError && error.message !== error.code ? `${error.code}: ${error.message}` : error.message],
    ['File', file.path],
    ['Thread', file.threadId],
  ] : []
  const pin = () => useWorkbench.getState().pin(file.id)
  const text = useMemo(() => (markdown || html) && contents?.kind === 'text' && !contents.next && contents.size <= 1024 * 1024
    ? rows.join('\n') : undefined, [markdown, html, contents, rows])
  const lines = rows.length
  const stale = match && !error && contents?.kind === 'text' && (match.line <= lines || !query.hasNextPage)
    && !rows[match.line - 1]?.startsWith(match.preview, match.preview_start)
  const line = match && target === match.line ? (stale || error ? undefined : target)
    : lines && target ? (query.hasNextPage ? target : Math.min(target, lines)) : undefined
  const version = contents && 'mtime' in contents ? [contents.mtime, contents.ctime, contents.size].join('/') : undefined
  const needMore = Boolean(file.review?.note.range && file.review.note.revision === version && file.review.note.range.end > lines && query.hasNextPage && !error)
  const review = useReview(file, contents && version && !error ? {
    source: 'file', path: contents.resource.path, workspacePath: contents.workspacePath, revision: version,
  } : undefined, (_, n) => rows[n - 1], query.isPending || needMore)
  const { fetchNextPage, isFetching } = query
  useEffect(() => {
    if (needMore && !isFetching) void fetchNextPage()
  }, [needMore, isFetching, fetchNextPage])
  useEffect(() => { if (file.review?.note.range) setSource(true) }, [file.review])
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
        href={`${workspacePath(file.threadId)}/preview#${new URLSearchParams({ path: contents.resource.path })}`}
        target="_blank" rel="noopener noreferrer" aria-label="Open HTML preview in new tab">
        <Icon name="externalLink" size={12} />
      </a>}
      {review.button}
      {contents?.workspacePath && <CopyButton hideTitle text={contents.workspacePath} label="Copy file path" />}
      {contents && !error && <Download file={file} resource={contents.resource} />}
      {error && <CopyButton hideTitle text={details.map(row => row.join(': ')).join('\n')} label="Copy file error" />}
      <button type="button" aria-label="Refresh file" disabled={query.isFetching} onClick={() => {
        if (watchFailed) useWorkbench.getState().resumeWorkspace()
        void query.refetch()
      }}>
        <Icon name="refresh" size={12} />
      </button>
    </div>
    {review.panel}
    {stale && <p role="alert" className="trk-tree-notice">This match has changed. Search again to update the results.</p>}
    {error && <div className="trk-workbench-empty trk-workbench-file-failure">
      <p role="alert">{message}</p>
      <details>
        <summary><span className="lt-disclose" aria-hidden="true">›</span>Error details</summary>
        <dl className="trk-workbench-file-error">
          {details.map(([label, value]) => <Fragment key={label}><dt>{label}</dt><dd>{value}</dd></Fragment>)}
        </dl>
      </details>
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
          : <Source review={review} rows={rows} name={file.name} line={line} match={stale || error ? undefined : match} root={sourceRoot} onPosition={setPosition}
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
