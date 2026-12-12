import { memo, useMemo, useState, type ReactNode } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { BracketTabs } from '@/components/BracketTabs'
import { Icon } from '@/components/Icon'
import { chatRows } from '@/features/chat/ledger'
import { toolHeader } from '@/features/chat/trace'
import { WorkspaceClient, WorkspaceError, type GitDiff, type GitRepository, type WorkspaceRoot } from '@/lib/api/workspace'
import { useConsole } from '@/state/console'
import type { LedgerItem, RecordedEdit } from '@/lib/api/types'
import { tabPane, threadTabId, useWorkbench } from '@/state/workbench'
import { FileIcon } from '../FileIcon'
import { comparisons, groupChanges, recordedPatch } from './review'

const labels: Record<string, string> = {
  M: 'Modified', A: 'Added', D: 'Deleted', R: 'Renamed', C: 'Copied', T: 'Type changed', U: 'Conflict', '?': 'Untracked',
}

type ToolCall = Extract<LedgerItem, { kind: 'tool' }>

const editTime = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit', second: '2-digit' })

function showInChat(uid: string) {
  const { selThreadId, selConversationId, actions } = useConsole.getState()
  const { open, tabs, setSplit } = useWorkbench.getState()
  const thread = tabs.find(tab => tab.id === threadTabId(selThreadId, selConversationId))
  if (thread) {
    open(thread)
    if (tabPane(thread) === 'left' && document.querySelector('.trk-workbench-thread')?.clientWidth === 0) setSplit(false)
  }
  requestAnimationFrame(() => void actions.revealLedgerUid(uid))
}

const ActivityFile = memo(function ActivityFile({ id, threadId, file, agentId, time }: {
  id: string; threadId: string; file: RecordedEdit['files'][number]; agentId?: string; time: string
}) {
  const { path } = file
  const name = path.split('/').at(-1) || path
  const { patch, status, adds, dels } = useMemo(() => recordedPatch(file), [file])
  const selected = useWorkbench(s => s.shownFile.left === id || s.shownFile.right === id)
  const label = [labels[status], agentId, time].filter(Boolean).join(' · ')
  return <button type="button" title={path} aria-label={labels[status] + ' · ' + name}
    aria-current={selected}
    onClick={() => {
      useWorkbench.getState().open({ kind: 'file', threadId, path, name, id, diff: { scope: 'activity', patch, time, label } })
      if (window.matchMedia('(max-width: 599px), (max-height: 519px) and (max-width: 999px)').matches) useConsole.getState().actions.closeOverlays()
    }}
    onDoubleClick={() => useWorkbench.getState().pin(id)}>
    <FileIcon name={name} /><span>{name}</span>
    <span className="trk-review-counts"><b>+{adds}</b><b>−{dels}</b></span>
    <b data-status={status}>{status}</b>
  </button>
})

function EditPrompt({ uid, prompt }: { uid: string; prompt: string }) {
  const [preview, setPreview] = useState<{ above: boolean; height: number } | null>(null)
  function show(button: HTMLButtonElement) {
    const text = button.firstElementChild!
    if (!prompt || text.scrollWidth <= text.clientWidth) return
    const list = button.closest('.trk-review-list')!.getBoundingClientRect()
    const row = button.getBoundingClientRect()
    const above = row.top - list.top
    const below = list.bottom - row.bottom
    setPreview({ above: above > below, height: Math.max(above, below) })
  }
  return <button type="button" className="trk-review-prompt" aria-label={prompt || 'Show edit in chat'} aria-description="Show edit in chat"
    onMouseEnter={event => show(event.currentTarget)} onMouseLeave={() => setPreview(null)}
    onFocus={event => show(event.currentTarget)}
    onBlur={() => setPreview(null)} onKeyDown={event => { if (event.key === 'Escape') setPreview(null) }}
    onClick={() => { setPreview(null); showInChat(uid) }}>
    <span>{prompt || 'Show edit in chat'}</span><Icon name="cornerDownRight" size={11} />
    {preview && <span role="tooltip" ref={node => {
      if (node) node.style.pointerEvents = node.scrollHeight > node.clientHeight ? 'auto' : 'none'
    }} style={{
      [preview.above ? 'bottom' : 'top']: '100%', maxHeight: `calc(${preview.height}px / var(--trk-zoom, 1))`,
    }}>{prompt}</span>}
  </button>
}

