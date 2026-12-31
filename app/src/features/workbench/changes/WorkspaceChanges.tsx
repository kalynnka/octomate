import { memo, useCallback, useMemo, useState, type ReactNode } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Fold } from '@/components/Fold'
import { Icon } from '@/components/Icon'
import { chatRows } from '@/features/chat/ledger'
import { toolHeader } from '@/features/chat/trace'
import { WorkspaceClient, WorkspaceError, type GitDiff, type GitFile, type GitUpdate, type GitRepository, type WorkspaceRoot } from '@/lib/api/workspace'
import { useConsole } from '@/state/console'
import type { LedgerItem, RecordedEdit } from '@/lib/api/types'
import { tabPane, threadTabId, useWorkbench } from '@/state/workbench'
import { FileIcon } from '../FileIcon'
import type { FileTab } from '../contents'
import { useChanges } from './useChanges'
import { editTime } from './feedback'
import { comparisons, groupChanges, recordedPatch } from './review'

const labels: Record<string, string> = {
  M: 'Modified', A: 'Added', D: 'Deleted', R: 'Renamed', C: 'Copied', T: 'Type changed', U: 'Conflict', '?': 'Untracked',
}

type ToolCall = Extract<LedgerItem, { kind: 'tool' }>

function openFile(tab: FileTab) {
  useWorkbench.getState().open(tab)
  if (window.matchMedia('(max-width: 599px), (max-height: 519px) and (max-width: 999px)').matches) useConsole.getState().actions.closeOverlays()
}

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

const ActivityFile = memo(function ActivityFile({ id, editId, threadId, file, agentId, time }: {
  id: string; editId: string; threadId: string; file: RecordedEdit['files'][number]; agentId?: string; time: string
}) {
  const { path } = file
  const name = path.split('/').at(-1) || path
  const { patch, status, adds, dels } = useMemo(() => recordedPatch(file), [file])
  const selected = useWorkbench(s => s.shownFile.left === id || s.shownFile.right === id)
  const label = [labels[status], agentId, time].filter(Boolean).join(' · ')
  return <button type="button" title={path} aria-label={labels[status] + ' · ' + name}
    aria-current={selected}
    onClick={() => openFile({ kind: 'file', threadId, path, name, id, diff: { scope: 'activity', editId, patch, time, label } })}
    onDoubleClick={() => useWorkbench.getState().pin(id)}>
    <FileIcon name={name} /><span>{name}</span>
    {status !== 'D' && <span className="trk-review-counts"><b>+{adds}</b><b>−{dels}</b></span>}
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
      <div className="trk-review-edit">
        <EditPrompt uid={item.uid} prompt={prompt} />
        {files.map(file => <ActivityFile key={file.path} editId={edit.id} id={JSON.stringify([threadId, 'activity', edit.id, file.path])}
          threadId={threadId} file={file} agentId={item.agentId} time={time} />)}
      </div>
    </details>
  })
  return <section className="trk-review-group trk-review-activity">
    {groups.some(Boolean) ? groups : <p>{edits.length ? 'No matching edits.' : 'No recorded file edits in this chat.'}</p>}
  </section>
}

function ReviewHeading({ label, count, open, onClick, title, disabled }: {
  label: string; count: number; open: boolean; onClick: () => void; title?: string; disabled?: boolean
}) {
  return <button type="button" className="trk-outline-heading" aria-expanded={open} onClick={onClick} title={title} disabled={disabled}>
    <span className="lt-disclose" data-open={open || undefined} aria-hidden="true">›</span>
    {label}<small>{count}</small>
  </button>
}

