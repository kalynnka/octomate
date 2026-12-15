/**
 * Threads × channels sidebar — brand header, the 26px channel letter-rail,
 * the channel/thread tree, and the index footer. Ported from the comp's
 * "SIDEBAR: THREADS × CHANNELS" aside.
 */
import { useEffect, useRef, useState, type CSSProperties, type ReactNode } from 'react'
import { useShallow } from 'zustand/react/shallow'
import { Fold } from '@/components/Fold'
import { Icon } from '@/components/Icon'
import { Skeleton } from '@/components/Skeleton'
import { ThreadActivity } from '@/components/ThreadActivity'
import { TextSwap } from '@/components/TextSwap'
import { display, ellipsis, label, mono } from '@/components/text'
import { useChannels, useNestedSessions, useThreads } from '@/lib/api/hooks'
import type { NestedSession, ThreadSummary } from '@/lib/api/types'
import { channelMeta } from '@/lib/api/live'
import { useRailDrag } from '@/lib/useRailDrag'
import { useConsole } from '@/state/console'
import { threadTabId, useWorkbench } from '@/state/workbench'
import { useActivity } from '@/state/activity'

// How many of a channel's threads are rendered before the rail asks for more.
const THREAD_PAGE = 12
// How many of a thread's nested sessions show before it asks for the earlier ones.
const NESTED_PAGE = 6