function EditActivity({ threadId, edits, filter }: {
  threadId: string; edits: { item: ToolCall; prompt: string }[]; filter: string
}) {
  const groups = edits.map(({ item, prompt }) => {
    const { title, status, color } = toolHeader(item)
    const match = !filter || item.agentId?.toLowerCase().includes(filter) || prompt.toLowerCase().includes(filter)
    const edit = item.edit
    if (!edit) {
      if (!match && !title.toLowerCase().includes(filter)) return null
      return <button key={item.uid} type="button" title={title + ' · Show in chat'} onClick={() => showInChat(item.uid)}>
        <Icon name="fileDiff" size={13} /><span>{item.action?.target}</span><small>{item.agentId}</small>
        <strong style={{ color }}>{status}</strong>
      </button>
    }
    const files = edit.files.filter(file => match || file.path.toLowerCase().includes(filter))
    if (!files.length) return null
    const time = editTime.format(edit.time)
    return <details className="trk-review-group" key={item.uid} open>
      <summary>{time}<small>{files.length} {files.length === 1 ? 'file' : 'files'}</small><span>{item.agentId}</span></summary>
      <EditPrompt uid={item.uid} prompt={prompt} />
      {files.map(file => <ActivityFile key={file.path} id={JSON.stringify([threadId, 'activity', edit.id, file.path])}
        threadId={threadId} file={file} agentId={item.agentId} time={time} />)}
    </details>
  })
  return <section className="trk-review-group trk-review-activity">
    {groups.some(Boolean) ? groups : <p>{edits.length ? 'No matching edits.' : 'No recorded file edits in this chat.'}</p>}
  </section>
}

const RepositoryChanges = memo(function RepositoryChanges({ root, threadId, repo, filter }: {
  root: WorkspaceRoot; threadId: string; repo: GitRepository; filter: string
}) {
  const selected = useWorkbench(s => s.shownFile)
  const { repository, branch, files } = repo
  const volume = root.path.slice(1)
  const folder = repository === '.' ? '' : '/' + repository
  const visible = !filter ? files : files.filter(file => [file.path, file.original].some(path => path?.toLowerCase().includes(filter)))
  const groups = groupChanges(visible)
  return <section>
    <div className="trk-review-repo"><Icon name="gitBranch" size={13} /><strong>{root.name}{folder}</strong><small>{branch}</small></div>
    {!files.length ? <p>Working tree clean.</p> : !visible.length ? <p>No matching changes.</p> : null}
    {(Object.keys(groups) as GitDiff['scope'][]).map(scope => !groups[scope].length ? null :
      <details className="trk-review-group" key={scope} open>
        <summary>{scope} <small>{groups[scope].length}</small><span>{comparisons[scope]}</span></summary>
        {groups[scope].map(file => {
          const name = file.path.split('/').at(-1) || file.path
          const path = root.path + folder + '/' + file.path
          const original = scope === 'staged' ? file.original : null
          const counts = scope === 'staged' || scope === 'unstaged' ? file[scope] : undefined
          const code = scope === 'conflict' ? 'U' : file.status[scope === 'unstaged' ? 1 : 0]
          const id = JSON.stringify([threadId, scope, path, original])
          const description = original ? original + ' → ' + file.path : file.path
          const label = scope + ' · ' + labels[code] + ' · ' + description
          return <button key={id} type="button" aria-label={label} title={label}
            aria-description={counts && ('binary' in counts ? 'Binary file' : `${counts.additions} additions, ${counts.deletions} deletions`)} aria-current={selected.left === id || selected.right === id}
            onClick={() => {
              useWorkbench.getState().open({ kind: 'file', threadId, path, name, id, diff: { volume, repository, scope, path: file.path, original } })
              if (window.matchMedia('(max-width: 599px), (max-height: 519px) and (max-width: 999px)').matches) useConsole.getState().actions.closeOverlays()
            }}
            onDoubleClick={() => useWorkbench.getState().pin(id)}>
            <FileIcon name={name} /><span>{name}</span><small>{original ? '← ' + original : file.path.slice(0, -name.length)}</small>
            <span className="trk-review-counts">{counts && ('binary' in counts ? 'Binary' :
              <><b>+{counts.additions}</b><b>−{counts.deletions}</b></>)}</span>
            <b data-status={code}>{code}</b>
          </button>
        })}
      </details>)}
  </section>
})