const RepositoryChanges = memo(function RepositoryChanges({ root, threadId, repo, filter, activity, setActivity }: {
  root: WorkspaceRoot; threadId: string; repo: GitRepository; filter: string; activity: boolean; setActivity: (open: boolean) => void
}) {
  const selected = useWorkbench(s => s.shownFile)
  const [folded, setFolded] = useState<Record<string, boolean>>({})
  const { repository, files } = repo
  const volume = root.path.slice(1)
  const folder = repository === '.' ? '' : '/' + repository
  const client = useQueryClient()
  const update = useMutation({
    mutationFn: async ({ volume, request }: { volume: string; request: GitUpdate }) => {
      const connection = await WorkspaceClient.connect(threadId)
      try { await connection.updateChanges(volume, request) }
      finally { connection.close() }
    },
    onError: () => { void client.invalidateQueries({ queryKey: ['workspace-review', threadId] }) },
    onSuccess: async (_, { volume, request }) => {
      if (request.action === 'discard') {
        const path = '/' + volume + (request.repository === '.' ? '' : '/' + request.repository) + '/' + request.paths[0]
        void client.invalidateQueries({ queryKey: ['workspace-file', threadId, path] })
      }
      await client.invalidateQueries({ queryKey: ['workspace-review', threadId] })
    },
  })
  const pending = update.isPending && update.variables.volume === volume && update.variables.request.repository === repository
    ? update.variables.request : undefined
  function stageButton(scope: GitDiff['scope'], files: GitFile[], section = false) {
    const staged = scope === 'staged'
    const label = (staged ? 'Unstage ' : 'Stage ') + (section ? `${files.length} ${scope} ${files.length === 1 ? 'file' : 'files'}` : files[0].path)
    return <button type="button" disabled={update.isPending} aria-label={label} title={label} onClick={() => {
      if (scope === 'conflict' && !window.confirm('Mark ' + files[0].path + ' as resolved and stage it?')) return
      update.mutate({ volume, request: { repository, action: staged ? 'unstage' : 'stage', scope, paths: files.map(file => file.path) } })
    }}><Icon name={staged ? 'minus' : 'plus'} size={14} /></button>
  }
  const visible = !filter ? files : files.filter(file => [file.path, file.original].some(path => path?.toLowerCase().includes(filter)))
  const groups = groupChanges(visible, pending)
  const scopes = Object.keys(groups) as GitDiff['scope'][]
  const destinations = scopes.filter(scope => groups[scope].some(file => file.moving))
  const bulk = (pending?.paths.length ?? 0) > 1 || destinations.length > 1
  return <section>
    {update.isError && <p role="alert">Could not {update.variables.request.action} changes. {update.error instanceof WorkspaceError && update.error.code === 'NoPermissions'
      ? 'Check write access and the current file status.' : update.error.message}</p>}
    {!activity && (!files.length ? <p>Working tree clean.</p> : !visible.length ? <p>No matching changes.</p> : null)}
    {scopes.map(scope => {
      if (!groups[scope].length) return null
      const key = root.path + folder + '/' + scope
      const open = !activity && !folded[key]
      const moving = destinations.includes(scope)
      return <section key={scope}>
        <div className="trk-review-row">
          <ReviewHeading label={scope} count={groups[scope].length} title={comparisons[scope]} open={open} onClick={() => {
            setActivity(false)
            setFolded({ ...folded, [key]: open })
          }} />
          {!activity && <div className="trk-review-tools">
            <button type="button" disabled={moving} title={'Open all ' + scope + ' changes'} aria-label={'Open all ' + scope + ' changes'}
              onClick={() => openFile({ kind: 'file', threadId, path: root.path + folder, id: JSON.stringify([threadId, 'section', key]),
                name: scope === 'conflict' ? 'Conflicts' : scope[0].toUpperCase() + scope.slice(1) + ' changes',
                diff: { scope: 'section', group: scope, volume, repository } })}><Icon name="fileDiff" size={13} /></button>
            {scope !== 'conflict' && stageButton(scope, groups[scope], true)}
          </div>}
          {(bulk || !open) && scope === destinations[0] && <span className="lt-scanbar" aria-hidden="true" />}
        </div>
        <Fold open={open}><div className="trk-review-group" inert={!open} aria-hidden={!open}>{groups[scope].map(file => {
          const name = file.path.split('/').at(-1) || file.path
          const path = root.path + folder + '/' + file.path
          const original = scope === 'staged' ? file.original : null
          const code = scope === 'conflict' ? 'U' : file.status[scope === 'unstaged' ? 1 : 0]
          const counts = code !== 'D' && (scope === 'staged' || scope === 'unstaged') ? file[scope] : undefined
          const id = JSON.stringify([threadId, scope, path, original])
          const description = original ? original + ' → ' + file.path : file.path
          const label = scope + ' · ' + labels[code] + ' · ' + description
          const working = file.status[1] !== 'D' && file.status !== 'D '
          const discarding = pending?.action === 'discard' && pending.scope === scope && pending.paths[0] === file.path
          return <div className="trk-review-row" key={id}>
            <button type="button" aria-label={label} title={label} disabled={file.moving} aria-busy={file.moving}
              aria-description={counts && ('binary' in counts ? 'Binary file' : `${counts.additions} additions, ${counts.deletions} deletions`)} aria-current={selected.left === id || selected.right === id}
              onClick={() => openFile({ kind: 'file', threadId, path, name, id, diff: { volume, repository, scope, path: file.path, original } })}
              onDoubleClick={() => useWorkbench.getState().pin(id)}>
              <FileIcon name={name} /><span>{name}</span><small>{original ? '← ' + original : file.path.slice(0, -name.length)}</small>
              {counts && <span className="trk-review-counts">{'binary' in counts ? 'Binary' :
                <><b>+{counts.additions}</b><b>−{counts.deletions}</b></>}</span>}
              <b data-status={code}>{code}</b>
            </button>
            {file.moving ? !bulk && <span className="lt-scanbar" aria-hidden="true" /> : <div className="trk-review-tools">
              {working && <button type="button" title="Open file" aria-label={'Open file ' + file.path}
                onClick={() => openFile({ kind: 'file', threadId, path, name, id: threadId + ':' + path })}><Icon name="file" size={12} /></button>}
              {(scope === 'unstaged' || scope === 'untracked') && <button type="button" disabled={update.isPending} aria-busy={discarding}
                title="Discard changes" aria-label={'Discard changes to ' + file.path} onClick={() => {
                  const prompt = scope === 'untracked' ? 'Permanently delete the untracked file ' + file.path + '?'
                    : 'Discard unstaged changes to ' + file.path + '? The staged version will be kept.'
                  if (window.confirm(prompt + '\nThis cannot be undone.')) update.mutate({ volume, request: { repository, scope, action: 'discard', paths: [file.path] } })
                }}><Icon name={discarding ? 'refresh' : 'discard'} className={discarding ? 'lt-spin' : undefined} size={13} /></button>}
              {stageButton(scope, [file])}
            </div>}
          </div>
        })}</div></Fold>
      </section>
    })}
  </section>
})

