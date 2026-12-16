import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Icon } from '@/components/Icon'
import { Skeleton } from '@/components/Skeleton'
import { WorkspaceClient } from '@/lib/api/workspace'
import { useConsole } from '@/state/console'
import { useWorkbench } from '@/state/workbench'
import { FileIcon } from './FileIcon'
import { WorkspaceSearch, type SearchSnapshot } from './search'

export function WorkspaceSearchPanel({ threadId, actions }: { threadId: string; actions: ReactNode }) {
  const client = useQueryClient()
  const selected = useWorkbench(s => {
    const tab = s.tabs.find(item => item.id === s.activeFile)
    return tab?.kind === 'file' && tab.threadId === threadId ? tab.match : undefined
  })
  const [draft, setDraft] = useState({ query: '', case_sensitive: false, include: '', exclude: '' })
  const [filters, setFilters] = useState(false)
  const [snapshot, setSnapshot] = useState<SearchSnapshot | { status: 'waiting' }>({ status: 'idle' })
  const [search] = useState(() => new WorkspaceSearch(setSnapshot))
  const timer = useRef<number | undefined>(undefined)
  const results = useRef<HTMLDivElement>(null)
  const roots = useQuery({
    queryKey: ['workspace-roots', threadId],
    enabled: !!threadId,
    retry: false,
    queryFn: async ({ signal }) => {
      const client = await WorkspaceClient.connect(threadId, signal)
      try {
        return await client.roots(signal)
      } finally { client.close() }
    },
  })
  const cancel = useCallback(() => {
    clearTimeout(timer.current)
    search.cancel()
  }, [search])
  useEffect(() => cancel, [cancel])

  function run({ query, case_sensitive, include, exclude }: typeof draft) {
    clearTimeout(timer.current)
    void search.start(threadId, { query, case_sensitive,
      include: include.split(',').map(value => value.trim()).filter(Boolean),
      exclude: exclude.split(',').map(value => value.trim()).filter(Boolean),
    })
  }

  function update(patch: Partial<typeof draft>) {
    const next = { ...draft, ...patch }
    setDraft(next)
    cancel()
    if (!next.query) return
    setSnapshot({ status: 'waiting' })
    timer.current = window.setTimeout(() => run(next), 300)
  }

  const busy = snapshot.status === 'waiting' || snapshot.status === 'searching'
  const summary = snapshot.status === 'complete' ? snapshot.summary : null
  const error = roots.error?.message ?? (snapshot.status === 'error' ? snapshot.message : null)
  const unavailable = !threadId || roots.data?.length === 0 || !!roots.error
  const groups = 'groups' in snapshot ? snapshot.groups : null
  function status() {
    if (!threadId) return 'Open a thread to search its workspace.'
    if (unavailable) return 'This thread has no workspace.'
    if (!summary) return draft.query ? 'Press Enter to search again.' : 'Search text across workspace files.'
    if (!summary.matches) return 'No matches.'
    const { matches, files, truncated } = summary
    return `${truncated ? 'Showing first ' : ''}${matches} ${matches === 1 ? 'match' : 'matches'} in ${files} ${files === 1 ? 'file' : 'files'}`
  }

  return <>
    <form role="search" aria-label="Workspace content" onSubmit={event => { event.preventDefault(); run(draft) }}
      onKeyDown={event => {
        if (event.key === 'Escape' && busy) { event.preventDefault(); cancel() }
      }}>
      <div className="trk-workbench-file-filter">
        <label><Icon name="search" size={10} /><input id="trk-search-query" aria-label="Search workspace" placeholder="Find text…"
          value={draft.query} maxLength={256} disabled={unavailable} onChange={event => update({ query: event.target.value })}
          onKeyDown={event => {
            if (event.key === 'ArrowDown' && groups?.size) { event.preventDefault(); results.current?.querySelector('summary')?.focus() }
          }} /></label>
        {actions}
      </div>
      <div className="trk-tree-heading">
        <div className="trk-tree-toolbar trk-search-tools">
          <button type="button" aria-pressed={draft.case_sensitive} aria-label="Match case" title="Match case" disabled={unavailable}
            onClick={() => update({ case_sensitive: !draft.case_sensitive })}>Aa</button>
          <button type="button" aria-expanded={filters} disabled={unavailable} onClick={() => setFilters(!filters)}>
            <span className="lt-disclose" data-open={filters ? '' : undefined} aria-hidden="true">›</span>
            Filters{!filters && (draft.include || draft.exclude) ? ' (on)' : ''}
          </button>
          <button type="submit" disabled={unavailable || !draft.query}>Search</button>
          {busy && <button type="button" onClick={cancel}>Cancel</button>}
        </div>
      </div>
      {filters && <div className="trk-workbench-file-filter trk-search-filters">
        <label>Include<input value={draft.include} placeholder="*.ts, *.tsx" onChange={event => update({ include: event.target.value })} /></label>
        <label>Exclude<input value={draft.exclude} placeholder="build/**, *.test.ts" onChange={event => update({ exclude: event.target.value })} /></label>
      </div>}
    </form>
    <div className="trk-workbench-tree trk-search-results" ref={results}>
      {error ? <p role="alert">{error}</p> : busy ? <Skeleton label="Searching workspace" style={{ margin: '12px' }} /> : <p role="status">
        {status()}
        {!!summary?.oversized && <span>Skipped {summary.oversized} oversized {summary.oversized === 1 ? 'file' : 'files'}.</span>}
      </p>}
      {groups && Array.from(groups, ([path, matches]) => {
        const [, volume, ...parts] = path.split('/')
        const name = parts.pop()!
        const root = roots.data?.find(item => item.path === '/' + volume)
        const directory = [root?.name ?? volume, ...parts].join('/')
        return <details key={path} open>
          <summary title={directory + '/' + name}>
            <span className="lt-disclose" aria-hidden="true">›</span><FileIcon name={name} />
            <strong>{name}</strong><small>{directory}</small><span>{matches.length}</span>
          </summary>
          {matches.map(match => {
            const { line, start, end, preview, preview_start } = match
            return <button type="button" key={line + ':' + start} title={preview}
              aria-label={`${name}, line ${line}, column ${start + 1}: ${preview}`} aria-current={selected === match || undefined}
              onClick={() => {
                void client.resetQueries({ queryKey: ['workspace-file', threadId, path] })
                useWorkbench.getState().open({ kind: 'file', id: `${threadId}:${path}`, threadId, path, name, match })
                if (window.matchMedia('(max-width: 599px), (max-height: 519px) and (max-width: 999px)').matches) useConsole.getState().actions.closeOverlays()
              }}>
              <small>{line}</small><span>{preview.slice(0, start - preview_start)}</span>
              <mark>{preview.slice(start - preview_start, end - preview_start)}</mark>
              <span>{preview.slice(end - preview_start)}</span>
            </button>
          })}
        </details>
      })}
    </div>
    <div className="trk-workbench-sidebar-footer">{summary ? `File size limit · ${summary.max_file_bytes / 1048576} MiB` : 'Workspace text search'}</div>
  </>
}