export function WorkspaceChanges({ threadId, actions }: { threadId: string; actions: ReactNode }) {
  const [filter, setFilter] = useState('')
  const [activity, setActivity] = useState(false)
  const ledger = useConsole(s => s.detail?.ledger)
  const live = useConsole(s => s.live)
  const edits = useMemo(() => {
    let prompt = ''
    const calls = []
    for (const item of chatRows(ledger ?? [], live)) {
      if (item.kind === 'user') prompt = item.text
      if (item.kind === 'tool' && item.action?.kind === 'edit') calls.push({ item, prompt })
    }
    return calls.reverse()
  }, [ledger, live])
  const client = useQueryClient()
  const query = useQuery({
    queryKey: ['workspace-review', threadId, 'changes'],
    enabled: !!threadId,
    retry: false,
    queryFn: async ({ signal }) => {
      const connection = await WorkspaceClient.connect(threadId, signal)
      try {
        const roots = await connection.roots(signal)
        return await Promise.all(roots.map(async root => {
          try {
            return { root, repos: await connection.changes(root.path.slice(1), signal) }
          } catch (error) {
            if (!(error instanceof WorkspaceError)) throw error
            return { root, error }
          }
        }))
      } finally { connection.close() }
    },
  })
  const total = query.data?.flatMap(item => item.repos ?? []).reduce((sum, repo) => sum + repo.files.length, 0)
  const search = filter.trim().toLowerCase()
  return <>
    <div className="trk-workbench-file-filter">
      <label><Icon name="search" size={10} /><input aria-label="Filter changes" placeholder={activity ? 'Filter activity…' : 'Filter changes…'} value={filter}
        onChange={event => setFilter(event.target.value)} /></label>
      <div className="trk-workbench-sidebar-actions">
        <button type="button" aria-label="Refresh changes" aria-busy={query.isFetching} disabled={!threadId || query.isFetching}
          onClick={() => void client.invalidateQueries({ queryKey: ['workspace-review', threadId] })}>
          <Icon name="refresh" size={12} className={query.isFetching ? 'lt-spin' : undefined} />
        </button>
        {actions}
      </div>
    </div>
    <div className="trk-review-modes" role="group" aria-label="Review source">
      <BracketTabs compact
        tabs={[
          { id: 'git', label: `Git ${total ?? ''}` },
          { id: 'activity', label: `Agent ${threadId && edits.length}` },
        ]}
        current={activity ? 'activity' : 'git'}
        onPick={id => setActivity(id === 'activity')}
      />
    </div>
    <div className="trk-review-list" aria-busy={!activity && query.isFetching}>
      {!threadId ? <p>Open a thread to review changes.</p>
        : activity ? <EditActivity threadId={threadId} edits={edits} filter={search} />
        : query.isPending ? <div className="trk-workbench-tree-skeleton" role="status" aria-label="Scanning changes">
          {[72, 44, 58, 34, 68].map(width => <div key={width}><span className="lt-skeleton" /><span className="lt-skeleton" style={{ width: width + '%' }} /></div>)}
        </div>
        : query.error ? <p role="alert">Could not inspect Git changes. {query.error.message}</p>
        : !query.data?.length ? <p>This thread has no workspace.</p>
        : query.data.map(({ root, repos, error }) => {
          if (error) return <p key={root.path} role="alert">Cannot review {root.name}. {error.code === 'NoPermissions'
            ? 'Repository settings or paths prevent read-only access.' : error.code === 'EntryTooLarge'
              ? 'The change list exceeds the review limit.' : 'Git is unavailable. Refresh to retry.'}</p>
          if (!repos.length) return <p key={root.path}>No Git repository in {root.name} or its immediate folders.</p>
          return repos.map(repo => <RepositoryChanges key={root.path + '/' + repo.repository} root={root} threadId={threadId}
            repo={repo} filter={search} />)
        })}
    </div>
    {activity && <div className="trk-workbench-sidebar-footer">Loaded chat only · Excludes shell commands</div>}
  </>
}