export function WorkspaceChanges({ threadId, actions, watchFailed }: { threadId: string; actions: ReactNode; watchFailed: boolean }) {
  const [filter, setFilter] = useState('')
  const [activityFilter, setActivityFilter] = useState('')
  const [activityState, setActivityState] = useState<'closed' | 'open' | 'closing'>('closed')
  const activity = activityState === 'open'
  const setActivity = useCallback((open: boolean) => {
    if (open) setActivityState('open')
    else if (activity) setActivityState(window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'closed' : 'closing')
  }, [activity])
  const [repository, setRepository] = useState<string>()
  const [showRepos, setShowRepos] = useState(true)
  const inChat = useConsole(s => s.selThreadId === threadId)
  const ledger = useConsole(s => s.detail?.ledger)
  const live = useConsole(s => s.live)
  const edits = useMemo(() => {
    let prompt = ''
    const calls = []
    for (const item of chatRows(ledger ?? [], live)) {
      if (item.kind === 'user') prompt = item.text || item.reviews?.map(note => note.comment || note.path).join(' · ') || ''
      if (item.kind === 'tool' && item.action?.kind === 'edit') calls.push({ item, prompt })
    }
    return calls.reverse()
  }, [ledger, live])
  const client = useQueryClient()
  const query = useChanges(threadId)
  const repositories = query.data?.flatMap(({ root, repos }) => (repos ?? []).map(repo => {
    const folder = repo.repository === '.' ? '' : '/' + repo.repository
    return { root, repo, id: root.path + folder, name: root.name + folder }
  })) ?? []
  const current = repositories.find(item => item.id === repository) ?? repositories.find(item => item.repo.files.length) ?? repositories[0]
  const reposOpen = Boolean(current) && !activity && showRepos
  return <>
    <div className="trk-workbench-file-filter">
      <label><Icon name="search" size={10} /><input aria-label={activity ? 'Filter activity' : 'Filter changes'}
        placeholder={activity ? 'Filter activity…' : 'Filter changes…'} value={activity ? activityFilter : filter}
        onChange={event => (activity ? setActivityFilter : setFilter)(event.target.value)} /></label>
      {actions}
    </div>
    <div className="trk-repositories-heading">
      <ReviewHeading label="Repositories" count={repositories.length} open={reposOpen} disabled={!current} onClick={() => {
        setActivity(false)
        setShowRepos(!reposOpen)
      }} />
      <div className="trk-review-tools">
        <button type="button" aria-label="Refresh changes" title="Refresh" aria-busy={query.isFetching} disabled={!threadId || query.isFetching}
          onClick={() => void client.invalidateQueries({ queryKey: ['workspace-review', threadId] })}>
          <Icon name="refresh" size={11} className={query.isFetching ? 'lt-spin' : undefined} />
        </button>
      </div>
    </div>
    <div className="trk-review-list" data-folded={activity || undefined} aria-busy={query.isFetching}>
      {current && <>
        {watchFailed && !activity && !query.error && <p role="alert">Live Git updates stopped. Refresh to check for changes.</p>}
        <Fold open={reposOpen}><div className="trk-review-group trk-review-repos" inert={!reposOpen} aria-hidden={!reposOpen}>
          {repositories.map(({ id, name, repo }) => <button key={id} type="button" aria-pressed={id === current.id}
            title={name + ' · ' + repo.branch} onClick={() => setRepository(id)}>
            <Icon name="git" size={13} /><span>{name}</span><small>{repo.branch}</small>
          </button>)}
        </div></Fold>
        <RepositoryChanges root={current.root} repo={current.repo} threadId={threadId} filter={filter.trim().toLowerCase()}
          activity={activity} setActivity={setActivity} />
      </>}
      {!threadId ? <p>Open a thread to review changes.</p>
        : activity ? null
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
          return null
        })}
    </div>
    {threadId && inChat && <ReviewHeading label="Agent activity" count={edits.length} open={activity} onClick={() => setActivity(!activity)} />}
    <div className="trk-review-history" inert={!activity} aria-hidden={!activity}
      onTransitionEnd={event => {
        if (event.target === event.currentTarget && event.propertyName === 'flex-grow' && !activity) setActivityState('closed')
      }}>
      {activityState !== 'closed' && <>
        <div className="trk-review-list">
          <EditActivity threadId={threadId} edits={edits} filter={activityFilter.trim().toLowerCase()} />
        </div>
        <div className="trk-workbench-sidebar-footer">Loaded chat only · Excludes shell commands</div>
      </>}
    </div>
  </>
}
