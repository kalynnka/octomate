import { Fragment, memo, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { goLedgerTarget, isWorkbenchEmpty, syncRails, useConsole } from '@/state/console'
import { Icon } from '@/components/Icon'
import { chipLabel, ellipsis, label, microSection, mono, serif } from '@/components/text'
import { Disclose, Fold } from '@/components/Fold'
import { Skeleton } from '@/components/Skeleton'
import { TextSwap } from '@/components/TextSwap'
import { useNearViewport } from '@/lib/useNearViewport'
import { useAgents } from '@/lib/api/hooks'
import { AgentLabel } from '@/features/chat/cards'
import { traceHeader, useChatRows } from '@/features/chat/useChatRows'
import type { SessionKind, SessionTone } from '@/lib/api/types'
import { useThreadTimeline, type TlEvent, type TlKind } from './model'
import { useTimelineSearch } from './useTimelineSearch'

const WARM = 'color-mix(in srgb, var(--color-accent) 68%, var(--fg-1))'
const MUTED = 'color-mix(in srgb, var(--fg-2) 60%, var(--fg-3))'

interface DotSpec {
  tag: string
  color: string
  round?: boolean
  filled?: boolean
  dashed?: boolean
}

const KS: Record<TlKind, DotSpec> = {
  turn: { tag: 'trn', color: 'var(--fg-2)', round: true, filled: true },
  msg: { tag: 'msg', color: 'color-mix(in srgb, var(--fg-2) 80%, var(--fg-1))', round: true, filled: true },
  think: { tag: 'thk', color: MUTED, round: true },
  plan: { tag: 'pln', color: WARM, round: true },
  tool: { tag: 'tol', color: 'var(--fg-2)' },
  write: { tag: 'wrt', color: 'var(--color-accent)', filled: true },
  ask: { tag: 'ask', color: 'var(--color-accent)', filled: true },
  sub: { tag: 'sub', color: 'var(--fg-1)', dashed: true },
  card: { tag: 'crd', color: WARM, filled: true },
  end: { tag: 'end', color: MUTED, round: true, filled: true },
  cancel: { tag: 'cancel', color: MUTED },
  wait: { tag: 'nxt', color: 'var(--color-accent)', dashed: true },
}

/** Trailing row of the live run — not a ledger card, so it neither jumps nor counts. */
const WAIT_ROW: TlEvent = { k: 'wait', title: '', sub: '', t: '', uid: '', tgt: '' }

type TimelineRow = TlEvent & { trace?: { key: string; open: boolean; count: number } }

const DASH_V = 'repeating-linear-gradient(180deg, var(--trk-vline) 0 3px, transparent 3px 6px)'
const DASH_H = 'repeating-linear-gradient(90deg, var(--trk-vline) 0 2px, transparent 2px 4px)'
const FOLD_MOTION = 'opacity var(--motion-base) var(--ease-out), transform var(--motion-base) var(--ease-out)'

const KIND_COLOR: Record<SessionKind, string> = {
  entry: 'var(--fg-3)',
  summon: WARM,
  teleport: 'var(--fg-1)',
  ingest: 'var(--fg-2)',
}

const TONE_COLOR: Record<SessionTone, string> = {
  accent: 'var(--color-accent)',
  gold: WARM,
  sage: 'var(--fg-2)',
  teal: 'var(--fg-1)',
  ghost: 'var(--fg-3)',
}

const skeletonBars = [
  { w: '52%', delay: '.4s' },
  { w: '34%', delay: '.8s' },
  { w: '61%', delay: '1.2s' },
]

function matchPreview(text: string, pattern: RegExp) {
  const match = pattern.exec(text)
  if (!match) return
  const start = Math.max(0, match.index - 32)
  const end = match.index + match[0].length + 56
  return <span className="trk-timeline-match">
    {start > 0 && '…'}
    {text.slice(start, end).split(pattern).map((part, i) => i % 2 ? <mark key={i}>{part}</mark> : part)}
    {end < text.length && '…'}
  </span>
}

const skeletonRows = [72, 49, 86, 65, 47, 78, 55].map(width => <div key={width}>
  <span className="lt-skeleton" style={{ width: width + '%' }} />
  <span className="lt-skeleton" />
</div>)

function EarlierEvents() {
  const pending = useConsole(s => s.loadingOlder)
  return pending && <span className="trk-timeline-history lt-skeleton" aria-hidden="true" />
}

function HistoryHint() {
  const pending = useConsole(s => s.loadingOlder)
  if (!pending) return null
  return <span className="trk-history-loading">
    Loading earlier messages
    <span className="lt-dots" aria-hidden="true"><i /><i /><i /></span>
  </span>
}

/** Per-session event index of the thread. */
export function TimelinePanel({ actions }: { actions?: ReactNode }) {
  const [filter, setFilter] = useState('')
  const query = filter.trim()
  const [searchFolds, setSearchFolds] = useState<Record<string, boolean>>({})
  const history = useTimelineSearch(query)
  const rail = useRef<HTMLDivElement>(null)
  const events = useRef<HTMLDivElement>(null)
  const { data: agents } = useAgents(true, false)
  const {
    selThreadId,
    loading,
    sessions,
    runsBySession,
    route,
    eventTally,
    runCount,
    running,
  } = useThreadTimeline(!!query)
  const folds = useConsole((s) => s.tlFold)
  const tlFold = query ? searchFolds : folds
  const empty = useConsole(isWorkbenchEmpty)
  const ntOn = useConsole((s) => s.ntOn)
  const ntStarted = useConsole((s) => s.ntStarted)
  const { toggleTimelineFold, revealLedgerUid, loadOlder } = useConsole((s) => s.actions)
  const { renderedRows, earlier } = useChatRows()
  const open = useConsole(s => s.open)
  const traces = useMemo(() => {
    const headers = new Map<string, TimelineRow>()
    const visible = new Set<string>()
    for (const row of renderedRows) {
      if (row.kind === 'tool' || row.kind === 'think') visible.add(row.uid)
      if (row.kind !== 'trace') continue
      const { key, summary, hasTools, live } = traceHeader(row)
      const expanded = open[key] ?? row.active
      headers.set(row.uid, {
        k: hasTools ? 'tool' : 'think', title: summary, live, sub: '', t: '', tgt: key, uid: row.uid,
        trace: { key, open: expanded, count: row.items.length },
      })
      if (expanded) for (const item of row.items) visible.add(item.uid)
    }
    return { headers, visible }
  }, [renderedRows, open])

  function toggleFold(key: string) {
    if (query) setSearchFolds(prev => ({ ...prev, [key]: !prev[key] }))
    else toggleTimelineFold(key)
  }

  const matches = new Map<TlEvent, { title?: ReactNode; sub?: ReactNode }>()
  const pattern = query ? new RegExp('(' + query.replace(/[.*+?^$(){}|[\]\\]/g, '\\$&') + ')', 'iu') : null
  if (pattern) {
    for (const { head, events } of runsBySession.flat()) {
      for (const event of head ? [head, ...events] : events) {
        const title = event.k === 'msg' || event.k === 'turn' ? undefined : matchPreview(event.title, pattern)
        const sub = matchPreview(event.sub, pattern)
        if (title || sub) matches.set(event, { title, sub })
      }
    }
  }
  const count = matches.size + history.total
  useLayoutEffect(() => {
    if (query) rail.current?.scrollTo({ top: 0 })
    syncRails('chat')
  }, [query])
  const oldest = renderedRows[0]?.uid
  const latest = renderedRows.at(-1)?.uid
  const shown = useRef(new Set<string>())
  useLayoutEffect(() => {
    if (query || matchMedia('(prefers-reduced-motion: reduce)').matches) return
    // Loading a run's prompt can remount its existing cards. Reveal only new
    // anchors, starting beside the rows the reader was already looking at.
    const cards = events.current!.querySelectorAll<HTMLElement>('[data-uid]')
    const next = new Set<string>()
    let delay = 0
    for (let i = cards.length - 1; i >= 0; i--) {
      const card = cards[i]
      const uid = card.dataset.uid!
      next.add(uid)
      if (cards.length <= shown.current.size || shown.current.has(uid) || delay >= 100) continue
      card.animate([{ opacity: 0.6 }, { opacity: 1 }], {
        duration: 180, delay, easing: 'ease-out', fill: 'backwards',
      })
      delay += 5
    }
    shown.current = next
  }, [oldest, latest, query])
  useLayoutEffect(() => {
    if (!running || query) return
    // A live group scrolls internally once it fills its chat viewport.
    // The timeline can keep growing without another chat scroll.
    const pane = rail.current!
    let end = pane.scrollHeight - pane.clientHeight
    const observer = new ResizeObserver(() => {
      // A new batch can extend the timeline before the last scroll event fires.
      const wasAtEnd = end - pane.scrollTop < 2
      end = pane.scrollHeight - pane.clientHeight
      syncRails('live', wasAtEnd)
    })
    observer.observe(events.current!)
    observer.observe(pane)
    return () => observer.disconnect()
  }, [running, query])

  const counts = selThreadId ? `${sessions.length} cnv · ${runCount} runs · ${eventTally} msg` : ''
  const browsing = !query && !ntOn && !loading && sessions.length > 0
  const fillable = browsing && earlier && !Object.values(folds).some(Boolean)

  return (
    <>
      <div className="trk-workbench-file-filter">
        <label><Icon name="search" size={10} /><input type="search" aria-label="Search messages" placeholder="Search messages…"
          value={filter} maxLength={256} disabled={!sessions.length} onChange={event => { setFilter(event.target.value); setSearchFolds({}) }}
          onKeyDown={event => {
            if (event.nativeEvent.isComposing) return
            if (event.key === 'Escape' && filter) {
              event.preventDefault()
              setFilter('')
            }
            if (event.key === 'Enter') {
              const first = matches.keys().next().value
              if (history.hits.length) void history.open(history.hits[0])
              else if (first) void revealLedgerUid(first.uid)
            }
          }} /></label>
        {actions}
      </div>
      {query ? (
        <div className="trk-timeline-route">
          <span role="status">{history.searching ? 'Searching…' : count ? `${count} ${count === 1 ? 'result' : 'results'}` : history.error ? 'Search incomplete' : 'No matches'}</span>
          {history.more && <button type="button" className="trk-nav-button" disabled={history.paging}
            onClick={() => void history.loadMore()}>{history.paging ? 'Loading…' : 'More results'}</button>}
        </div>
      ) : (route !== '—' || loading || (selThreadId && !ntOn)) && (
        <div className="trk-timeline-route trk-header-roll">
          {loading && route === '—' ? <span className="lt-skeleton" /> : <TextSwap title={route} style={ellipsis}>{route}</TextSwap>}
          <HistoryHint />
        </div>
      )}
      <div
        id="trk-timeline"
        ref={rail}
        data-fillable={fillable ? '' : undefined}
        data-searching={query ? '' : undefined}
        className="trk-quiet-scroll"
        onScroll={() => syncRails('timeline')}
        onWheel={event => {
          if (!ntOn && !query && !event.ctrlKey && event.deltaY < 0 && event.currentTarget.scrollTop <= 1) loadOlder()
        }}
        style={{ overflowY: 'auto', overflowX: 'hidden', minHeight: 0, padding: '0 0 12px' }}
      >
        {loading && <div className="trk-timeline-placeholder trk-timeline-skeleton" aria-hidden="true">
          <span className="lt-skeleton" /><span className="lt-skeleton" />
          {skeletonRows}
        </div>}
        {history.error && <div role="alert" className="trk-timeline-error">{history.error}</div>}
        {pattern && history.hits.length > 0 && <div className="trk-timeline-earlier">
          <div style={microSection}>Earlier messages</div>
          {history.hits.map(hit => <button key={hit.id} type="button" className="trk-nav-button hov-wash"
            aria-busy={history.opening === hit.id} onClick={() => void history.open(hit)}>
            <strong>{hit.role === 'user' ? 'User' : 'Assistant'}</strong>
            {matchPreview(hit.excerpt, pattern)}
          </button>)}
        </div>}
        <div ref={events} className={browsing ? 'trk-timeline-fill' : undefined}>
          {sessions.map((ses, si) => {
            const kColor = KIND_COLOR[ses.kind]
            const runs = runsBySession[si]
            const results = query ? runs.map(({ head, events }) => ({
              prompt: head && matches.get(head)?.sub,
              rows: events.filter(event => matches.has(event)),
            })) : null
            if (results && !results.some(({ prompt, rows }) => prompt || rows.length)) return null
            const folded = !!tlFold[ses.id]
            const msgCount = runs.reduce((n, run) => n + run.events.length, 0)
            return (
              <Fragment key={ses.id}>
                {/* The sticky header needs an opaque bed; the hover wash rides on top of it. */}
                <div style={{ position: 'sticky', top: 0, zIndex: 3, background: 'var(--card-bg)' }}>
                  <button type="button" aria-expanded={!folded} aria-controls={`trk-session-${si}`}
                    onClick={() => toggleFold(ses.id)}
                    title="Fold / unfold conversation"
                    className="hov-wash trk-nav-button"
                    style={{ display: 'block', width: '100%', position: 'relative', padding: '8px 10px 8px 28px', cursor: 'pointer' }}
                  >
                    <i
                      style={{
                        position: 'absolute',
                        left: 10,
                        top: 11,
                        width: 9,
                        height: 9,
                        boxSizing: 'border-box',
                        border: `2px solid ${kColor}`,
                        background: 'var(--card-bg)',
                      }}
                    />
                    <div style={{ display: 'flex', alignItems: 'center', gap: 7 }}>
                      <Disclose
                        open={!folded}
                        style={{ ...mono(10), color: 'var(--fg-3)', width: 11, textAlign: 'center', flexShrink: 0 }}
                      />
                      <span title={ses.name ?? ses.id} style={{ ...mono(10, 700), color: 'var(--color-accent)', flex: 1, minWidth: 0, ...ellipsis }}>
                        <TextSwap>{ses.name ?? ses.id}</TextSwap>
                      </span>
                      <span className="trk-badge"
                        style={{
                          ...chipLabel,
                          color: kColor,
                          border: `1px solid ${kColor}`,
                          padding: '1px 4px',
                          minWidth: 0,
                          maxWidth: '25%',
                          ...ellipsis,
                        }}
                      >
                        <TextSwap>{ses.kind}</TextSwap>
                      </span>
                      {ses.status !== 'ingested' && <span style={{ ...label(7.5, '.12em'), color: TONE_COLOR[ses.tone], minWidth: 0, maxWidth: '25%', ...ellipsis }}>
                        <TextSwap>{`● ${ses.status}`}</TextSwap>
                      </span>}
                    </div>
                    <div style={{ display: 'flex', alignItems: 'baseline', gap: 7, marginTop: 3, paddingLeft: 18 }}>
                      <span
                        style={{
                          ...serif(11),
                          color: 'var(--fg-3)',
                          fontStyle: 'italic',
                          lineHeight: 1.45,
                          flex: 1,
                          minWidth: 0,
                          overflowWrap: 'anywhere',
                          display: '-webkit-box',
                          WebkitBoxOrient: 'vertical',
                          WebkitLineClamp: 2,
                          overflow: 'hidden',
                        }}
                      >
                        <TextSwap>{ses.reason}</TextSwap>
                      </span>
                      <span style={{ ...mono(8), color: 'var(--fg-3)', flexShrink: 0 }}><TextSwap>{ses.t}</TextSwap></span>
                    </div>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 7, paddingLeft: 18 }}>
                      <span style={{ ...mono(7.5), color: 'var(--fg-3)', flex: '1 0 auto', whiteSpace: 'nowrap' }}>
                        <TextSwap>{`${runs.length} ${runs.length === 1 ? 'run' : 'runs'} · ${msgCount} msg`}</TextSwap>
                      </span>
                      {/* A long conversation's strip outgrows the rail; it gives up its oldest runs first. */}
                      <div
                        style={{
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'flex-end',
                          gap: 4,
                          minWidth: 0,
                          overflow: 'hidden',
                        }}
                      >
                        {runs.map(
                          (run, ri) =>
                            run.events.length > 0 && (
                              <span
                                key={ri}
                                title={`R${String(ri + 1).padStart(2, '0')}`}
                                style={{
                                  display: 'flex',
                                  alignItems: 'flex-end',
                                  gap: 2,
                                  flexShrink: 0,
                                  paddingLeft: 4,
                                  borderLeft: '1px solid var(--line-divider)',
                                }}
                              >
                                {run.events.map((ev, ei) => (
                                  <i
                                    key={ei}
                                    style={{
                                      display: 'block',
                                      width: 3,
                                      height: ev.k === 'sub' ? 9 : ev.k === 'msg' ? 7 : 5,
                                      background: ev.live ? 'var(--color-accent)' : KS[ev.k].color,
                                    }}
                                  />
                                ))}
                              </span>
                            ),
                        )}
                      </div>
                    </div>
                  </button>
                  {browsing && si === 0 && <EarlierEvents />}
                </div>
                {browsing && si === 0 && <div className="trk-timeline-space lt-skeleton" aria-hidden="true" />}
                <Fold open={!folded}>
                  <div id={`trk-session-${si}`} style={{ padding: '2px 0 8px' }}>
                    {runs.map((run, ri) => {
                      const isLive = running && si === sessions.length - 1 && ri === runs.length - 1
                      // Search still indexes every call. A folded group contributes just one scroll anchor.
                      const rows: TimelineRow[] = results ? results[ri].rows : []
                      if (!results) {
                        for (const event of run.events) {
                          const header = traces.headers.get(event.uid)
                          if (header) rows.push(header)
                          if ((event.k !== 'tool' && event.k !== 'think') || traces.visible.has(event.uid)) rows.push(event)
                        }
                        if (isLive) rows.push(WAIT_ROW)
                      }
                      const prompt = results?.[ri].prompt
                      if (results && !prompt && !rows.length) return null
                      const branches = rows.map(ev => ev.trace?.key ?? ev.k)
                      const lastBranch = branches.findLastIndex(kind => kind !== branches.at(-1)) + 1
                      const key = `${ses.id}/${run.head?.uid ?? 'open'}`
                      const runFolded = !prompt && !!tlFold[key]
                      const chip = run.head ? run.head.chip : ses.hop ? 'brief' : 'open'
                      // Only a user's own turn heads its run without a chip.
                      const user = chip === undefined
                      return (
                        <Fragment key={key}>
                          <button type="button" aria-expanded={prompt ? undefined : !runFolded} aria-controls={prompt ? undefined : `trk-run-${si}-${ri}`}
                            data-uid={run.head?.uid}
                            onClick={() => prompt && run.head ? revealLedgerUid(run.head.uid) : toggleFold(key)}
                            title={prompt ? 'Jump to this moment in the ledger' : 'Fold / unfold run'}
                            className="hov-wash trk-nav-button"
                            style={{
                              display: 'block', width: '100%',
                              position: 'relative',
                              padding: '6px 12px 6px 48px',
                              cursor: 'pointer',
                              opacity: folded ? 0 : 1,
                              transform: folded ? 'translateY(-4px)' : 'none',
                              transition: FOLD_MOTION,
                              transitionDelay: `${40 + Math.min(ri, 4) * 50}ms`,
                            }}
                          >
                            {!runFolded && rows.length > 0 && (
                              <span style={{ position: 'absolute', left: 34, top: 13, bottom: 0, width: 1, background: DASH_V }} />
                            )}
                            <i
                              style={{
                                position: 'absolute',
                                left: 30,
                                top: 9,
                                width: 9,
                                height: 9,
                                boxSizing: 'border-box',
                                borderRadius: user ? 9999 : 0,
                                background: user ? KS.turn.color : 'var(--card-bg)',
                                border: `1.5px solid ${user ? KS.turn.color : WARM}`,
                              }}
                            />
                            <div style={{ display: 'flex', alignItems: 'baseline', gap: 6 }}>
                              <span
                                style={{
                                  ...mono(7.5, 700),
                                  letterSpacing: '.06em',
                                  color: isLive ? 'var(--color-accent)' : 'var(--fg-3)',
                                  flexShrink: 0,
                                }}
                              >
                                R{String(ri + 1).padStart(2, '0')}
                              </span>
                              <span style={{ ...mono(9.5, 700), color: 'var(--fg-1)', ...ellipsis, minWidth: 0 }}>
                                {run.head?.title ?? (ses.hop ? 'brief' : 'agent')}
                              </span>
                              {chip && (
                                <span className="trk-badge"
                                  style={{
                                    ...label(6.5, '.1em'),
                                    color: WARM,
                                    border: '1px solid currentColor',
                                    padding: '0 3px',
                                    flexShrink: 0,
                                  }}
                                >
                                  {chip}
                                </span>
                              )}
                              <span style={{ flex: 1 }} />
                              {isLive && (
                                <span style={{ ...mono(7.5, 700), color: 'var(--color-accent)', flexShrink: 0 }}>● live</span>
                              )}
                              <span style={{ ...mono(7.5), color: 'var(--fg-3)', flexShrink: 0 }}>{run.head?.t ?? ses.t}</span>
                              {!prompt && <Disclose
                                open={!runFolded}
                                style={{ ...mono(9), color: 'var(--fg-3)', width: 9, textAlign: 'center', flexShrink: 0 }}
                              />}
                            </div>
                            <div
                              style={{
                                marginTop: 2,
                                ...serif(11.5),
                                fontStyle: 'italic',
                                lineHeight: 1.45,
                                color: 'var(--fg-2)',
                                display: '-webkit-box',
                                WebkitBoxOrient: 'vertical',
                                WebkitLineClamp: prompt ? undefined : 2,
                                overflow: 'hidden',
                              }}
                            >
                              {prompt ?? run.head?.sub ?? (ses.hop || ses.reason)}
                            </div>
                            {runFolded && (
                              <div className="lt-fade-in" style={{ marginTop: 3, ...microSection, color: 'var(--fg-3)' }}>
                                {run.events.length} msg · folded
                              </div>
                            )}
                          </button>
                          <Fold open={!runFolded}>
                            <div id={`trk-run-${si}-${ri}`}>
                              {rows.map((ev, ei) => (
                                <EventCard key={ev.tgt} {...ev} match={matches.get(ev)}
                                  iconUrl={ev.k === 'msg' ? agents?.find(agent => agent.id === ev.agentId)?.icon_url : undefined}
                                  joined={branches[ei - 1] === branches[ei]} continues={branches[ei + 1] === branches[ei]}
                                  branch={ei < lastBranch ? 'through' : ei === lastBranch ? 'last' : undefined}
                                  runFolded={runFolded} foldDelay={40 + Math.min(ei, 7) * 28} />
                              ))}
                            </div>
                          </Fold>
                        </Fragment>
                      )
                    })}
                    {runs.length === 0 && (
                      <div
                        style={{
                          padding: '3px 12px 3px 46px',
                          ...serif(11),
                          fontStyle: 'italic',
                          color: 'var(--fg-3)',
                          lineHeight: 1.5,
                        }}
                      >
                        no messages indexed for this conversation
                      </div>
                    )}
                  </div>
                </Fold>
              </Fragment>
            )
          })}
        </div>
        {(empty || (ntOn && !ntStarted)) && (
          <div className="lt-fade-in">
            <div style={{ position: 'relative', display: 'flex', alignItems: 'center', gap: 7, padding: '12px 10px 8px 28px' }}>
              <i
                style={{
                  position: 'absolute',
                  left: 10,
                  top: 15,
                  width: 9,
                  height: 9,
                  boxSizing: 'border-box',
                  border: '2px dashed var(--fg-3)',
                  background: 'var(--card-bg)',
                }}
              />
              <span style={{ width: 11, flexShrink: 0 }} />
              <span style={{ ...mono(10, 700), color: 'var(--fg-3)', letterSpacing: '.04em', flex: 1 }}>{empty ? 'Thread activity' : 'CNV-····'}</span>
              {ntOn && <span className="trk-badge"
                style={{
                  ...chipLabel,
                  color: 'var(--fg-3)',
                  border: '1px dashed var(--line-divider)',
                  padding: '1px 4px',
                  flexShrink: 0,
                }}
              >
                entry
              </span>}
              {ntOn && <span style={{ ...label(7.5, '.12em'), color: 'var(--fg-3)', flexShrink: 0 }}>○ pending</span>}
            </div>
            <div className="trk-timeline-ghost" aria-hidden="true" style={{ padding: '2px 0 8px' }}>
              <div style={{ position: 'relative', padding: '8px 12px 6px 48px' }}>
                <span
                  style={{
                    position: 'absolute',
                    left: 34,
                    top: 14,
                    bottom: 0,
                    width: 1,
                    background: 'repeating-linear-gradient(180deg, var(--trk-vline) 0 4px, transparent 4px 8px)',
                  }}
                />
                <i
                  style={{
                    position: 'absolute',
                    left: 30,
                    top: 10,
                    width: 9,
                    height: 9,
                    boxSizing: 'border-box',
                    borderRadius: 9999,
                    border: '1.5px dashed var(--fg-3)',
                    background: 'var(--card-bg)',
                  }}
                />
                <div style={{ display: 'flex', alignItems: 'center', gap: 7 }}>
                  <span style={{ width: 16, height: 5, background: 'var(--surface-sunken)', flexShrink: 0 }} />
                  <span style={{ width: '46%', height: 6, background: 'var(--surface-sunken)' }} />
                  <span style={{ flex: 1 }} />
                  <span style={{ width: 26, height: 5, background: 'var(--surface-sunken)', flexShrink: 0 }} />
                </div>
                <span style={{ display: 'block', marginTop: 7, width: '78%', height: 5, background: 'var(--surface-sunken)' }} />
              </div>
              {skeletonBars.map((b, i) => (
                <div
                  key={i}
                  style={{
                    position: 'relative',
                    display: 'flex',
                    alignItems: 'center',
                    gap: 8,
                    padding: '6px 12px 6px 60px',
                    animationDelay: b.delay,
                  }}
                >
                  <span
                    style={{
                      position: 'absolute',
                      left: 34,
                      top: 0,
                      bottom: i === skeletonBars.length - 1 ? '50%' : 0,
                      width: 1,
                      background: 'repeating-linear-gradient(180deg, var(--trk-vline) 0 4px, transparent 4px 8px)',
                    }}
                  />
                  <span style={{ position: 'absolute', left: 34, top: '50%', width: 12, height: 1, background: DASH_H }} />
                  <i
                    style={{
                      position: 'absolute',
                      left: 47,
                      top: 'calc(50% - 3px)',
                      width: 7,
                      height: 7,
                      boxSizing: 'border-box',
                      border: '1px dashed var(--fg-3)',
                      background: 'var(--card-bg)',
                    }}
                  />
                  <span style={{ width: 27, height: 5, background: 'var(--surface-sunken)', flexShrink: 0 }} />
                  <span style={{ width: b.w, height: 5, background: 'var(--surface-sunken)' }} />
                  <span style={{ flex: 1 }} />
                  <span style={{ width: 22, height: 5, background: 'var(--surface-sunken)', flexShrink: 0 }} />
                </div>
              ))}
            </div>
          </div>
        )}
      </div>
      <div className="trk-workbench-sidebar-footer trk-timeline-summary">
        {loading ? <Skeleton label="Loading timeline" style={{ flex: 1, paddingRight: '15%' }} />
          : <TextSwap title={counts} style={ellipsis}>{counts}</TextSwap>}
      </div>
    </>
  )
}

