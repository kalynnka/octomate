import { Component, createRef, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { useMutation } from '@tanstack/react-query'
import { Disclose, Fold } from '@/components/Fold'
import { Icon } from '@/components/Icon'
import { Skeleton } from '@/components/Skeleton'
import { ThreadActivity } from '@/components/ThreadActivity'
import { TextSwap } from '@/components/TextSwap'
import { ellipsis, label } from '@/components/text'
import { refusalText } from '@/lib/api/auth'
import { archiveThread } from '@/lib/api/client'
import type { ApiProjectInfo } from '@/lib/api/events'
import { useManagedProjects, useNestedSessions, useThreads, useThreadSummary } from '@/lib/api/hooks'
import type { NestedSession, ThreadSummary } from '@/lib/api/types'
import { useRailDrag } from '@/lib/useRailDrag'
import { useAuth } from '@/state/auth'
import { toggleSidebarIds, useConsole } from '@/state/console'
import { refreshArchivedThreads } from '@/state/threads'
import { threadTabId, useWorkbench } from '@/state/workbench'
import { observeActivity, useActivity, type Activity } from '@/state/activity'
import { useChanges } from '@/features/workbench/changes/useChanges'
import { ActivityRail, type ThreadFilters } from './ActivityRail'
import { ProjectActions } from './ProjectActions'

const ALL: ThreadFilters = { mode: 'All', agents: [], channels: [] }
const sections = new Map([
  ['pinned', { name: 'Pinned', icon: 'pin', rank: 0 }],
  ['native', { name: 'Uploads', icon: 'terminal', rank: 3 }],
  ['recent', { name: 'Recent', icon: 'message', rank: 4 }],
])
// How many of a thread's nested sessions show before it asks for the earlier ones.
const NESTED_PAGE = 6

interface ThreadRow {
  id: string
  tag?: string
  title: string
  agent: string
  channel?: string
  project?: string
  native?: boolean
  archived?: boolean
  updatedAt?: string
  activity?: Activity
  dot?: 'live' | 'attention'
  on: boolean
  running: boolean
  pick?: () => Promise<void>
}

function ThreadPlaceholders({ group }: { group: number }) {
  const widths = group % 2
    ? [[67, 38], [84, 54], [51, 41]]
    : [[82, 46], [56, 34], [91, 61], [72, 39]]
  return widths.map(([title, meta]) => (
    <div key={title} className="trk-thread-pick trk-thread-loading" aria-hidden="true">
      <span className="lt-skeleton" style={{ width: `${title}%` }} />
      <span className="lt-skeleton" style={{ width: `${meta}%` }} />
    </div>
  ))
}

function highlight(text: string, pattern?: RegExp) {
  if (!pattern) return text
  return text.split(pattern).map((part, i) => i % 2 ? <mark key={i}>{part}</mark> : part)
}

function ThreadCard({ row, depth, pattern }: { row: ThreadRow; depth?: number; pattern?: RegExp }) {
  const button = useRef<HTMLButtonElement>(null)
  const match = pattern?.exec(row.title)
  const channel = row.native ? ['uploads', 'native'].find(name => pattern?.test(name))
    : row.channel === 'trunkline' && !pattern?.test('trunkline') ? 'Web' : row.channel
  const phase = row.activity?.attention ? 'attention' : row.running ? 'running' : 'idle'
  const label = row.native && phase === 'running' ? 'live' : row.activity?.text
  const previous = useRef({ phase, label })
  useLayoutEffect(() => {
    const before = previous.current
    previous.current = { phase, label }
    if (before.phase === phase && before.label === label) return
    const element = button.current!
    if (element.closest('[inert]') || matchMedia('(prefers-reduced-motion: reduce)').matches) return
    const ink = phase === 'attention' ? '--color-gold' : phase === 'running' ? '--sidebar-sage' : '--sidebar-accent'
    const strength = before.phase === phase ? 17 : 28
    element.getAnimations().find(animation => animation.id === 'thread-highlight')?.cancel()
    element.animate([
      { offset: .16, backgroundColor: `color-mix(in srgb, var(${ink}) ${strength}%, transparent)` },
    ], { id: 'thread-highlight', duration: 760, easing: 'ease-out' })
  }, [phase, label])

  return (
    <button ref={button} type="button" aria-current={row.on ? 'page' : undefined} disabled={!row.pick}
      data-thread-id={row.id} data-running={row.running ? '' : undefined}
      data-native={row.native || undefined} data-attention={row.activity?.attention || undefined}
      onClick={row.pick} title={row.title}
      onDoubleClick={() => {
        const { selThreadId, selConversationId } = useConsole.getState()
        useWorkbench.getState().pin(threadTabId(selThreadId, selConversationId))
      }}
      className="trk-nav-button trk-thread-pick"
      style={depth === undefined ? undefined : { paddingLeft: 22 + (depth + 1) * 20 }}>
      <span className="trk-thread-heading">
        <i className="trk-thread-dot" hidden={!row.dot} />
        {match ? (
          <span className="trk-thread-title trk-thread-match">
            <span>{row.title.slice(0, match.index)}</span>
            <mark>{match[0]}</mark>
            <span>{highlight(row.title.slice(match.index + match[0].length), pattern)}</span>
          </span>
        ) : <TextSwap className="trk-thread-title" style={ellipsis}>{row.title}</TextSwap>}
      </span>
      <span className="trk-thread-tagline">
        <span className="trk-thread-id">{highlight(row.tag ?? row.id, pattern)}</span>
        {channel && <span data-channel={row.channel}>{highlight(channel, pattern)}</span>}
        <span style={ellipsis}>{highlight(row.agent, pattern)}</span>
        {row.project && <span className="trk-thread-project" style={ellipsis}>· {row.project}</span>}
        <ThreadActivity id={row.id} activity={row.activity} running={row.running} native={row.native}
          archived={row.archived} updatedAt={row.updatedAt} />
      </span>
    </button>
  )
}

/**
 * A thread's row and the subagents its sessions spawned. The nest is open while its thread is
 * open or running, and the count on the row's tag line folds it either way.
 */
function ThreadNest({ threadId, nestedCount, enabled, on, running, pick, children, selectedId }: {
  threadId: string
  nestedCount: number
  enabled: boolean
  on: boolean
  running: boolean
  selectedId?: string
  pick: (session: NestedSession) => Promise<void>
  children: ReactNode
}) {
  const [chosen, setChosen] = useState<boolean>()
  const [all, setAll] = useState(false)
  const open = chosen ?? (on || running)
  const { data: sessions, hasData, loading } = useNestedSessions(threadId, enabled && open, running, chosen ? 'history' : 'latest')
  const count = hasData ? sessions.length : nestedCount
  const earlier = all ? 0 : Math.max(0, count - NESTED_PAGE)
  return (
    <>
      <div className="trk-thread-row" data-nested={count ? '' : undefined}>
        {children}
        {count > 0 && (
          <button type="button" className="trk-nav-button trk-thread-nest-toggle" aria-expanded={open}
            aria-controls={`trk-nest-${threadId}`}
            aria-label={`${count} nested ${count === 1 ? 'session' : 'sessions'}`}
            title={open ? 'Fold nested sessions' : 'Show nested sessions'}
            onClick={() => setChosen(!open)}
          >
            <TextSwap>{count}</TextSwap>
            <svg className="lt-disclose" data-open={open ? '' : undefined} aria-hidden="true"
              width="7" height="7" viewBox="0 0 10 10" fill="currentColor">
              <path d="m3 2 4 3-4 3Z" />
            </svg>
          </button>
        )}
      </div>
      {count > 0 && (
        <div id={`trk-nest-${threadId}`} aria-hidden={!open || undefined} inert={!open}>
          <Fold open={open}>
            <div className="trk-thread-nest" aria-busy={loading || undefined}>
              {earlier > 0 && (
                <button type="button" className="hov-wash trk-nav-button trk-thread-nested" onClick={() => setAll(true)}
                  style={{ ...label(7.5, '.14em'), color: 'var(--fg-3)' }}>
                  {`↑ ${earlier} earlier`}
                </button>
              )}
              {loading && Array.from({ length: count - earlier }, (_, index) => (
                <div key={index} className="trk-thread-pick trk-thread-placeholder" aria-hidden="true">
                  <span className="lt-skeleton" /><span className="lt-skeleton" />
                </div>
              ))}
              {sessions.slice(earlier).map((session, index) => (
                <div key={session.id} className="trk-thread-branch">
                  <ThreadCard depth={session.depth}
                    row={{ id: session.id, title: session.title, tag: session.tag, agent: session.agent,
                      on: on && selectedId === session.id, running: session.running && running,
                      dot: session.running && running ? 'live' : undefined,
                      pick: () => pick(session) }} />
                  {Array.from({ length: session.depth + 1 }, (_, level) => {
                    const next = sessions.find((item, at) => at > earlier + index && item.depth <= level)
                    const continues = next?.depth === level
                    if (level < session.depth && !continues) return null
                    return <i key={level} className="trk-thread-connector" aria-hidden="true"
                      data-branch={level === session.depth ? '' : undefined}
                      data-last={!continues ? '' : undefined} style={{ left: 26 + level * 20 }} />
                  })}
                </div>
              ))}
            </div>
          </Fold>
        </div>
      )}
    </>
  )
}

interface ThreadListProps {
  pending: boolean
  projectCount: number
  threadCount: number
  filters: ThreadFilters
  query: string
  order: string
  loadMore?: () => void
  loadingMore: boolean
  children: ReactNode
}

// Measure before React moves the DOM. A pin creates a new row in a different fold,
// so match by thread ID and include the nested sessions in the moving block.
class ThreadList extends Component<ThreadListProps> {
  private list = createRef<HTMLDivElement>()
  private scrollTops = new WeakMap<Element, number>()
  private touchY = 0

  private loadAtEnd(target: EventTarget, distance = 1) {
    if (!this.props.loadMore || !(target instanceof Element)) return
    const scroller = target.closest('.trk-project-threads') ?? this.list.current!
    if (scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop <= distance) this.props.loadMore()
  }

  private positions() {
    const items = this.list.current!.querySelectorAll<HTMLElement>('[data-move-key]:not([inert] *)')
    return [...items].map(item => ({ item, key: item.dataset.moveKey!, top: item.getBoundingClientRect().top }))
  }

  getSnapshotBeforeUpdate(previous: ThreadListProps) {
    if (previous.pending || this.props.pending || previous.order === this.props.order
      || previous.filters !== this.props.filters || previous.query !== this.props.query) return null
    // Older threads may fill a project above the reader. Keep the first visible section in place.
    if (previous.threadCount !== this.props.threadCount || previous.projectCount !== this.props.projectCount) {
      const list = this.list.current!
      if (!list.scrollTop) return null
      const top = list.getBoundingClientRect().top
      const anchor = [...list.querySelectorAll<HTMLElement>('.trk-project-group')].find(group => group.getBoundingClientRect().bottom > top)
      return anchor ? { anchor, top: anchor.getBoundingClientRect().top } : null
    }
    if (matchMedia('(prefers-reduced-motion: reduce)').matches) return null
    return { positions: new Map(this.positions().map(({ key, top }) => [key, top])) }
  }

  componentDidUpdate(_previous: ThreadListProps, _state: unknown, before: ReturnType<ThreadList['getSnapshotBeforeUpdate']>) {
    const list = this.list.current!
    if (!before || !list.clientHeight) return
    const scale = list.getBoundingClientRect().height / list.clientHeight
    if (before.anchor) {
      const shift = before.anchor.getBoundingClientRect().top - before.top
      if (shift && before.anchor.isConnected) {
        list.scrollBy({ top: Math.ceil(shift / scale), behavior: 'instant' })
        this.scrollTops.set(list, list.scrollTop)
      }
      return
    }
    for (const item of list.querySelectorAll<HTMLElement>('[data-moving]')) {
      for (const animation of item.getAnimations()) if (animation.id === 'thread-move') animation.cancel()
      delete item.dataset.moving
    }
    const style = getComputedStyle(list)
    const duration = parseFloat(style.getPropertyValue('--motion-entry'))
    const easing = style.getPropertyValue('--ease-out').trim()
    for (const { item, key, top } of this.positions()) {
      const delta = ((before.positions.get(key) ?? top) - top) / scale
      if (Math.abs(delta) < 1) continue
      item.dataset.moving = ''
      const zIndex = Math.round(Math.abs(delta))
      const move = item.animate([
        { transform: `translateY(${delta}px)`, zIndex },
        { transform: 'translateY(0)', zIndex },
      ], { id: 'thread-move', duration, easing })
      move.onfinish = () => { delete item.dataset.moving }
    }
  }

  render() {
    const { pending, children, loadingMore } = this.props
    return <div ref={this.list} id="trk-channel-list" className="trk-quiet-scroll" aria-busy={pending || loadingMore}
      onScrollCapture={event => {
        const target = event.target
        if (!(target instanceof Element) || (target !== event.currentTarget && !target.classList.contains('trk-project-threads'))) return
        if (target.scrollTop > (this.scrollTops.get(target) ?? 0)) this.loadAtEnd(target, 100)
        this.scrollTops.set(target, target.scrollTop)
      }}
      // Short lists and collapsed projects can leave no scroll range.
      onWheel={event => { if (event.deltaY > 0) this.loadAtEnd(event.target) }}
      onKeyDown={event => { if (event.key === 'PageDown' || event.key === 'End') this.loadAtEnd(event.target) }}
      onTouchStart={event => { this.touchY = event.touches[0].clientY }}
      onTouchMove={event => {
        if (this.touchY - event.touches[0].clientY < 20) return
        this.touchY = 0
        this.loadAtEnd(event.target)
      }}>
      {children}
      {loadingMore && <div className="trk-thread-paging">
        <span role="status" style={label(7.5, '.14em')}>Loading more threads…</span>
      </div>}
    </div>
  }
}

export function ThreadsSidebar({ signedIn }: { signedIn: boolean }) {
  const [filters, setFilters] = useState(ALL)
  const [search, setSearchText] = useState('')
  const [searchCollapsed, setSearchCollapsed] = useState<string[]>([])
  const query = search.trim()
  const pattern = query ? new RegExp('(' + query.replace(/[.*+?^$(){}|[\]\\]/g, '\\$&') + ')', 'iu') : undefined
  const { agents, channels, mode } = filters
  const projects = useManagedProjects('all', '', signedIn)
  const catalog = projects.data?.pages.flatMap(page => page.items ?? []) ?? []
  const projectIds = query ? catalog.filter(p => p.name.toLowerCase().includes(query.toLowerCase())).map(p => p.id) : []
  const { threads, hits, total, isPending, isError, hasMore, loadingMore, loadMore } =
    useThreads({ query, archived: mode === 'Archived', agents, channels, projectIds })
  const { hasNextPage, isFetchingNextPage, isFetchNextPageError, fetchNextPage } = projects
  useEffect(() => {
    if (hasNextPage && !isFetchingNextPage && !isFetchNextPageError) void fetchNextPage()
  }, [hasNextPage, isFetchingNextPage, isFetchNextPageError, fetchNextPage])

  const sbFold = useConsole(s => s.sbFold)
  const { collapsed, pinnedProjects, pinnedThreads } = useConsole(s => s.sidebarPrefs)
  const userId = useAuth(s => s.user?.id)
  const archive = useMutation({
    mutationFn: archiveThread,
    onSuccess: (_, threadId) => refreshArchivedThreads({ threadId }),
  })
  const selThreadId = useConsole(s => s.selThreadId)
  const opened = useThreadSummary(selThreadId)
  const selConversationId = useConsole(s => s.selConversationId)
  const currentRunning = useConsole(s => s.running)
  const ntOn = useConsole(s => s.ntOn)
  const ntStarted = useConsole(s => s.ntStarted)
  const ntTitle = useConsole(s => s.ntTitle)
  const ntAgent = useConsole(s => s.ntAgent)
  const ntProject = useConsole(s => s.ntProjects[0])
  // Reuse Git information read by the Changes tab without opening a workspace for the sidebar.
  const branch = useChanges(selThreadId, false).data?.[0]?.repos?.find(repo => repo.repository === '.')?.branch
  const dark = useConsole(s => s.theme === 'dark' || (s.theme === 'auto' && s.sysDark))
  const width = useConsole(s => s.widths.sb)
  const dragging = useConsole(s => s.railDrag === 'sb')
  const { toggleSidebar, toggleSidebarItem, toggleTheme, selectThread, startNewThread, closeOverlays } = useConsole(s => s.actions)
  const dragStart = useRailDrag('sb', 'trk-sidebar-index', 220, 380)
  const [locked, setLocked] = useState(false)
  const [preview, setPreview] = useState(false)
  const folded = sbFold && !preview
  const searchBox = useRef<HTMLInputElement>(null)
  const [liveRows, setLiveRows] = useState(() => new Set<string>())
  const [read, setRead] = useState(() => new Map<string, Activity | undefined>())
  const activity = useActivity()

  // Keep watching the recent page while a search is open.
  useEffect(() => {
    const stops = threads.filter(t => !t.archived).map(t =>
      t.channelId === 'trunkline' && t.key ? observeActivity(t.key, true) : observeActivity(t.id))
    return () => stops.forEach(stop => stop())
  }, [threads])

  useEffect(() => {
    function focusSearch(event: KeyboardEvent) {
      if (event.key !== '/' || event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return
      if (event.target instanceof HTMLElement && (event.target.isContentEditable || event.target.closest('input, textarea, select, [role="dialog"]'))) return
      event.preventDefault()
      if (sbFold) toggleSidebar()
      requestAnimationFrame(() => searchBox.current?.select())
    }
    window.addEventListener('keydown', focusSearch)
    return () => window.removeEventListener('keydown', focusSearch)
  }, [sbFold, toggleSidebar])

  const managed = new Map(catalog.filter(project => project.enabled || mode === 'Archived').map(project => [project.id, project]))
  const selected = (t: ThreadSummary) => t.id === selThreadId || (t.channelId === 'trunkline' && !!t.key && t.key === selThreadId)
  const listing = opened && !threads.some(selected) ? [...threads, opened] : threads
  // A draft is identified by its directive key until the real row arrives.
  const draft: ThreadSummary[] = ntOn && !listing.some(selected) ? [{
    id: 'THR-NEW', key: selThreadId, tag: ntStarted ? selThreadId : 'THR-NEW',
    title: ntTitle || 'untitled — new thread', nestedCount: 0, channelId: 'trunkline',
    agentId: ntAgent, agentLabel: ntAgent, projectId: ntProject?.id ?? null, tone: 'active', archived: false, updatedAt: '',
  }] : []
  const rows = [...draft, ...listing].map(t => {
    const on = selected(t)
    const native = t.tone === 'native'
    const status = activity[`id:${t.id}`] ?? (t.channelId === 'trunkline' && t.key ? activity[`key:${t.key}`] : undefined)
    const running = !t.archived && (!!status || (on && currentRunning))
    const unread = running && (!read.has(t.id) || read.get(t.id) !== status)
    const dot: ThreadRow['dot'] = unread ? status?.attention ? 'attention' : 'live' : undefined
    const bound = t.id === 'THR-NEW' ? ntProject : managed.get(t.projectId ?? '')
    const groupId = bound?.id ?? (native ? 'native' : 'recent')
    const project = bound?.name ?? sections.get(groupId)!.name
    return { ...t, native, groupId, project, on, running, dot, activity: status, pinned: pinnedThreads.includes(t.id) }
  })
  const live = rows.filter(t => t.running)
  const filtered = !!(query || agents.length || channels.length || mode !== 'All')
  const matches = rows.filter(t => {
    if (t.archived !== (mode === 'Archived') || (mode === 'Live' && !t.running && !liveRows.has(t.id))) return false
    if (t.id !== 'THR-NEW') return !hits || hits.has(t.id)
    if (channels.length && (t.native || !channels.includes(t.channelId))) return false
    if (agents.length && (!t.agentId || !agents.includes(t.agentId))) return false
    return !query || [t.tag, t.title, 'web trunkline', t.agentId, t.project].join(' ').toLowerCase().includes(query.toLowerCase())
  })
  // Retain finished rows only in the current Live view until their exit completes.
  const displayed = mode === 'Live' && !folded ? matches : []
  if (displayed.length !== liveRows.size || displayed.some(t => !liveRows.has(t.id))) {
    setLiveRows(new Set(displayed.map(t => t.id)))
  }
  const count = mode === 'Live' ? matches.filter(t => t.running).length
    : Math.max(matches.length, total + Number(matches.some(t => t.id === 'THR-NEW')))
  const countLabel = filtered ? `${count} ${mode === 'Archived' ? 'archived' : 'matched'}` : `${count} active · ${live.length} live`
  const loadOlder = hasMore && count > 0 && !loadingMore ? () => void loadMore({ cancelRefetch: false }) : undefined
  const groups = new Map<string, typeof rows>()
  if (!filtered) {
    for (const id of managed.keys()) groups.set(id, [])
  }
  for (const row of matches) {
    const id = row.pinned ? 'pinned' : row.groupId
    if (!groups.has(id)) groups.set(id, [])
    groups.get(id)!.push(row)
  }
  const rank = (id: string) => sections.get(id)?.rank ?? (pinnedProjects.includes(id) ? 1 : 2)
  const ordered = [...groups].sort(([a], [b]) => rank(a) - rank(b))
  if (mode !== 'Live') {
    for (const [, group] of ordered) group.sort((a, b) => Number(b.running) - Number(a.running))
  }
  const order = ordered.flatMap(([, group]) => group)
  const currentIndex = order.findIndex(t => t.on)
  const summary = [agents.join('+'), channels.map(id => id === 'trunkline' ? 'web' : id).join('+')].filter(Boolean).join(' · ') || 'all'
  const setSearch = (value: string) => {
    setSearchText(value)
    if (value.trim() !== query) setSearchCollapsed([])
  }
  const toggleGroup = (id: string, all: boolean) => {
    const targets = all ? groups.keys() : undefined
    if (query) setSearchCollapsed(toggleSidebarIds(searchCollapsed, id, targets))
    else toggleSidebarItem('collapsed', id, targets)
  }
  const reset = () => { setSearch(''); setFilters(ALL) }
  const newThread = (project?: ApiProjectInfo) => {
    reset()
    const group = project?.id ?? 'recent'
    if (collapsed.includes(group)) toggleSidebarItem('collapsed', group)
    startNewThread(project)
    if (matchMedia('(max-width: 599px), (max-height: 519px) and (max-width: 999px)').matches) closeOverlays()
  }

  return (
    <aside id="trk-sb-panel" className="trk-sb" aria-label="Threads" data-folded={folded ? '' : undefined}
      data-dragging={dragging ? '' : undefined} data-rail-expanded={locked && !folded ? '' : undefined}
      onPointerEnter={event => {
        if (!sbFold || event.pointerType !== 'mouse') return
        if (!matchMedia('(max-width: 599px), (max-height: 519px) and (max-width: 999px)').matches) setPreview(true)
      }}
      onPointerLeave={() => setPreview(false)}
      style={{ width: folded ? 'var(--trk-rail-w)' : `calc(${width ?? 270}px + var(--rail-width))` }}>
      {sbFold && <button type="button" aria-label="Show channels" className="trk-rail-tap trk-nav-button" onClick={toggleSidebar} />}
      <header className="trk-sidebar-head">
        <button type="button" className="trk-nav-button trk-sidebar-brand" aria-controls="trk-channel-list"
          aria-label={sbFold ? 'Show channels' : 'Hide threads'} aria-expanded={!sbFold} title={sbFold ? 'Show threads' : 'Hide threads'}
          onClick={() => { setPreview(false); toggleSidebar() }}>
          {folded ? <Icon name="panelLeft" size={13} /> : <>Octomate <span>v0.4.1</span></>}
        </button>
        {!folded && <>
          <button type="button" className="trk-nav-button" onClick={toggleTheme} title="Toggle theme" aria-label="Toggle theme">
            <Icon name={dark ? 'moon' : 'sun'} size={11} />
          </button>
          <button type="button" className="trk-nav-button" onClick={() => setLocked(!locked)}
            title="Lock expanded rail" aria-label="Lock expanded rail" aria-pressed={locked}>
            <Icon name="panelLeft" size={11} />
          </button>
        </>}
      </header>
      <div className="trk-sidebar-body">
        <ActivityRail signedIn={signedIn} rows={rows} filters={filters} live={live.length > 0}
          change={next => { setFilters(next); if (sbFold) toggleSidebar() }} />
        {!folded && <div id="trk-sidebar-index" className="trk-sidebar-index">
          <div className="trk-sidebar-count trk-dot-grid">
            {isPending ? <Skeleton label="Loading threads" /> : isError ? 'Could not load threads' : <span>{countLabel}</span>}
            {live.some(t => t.dot) && <button type="button" className="trk-nav-button" aria-label="mark read" title="Dismiss all activity dots"
              onClick={() => setRead(new Map(live.map(t => [t.id, t.activity])))}>
              <Icon name="checkCheck" size={11} /><span>mark read</span>
            </button>}
            {filtered && <button type="button" className="trk-nav-button" aria-label="Reset filters" title="Reset filters" onClick={reset}>
              <Icon name="refresh" size={11} />
            </button>}
          </div>
          <div className="trk-sidebar-new">
            <button type="button" className="trk-nav-button" disabled={!signedIn} aria-label="New trunkline thread"
              onClick={() => newThread()}>+ new</button>
          </div>
          <div className="trk-sidebar-search">
            <Icon name="search" size={11} />
            <input ref={searchBox} aria-label="Search threads" aria-keyshortcuts="/" placeholder="Search threads…"
              maxLength={256} value={search} onChange={event => setSearch(event.target.value)} />
            {search ? <button type="button" className="trk-nav-button" aria-label="Clear search"
              onClick={() => { setSearch(''); searchBox.current?.focus() }}><Icon name="close" size={12} /></button> : <kbd>/</kbd>}
          </div>
          {archive.isError && <div className="trk-archive-error" role="alert">
            {refusalText(archive.error) ?? 'Could not archive the thread. Try again.'}
            <button type="button" className="trk-nav-button" aria-label="Dismiss" onClick={archive.reset}><Icon name="close" size={12} /></button>
          </div>}
          <ThreadList pending={isPending} filters={filters} query={query} loadMore={loadOlder} loadingMore={loadingMore}
            projectCount={catalog.length} threadCount={listing.length}
            order={ordered.map(([id, group]) => `${id}:${group.map(t => t.id).join(',')}`).join('|')}>
            {isPending && [58, 39, 50].map((width, index) => (
              <div key={width} className="trk-channel-placeholder" aria-hidden="true">
                <div className="trk-channel-placeholder-heading">
                  <span className="lt-skeleton" />
                  <span className="lt-skeleton" style={{ width }} />
                </div>
                <ThreadPlaceholders group={index} />
              </div>
            ))}
            {!isPending && !isError && !matches.length && <div className="trk-sidebar-empty">
              {filtered ? 'No threads match the current filters.' : 'No threads yet.'}
            </div>}
            {!isPending && ordered.map(([id, group]) => {
              const pinned = id === 'pinned'
              const section = sections.get(id)
              const project = managed.get(id)
              const projectPinned = pinnedProjects.includes(id)
              const name = section?.name ?? project?.name ?? group[0].project
              const open = !(query ? searchCollapsed : collapsed).includes(id)
              return <section key={id} className="trk-project-group" data-project={id}>
                <div className="trk-project-heading" data-move-key={`project:${id}`}
                  data-exiting={mode === 'Live' && !group.some(t => t.running) ? '' : undefined}>
                  <button type="button" className="trk-nav-button trk-project-toggle" aria-label={`${name} threads`} aria-expanded={open}
                    aria-controls={`trk-project-${id}`} title={`⌘/Ctrl-click to ${open ? 'collapse' : 'expand'} all groups`}
                    onClick={event => toggleGroup(id, event.metaKey || event.ctrlKey)}>
                    <Disclose open={open} />
                    <Icon name={section?.icon ?? 'folder'} size={10} strokeWidth={1.8} />
                    <span style={ellipsis}>{name}</span>
                  </button>
                  {project?.enabled && <>
                    <ProjectActions project={project} pinned={projectPinned} />
                    <button type="button" className="trk-nav-button trk-project-new" aria-label={`New thread in ${name}`}
                      title={`New thread in ${name}`} onClick={() => newThread(project)}>
                      <Icon name="plus" size={11} />
                    </button>
                  </>}
                </div>
                <Fold open={open}>
                  <div id={`trk-project-${id}`} inert={!open} aria-hidden={!open}
                    className={id !== 'recent' && group.length > 5 ? 'trk-project-threads trk-quiet-scroll' : undefined}>
                    {group.map(t => {
                      const isDraft = t.id === 'THR-NEW'
                      const exiting = mode === 'Live' && !t.running
                      return <div key={t.id} data-move-key={`thread:${t.id}`} className={isDraft ? 'trk-thread-enter' : undefined}
                        data-exiting={exiting ? '' : undefined} inert={exiting}
                        onAnimationEnd={exiting ? event => {
                          if (event.target !== event.currentTarget) return
                          setLiveRows(ids => {
                            const next = new Set(ids)
                            next.delete(t.id)
                            return next
                          })
                        } : undefined}>
                        <ThreadNest threadId={t.id} nestedCount={t.nestedCount} enabled={open && !isDraft}
                          on={t.on} running={t.running} selectedId={selConversationId}
                          pick={session => selectThread(t.channelId, t.id, 'down', session.id)}>
                          <ThreadCard pattern={pattern} row={{ ...t, agent: t.agentId ?? t.agentLabel, channel: t.native ? undefined : t.channelId,
                            project: pinned ? t.project : undefined, on: t.on && !selConversationId,
                            pick: isDraft ? undefined : () => selectThread(t.channelId, t.id, order.indexOf(t) < currentIndex ? 'up' : 'down') }} />
                          {!isDraft && <>
                            {!t.archived && t.ownerId === userId && <button type="button" className="trk-nav-button trk-thread-archive"
                              title="Archive thread" aria-label="Archive thread" disabled={archive.isPending}
                              onClick={() => archive.mutate(t.id)}><Icon name="archive" size={10} /></button>}
                            <button type="button" className="trk-nav-button trk-sidebar-pin"
                              title={pinned ? 'Unpin thread' : 'Pin thread'} aria-label={pinned ? 'Unpin thread' : 'Pin thread'}
                              aria-pressed={pinned} onClick={() => toggleSidebarItem('pinnedThreads', t.id)}>
                              <Icon name="pin" size={10} />
                            </button>
                          </>}
                        </ThreadNest>
                      </div>
                    })}
                  </div>
                </Fold>
              </section>
            })}
          </ThreadList>
          <footer className="trk-sidebar-footer">
            <span style={ellipsis}>{branch ?? rows.find(t => t.on)?.project}</span><span style={ellipsis} title={summary}>{summary}</span>
          </footer>
        </div>}
      </div>
      {!sbFold && <span onMouseDown={dragStart} title="Drag to resize" className="hov-resize" />}
    </aside>
  )
}
