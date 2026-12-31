import { Component, createRef, useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties, type ReactNode } from 'react'
import { useMutation } from '@tanstack/react-query'
import { Disclose, Fold } from '@/components/Fold'
import { Icon } from '@/components/Icon'
import { Skeleton } from '@/components/Skeleton'
import { ThreadActivity } from '@/components/ThreadActivity'
import { TextSwap } from '@/components/TextSwap'
import { ellipsis, label } from '@/components/text'
import { refusalText } from '@/lib/api/auth'
import { updateThreadStatus } from '@/lib/api/client'
import type { ApiProjectInfo, ApiThread } from '@/lib/api/events'
import { useManagedProjects, useNestedSessions, useThreads, useThreadSummary } from '@/lib/api/hooks'
import type { NestedSession, ThreadSummary } from '@/lib/api/types'
import { isDesktopApp } from '@/lib/desktop'
import { queryClient } from '@/lib/queryClient'
import { useRailDrag } from '@/lib/useRailDrag'
import { useAuth } from '@/state/auth'
import { toggleSidebarIds, useConsole } from '@/state/console'
import { refreshArchivedThreads } from '@/state/threads'
import { threadTabId, useWorkbench } from '@/state/workbench'
import { observeActivity, useActivity, type Activity } from '@/state/activity'
import { useChanges } from '@/features/workbench/changes/useChanges'
import { ActivityRail, type ThreadFilters } from './ActivityRail'
import { ProjectActions } from './ProjectActions'

