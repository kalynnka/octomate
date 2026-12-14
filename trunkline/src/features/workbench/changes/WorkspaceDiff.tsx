import { Fragment, useEffect, useMemo, useRef, useState, type CSSProperties } from 'react'
import { skipToken, useQuery } from '@tanstack/react-query'
import { Icon } from '@/components/Icon'
import { WorkspaceClient, WorkspaceError, type GitDiff } from '@/lib/api/workspace'
import { useWorkbench, type GitSection } from '@/state/workbench'
import type { FileTab } from '../contents'
import { FileIcon } from '../FileIcon'
import { comparisons, parsePatch } from './review'
import { WorkspaceBreadcrumbs } from '../WorkspaceBreadcrumbs'
import { useSection } from './useChanges'
import { useReview } from './useReview'
import { FileSkeleton } from '../WorkspaceFile'

export function WorkspaceSection({ file, section }: { file: FileTab; section: GitSection }) {
  const { files, loading, error } = useSection(file.threadId, section)
  if (loading) return <FileSkeleton />
  if (error || !files) return <p role="alert" className="trk-workbench-empty">Cannot load changes for this repository. Refresh changes to retry.</p>
  if (!files.length) return <p role="status" className="trk-workbench-empty">No {section.group} changes remain.</p>
  return <div className="trk-review-section" role="region" aria-label={file.name}>
    {files.map(item => <SectionFile key={item.path} file={file} target={{
      volume: section.volume, repository: section.repository, scope: section.group,
      path: item.path, original: section.group === 'staged' ? item.original : null,
    }} />)}
  </div>
}

function SectionFile({ file, target }: { file: FileTab; target: GitDiff }) {
  const ref = useRef<HTMLDivElement>(null)
  const [ready, setReady] = useState(false)
  useEffect(() => {
    const observer = new IntersectionObserver(([entry]) => {
      if (!entry.isIntersecting) return
      observer.disconnect()
      setReady(true)
    }, { root: ref.current!.parentElement, rootMargin: '300px' })
    observer.observe(ref.current!)
    return () => observer.disconnect()
  }, [])
  const name = target.path.split('/').at(-1)!
  return <div ref={ref}>
    {ready ? <WorkspaceDiff file={{ ...file, name, path: file.path + '/' + target.path }} target={target} />
      : <div className="lt-skeleton" style={{ height: 160 }} />}
  </div>
}