type EventProps = TimelineRow & {
  match?: { title?: ReactNode; sub?: ReactNode }
  iconUrl?: string | null
  joined: boolean
  continues: boolean
  branch?: 'through' | 'last'
  runFolded: boolean
  foldDelay: number
}

// Keep the title, preview and button at their natural height even offscreen.
const EventCard = memo(function EventCard({
  match, iconUrl, joined, continues, branch, runFolded, foldDelay, ...ev
}: EventProps) {
  const [near, observe] = useNearViewport('#trk-timeline')
  const { toggleCardOpen, openFile, revealLedgerUid } = useConsole(s => s.actions)
  const ks = KS[ev.k]
  const trace = ev.trace
  const file = ev.file
  const wait = ev.k === 'wait'
  const resolved = (ev.k === 'write' || ev.k === 'ask') && ev.resolved
  const tone = ev.live ? 'var(--color-accent)' : resolved ? MUTED : ks.color
  const badgeColor = ev.badge?.label === 'failed' ? 'var(--color-red)' : WARM
  return (
    <div style={{ position: 'relative' }}>
      <button ref={observe} type="button" disabled={wait}
        data-uid={wait || trace?.open ? undefined : ev.uid}
        data-event={trace ? 'trace' : ev.k}
        data-trace-key={trace?.key}
        aria-expanded={trace?.open}
        onClick={wait ? undefined : () => trace ? toggleCardOpen(trace.key, trace.open) : match ? revealLedgerUid(ev.uid) : goLedgerTarget(ev.tgt)}
        title={
          trace ? ev.title : wait
            ? 'Waiting for the next message from the live run'
            : 'Jump to this moment in the ledger'
        }
        className="hov-wash trk-nav-button"
        style={{
          display: 'block', width: '100%',
          position: 'relative',
          padding: `4px ${file ? 36 : 12}px 4px 60px`,
          cursor: wait ? 'default' : 'pointer',
          animation: wait ? 'trkWait 1.6s ease-in-out infinite' : undefined,
          opacity: runFolded ? 0 : 1,
          transform: runFolded ? 'translateY(-4px)' : 'none',
          transition: FOLD_MOTION,
          transitionDelay: runFolded ? '0ms' : `${foldDelay}ms`,
        }}
      >
        {near || wait || match || ev.badge ? <>
          {branch && <span
            style={{
              position: 'absolute',
              left: 34,
              top: 0,
              bottom: branch === 'last' ? 'calc(100% - 11px)' : 0,
              width: 1,
              background: DASH_V,
            }}
          />}
          {!joined && <span style={{ position: 'absolute', left: 34, top: 10, width: 13, height: 1, background: DASH_H }} />}
          {(joined || continues) && <span style={{
            position: 'absolute', left: 50, top: joined ? 0 : 10, bottom: continues ? 0 : 'calc(100% - 11px)',
            width: 1, background: tone, opacity: 0.35,
          }} />}
          <i
            style={{
              position: 'absolute',
              left: 47,
              top: 7,
              width: 7,
              height: 7,
              boxSizing: 'border-box',
              borderRadius: ks.round ? '50%' : 0,
              background: ks.filled || ev.live ? tone : 'var(--card-bg)',
              border: `1px ${ks.dashed ? 'dashed' : 'solid'} ${tone}`,
            }}
          />
          {!wait && <div style={{ display: 'flex', alignItems: 'center', gap: 6, height: 13, lineHeight: '13px' }}>
            <span style={{ display: 'flex', alignItems: 'center', gap: 4, width: 28, flexShrink: 0, ...label(7.5, '.12em'), color: tone }}>
              {trace ? <><Disclose open={trace.open} style={{ display: 'flex' }} />{trace.count}</> : ks.tag}
            </span>
            <span style={{
              ...ellipsis, minWidth: 0,
              ...(trace ? mono(9) : ev.k === 'think' ? { ...serif(11), fontStyle: 'italic' } : mono(9.5, ev.k === 'tool' ? 500 : 700)),
              color: trace ? 'var(--fg-2)' : ev.k === 'think' || ev.k === 'end' ? MUTED : 'var(--fg-1)',
            }}>
              {ev.k === 'msg' ? <AgentLabel label={ev.title} iconUrl={iconUrl} />
                : match?.title ?? <TextSwap style={{ ...ellipsis }}>{ev.title}</TextSwap>}
            </span>
            {ev.badge && (
              <span className="trk-badge"
                style={{
                  ...label(6.5, '.08em'),
                  color: badgeColor,
                  border: `1px solid ${badgeColor}`,
                  padding: '0 3px',
                  flexShrink: 0,
                }}
              >
                {ev.badge.label}
              </span>
            )}
            <span style={{ flex: 1 }} />
            <span style={{ ...mono(7.5), color: 'var(--fg-3)', flexShrink: 0 }}><TextSwap>{ev.t}</TextSwap></span>
          </div>}
          {wait && (
            <div aria-label="Waiting for the next message" style={{ display: 'flex', alignItems: 'center', gap: 6, padding: '4px 0' }}>
              <span style={{ width: '46%', height: 5, background: 'var(--surface-sunken)' }} />
              <span style={{ width: '18%', height: 5, background: 'var(--surface-sunken)' }} />
            </div>
          )}
        </> : <div style={{ ...ellipsis, ...mono(9.5), height: 13, lineHeight: '13px', paddingLeft: 34 }}>{ev.title}</div>}
        {ev.sub && (
          <div
            style={{
              marginTop: 1,
              paddingLeft: 34,
              ...(ev.k === 'msg' ? serif(11) : mono(8)),
              color: ev.live ? 'var(--color-accent)' : ev.k === 'msg' ? 'var(--fg-1)' : MUTED,
              lineHeight: 1.5,
              ...ellipsis,
            }}
          >
            {match?.sub ?? (near ? <TextSwap style={{ ...ellipsis }}>{ev.sub}</TextSwap> : ev.sub)}
          </div>
        )}
      </button>
      {file && <button type="button" onClick={() => openFile(file)} title="Open in review panel"
        aria-label={`Open ${file} in review panel`} className="trk-action trk-nav-button hov-border-accent"
        style={{ position: 'absolute', top: 4, right: 12, ...mono(9, 700), color: 'var(--color-accent)', padding: '0 4px', border: '1px solid transparent' }}>→</button>}
    </div>
  )
})
