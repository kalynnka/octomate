import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Icon } from '@/components/Icon'
import { WorkspaceClient, WorkspaceError, type GitDiff } from '@/lib/api/workspace'
import { useWorkbench } from '@/state/workbench'
import type { FileTab } from '../contents'
import { comparisons, parsePatch } from './review'
import { WorkspaceBreadcrumbs } from '../WorkspaceBreadcrumbs'
import { FileSkeleton } from '../WorkspaceFile'

export function WorkspaceDiff({ file, target }: { file: FileTab; target: GitDiff }) {
  const [context, setContext] = useState<3 | 20>(3)
  const query = useQuery({
    queryKey: ['workspace-review', file.threadId, 'diff', target, context],
    retry: false,
    queryFn: async ({ signal }) => {
      const connection = await WorkspaceClient.connect(file.threadId, signal)
      try { return await connection.diff(target, context, signal) }
      finally { connection.close() }
    },
  })
  const { rows, adds, dels } = useMemo(() => parsePatch(query.data ?? ''), [query.data])
  const error = query.error
  const deleted = rows.some(row => row.kind === 'note' && row.text.startsWith('deleted file mode '))
  const pin = () => useWorkbench.getState().pin(file.id)
  return <div className="trk-workbench-viewer" aria-busy={query.isFetching} onCopyCapture={pin}>
    <div className="trk-workbench-breadcrumb-bar">
      <WorkspaceBreadcrumbs file={file} path={file.path} />
      {target.scope !== 'untracked' && <button type="button" aria-label="Show 20 lines of context" aria-pressed={context === 20}
        onClick={() => { pin(); setContext(context === 3 ? 20 : 3) }}>±{context}</button>}
      {!deleted && <button type="button" aria-label="Open working file" onClick={() => {
        pin()
        useWorkbench.getState().open({ kind: 'file', threadId: file.threadId, name: file.name, path: file.path, id: file.threadId + ':' + file.path })
      }}><Icon name="file" size={12} /></button>}
      <button type="button" aria-label="Refresh diff" disabled={query.isFetching} onClick={() => void query.refetch()}>
        <Icon name="refresh" size={12} />
      </button>
    </div>
    <div className="trk-review-summary">
      <Icon name="fileDiff" size={13} /><strong>{target.scope}</strong><span>{comparisons[target.scope]}</span>
      {(adds > 0 || dels > 0) && !error && <span><b>+{adds}</b> <b>−{dels}</b></span>}
    </div>
    {error ? <p role="alert" className="trk-workbench-empty">
      {error instanceof WorkspaceError && error.code === 'EntryTooLarge'
        ? 'This patch exceeds the review limit. Open the file to inspect its contents.'
        : 'Cannot show this comparison. Refresh changes to check the current Git status. ' + error.message}
    </p> : query.isPending ? <FileSkeleton /> : !rows.length ? <p className="trk-workbench-empty" role="status">No differences remain for this comparison.</p>
      : <div className="trk-review-patch" role="region" aria-label={file.name + ' diff'} tabIndex={0}>
        <div>{rows.map((row, index) => <div key={index} data-line={row.kind}>
          {row.kind !== 'hunk' && row.kind !== 'note' && <>
            <span>{row.before}</span><span>{row.after}</span><b>{row.kind === 'add' ? '+' : row.kind === 'delete' ? '−' : ''}</b>
          </>}
          <code>{row.highlight ? <>{row.highlight[0]}<mark>{row.highlight[1]}</mark>{row.highlight[2]}</> : row.text}</code>
        </div>)}</div>
      </div>}
  </div>
}
