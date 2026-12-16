import { Fragment, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { goLedgerTarget, syncRails, useConsole } from '@/state/console'
import { Icon } from '@/components/Icon'
import { chipLabel, ellipsis, label, microSection, mono, serif } from '@/components/text'
import { Disclose, Fold } from '@/components/Fold'
import { Skeleton } from '@/components/Skeleton'
import { TextSwap } from '@/components/TextSwap'
import { useAgents } from '@/lib/api/hooks'
import { AgentLabel } from '@/features/chat/cards'
import type { SessionKind, SessionTone } from '@/lib/api/types'
import { useThreadTimeline, type TlEvent, type TlKind } from './model'
import { useTimelineSearch } from './useTimelineSearch'

interface DotSpec {
  tag: string
  tagColor: string
  rad: string
  fill: string
  bd: string
  bs: 'solid' | 'dashed'
  titleColor: string
}

/** Dot/tag styling per event kind — ported from the comp's KS map. */
const KS: Record<TlKind, DotSpec> = {
  turn: { tag: 'trn', tagColor: 'var(--color-teal)', rad: '9999px', fill: 'var(--color-teal)', bd: 'var(--color-teal)', bs: 'solid', titleColor: 'var(--fg-1)' },
  msg: { tag: 'msg', tagColor: 'var(--fg-2)', rad: '9999px', fill: 'var(--fg-1)', bd: 'var(--fg-1)', bs: 'solid', titleColor: 'var(--fg-1)' },
  think: { tag: 'thk', tagColor: 'var(--fg-3)', rad: '9999px', fill: 'var(--card-bg)', bd: 'var(--fg-3)', bs: 'solid', titleColor: 'var(--fg-2)' },
  plan: { tag: 'pln', tagColor: 'var(--fg-3)', rad: '9999px', fill: 'var(--card-bg)', bd: 'var(--fg-3)', bs: 'solid', titleColor: 'var(--fg-2)' },
  tool: { tag: 'tol', tagColor: 'var(--fg-3)', rad: '0', fill: 'var(--card-bg)', bd: 'var(--fg-3)', bs: 'solid', titleColor: 'var(--fg-2)' },
  write: { tag: 'wrt', tagColor: 'var(--color-gold)', rad: '0', fill: 'var(--color-gold)', bd: 'var(--color-gold)', bs: 'solid', titleColor: 'var(--fg-1)' },
  ask: { tag: 'ask', tagColor: 'var(--color-gold)', rad: '0', fill: 'var(--color-gold)', bd: 'var(--color-gold)', bs: 'solid', titleColor: 'var(--fg-1)' },
  sub: { tag: 'sub', tagColor: 'var(--color-teal)', rad: '0', fill: 'var(--card-bg)', bd: 'var(--color-teal)', bs: 'dashed', titleColor: 'var(--fg-1)' },
  card: { tag: 'crd', tagColor: 'var(--color-accent)', rad: '0', fill: 'var(--color-accent)', bd: 'var(--color-accent)', bs: 'solid', titleColor: 'var(--color-accent)' },
  end: { tag: 'end', tagColor: 'var(--fg-3)', rad: '9999px', fill: 'var(--line-color)', bd: 'var(--line-color)', bs: 'solid', titleColor: 'var(--fg-3)' },
  cancel: { tag: 'cancel', tagColor: 'var(--fg-3)', rad: '0', fill: 'var(--card-bg)', bd: 'var(--fg-3)', bs: 'solid', titleColor: 'var(--fg-2)' },
  wait: { tag: 'nxt', tagColor: 'var(--color-accent)', rad: '0', fill: 'var(--card-bg)', bd: 'var(--color-accent)', bs: 'dashed', titleColor: 'var(--fg-3)' },
}

/** Conversation-header tick colour per kind; a kind not listed ticks in --fg-1. */
const TICK: Partial<Record<TlKind, string>> = {
  turn: 'var(--color-teal)',
  msg: 'var(--fg-1)',
  think: 'var(--fg-3)',
  plan: 'var(--fg-3)',
  tool: 'var(--fg-3)',
  write: 'var(--color-gold)',
  ask: 'var(--color-gold)',
  sub: 'var(--color-teal)',
  card: 'var(--color-accent)',
}

/** Trailing row of the live run — not a ledger card, so it neither jumps nor counts. */
const WAIT_ROW: TlEvent = { k: 'wait', title: '', sub: '', t: '', uid: '', tgt: '' }

const DASH_V = 'repeating-linear-gradient(180deg, var(--trk-vline) 0 3px, transparent 3px 6px)'
const DASH_H = 'repeating-linear-gradient(90deg, var(--trk-vline) 0 2px, transparent 2px 4px)'
const FOLD_MOTION = 'opacity var(--motion-base) var(--ease-out), transform var(--motion-base) var(--ease-out)'
const SCAN_STEP = 12
const SCAN_ROWS = 20

const KIND_COLOR: Record<SessionKind, string> = {
  entry: 'var(--fg-3)',
  summon: 'var(--color-terra)',
  teleport: 'var(--color-teal)',
  ingest: 'var(--color-teal)',
}

const TONE_COLOR: Record<SessionTone, string> = {
  accent: 'var(--color-accent)',
  gold: 'var(--color-gold)',
  sage: 'var(--color-sage)',
  teal: 'var(--color-teal)',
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

/** Per-session event index of the thread. */
export function TimelinePanel({ actions }: { actions?: ReactNode }) {
  const [filter, setFilter] = useState('')
  const query = filter.trim()
  const [searchFolds, setSearchFolds] = useState<Record<string, boolean>>({})
  const history = useTimelineSearch(query)
  const rail = useRef<HTMLDivElement>(null)
  const { data: agents } = useAgents(true, false)
  const {
    selThreadId,
    loading,
    sessions,
    runsBySession,
    route,
    eventCount,
    eventTally,
    runCount,
    running,
  } = useThreadTimeline(!!query)
  const folds = useConsole((s) => s.tlFold)
  const tlFold = query ? searchFolds : folds
  const empty = useConsole(s => !s.selChannel)
  const ntOn = useConsole((s) => s.ntOn)
  const ntStarted = useConsole((s) => s.ntStarted)
  const { toggleTimelineFold, openFile, revealLedgerUid } = useConsole((s) => s.actions)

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

  const counts = selThreadId ? `${sessions.length} cnv · ${runCount} runs · ${eventTally} msg` : ''
  const opened = useRef({ thread: selThreadId, at: Date.now() })
  if (opened.current.thread !== selThreadId) opened.current = { thread: selThreadId, at: Date.now() }

  // A loaded row scans in from its top. For two seconds after a thread opens the
  // rows scan one after another down the rail; a row arriving later, such as a
  // live message, scans at once. The rail opens on its tail, so only its last
  // SCAN_ROWS take turns: waiting on the rows above, off screen, would leave the
  // rows in view blank.
  const scanFrom = Math.max(0, runCount + eventCount - SCAN_ROWS)
  const stagger = Date.now() - opened.current.at < 2000 ? SCAN_STEP : 0
  // Counts run heads and rows in render order.
  let entry = 0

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
      ) : (route !== '—' || loading) && (
        <div className="trk-timeline-route trk-header-roll">
          {route === '—' ? <span className="lt-skeleton" /> : <TextSwap title={route} style={ellipsis}>{route}</TextSwap>}
        </div>
      )}
      <div
        id="trk-timeline"
        ref={rail}
        data-searching={query ? '' : undefined}
        className="trk-quiet-scroll"
        onScroll={() => syncRails('timeline')}
        style={{ flex: 1, overflowY: 'auto', overflowX: 'hidden', minHeight: 0, padding: '0 0 12px' }}
      >
        {loading && <div className="trk-timeline-placeholder" aria-hidden="true">
          <span className="lt-skeleton" />
          <span className="lt-skeleton" />
          {[72, 49, 86, 65, 47, 78, 55].map(width => <div key={width}>
            <span className="lt-skeleton" style={{ width: width + '%' }} />
            <span className="lt-skeleton" />
          </div>)}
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
        <div>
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
                                      background: ev.live ? 'var(--color-accent)' : (TICK[ev.k] ?? 'var(--fg-1)'),
                                    }}
                                  />
                                ))}
                              </span>
                            ),
                        )}
                      </div>
                    </div>
                  </button>
                </div>
                <Fold open={!folded}>
                  <div id={`trk-session-${si}`} style={{ padding: '2px 0 8px' }}>
                    {runs.map((run, ri) => {
                      const isLive = running && si === sessions.length - 1 && ri === runs.length - 1
                      const rows = results ? results[ri].rows : isLive ? [...run.events, WAIT_ROW] : run.events
                      const prompt = results?.[ri].prompt
                      if (results && !prompt && !rows.length) return null
                      const key = `${ses.id}/${ri}`
                      const runFolded = !prompt && !!tlFold[key]
                      const chip = run.head ? run.head.chip : ses.hop ? 'brief' : 'open'
                      // Only a user's own turn heads its run without a chip.
                      const user = chip === undefined
                      return (
                        <Fragment key={ri}>
                          <button type="button" aria-expanded={prompt ? undefined : !runFolded} aria-controls={prompt ? undefined : `trk-run-${si}-${ri}`}
                            data-uid={run.head?.uid}
                            onClick={() => prompt && run.head ? revealLedgerUid(run.head.uid) : toggleFold(key)}
                            title={prompt ? 'Jump to this moment in the ledger' : 'Fold / unfold run'}
                            className="hov-wash trk-scan trk-nav-button"
                            style={{
                              display: 'block', width: '100%',
                              position: 'relative',
                              padding: '6px 12px 6px 48px',
                              cursor: 'pointer',
                              opacity: folded ? 0 : 1,
                              transform: folded ? 'translateY(-4px)' : 'none',
                              transition: FOLD_MOTION,
                              transitionDelay: `${40 + ri * 50}ms`,
                              animationDelay: `${Math.max(0, entry++ - scanFrom) * stagger}ms`,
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
                                background: user ? 'var(--color-teal)' : 'var(--card-bg)',
                                border: `1.5px solid ${user ? 'var(--color-teal)' : 'var(--color-terra)'}`,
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
                                    color: 'var(--color-terra)',
                                    border: '1px solid var(--color-terra)',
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
                            {rows.map((ev, ei) => {
                              const match = matches.get(ev)
                              const ks = KS[ev.k]
                              const indent = ev.k === 'sub' ? 16 : 0
                              const file = ev.file
                              const wait = ev.k === 'wait'
                              const resolved = (ev.k === 'write' || ev.k === 'ask') && ev.resolved
                              const tone = ev.live ? 'var(--color-accent)' : resolved ? 'var(--color-sage)' : undefined
                              const badgeColor =
                                ev.badge?.label === 'failed' ? 'var(--color-red)' : ev.badge?.tone === 'terra' ? 'var(--color-terra)' : 'var(--color-gold)'
                              return (
                                <div key={`${ev.tgt}-${ei}`} style={{ position: 'relative' }}>
                                <button type="button" disabled={wait}
                                  data-uid={wait ? undefined : ev.uid}
                                  onClick={wait ? undefined : () => match ? revealLedgerUid(ev.uid) : goLedgerTarget(ev.tgt)}
                                  title={
                                    wait
                                      ? 'Waiting for the next message from the live run'
                                      : 'Jump to this moment in the ledger'
                                  }
                                  className={wait ? 'hov-wash trk-nav-button' : 'hov-wash trk-scan trk-nav-button'}
                                  style={{
                                    display: 'block', width: '100%',
                                    position: 'relative',
                                    padding: `4px ${file ? 36 : 12}px 4px ${60 + indent}px`,
                                    cursor: wait ? 'default' : 'pointer',
                                    // One or the other: React warns on a shorthand and
                                    // its longhand in one style, even undefined.
                                    ...(wait
                                      ? { animation: 'trkWait 1.6s ease-in-out infinite' }
                                      : { animationDelay: `${Math.max(0, entry++ - scanFrom) * stagger}ms` }),
                                    opacity: runFolded ? 0 : 1,
                                    transform: runFolded ? 'translateY(-4px)' : 'none',
                                    transition: FOLD_MOTION,
                                    transitionDelay: runFolded ? '0ms' : `${40 + ei * 28}ms`,
                                  }}
                                >
                                  <span
                                    style={{
                                      position: 'absolute',
                                      left: 34,
                                      top: 0,
                                      bottom: ei === rows.length - 1 ? 'calc(100% - 11px)' : 0,
                                      width: 1,
                                      background: DASH_V,
                                    }}
                                  />
                                  <span style={{ position: 'absolute', left: 34, top: 10, width: 13 + indent, height: 1, background: DASH_H }} />
                                  <i
                                    style={{
                                      position: 'absolute',
                                      left: 47 + indent,
                                      top: 7,
                                      width: 7,
                                      height: 7,
                                      boxSizing: 'border-box',
                                      borderRadius: ks.rad,
                                      background: tone ?? ks.fill,
                                      borderWidth: 1,
                                      borderColor: tone ?? ks.bd,
                                      borderStyle: ks.bs,
                                    }}
                                  />
                                  {!wait && <div style={{ display: 'flex', alignItems: 'baseline', gap: 6 }}>
                                    <span style={{ width: 28, flexShrink: 0, ...label(6.5, '.14em'), color: tone ?? ks.tagColor }}>
                                      {ks.tag}
                                    </span>
                                    <span style={{ ...mono(9, ev.k === 'think' || ev.k === 'tool' ? 500 : 700), color: ks.titleColor, ...ellipsis, minWidth: 0 }}>
                                      {ev.k === 'msg' ? <AgentLabel label={ev.title} iconUrl={agents?.find(agent => agent.id === ev.agentId)?.icon_url} />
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
                                  {ev.sub && (
                                    <div
                                      style={{
                                        marginTop: 1,
                                        paddingLeft: 34,
                                        ...mono(8),
                                        color: ev.live ? 'var(--color-accent)' : 'var(--fg-3)',
                                        lineHeight: 1.5,
                                        ...ellipsis,
                                      }}
                                    >
                                      {match?.sub ?? <TextSwap style={{ ...ellipsis }}>{ev.sub}</TextSwap>}
                                    </div>
                                  )}
                                </button>
                                {file && <button type="button" onClick={() => openFile(file)} title="Open in review panel"
                                  aria-label={`Open ${file} in review panel`} className="trk-action trk-nav-button hov-border-accent"
                                  style={{ position: 'absolute', top: 4, right: 12, ...mono(9, 700), color: 'var(--color-accent)', padding: '0 4px', border: '1px solid transparent' }}>→</button>}
                                </div>
                              )
                            })}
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