const ALL: ThreadFilters = { mode: 'All', agents: [], channels: [], projectIds: [] }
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
  const channel = row.native ? ['uploads', 'native'].find(name => pattern?.test(name)) : row.channel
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
  const { data: sessions, hasData, loading } = useNestedSessions(threadId, enabled && open, chosen ? 'history' : 'latest')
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
  pendingGroups: Set<string>
  projectCount: number
  threads: ThreadSummary[]
  recentThreads?: ApiThread[]
  filters: ThreadFilters
  query: string
  order: string
  loadMore: (projectId?: string) => void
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
    if (!(target instanceof Element)) return
    const scroller = target.closest('.trk-project-threads') ?? this.list.current!
    if (scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop <= distance) {
      this.props.loadMore(scroller.closest<HTMLElement>('[data-project]')?.dataset.project)
    }
  }

  private positions() {
    const items = this.list.current!.querySelectorAll<HTMLElement>('[data-move-key]:not([inert] *)')
    return [...items].map(item => ({ item, key: item.dataset.moveKey!, top: item.getBoundingClientRect().top }))
  }

  getSnapshotBeforeUpdate(previous: ThreadListProps) {
    if (this.props.pending) return null
    if (previous.pending || previous.filters !== this.props.filters || previous.query !== this.props.query) {
      return matchMedia('(prefers-reduced-motion: reduce)').matches ? null : 'results'
    }
    const list = this.list.current!
    const settled = [...previous.pendingGroups].filter(id => !this.props.pendingGroups.has(id))
    const countChanged = previous.threads.length !== this.props.threads.length || previous.projectCount !== this.props.projectCount
    if (!settled.length && previous.order === this.props.order) return null
    // Older threads may fill a project above the reader. Keep the first visible section in place.
    if (list.scrollTop && (settled.length || countChanged)) {
      const anchor = [...list.querySelectorAll<HTMLElement>('.trk-project-group > .lt-fold')]
        .find(fold => fold.getBoundingClientRect().bottom > fold.previousElementSibling!.getBoundingClientRect().bottom)
      return anchor ? { anchor, top: anchor.getBoundingClientRect().top } : null
    }
    if (matchMedia('(prefers-reduced-motion: reduce)').matches) return null
    // Only the live page receives newly tracked threads. Project pages also load older rows.
    const { recentThreads } = this.props
    if (previous.recentThreads && recentThreads && previous.recentThreads !== recentThreads) {
      const known = new Set(previous.threads.map(thread => thread.id))
      const draft = previous.threads.find(thread => thread.id === 'THR-NEW')
      const arrivals = recentThreads.filter(thread => !known.has(thread.id) &&
        !(draft && thread.channel_tentacle_id === 'trunkline' && thread.channel_thread_id === draft.key))
      if (arrivals.length) return { arrivals }
    }
    if (settled.length) {
      const heights = settled.flatMap(id => {
        const node = document.getElementById(`trk-project-${id}`)
        return node ? [{ node, height: node.offsetHeight }] : []
      })
      return { heights }
    }
    if (countChanged) return null
    return { positions: new Map(this.positions().map(({ key, top }) => [key, top])) }
  }

  componentDidUpdate(_previous: ThreadListProps, _state: unknown, before: ReturnType<ThreadList['getSnapshotBeforeUpdate']>) {
    const list = this.list.current!
    if (!before || !list.clientHeight) return
    if (before === 'results') {
      const style = getComputedStyle(list)
      list.getAnimations().find(animation => animation.id === 'thread-results')?.cancel()
      list.animate([
        { opacity: 0, transform: 'translateY(8px)' },
        { opacity: 1, transform: 'none' },
      ], {
        id: 'thread-results', duration: parseFloat(style.getPropertyValue('--motion-base')),
        easing: style.getPropertyValue('--ease-out').trim(),
      })
      return
    }
    if (before.arrivals) {
      for (const { id } of before.arrivals) {
        const row = list.querySelector<HTMLElement>(`[data-move-key="thread:${CSS.escape(id)}"]:not([inert] *)`)
        if (row) row.classList.add('trk-thread-enter')
      }
      return
    }
    if (before.heights) {
      const style = getComputedStyle(list)
      const timing = { duration: parseFloat(style.getPropertyValue('--motion-fast')), easing: style.getPropertyValue('--ease-out').trim() }
      for (const { node, height } of before.heights) {
        const end = node.offsetHeight
        if (height !== end && node.isConnected && !node.inert) {
          node.animate([{ height: `${height}px` }, { height: `${end}px` }], timing)
        }
      }
      return
    }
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
  const { agents, channels, projectIds, mode } = filters
  const recentOnly = mode === 'Recent'
  const filtered = !!(query || agents.length || channels.length || projectIds.length || mode !== 'All')
  const { collapsed, pinnedProjects, pinnedThreads, groupOrder } = useConsole(s => s.sidebarPrefs)
  const groupDrag = useRef<{ id: string; target?: HTMLElement } | null>(null)
  const projects = useManagedProjects('all', '', signedIn)
  const catalog = projects.data?.pages.flatMap(page => page.items ?? []) ?? []
  const searchProjectIds = query ? catalog.filter(p => p.name.toLowerCase().includes(query.toLowerCase())).map(p => p.id) : []
  const sbFold = useConsole(s => s.sbFold)
  const mac = globalThis.window?.octomateDesktop?.platform === 'darwin'
  const [preview, setPreview] = useState(false)
  const folded = sbFold && !preview
  const watchProjects = !filtered && !folded && signedIn
  const [nearby, setNearby] = useState(new Map<string, boolean>())
  const projectGroups = catalog.filter(p => p.enabled && nearby.has(p.id)).map(p => ({
    id: p.id, open: watchProjects && !collapsed.includes(p.id) && !!nearby.get(p.id),
  }))
  const { threads, recentThreads, hits, rows: threadRows, total, isPending: pending, isRefetching, isError, hasMore, loadingMore, loadMore, projectPaging } =
    useThreads({ query, archived: mode === 'Archived', agents, channels, projectIds, searchProjectIds }, projectGroups)
  const { hasNextPage, isFetchingNextPage, isFetchNextPageError, fetchNextPage } = projects
  useEffect(() => {
    if (hasNextPage && !isFetchingNextPage && !isFetchNextPageError) void fetchNextPage()
  }, [hasNextPage, isFetchingNextPage, isFetchNextPageError, fetchNextPage])

  const userId = useAuth(s => s.user?.id)
  const archive = useMutation({
    mutationFn: updateThreadStatus,
    onSuccess: (_, target) => refreshArchivedThreads(target),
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
  const width = useConsole(s => s.widths.sb)
  const dragging = useConsole(s => s.railDrag === 'sb')
  const { toggleSidebar, toggleSidebarItem, setSidebarOrder, selectThread, startNewThread, closeOverlays } = useConsole(s => s.actions)
  const dragStart = useRailDrag('sb', 'trk-sidebar-index', 220, 380)
  const [locked, setLocked] = useState(false)
  useEffect(() => {
    if (!watchProjects) return
    const list = document.getElementById('trk-channel-list')
    if (!list) return
    const observer = new IntersectionObserver(entries => {
      setNearby(previous => {
        const next = new Map(previous)
        for (const entry of entries) {
          const id = (entry.target as HTMLElement).dataset.projectPage!
          if (entry.isIntersecting || next.has(id)) next.set(id, entry.isIntersecting)
        }
        return next
      })
    }, { root: list, rootMargin: '100px 0px' })
    // Sticky headings stay in view after scrolling past their threads.
    list.querySelectorAll('[data-project-page]').forEach(node => observer.observe(node))
    return () => observer.disconnect()
  }, [watchProjects, projects.data])
  const layoutKey = `trk-project-rows:${userId}`
  const initialRows = useMemo<Record<string, number>>(() => {
    try {
      return JSON.parse(sessionStorage.getItem(layoutKey) ?? '{}') ?? {}
    } catch {
      return {}
    }
  }, [layoutKey])
  const searchBox = useRef<HTMLInputElement>(null)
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
  const candidates = rows.filter(t => {
    if (t.archived !== (mode === 'Archived') || (mode === 'Live' && !t.running)) return false
    if (projectIds.length && (!t.projectId || !projectIds.includes(t.projectId))) return false
    if (t.id !== 'THR-NEW') return !hits || hits.has(t.id)
    if (recentOnly) return false
    if (channels.length && (t.native || !channels.includes(t.channelId))) return false
    if (agents.length && (!t.agentId || !agents.includes(t.agentId))) return false
    return !query || [t.tag, t.title, 'web trunkline', t.agentId, t.project].join(' ').toLowerCase().includes(query.toLowerCase())
  })
  const matches = recentOnly ? candidates.slice(0, 20) : candidates
  // Keep departing rows in their slots until the fade ends, only within the same view.
  const [shown, setShown] = useState({ filters, query, rows: matches })
  const sameView = shown.filters === filters && shown.query === query
  // Wait for a stale archive on entry, but keep visible rows mounted during a restore.
  const loading = pending || (projects.isPending && matches.some(t => t.projectId)) ||
    (mode === 'Archived' && isRefetching && (!sameView || !shown.rows.length))
  const isPending = loading && (filtered || !managed.size)
  const present = new Set(matches.map(t => t.id))
  const displayed = isPending ? [] : [...matches]
  if (sameView && !folded && !isPending && !isError) {
    shown.rows.forEach((t, index) => {
      if (t.id !== 'THR-NEW' && !present.has(t.id)) displayed.splice(index, 0, t)
    })
  }
  if (!sameView || shown.rows.length !== displayed.length || displayed.some((t, i) => {
    const prior = shown.rows[i]
    return t.id !== prior.id || t.groupId !== prior.groupId || t.pinned !== prior.pinned ||
      t.running !== prior.running || t.on !== prior.on || t.title !== prior.title
  })) {
    setShown({ filters, query, rows: displayed })
  }
  const count = mode === 'Live' ? matches.length
    : Math.max(matches.length, total + Number(matches.some(t => t.id === 'THR-NEW')))
  const countLabel = recentOnly ? `${matches.length} recent`
    : filtered ? `${count} ${mode === 'Archived' ? 'archived' : 'matched'}` : `${count} active · ${live.length} live`
  const loadOlder = (projectId?: string) => {
    const project = !filtered && projectId ? projectPaging.get(projectId) : undefined
    if (project) project.loadMore?.()
    else if (!recentOnly && hasMore && count > 0 && !loadingMore) void loadMore({ cancelRefetch: false })
  }
  const groups = new Map<string, typeof rows>()
  if (!filtered) {
    for (const id of managed.keys()) groups.set(id, [])
  }
  for (const row of displayed) {
    const id = row.pinned && !recentOnly ? 'pinned' : row.groupId
    if (!groups.has(id)) groups.set(id, [])
    groups.get(id)!.push(row)
  }
  const saved = userId ? groupOrder?.[userId] ?? [] : []
  const positions = new Map(saved.map((id, index) => [id, index]))
  const pinnedGroup = (id: string) => id === 'pinned' || pinnedProjects.includes(id)
  const rank = (id: string) => positions.get(id) ?? saved.length + (sections.get(id)?.rank ?? 2)
  const compareGroups = (a: string, b: string) => Number(pinnedGroup(b)) - Number(pinnedGroup(a)) || rank(a) - rank(b)
  const ordered = [...groups].sort(([a], [b]) => compareGroups(a, b))
  const pendingGroups = new Set<string>()
  const sizes = { ...initialRows }
  for (const [id, page] of projectPaging) {
    if (page.initial) pendingGroups.add(id)
    else if (!page.retry && groups.has(id)) sizes[id] = Math.min(5, groups.get(id)!.length)
  }
  const layout = watchProjects && userId && projectPaging.size ? JSON.stringify(sizes) : undefined
  useEffect(() => {
    if (!layout) return
    try {
      sessionStorage.setItem(layoutKey, layout)
    } catch {
      // The layout is only a hint for the next refresh.
    }
  }, [layoutKey, layout])
  const moveGroup = (from: string, to?: string) => {
    if (!userId || !to || from === to || !groups.has(from) || pinnedGroup(from) !== pinnedGroup(to)) return
    const visible = ordered.map(([id]) => id)
    const index = visible.indexOf(to)
    visible.splice(visible.indexOf(from), 1)
    visible.splice(index, 0, from)
    // Refill only visible slots. A search can hide groups between the two headings.
    const ids = [...new Set([...saved, ...managed.keys(), ...groups.keys()])].sort(compareGroups)
    let slot = 0
    setSidebarOrder(userId, ids.map(id => groups.has(id) ? visible[slot++] : id))
  }
  const clearDrop = () => {
    if (groupDrag.current?.target) delete groupDrag.current.target.dataset.drop
  }
  if (!recentOnly && mode !== 'Live') {
    for (const [, group] of ordered) group.sort((a, b) => Number(b.running) - Number(a.running))
  }
  const order = ordered.flatMap(([, group]) => group)
  const currentIndex = order.findIndex(t => t.on)
  const railProjects = catalog.filter(p => managed.has(p.id) || projectIds.includes(p.id)).sort((a, b) => compareGroups(a.id, b.id))
  const summary = [
    agents.join('+'), channels.join('+'),
    railProjects.filter(p => projectIds.includes(p.id)).map(p => p.name).join('+'),
  ].filter(Boolean).join(' · ') || 'all'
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
    const workbench = useWorkbench.getState()
    const existing = workbench.tabs.find(tab => tab.kind === 'thread' && tab.draft &&
      (ntOn && !ntStarted ? tab.id === selThreadId : tab.id !== selThreadId && !tab.draft.ntStarted))
    if (project || existing?.kind !== 'thread') {
      startNewThread(project)
    } else if (existing.id === selThreadId) {
      useConsole.getState().actions.goChat()
      workbench.open(existing)
    } else {
      void selectThread(existing.channelId, existing.threadId)
    }
    if (matchMedia('(max-width: 599px), (max-height: 519px) and (max-width: 999px)').matches) closeOverlays()
  }

  const brand = <>Octomate <span>v0.4.1</span></>
  const foldLabel = sbFold ? 'Show threads' : 'Hide threads'
  const foldButton = (
    <button type="button" className={mac && !folded ? 'trk-nav-button' : 'trk-nav-button trk-sidebar-brand'}
      aria-controls="trk-channel-list" aria-expanded={!sbFold} title={foldLabel}
      aria-label={!mac && sbFold ? 'Show channels' : foldLabel}
      onClick={() => { setPreview(false); toggleSidebar() }}>
      {mac || folded ? <Icon name="panelLeft" size={folded ? 13 : 11} /> : brand}
    </button>
  )

  return (
    <aside id="trk-sb-panel" className="trk-sb" aria-label="Threads" data-folded={folded ? '' : undefined}
      data-dragging={dragging ? '' : undefined} data-rail-expanded={locked && !folded ? '' : undefined}
      onPointerEnter={event => {
        if (mac || !sbFold || event.pointerType !== 'mouse') return
        if (!matchMedia('(max-width: 599px), (max-height: 519px) and (max-width: 999px)').matches) setPreview(true)
      }}
      onPointerLeave={() => setPreview(false)}
      style={{ width: folded ? 'var(--trk-rail-w)' : `calc(${width ?? 270}px + var(--rail-width))` }}>
      {sbFold && !mac && <button type="button" aria-label="Show channels" className="trk-rail-tap trk-nav-button" onClick={toggleSidebar} />}
      <header className="trk-sidebar-head">
        {!mac && foldButton}
        {mac && !folded && <span className="trk-sidebar-brand" style={{ display: 'flex', alignItems: 'center' }}>{brand}</span>}
        {mac ? foldButton : !folded && (
          <button type="button" className="trk-nav-button" onClick={() => setLocked(!locked)}
            title="Lock expanded rail" aria-label="Lock expanded rail" aria-pressed={locked}>
            <Icon name="panelLeft" size={11} />
          </button>
        )}
      </header>
      <div className="trk-sidebar-body">
        <ActivityRail signedIn={signedIn} rows={rows} projects={railProjects} filters={filters} live={live.length > 0}
          change={next => { setFilters(next); if (sbFold) toggleSidebar() }} />
        {!folded && <div id="trk-sidebar-index" className="trk-sidebar-index">
          <div className="trk-sidebar-count trk-dot-grid">
            {loading ? <Skeleton label="Loading threads" /> : isError ? 'Could not load threads' : <span>{countLabel}</span>}
            {live.some(t => t.dot) && <button type="button" className="trk-nav-button" aria-label="mark read" title="Dismiss all activity dots"
              onClick={() => setRead(new Map(live.map(t => [t.id, t.activity])))}>
              <Icon name="checkCheck" size={11} /><span>mark read</span>
            </button>}
            {filtered && <button type="button" className="trk-nav-button" aria-label="Reset filters" title="Reset filters" onClick={reset}>
              <Icon name="refresh" size={11} />
            </button>}
          </div>
          <div className="trk-sidebar-new">
            <button type="button" className="trk-nav-button" disabled={!signedIn} aria-label="New thread"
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
            {refusalText(archive.error) ?? 'Could not update the thread status. Try again.'}
            <button type="button" className="trk-nav-button" aria-label="Dismiss" onClick={archive.reset}><Icon name="close" size={12} /></button>
          </div>}
          <ThreadList pending={isPending} filters={filters} query={query}
            pendingGroups={pendingGroups}
            loadMore={loadOlder} loadingMore={!recentOnly && loadingMore}
            projectCount={catalog.length} threads={rows} recentThreads={recentThreads}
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
            {!isPending && !isError && !ordered.length && <div className="trk-sidebar-empty">
              {filtered ? 'No threads match the current filters.' : 'No threads yet.'}
            </div>}
            {!isPending && ordered.map(([id, group], index) => {
              const section = sections.get(id)
              const project = managed.get(id)
              const projectPinned = pinnedProjects.includes(id)
              const name = section?.name ?? project?.name ?? group[0].project
              const open = !(query ? searchCollapsed : collapsed).includes(id)
              const paging = !filtered && open ? projectPaging.get(id) : undefined
              const initial = !filtered && open && project && (!paging || paging.initial)
              const reserved = initial ? Math.max(0, (initialRows[id] ?? 3) - group.length) : 0
              const scrollable = mode !== 'Archived' && id !== 'recent' && (group.length > 5 || paging?.loadMore || paging?.loading)
              return <section key={id} className="trk-project-group" data-project={id}
                onDragOver={event => {
                  const drag = groupDrag.current
                  if (!drag || drag.id === id || pinnedGroup(drag.id) !== pinnedGroup(id)) return
                  event.preventDefault()
                  event.dataTransfer.dropEffect = 'move'
                  if (drag.target === event.currentTarget && drag.target.dataset.drop) return
                  clearDrop()
                  drag.target = event.currentTarget
                  const source = ordered.findIndex(([key]) => key === drag.id)
                  drag.target.dataset.drop = source < index ? 'after' : 'before'
                }}
                onDragLeave={event => {
                  if (event.relatedTarget instanceof Node && event.currentTarget.contains(event.relatedTarget)) return
                  delete event.currentTarget.dataset.drop
                }}
                onDrop={event => {
                  if (!groupDrag.current) return
                  event.preventDefault()
                  clearDrop()
                  moveGroup(groupDrag.current.id, id)
                  groupDrag.current = null
                }}>
                <div className="trk-project-heading" data-move-key={`project:${id}`} style={{ '--trk-group-index': index } as CSSProperties}
                  data-exiting={(filtered || !project) && !group.some(t => present.has(t.id)) ? '' : undefined}>
                  <button type="button" className="trk-nav-button trk-project-toggle" aria-label={`${name} threads`} aria-expanded={open}
                    aria-controls={`trk-project-${id}`} title={`Drag to reorder · ⌘/Ctrl-click to ${open ? 'collapse' : 'expand'} all groups`}
                    draggable aria-keyshortcuts="Alt+ArrowUp Alt+ArrowDown"
                    onDragStart={event => {
                      groupDrag.current = { id }
                      event.dataTransfer.effectAllowed = 'move'
                      event.dataTransfer.setData('application/x-trunkline-group', id)
                    }}
                    onDragEnd={() => { clearDrop(); groupDrag.current = null }}
                    onKeyDown={event => {
                      if (!event.altKey || (event.key !== 'ArrowUp' && event.key !== 'ArrowDown')) return
                      event.preventDefault()
                      moveGroup(id, ordered[index + (event.key === 'ArrowUp' ? -1 : 1)]?.[0])
                    }}
                    onClick={event => toggleGroup(id, event.metaKey || event.ctrlKey)}>
                    <Disclose open={open} />
                    <Icon name={section?.icon ?? 'folder'} size={10} strokeWidth={1.8} />
                    <span draggable style={{ ...ellipsis, flex: 1, textAlign: 'left' }}>{name}</span>
                  </button>
                  {paging?.loading && <span className="trk-project-loading lt-dots" role="status"
                    aria-label={group.length ? 'Loading more threads' : 'Loading threads'}>
                    <i /><i /><i />
                  </span>}
                  {paging?.retry && <button type="button" className="trk-nav-button trk-project-retry" onClick={() => void paging.retry?.()}
                    aria-label={`Retry loading ${name} threads`}>Retry</button>}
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
                    data-project-page={project?.id} aria-busy={initial || paging?.loading}
                    className={scrollable ? 'trk-project-threads trk-quiet-scroll' : undefined}>
                    {group.map(t => {
                      const pinned = t.pinned
                      const isDraft = t.id === 'THR-NEW'
                      const exiting = !present.has(t.id)
                      const archiveLabel = t.archived ? 'Restore thread' : 'Archive thread'
                      const pick = (conversationId?: string) => {
                        queryClient.setQueryData(['opened-thread', t.id], threadRows.get(t.id))
                        return selectThread(t.channelId, t.id, !conversationId && order.indexOf(t) < currentIndex ? 'up' : 'down', conversationId)
                      }
                      return <div key={t.id} data-move-key={`thread:${t.id}`} className={isDraft ? 'trk-thread-enter' : undefined}
                        data-exiting={exiting ? '' : undefined} inert={exiting}
                        onAnimationEnd={event => {
                          if (event.target !== event.currentTarget) return
                          if (exiting) setShown(previous => ({ ...previous, rows: previous.rows.filter(row => row.id !== t.id) }))
                          else if (!isDraft) event.currentTarget.classList.remove('trk-thread-enter')
                        }}>
                        <ThreadNest threadId={t.id} nestedCount={t.nestedCount} enabled={open && !isDraft}
                          on={t.on} running={t.running} selectedId={selConversationId}
                          pick={session => pick(session.id)}>
                          <ThreadCard pattern={pattern} row={{ ...t, agent: t.agentId ?? t.agentLabel, channel: t.native ? undefined : t.channelId,
                            project: id === 'pinned' ? t.project : undefined, on: t.on && !selConversationId,
                            pick: isDraft ? undefined : () => pick() }} />
                          {!isDraft && <>
                            {t.ownerId === userId && <button type="button" className="trk-nav-button trk-thread-archive"
                              title={archiveLabel} aria-label={archiveLabel} disabled={archive.isPending}
                              onClick={() => archive.mutate({ threadId: t.id, status: t.archived ? 'active' : 'archived' })}>
                              <Icon name={t.archived ? 'archiveRestore' : 'archive'} size={10} />
                            </button>}
                            <button type="button" className="trk-nav-button trk-sidebar-pin"
                              title={pinned ? 'Unpin thread' : 'Pin thread'} aria-label={pinned ? 'Unpin thread' : 'Pin thread'}
                              aria-pressed={pinned} onClick={() => toggleSidebarItem('pinnedThreads', t.id)}>
                              <Icon name="pin" size={10} />
                            </button>
                          </>}
                        </ThreadNest>
                      </div>
                    })}
                    {reserved > 0 && <div aria-hidden="true" className="trk-project-reserved"
                      style={{ height: `calc(${reserved} * var(--trk-thread-h))` }} />}
                  </div>
                </Fold>
              </section>
            })}
          </ThreadList>
          <footer className="trk-sidebar-footer">
            {!isDesktopApp() && <>
              <span style={ellipsis}>{branch ?? rows.find(t => t.on)?.project}</span>
              <span style={ellipsis} title={summary}>{summary}</span>
            </>}
          </footer>
        </div>}
      </div>
      {!sbFold && <span onMouseDown={dragStart} title="Drag to resize" className="hov-resize" />}
    </aside>
  )
}
