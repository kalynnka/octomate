import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type ReactNode } from 'react'
import { skipToken, useQuery, useQueryClient } from '@tanstack/react-query'
import { Icon } from '@/components/Icon'
import type { WorkspaceRoot } from '@/lib/api/workspace'
import { useWorkbench } from '@/state/workbench'
import { FileIcon } from './FileIcon'
import { SidebarOutline } from './SymbolOutline'
import { WorkspaceTree, treeRows, type TreeRow, type TreeSnapshot } from './tree'

const rowHeight = 26

type Picker = { directory: WorkspaceRoot; selected: string; pick: (row: TreeRow) => void }

export function WorkspaceExplorer({ threadId, actions, picker }: { threadId: string; actions?: ReactNode; picker?: Picker }) {
  const queryClient = useQueryClient()
  const cached = useQuery<TreeSnapshot>({ queryKey: ['workspace-tree', threadId], queryFn: skipToken })
  const [tree] = useState(() => new WorkspaceTree(threadId, cached.data, picker?.directory))
  const snapshot = useSyncExternalStore(tree.subscribe, tree.getSnapshot)
  const [refreshing, setRefreshing] = useState(false)
  const [filter, setFilter] = useState('')
  const [selected, setSelected] = useState(picker?.selected ?? '')
  const folder = useWorkbench(s => picker ? null : s.folder)
  const [viewport, setViewport] = useState({ top: 0, height: 600 })
  const container = useRef<HTMLDivElement>(null)
  const id = useId()
  const typed = useRef({ text: '', at: 0 })
  const directory = picker?.directory.path
  const parent = directory && snapshot.status === 'ready' ? snapshot.folders.get(directory) : undefined
  const rows = useMemo(() => treeRows(snapshot, filter, directory), [snapshot, filter, directory])
  const loading = refreshing || snapshot.status === 'loading' || (snapshot.status === 'ready' && snapshot.roots.some(root => {
    const folder = snapshot.folders.get(root.path)
    return folder?.loading && !folder.entries.length
  }))
  const active = Math.max(0, rows.findIndex(row => row.resource.path === selected))
  const start = Math.max(0, Math.floor(viewport.top / rowHeight) - 4)
  const end = Math.min(rows.length, Math.ceil((viewport.top + viewport.height) / rowHeight) + 4)
  useEffect(() => {
    if (!directory && snapshot.status === 'ready') queryClient.setQueryData(['workspace-tree', threadId], snapshot)
  }, [queryClient, threadId, snapshot, directory])
  useEffect(() => {
    // Paint the tree before starting the first workspace connection.
    let frame = requestAnimationFrame(() => {
      frame = requestAnimationFrame(() => void tree.start())
    })
    return () => { cancelAnimationFrame(frame); tree.close() }
  }, [tree])
  useEffect(() => {
    const element = container.current!
    const observer = new ResizeObserver(() => setViewport({ top: element.scrollTop, height: element.clientHeight }))
    observer.observe(element)
    return () => observer.disconnect()
  }, [])

  const focus = useCallback((index: number) => {
    const row = rows[index]
    if (!row) return
    setSelected(row.resource.path)
    const element = container.current!
    const top = index * rowHeight
    if (top < element.scrollTop) element.scrollTop = top
    else if (top + rowHeight > element.scrollTop + element.clientHeight) element.scrollTop = top + rowHeight - element.clientHeight
    setViewport({ top: element.scrollTop, height: element.clientHeight })
  }, [rows])
  const initialSelection = useRef(Boolean(picker))
  useLayoutEffect(() => {
    if (directory) container.current?.focus({ preventScroll: true })
  }, [directory])
  useLayoutEffect(() => {
    if (!initialSelection.current || !rows.length) return
    focus(active)
    initialSelection.current = false
  }, [rows, active, focus])

  const refresh = async () => {
    setRefreshing(true)
    try {
      // Keep the skeleton visible for one entry animation even on a local connection.
      await Promise.all([tree.refresh(), new Promise(resolve => setTimeout(resolve, 140))])
    } finally { setRefreshing(false) }
  }
  const activate = (row: TreeRow) => {
    if (row.type & 2) {
      if (snapshot.status === 'ready' && snapshot.folders.get(row.resource.path)?.expanded) tree.collapse(row.resource.path)
      else tree.expand(row.resource)
      return
    }
    if (picker) return picker.pick(row)
    useWorkbench.getState().open({ kind: 'file', id: `${threadId}:${row.resource.path}`, threadId, path: row.resource.path, name: row.name })
  }

  useEffect(() => {
    if (!folder || folder.threadId !== threadId || snapshot.status !== 'ready') return
    if (filter) { setFilter(''); return }
    for (const [index, row] of rows.entries()) {
      if (!(row.type & 2) || (folder.path !== row.resource.path && !folder.path.startsWith(`${row.resource.path}/`))) continue
      const expanded = snapshot.folders.get(row.resource.path)
      if (!expanded?.expanded) tree.expand(row.resource)
      if (folder.path === row.resource.path || (folder.path + '/').startsWith(row.resource.path + '/.git/')) {
        focus(index)
        container.current?.focus()
        useWorkbench.setState({ folder: null })
        return
      }
      if (!expanded?.expanded || expanded.loading || expanded.error) return
    }
  }, [folder, threadId, snapshot, filter, rows, tree, focus])

  return <>
    {!picker && <div className="trk-workbench-file-filter">
      <label><Icon name="search" size={10} /><input aria-label="Filter loaded files" placeholder="Filter files…" title="Filter files in loaded folders"
        value={filter} disabled={snapshot.status !== 'ready' || !snapshot.roots.length}
        onChange={event => { setFilter(event.target.value); container.current!.scrollTop = 0; setViewport(value => ({ ...value, top: 0 })) }}
        onKeyDown={event => { if (event.key === 'ArrowDown') { event.preventDefault(); container.current?.focus(); focus(0) } }} /></label>
      <div className="trk-workbench-sidebar-actions">
        <button type="button" aria-label="Refresh workspace" disabled={!threadId || refreshing || snapshot.status === 'loading'} onClick={() => void refresh()}>
          <Icon name="refresh" size={12} />
        </button>
        {actions}
      </div>
    </div>}
    <div ref={container} role="tree" aria-label={picker ? 'Breadcrumb files' : 'Workspace files'} tabIndex={0} className="trk-workbench-tree"
      aria-busy={loading} aria-activedescendant={!refreshing && rows.length && active >= start && active < end ? `${id}-${active}` : undefined}
      onScroll={event => setViewport({ top: event.currentTarget.scrollTop, height: event.currentTarget.clientHeight })}
      onKeyDown={event => {
        const row = rows[active]
        if (refreshing || !row) return
        const expanded = snapshot.status === 'ready' && snapshot.folders.get(row.resource.path)?.expanded
        if (['ArrowDown', 'ArrowUp', 'Home', 'End', 'ArrowRight', 'ArrowLeft', 'Enter', ' '].includes(event.key)) event.preventDefault()
        if (event.key === 'ArrowDown') focus(Math.min(rows.length - 1, active + 1))
        else if (event.key === 'ArrowUp') focus(Math.max(0, active - 1))
        else if (event.key === 'Home') focus(0)
        else if (event.key === 'End') focus(rows.length - 1)
        else if (event.key === 'ArrowRight' && row.type & 2) { if (!expanded) tree.expand(row.resource); else if (rows[active + 1]?.parent === row.resource.path) focus(active + 1) }
        else if (event.key === 'ArrowLeft') { if (expanded) tree.collapse(row.resource.path); else focus(rows.findIndex(item => item.resource.path === row.parent)) }
        else if (event.key === 'Enter' || event.key === ' ') activate(row)
        else if (event.key.length === 1 && !event.ctrlKey && !event.metaKey && !event.altKey) {
          typed.current = { text: (Date.now() - typed.current.at < 700 ? typed.current.text : '') + event.key.toLocaleLowerCase(), at: Date.now() }
          const next = [...rows.slice(active + 1), ...rows.slice(0, active + 1)].find(item => item.name.toLocaleLowerCase().startsWith(typed.current.text))
          if (next) focus(rows.indexOf(next))
        }
      }}>
      <div role="none" style={{ height: rows.length * rowHeight, position: 'relative' }}>
        {!refreshing && rows.slice(start, end).map((row, offset) => {
          const index = start + offset
          const cachedFolder = snapshot.status === 'ready' ? snapshot.folders.get(row.resource.path) : undefined
          const folder = cachedFolder?.expanded ? cachedFolder : undefined
          const status = folder?.error ?? folder?.watchError ?? (folder && !folder.loading && !folder.entries.length ? 'Empty folder' : '')
          return <div key={row.resource.path} id={`${id}-${index}`} role="treeitem" aria-label={row.name} aria-description={status || (row.ignored ? 'Ignored by Git' : undefined)}
            aria-level={row.level} aria-posinset={row.position} aria-setsize={row.siblings} aria-selected={active === index}
            aria-expanded={row.type & 2 ? Boolean(folder) : undefined} aria-busy={folder?.loading || undefined}
            className="trk-workbench-tree-row" data-root={!picker && row.level === 1 || undefined} data-error={Boolean(folder?.error || folder?.watchError) || undefined}
            title={picker ? undefined : `${row.resource.path}${status ? ` — ${status}` : ''}`} style={{ top: index * rowHeight, height: rowHeight, paddingLeft: 8 + (row.level - 1) * 14 }}
            onClick={() => { focus(index); container.current?.focus(); activate(row) }}
            onDoubleClick={() => {
              const { activeFile, pin } = useWorkbench.getState()
              if (!(row.type & 2) && activeFile) pin(activeFile)
            }}>
            <span className="lt-disclose" data-open={folder ? '' : undefined} aria-hidden="true">{row.type & 2 ? '›' : ''}</span>
            {row.type & 2 ? <Icon name="folder" size={14} /> : <FileIcon name={row.name} />}
            <span className="trk-workbench-tree-name" data-ignored={row.ignored || undefined}>{row.name}</span>
            {row.type & 64 ? <span title="Symbolic link" aria-label="Symbolic link">↗</span> : null}
            {(picker || row.level > 1) && folder?.loading && !folder.entries.length && <span className="lt-skeleton trk-workbench-folder-skeleton" aria-hidden="true" />}
            {status && <span className="trk-workbench-tree-status">{status}</span>}
          </div>
        })}
      </div>
      {loading ? <div className="trk-workbench-tree-skeleton" role="status" aria-label="Loading workspace files"
        style={refreshing ? { position: 'absolute', top: viewport.top, insetInline: 0 } : undefined}>
        {[48, 62, 44, 68, 52, 38].map((width, index) => <div key={index} style={{ paddingLeft: index === 0 && (refreshing || !rows.length) ? 14 : 28 }} aria-hidden="true">
          <span className="lt-skeleton" /><span className="lt-skeleton" style={{ width: `${width}%` }} />
        </div>)}
      </div> : picker && !rows.length ? <p className="trk-workbench-explorer-status" role={snapshot.status === 'error' || parent?.error ? 'alert' : 'status'}>
        {snapshot.status === 'error' ? snapshot.message : parent?.error ?? 'Empty folder'}
      </p> : !rows.length && <p className="trk-workbench-explorer-status" role={snapshot.status === 'error' ? 'alert' : 'status'}>
        {!threadId ? 'Open a thread to browse its workspace.' : snapshot.status === 'error' ? snapshot.message : !snapshot.roots.length ? 'This thread has no workspace.' : 'No matching loaded files.'}
      </p>}
    </div>
    {!picker && <SidebarOutline files={container} />}
    {!picker && <div className="trk-workbench-sidebar-footer">{filter ? 'Filtering loaded folders' : 'Read-only workspace'}</div>}
  </>
}