interface ThreadRow {
  /** the row's own id — unique, and what React keys on */
  id: string
  nestedCount?: number
  threadKey?: string
  /** the short chip shown under the title */
  tag: string
  title: string
  agent: string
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

function ThreadCard({ row, brand, enabled, depth }: { row: ThreadRow; brand: string; enabled: boolean; depth?: number }) {
  return (
    <button type="button" aria-current={row.on ? 'page' : undefined} disabled={!row.pick}
      data-thread-id={row.id} data-running={row.running ? '' : undefined}
      onClick={row.pick} title={row.title}
      onDoubleClick={() => {
        const { selThreadId, selConversationId } = useConsole.getState()
        useWorkbench.getState().pin(threadTabId(selThreadId, selConversationId))
      }}
      className="hov-wash trk-nav-button trk-thread-pick"
      style={{ '--trk-thread-brand': brand, paddingLeft: depth === undefined ? undefined : `${14 + (depth + 1) * 20}px` } as CSSProperties}>
      <div className="trk-thread-heading">
        <i className="trk-thread-dot" style={{ visibility: row.running ? 'visible' : 'hidden' }} />
        <span className="trk-thread-title" style={{ fontSize: 12, ...ellipsis, flex: 1 }}>
          <TextSwap style={ellipsis}>{row.title}</TextSwap>
        </span>
      </div>
      <div className="trk-thread-tagline">
        <span style={{ ...mono(8.5, 700), color: brand, whiteSpace: 'nowrap', flexShrink: 0 }}><TextSwap>{row.tag}</TextSwap></span>
        <ThreadActivity id={row.id} threadKey={row.threadKey} enabled={enabled} fallback={row.agent} />
      </div>
    </button>
  )
}

/**
 * A thread's row and the subagents its sessions spawned. The nest is open while its thread is
 * open or running, and the count on the row's tag line folds it either way.
 */
function ThreadNest({ threadId, nestedCount, enabled, on, running, pick, children, brand, selectedId }: {
  threadId: string
  nestedCount: number
  enabled: boolean
  on: boolean
  running: boolean
  brand: string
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
              width="8" height="8" viewBox="0 0 10 10" fill="currentColor">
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
                  <ThreadCard brand={brand} enabled={false} depth={session.depth}
                    row={{ id: session.id, title: session.title, tag: session.tag, agent: session.agent,
                      on: on && selectedId === session.id, running: session.running && running,
                      pick: () => pick(session) }} />
                  {Array.from({ length: session.depth + 1 }, (_, level) => {
                    const next = sessions.find((item, at) => at > earlier + index && item.depth <= level)
                    const continues = next?.depth === level
                    if (level < session.depth && !continues) return null
                    return <i key={level} className="trk-thread-connector" aria-hidden="true"
                      data-branch={level === session.depth ? '' : undefined}
                      data-last={!continues ? '' : undefined} style={{ left: 30 + level * 20 }} />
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

export function ThreadsSidebar({ signedIn }: { signedIn: boolean }) {
  const channelsQuery = useChannels()
  const threadsQuery = useThreads()
  const connected = channelsQuery.data ?? []
  const threadsByCh = threadsQuery.data ?? {}
  const loading = channelsQuery.isPending || threadsQuery.isPending
  const failed = channelsQuery.isError || threadsQuery.isError
  // The rail mirrors the relay's connected channels; a channel that is gone
  // from config but still owns threads keeps a group for its history.
  const channels = [
    ...connected,
    ...Object.keys(threadsByCh)
      .filter((id) => !connected.some((c) => c.id === id))
      .map(channelMeta),
  ]
  const sbFold = useConsole((s) => s.sbFold)
  const chFold = useConsole((s) => s.chFold)
  const focusId = useConsole((s) => s.channelFocusHistory.at(-1))
  const chPins = useConsole((s) => s.chPins)
  const selThreadId = useConsole((s) => s.selThreadId)
  const selConversationId = useConsole((s) => s.selConversationId)
  const currentRunning = useConsole((s) => s.running)
  const activeKeys = new Set(useActivity(useShallow(state => Object.keys(state).filter(key => state[key] !== undefined))))
  const ntOn = useConsole((s) => s.ntOn)
  const ntStarted = useConsole((s) => s.ntStarted)
  const ntTitle = useConsole((s) => s.ntTitle)
  const ntAgent = useConsole((s) => s.ntAgent)
  const ntModel = useConsole((s) => s.ntModel)
  const mgmtOpen = useConsole((s) => s.mgmtOpen)
  const widths = useConsole((s) => s.widths)
  const railDrag = useConsole((s) => s.railDrag)
  const {
    toggleSidebar,
    toggleChannelPin,
    focusChannel,
    toggleChannel,
    selectThread,
    startNewThread,
    toggleSettings,
  } = useConsole((s) => s.actions)
  const dragStart = useRailDrag('sb', 'trk-sb-panel', 170, 420)
  // Per channel, how many rows are on show. Local because it is a property of
  // this rail's scrolling and nothing else reads it.
  const [shown, setShown] = useState<Record<string, number>>({})
  const channelList = useRef<HTMLDivElement>(null)
  const channelRail = useRef<HTMLDivElement>(null)
  const canHoverRail = useRef(false)
  const [railExpanded, setRailExpanded] = useState(false)
  const sidebarFolded = sbFold && !railExpanded
  // Scrolling to the end of a channel asks for its next page, and so does the
  // row that says how many are left — a page short enough not to overflow its
  // own box would otherwise have no way to ask.
  const reveal = (channelId: string, total: number) =>
    setShown((seen) => {
      const at = seen[channelId] ?? THREAD_PAGE
      // The same object when there is nothing to add: a new one re-renders, and
      // re-rendering fires the scroll handler again.
      return at >= total ? seen : { ...seen, [channelId]: at + THREAD_PAGE }
    })

  const orderedCh = [...channels].sort((a, b) => {
    const pa = chPins.indexOf(a.id)
    const pb = chPins.indexOf(b.id)
    if (pa >= 0 && pb >= 0) return pa - pb
    if (pa >= 0 || pb >= 0) return pa >= 0 ? -1 : 1
    return channels.indexOf(a) - channels.indexOf(b)
  })
  const isRunning = (thread: ThreadSummary) => activeKeys.has(`id:${thread.id}`)
    || (thread.channelId === 'trunkline' && thread.key !== '' && activeKeys.has(`key:${thread.key}`))
    || (currentRunning && (thread.id === selThreadId || (thread.key !== '' && thread.key === selThreadId)))
  const threadOrder = orderedCh.flatMap(c => [...(threadsByCh[c.id] ?? [])].sort((a, b) => Number(isRunning(b)) - Number(isRunning(a))))
  const currentThreadIndex = threadOrder.findIndex((t) => t.id === selThreadId || (t.key !== '' && t.key === selThreadId))
  const threadTotal = Object.values(threadsByCh).flat().length

  useEffect(() => {
    const hover = window.matchMedia('(hover: hover) and (pointer: fine)')
    const compact = window.matchMedia('(max-width: 599px), (max-height: 519px) and (max-width: 999px)')
    const sync = () => {
      canHoverRail.current = hover.matches && !compact.matches
      setRailExpanded(false)
    }
    sync()
    hover.addEventListener('change', sync)
    compact.addEventListener('change', sync)
    return () => {
      hover.removeEventListener('change', sync)
      compact.removeEventListener('change', sync)
    }
  }, [])

  useEffect(() => {
    if (sidebarFolded || !focusId) return
    channelList.current
      ?.querySelector<HTMLElement>(`[data-channel-id="${CSS.escape(focusId)}"]`)
      ?.scrollIntoView({ block: 'nearest', behavior: 'instant' })
  }, [focusId, sidebarFolded])

  return (
    <aside
      id="trk-sb-panel"
      className="trk-sb"
      data-folded={sidebarFolded ? '' : undefined}
      data-dragging={railDrag === 'sb' ? '' : undefined}
      data-rail-expanded={railExpanded ? '' : undefined}
      onPointerMove={(event) => {
        if (event.pointerType !== 'mouse' || !canHoverRail.current) return
        if (sbFold) {
          setRailExpanded(true)
          return
        }
        const rail = channelRail.current
        if (rail) setRailExpanded(event.clientX < rail.getBoundingClientRect().right)
      }}
      onPointerLeave={() => setRailExpanded(false)}
      style={{
        width: sbFold ? 'var(--trk-rail-w, 26px)' : widths.sb ? `${widths.sb}px` : 'clamp(200px,21vw,272px)',
        flexShrink: 0,
        display: 'flex',
        flexDirection: 'column',
        borderRight: `1px solid ${sidebarFolded ? 'transparent' : 'var(--trk-rail-divider, var(--line-divider))'}`,
        backgroundColor: 'var(--card-bg)',
        minHeight: 0,
        position: 'relative',
      }}
    >
      <div
        ref={channelRail}
        aria-hidden="true"
        style={{
          position: 'absolute',
          inset: 'var(--trk-head-h, 44px) auto 0 0',
          width: 'var(--trk-rail-w, 26px)',
          background: 'var(--card-bg-hover)',
          borderRight: '1px solid var(--line-divider)',
          boxSizing: 'border-box',
          pointerEvents: 'none',
        }}
      />
      {/* On a phone the folded rail is a 36px strip: any touch on it opens
          the drawer, whose own rail then answers the letters and the gear. */}
      {sbFold && <button type="button" aria-label="Show channels" className="trk-rail-tap trk-nav-button" onClick={toggleSidebar} />}
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          gap: 10,
          padding: sidebarFolded ? 0 : '0 14px',
          position: 'relative',
          height: 'var(--trk-head-h, 44px)',
          boxSizing: 'border-box',
          borderBottom: '1px solid var(--line-divider)',
          flexShrink: 0,
        }}
      >
        {!sidebarFolded && (
          <>
            {/* The wordmark yields when the rail is squashed, so the toggle
                stays inside the panel instead of spilling over the chat title. */}
            <span
              style={{
                ...display(17),
                lineHeight: 1,
                letterSpacing: '-.01em',
                textTransform: 'uppercase',
                color: 'var(--color-ink)',
                ...ellipsis,
                minWidth: 0,
              }}
            >
              Octomate
            </span>
            <span style={{ ...label(7.5, '.18em'), color: 'var(--fg-3)', paddingTop: 3, whiteSpace: 'nowrap', flexShrink: 0 }}>
              v0.4.1
            </span>
            <span style={{ flex: 1 }} />
            <button type="button" aria-label="Channels panel" aria-expanded={!sidebarFolded} aria-controls="trk-channel-list"
              onClick={toggleSidebar}
              title="Channels panel"
              className="trk-action hov-ink-wash trk-nav-button"
              style={{
                width: 'var(--trk-btn, 22px)',
                height: 'var(--trk-btn, 22px)',
                boxSizing: 'border-box',
                flexShrink: 0,
                display: 'inline-flex',
                alignItems: 'center',
                justifyContent: 'center',
                cursor: 'pointer',
                color: 'var(--color-accent)',
                border: '1px solid var(--line-divider)',
              }}
            >
              <Icon name="panelLeft" size={13} />
            </button>
          </>
        )}
        {sidebarFolded && (
          <button type="button" aria-label="Show channels" aria-expanded="false" aria-controls="trk-channel-list"
            onClick={toggleSidebar}
            title="Show channels"
            className="trk-action hov-ink-wash trk-nav-button"
            style={{
              width: 'var(--trk-btn, 22px)',
              height: 'var(--trk-btn, 22px)',
              boxSizing: 'border-box',
              margin: '0 auto',
              display: 'inline-flex',
              alignItems: 'center',
              justifyContent: 'center',
              cursor: 'pointer',
              color: 'var(--fg-2)',
              border: '1px solid var(--line-divider)',
            }}
          >
            <Icon name="panelLeft" size={13} />
          </button>
        )}
      </div>
      {!sidebarFolded && (
        <div
          aria-hidden="true"
          style={{
            margin: '8px 14px 4px calc(var(--trk-rail-w, 26px) + 14px)',
            height: 8,
            backgroundImage:
              'repeating-linear-gradient(115deg, var(--color-accent) 0 2px, transparent 2px 9px)',
            opacity: 0.45,
            flexShrink: 0,
          }}
        />
      )}
      {!sidebarFolded && (
        <button type="button" aria-label="New trunkline thread" disabled={!signedIn}
          onClick={() => startNewThread()}
          title="New trunkline thread"
          className="trk-action hov-accent-border-wash trk-nav-button"
          style={{
            display: 'grid',
            placeItems: 'center',
            margin: '3px 14px 3px calc(var(--trk-rail-w, 26px) + 14px)',
            height: 20,
            flexShrink: 0,
            boxSizing: 'border-box',
            border: '1px dashed color-mix(in srgb, var(--color-accent) 55%, transparent)',
            color: 'var(--color-accent)',
            ...label(8, '.14em'),
            cursor: signedIn ? 'pointer' : 'default',
            opacity: signedIn ? undefined : 0.5,
          }}
        >
          <span style={{ lineHeight: 1, paddingLeft: '.14em', paddingTop: 1 }}>+ new</span>
        </button>
      )}
      <div
        id="trk-channel-list"
        ref={channelList}
        aria-busy={loading}
        className="trk-quiet-scroll"
        style={{ flex: 1, overflowY: 'auto', minHeight: 0, padding: '4px 0 10px', position: 'relative' }}
      >
          {loading && !sidebarFolded && !orderedCh.length && [58, 39, 50].map((width, index) => (
            <div key={width} className="trk-channel-placeholder" aria-hidden="true">
              <div className="trk-channel-placeholder-heading">
                <span className="lt-skeleton" />
                <span className="lt-skeleton" style={{ width }} />
                <span className="lt-skeleton trk-channel-count-placeholder" />
              </div>
              <ThreadPlaceholders group={index} />
            </div>
          ))}
          {orderedCh.map((c, index) => {
            const folded = !!chFold[c.id]
            const focused = focusId === c.id
            const pinned = chPins.includes(c.id)
            const ths = threadsByCh[c.id] ?? []
            // `selThreadId` is a row id when a thread was picked from this list, and a
            // platform key for the whole of the new-thread flow — the directive
            // addressed the thread by key, and the row id it was given is the relay's
            // answer, which the console never asks for. Both are matched, so a thread
            // is selected under either name; a key is never empty when it is one.
            const selected = (t: ThreadSummary) =>
              t.id === selThreadId || (t.key !== '' && t.key === selThreadId)
            const rows: ThreadRow[] = [
              // The placeholder stands in only until the thread it became reaches the
              // listing. On the row id it never matched, so it outlived the real row
              // and the thread showed twice.
              ...(c.id === 'trunkline' && ntOn && !ths.some(selected)
                ? [
                    {
                      id: 'THR-NEW',
                      threadKey: selThreadId,
                      tag: ntStarted ? selThreadId : 'THR-NEW',
                      title: ntTitle || 'untitled — new thread',
                      agent: `${ntAgent} · ${ntModel}`,
                      on: true,
                      running: currentRunning || activeKeys.has(`key:${selThreadId}`),
                    },
                  ]
                : []),
              ...ths.map((t) => ({
                id: t.id,
                threadKey: c.id === 'trunkline' ? t.key : undefined,
                tag: t.tag ?? t.id,
                title: t.title,
                nestedCount: t.nestedCount,
                agent: t.agentLabel,
                on: selected(t),
                running: isRunning(t),
                pick: () => selectThread(c.id, t.id, threadOrder.findIndex((row) => row.id === t.id) < currentThreadIndex ? 'up' : 'down'),
              })),
            ].sort((a, b) => Number(b.running) - Number(a.running))
            const visibleCount = Math.max(shown[c.id] ?? THREAD_PAGE, rows.filter(row => row.running).length)
            return (
              <div
                key={c.id}
                style={{ display: 'grid', gridTemplateColumns: 'var(--trk-rail-w, 26px) minmax(0, 1fr)' }}
              >
                <div style={{ position: 'relative', height: 'var(--trk-channel-row-h, 32px)' }}>
                  <button
                    type="button"
                    aria-label={`Focus ${c.label}`}
                    aria-pressed={focused}
                    onClick={() => focusChannel(c.id)}
                    title={`Focus ${c.label}`}
                    className="trk-chrail hov-wash"
                    style={{
                      position: 'absolute',
                      inset: '0 auto auto 0',
                      width: 'var(--trk-rail-w, 26px)',
                      zIndex: 2,
                      border: 0,
                      borderRight: '1px solid var(--line-divider)',
                      background: 'var(--card-bg-hover)',
                      overflow: 'hidden',
                      display: 'flex',
                      alignItems: 'center',
                      gap: 5,
                      cursor: 'pointer',
                      flexShrink: 0,
                      height: 'var(--trk-channel-row-h, 32px)',
                      boxSizing: 'border-box',
                      padding: 'var(--trk-rail-row-pad, 0 6px 0 2px)',
                    }}
                  >
                    <span
                      className="trk-chrail-letter"
                      aria-hidden="true"
                      style={{
                        width: 'var(--trk-rail-letter, 22px)',
                        height: 'var(--trk-rail-letter, 22px)',
                        flexShrink: 0,
                        display: 'inline-flex',
                        alignItems: 'center',
                        justifyContent: 'center',
                        ...mono(10, 700),
                        fontSize: 'var(--trk-rail-fs, 10px)',
                        color: focused ? 'var(--trk-on-fill)' : c.brand,
                        background: focused ? c.brand : 'transparent',
                        border: `1px solid ${focused ? c.brand : 'transparent'}`,
                        boxSizing: 'border-box',
                      }}
                    >
                      {c.id === 'codex' ? 'X' : c.label[0].toUpperCase()}
                    </span>
                    <span
                      className="trk-chrail-name"
                      aria-hidden="true"
                      style={{ background: focused ? c.brand : undefined }}
                    >
                      <span
                        style={{
                          ...label(8, '.12em'),
                          ...ellipsis,
                          minWidth: 0,
                          color: focused ? 'var(--trk-on-fill)' : c.brand,
                          flex: 1,
                          textAlign: 'left',
                        }}
                      >
                        {c.label}
                      </span>
                      <span
                        style={{
                          ...mono(7.5),
                          color: focused ? 'var(--trk-on-fill)' : 'var(--fg-3)',
                          whiteSpace: 'nowrap',
                          textAlign: 'right',
                          flexShrink: 0,
                        }}
                      >
                        {!threadsQuery.isPending && <TextSwap>{ths.length}</TextSwap>}
                      </span>
                    </span>
                  </button>
                </div>
                <div
                  data-channel-id={c.id}
                  className="hov-wash"
                  style={{
                    display: sidebarFolded ? 'none' : 'flex',
                    gridColumn: 2,
                    alignItems: 'center',
                    gap: 7,
                    height: 'var(--trk-channel-row-h, 32px)',
                    boxSizing: 'border-box',
                    padding: '0 14px',
                    cursor: 'pointer',
                    background: focused ? `color-mix(in srgb, ${c.brand} 12%, transparent)` : undefined,
                    boxShadow: focused ? `inset 3px 0 0 ${c.brand}` : undefined,
                  }}
                >
                  <button type="button" className="trk-nav-button trk-channel-toggle" aria-label={`${c.label} threads`}
                    aria-expanded={!folded} aria-controls={`trk-channel-${c.id}`}
                    onClick={() => toggleChannel(c.id)}
                    style={{ display: 'flex', alignItems: 'center', gap: 7, flex: 1, minWidth: 0, height: '100%' }}>
                  <svg className="lt-disclose" data-open={folded ? undefined : ''} aria-hidden="true"
                    width="9" height="9" viewBox="0 0 10 10" fill="currentColor"
                    style={{ color: 'var(--fg-3)', flexShrink: 0 }}>
                    <path d="m3 2 4 3-4 3Z" />
                  </svg>
                  <span style={{ ...label(10, '.16em'), color: c.brand }}>{c.label}</span>
                  <span style={{ flex: 1, borderTop: '1px solid var(--line-color)' }} />
                  <span style={{ ...mono(8), color: 'var(--fg-3)', whiteSpace: 'nowrap' }}>
                    {threadsQuery.isPending ? <span className="lt-skeleton trk-channel-count-placeholder" aria-hidden="true" /> : <TextSwap>{`${ths.length} thr`}</TextSwap>}
                  </span>
                  </button>
                  <button type="button" aria-label={`${pinned ? 'Unpin' : 'Pin'} ${c.label}`} aria-pressed={pinned}
                    onClick={(e) => {
                      e.stopPropagation()
                      toggleChannelPin(c.id)
                    }}
                    title={pinned ? 'Unpin' : 'Pin to top'}
                    className="hov-op trk-nav-button"
                    style={{
                      display: 'inline-flex',
                      alignItems: 'center',
                      flexShrink: 0,
                      color: pinned ? 'var(--color-accent)' : 'var(--fg-3)',
                      opacity: pinned ? 1 : 0.4,
                      cursor: 'pointer',
                      padding: 1,
                    }}
                  >
                    <Icon name="pin" size={10} />
                  </button>
                </div>
                {!sidebarFolded && (
                  <div id={`trk-channel-${c.id}`} data-channel-threads={c.id} aria-hidden={folded || undefined} inert={folded} style={{ gridColumn: 2, minWidth: 0 }}>
                    <Fold open={!folded}>
                    {/* Each channel scrolls under its own header, so a channel with
                        a hundred threads still leaves the ones below it reachable —
                        and gives out its rows a page at a time as one scrolls it. */}
                    <div
                      className="trk-quiet-scroll"
                      style={{ maxHeight: 300, overflowY: 'auto' }}
                      onScroll={(e) => {
                        const el = e.currentTarget
                        if (el.scrollHeight - el.scrollTop - el.clientHeight > 40) return
                        reveal(c.id, rows.length)
                      }}
                    >
                    {rows.slice(0, visibleCount).map((t) => (
                      <div key={t.id} className={t.id === 'THR-NEW' ? 'trk-thread-enter' : undefined}>
                      <div style={{ overflow: 'hidden' }}>
                      <ThreadNest threadId={t.id} nestedCount={t.nestedCount ?? 0} enabled={!folded && t.pick !== undefined} on={t.on} running={t.running}
                        brand={c.brand} selectedId={selConversationId}
                        pick={(session) => selectThread(c.id, t.id, 'down', session.id)}>
                        <ThreadCard row={{ ...t, on: t.on && !selConversationId }} brand={c.brand} enabled={!folded} />
                      </ThreadNest>
                      </div>
                      </div>
                    ))}
                    {threadsQuery.isPending && <ThreadPlaceholders group={index} />}
                    {rows.length > visibleCount && (
                      <button type="button"
                        onClick={() => reveal(c.id, rows.length)}
                        className="hov-wash trk-nav-button trk-thread-pick"
                        style={{ padding: '6px 14px 8px', ...label(7.5, '.14em'), color: 'var(--fg-3)', cursor: 'pointer' }}
                      >
                        <TextSwap>{`↓ ${rows.length - visibleCount} more`}</TextSwap>
                      </button>
                    )}
                    </div>
                    </Fold>
                  </div>
                )}
              </div>
            )
          })}
      </div>
      <div
        style={{
          flexShrink: 0,
          height: 'var(--trk-footer-h)',
          boxSizing: 'border-box',
          padding: '0 16px',
          display: 'flex',
          visibility: sidebarFolded ? 'hidden' : undefined,
          marginLeft: 'var(--trk-rail-w, 26px)',
          alignItems: 'center',
          gap: 8,
        }}
      >
        <span
          style={{
            ...mono(8, 700),
            letterSpacing: '.1em',
            color: 'var(--fg-1)',
            flexShrink: 0,
            whiteSpace: 'nowrap',
          }}
        >
          {loading ? <Skeleton label="Loading threads" /> : <TextSwap>{failed ? 'Could not load threads' : `${threadTotal} thr · ${channels.length} ch`}</TextSwap>}
        </span>
        <span style={{ flex: 1 }} />
        <span style={{ ...mono(7.5), color: 'var(--fg-3)', ...ellipsis, minWidth: 0 }}>
          {!loading && <TextSwap>{failed ? '// index unavailable' : '// end of index'}</TextSwap>}
        </span>
      </div>
      <button
        type="button"
        disabled={!signedIn}
        onClick={toggleSettings}
        title="Settings"
        aria-label="Settings"
        aria-pressed={mgmtOpen}
        className="hov-wash"
        style={{
          position: 'absolute',
          bottom: 0,
          left: 0,
          width: 'var(--trk-rail-w, 26px)',
          height: 'var(--trk-footer-h)',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'flex-start',
          gap: 7,
          padding: 0,
          overflow: 'hidden',
          boxSizing: 'border-box',
          border: 0,
          background: 'var(--card-bg-hover)',
          color: mgmtOpen ? 'var(--color-accent)' : 'var(--fg-2)',
          cursor: signedIn ? 'pointer' : 'default',
          opacity: signedIn ? undefined : 0.5,
        }}
      >
        <span style={{ width: 'var(--trk-rail-base-w, 26px)', flexShrink: 0, display: 'inline-flex', justifyContent: 'center' }}>
          <Icon name="gear" size={13} />
        </span>
        <span className="trk-settings-label" aria-hidden="true" style={label(9, '.12em')}>Settings</span>
      </button>
      {!sbFold && (
        <span
          onMouseDown={dragStart}
          title="Drag to resize"
          className="hov-resize"
          style={{
            position: 'absolute',
            top: 0,
            right: 0,
            bottom: 0,
            width: 6,
            cursor: 'col-resize',
            zIndex: 40,
          }}
        />
      )}
    </aside>
  )
}