export function WorkspaceDiff({ file, target }: { file: FileTab; target: Exclude<FileTab['diff'], GitSection | undefined> }) {
  const grouped = file.diff?.scope === 'section'
  const [folded, setFolded] = useState(false)
  const requested = file.review?.note.source === 'git' ? file.review.note.context : 3
  const [context, setContext] = useState<3 | 20>(requested)
  useEffect(() => { setContext(requested) }, [file.review, requested])
  const git = target.scope !== 'activity' ? target : null
  const query = useQuery({
    queryKey: ['workspace-review', file.threadId, 'diff', git, context],
    retry: false,
    queryFn: !git ? skipToken : async ({ signal }) => {
      const connection = await WorkspaceClient.connect(file.threadId, signal)
      try { return await connection.diff(git, context, signal) }
      finally { connection.close() }
    },
  })
  const patch = target.scope === 'activity' ? target.patch : query.data ?? ''
  const { rows, adds, dels } = useMemo(() => parsePatch(patch), [patch])
  const error = query.error
  const lines = useMemo(() => {
    const old = new Map<number, string>()
    const next = new Map<number, string>()
    let highest = 0
    for (const row of rows) {
      highest = Math.max(highest, row.before ?? 0, row.after ?? 0)
      if (row.before) old.set(row.before, row.text)
      if (row.after) next.set(row.after, row.text)
    }
    const columns = Number(old.size > 0) + Number(next.size > 0)
    const digits = Math.max(columns === 1 ? 3 : 2, String(highest).length)
    return { old, next, columns, digits }
  }, [rows])
  const review = useReview(file, error || !rows.length ? undefined : target.scope === 'activity'
    ? { source: 'agent', path: file.path, revision: target.editId, time: target.time }
    : { source: 'git', path: file.path, revision: patch.match(/^index (.+)$/m)?.[1] ?? target.scope, git: target, context },
  (side, n) => (side === 'old' ? lines.old : lines.next).get(n), Boolean(git && query.isPending))
  const deleted = rows.some(row => row.kind === 'note' && row.text.startsWith('deleted file mode '))
  const pin = () => useWorkbench.getState().pin(file.id)
  return <div className="trk-workbench-viewer" data-folded={folded || undefined} aria-busy={query.isFetching} onCopyCapture={pin}>
    <div className="trk-workbench-breadcrumb-bar">
      {grouped && git ? <button type="button" className="trk-review-file-heading" aria-expanded={!folded} title={git.path} onClick={() => setFolded(!folded)}>
        <span className="lt-disclose" data-open={!folded || undefined} aria-hidden="true">›</span>
        <FileIcon name={file.name} /><strong>{file.name}</strong><small>{git.path.slice(0, -file.name.length)}</small>
        {(adds > 0 || dels > 0) && !error && <span className="trk-review-counts"><b>+{adds}</b> <b>−{dels}</b></span>}
      </button> : git ? <WorkspaceBreadcrumbs file={file} path={file.path} />
        : <span className="trk-workbench-breadcrumb trk-review-path" title={file.path}><bdi dir="ltr">{file.path}</bdi></span>}
      {!folded && review.button}
      {git && git.scope !== 'untracked' && <button type="button" aria-label="Show 20 lines of context" aria-pressed={context === 20}
        onClick={() => { pin(); setContext(context === 3 ? 20 : 3) }}>±{context}</button>}
      {!deleted && <button type="button" aria-label="Open working file" onClick={() => {
        pin()
        useWorkbench.getState().open({ kind: 'file', threadId: file.threadId, name: file.name, path: file.path, reference: !git, id: file.threadId + ':' + file.path })
      }}><Icon name="file" size={12} /></button>}
      {git && <button type="button" aria-label="Refresh diff" disabled={query.isFetching} onClick={() => void query.refetch()}>
        <Icon name="refresh" size={12} />
      </button>}
    </div>
    {!grouped && <div className="trk-review-summary">
      <Icon name="fileDiff" size={13} /><strong>{target.scope}</strong>
      <span>{target.scope === 'activity' ? target.label : comparisons[target.scope]}</span>
      {(adds > 0 || dels > 0) && !error && <span><b>+{adds}</b> <b>−{dels}</b></span>}
    </div>}
    {review.panel}
    {error ? <p role="alert" className="trk-workbench-empty">
      {error instanceof WorkspaceError && error.code === 'EntryTooLarge'
        ? 'This patch exceeds the review limit. Open the file to inspect its contents.'
        : 'Cannot show this comparison. Refresh changes to check the current Git status. ' + error.message}
    </p> : git && query.isPending ? <FileSkeleton /> : !rows.length ? <p className="trk-workbench-empty" role="status">No differences remain for this comparison.</p>
      : <div className="trk-review-patch" role="region" aria-label={file.name + ' diff'} tabIndex={0}
        style={{ '--review-digits': lines.digits + 'ch', '--review-columns': lines.columns } as CSSProperties}>
        <div>{rows.map((row, index) => <Fragment key={index}>
          <div data-line={row.kind} data-old={row.before} data-new={row.after}>
            {row.kind !== 'hunk' && row.kind !== 'note' && <div className="trk-review-gutter">
              {lines.old.size > 0 && <span>{review.gutter('old', row.before)}</span>}
              {lines.next.size > 0 && <span>{review.gutter('new', row.after)}</span>}
              <b>{row.kind === 'add' ? '+' : row.kind === 'delete' ? '−' : ''}</b>
            </div>}
            <code>{row.highlight ? <>{row.highlight[0]}<mark>{row.highlight[1]}</mark>{row.highlight[2]}</> : row.text}</code>
          </div>
          {row.before && review.inline.old.get(row.before)}
          {row.after && review.inline.new.get(row.after)}
        </Fragment>)}</div>
      </div>}
  </div>
}
