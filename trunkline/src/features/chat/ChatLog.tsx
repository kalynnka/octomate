import { Fragment, useEffect, useLayoutEffect, useRef, useState, type CSSProperties } from 'react'
import { nearChatBottom, syncRails, useConsole } from '@/state/console'
import { useAgents } from '@/lib/api/hooks'
import { botLabel } from '@/lib/api/fold'
import { AgentLabel, LedgerRow, TraceGroupRow } from './cards'
import { MessageContext } from './MessageReferences'
import { traceRows } from './trace'
import { chatRows } from './ledger'
import { label, mono, display, statusNote } from '@/components/text'

const CARD_MAX = 'var(--trk-card-max)'
const TRACE_REVEAL_DELAY = 300

export function ChatLog() {
  const threadId = useConsole((s) => s.selThreadId)
  const { data: agents } = useAgents(true, false)
  const detail = useConsole((s) => s.detail)
  const live = useConsole((s) => s.live)
  const replayVersion = useConsole((s) => s.replayVersion)
  const running = useConsole((s) => s.running)
  const notices = useConsole((s) => s.notices)
  const ledgerN = useConsole((s) => s.ledgerN)
  const searchContext = useConsole(s => s.searchContext)
  const ntOn = useConsole((s) => s.ntOn)
  const ntAgent = useConsole((s) => s.ntAgent)
  const ntModel = useConsole((s) => s.ntModel)
  const sbFold = useConsole((s) => s.sbFold)
  const mgmtOpen = useConsole((s) => s.mgmtOpen)
  const traceOn = useConsole((s) => s.traceOn) ?? true
  const pvOpen = useConsole((s) => s.pvOpen)
  const { onChatScroll, loadOlder } = useConsole((s) => s.actions)
  const logRef = useRef<HTMLDivElement>(null)
  const ledgerRef = useRef<HTMLDivElement>(null)
  const arrivalsRef = useRef<MutationObserver | null>(null)
  const touchY = useRef<number | null>(null)
  const following = useRef(true)
  const approval = useRef<AbortController | null>(null)
  const revealing = useRef<HTMLElement | null>(null)
  const opened = useRef<HTMLElement | null>(null)
  const dimensions = useRef({ height: 0, viewport: 0 })

  useLayoutEffect(() => {
    const records = arrivalsRef.current?.takeRecords()
    if (!records?.length || !following.current || matchMedia('(prefers-reduced-motion: reduce)').matches) return
    // Reserve the full scroll range immediately. Only the tail unfolds, with
    // the same short timing whether the replay held ten events or thousands.
    const column = ledgerRef.current!
    const rows: HTMLElement[] = []
    for (const { target, addedNodes } of records) {
      if (target !== column && !(target instanceof HTMLElement && target.matches('.trk-trace-group[open] .trk-trace-items'))) continue
      for (const row of addedNodes) {
        if (!(row instanceof HTMLElement) || row.parentElement !== target) continue
        if (target === column) row.dataset.replayed = ''
        // A newly mounted group arrives as one node, with all its events already inside.
        if (row.matches('.trk-trace-group[open]')) {
          rows.push(...row.querySelectorAll<HTMLElement>('.trk-trace-summary, .trk-trace-items > :nth-last-child(-n+8)'))
        } else rows.push(row)
      }
    }
    const tokens = getComputedStyle(column)
    const duration = parseFloat(tokens.getPropertyValue('--motion-base'))
    const easing = tokens.getPropertyValue('--ease-out').trim()
    rows.slice(-8).forEach((row, index) => {
      row.animate([
        { opacity: 0, translate: '0 -8px', clipPath: 'inset(0 -24px min(100%, 28px) -24px)' },
        { opacity: 1, translate: '0 0', clipPath: 'inset(0 -24px)' },
      ], { id: 'thread-replay', duration, delay: index * 50, easing, fill: 'backwards' })
    })
  }, [replayVersion])

  useLayoutEffect(() => {
    following.current = true
    revealing.current = null
    opened.current = null
    const log = logRef.current!
    const column = ledgerRef.current!
    const track = column.parentElement!
    let ledgerHeight = 0  // The ledger's height as last laid out, to tell what a swap took away.
    let width = log.clientWidth
    let first = column.firstElementChild
    let resizeFrame: number | undefined
    let finished = false
    const followResize = () => {
      resizeFrame = undefined
      if (finished || width !== log.clientWidth || first !== column.firstElementChild) track.style.minHeight = ''
      first = column.firstElementChild
      const height = column.offsetHeight
      if (finished || (height < ledgerHeight && nearChatBottom(2))) following.current = true
      if (following.current && log.scrollHeight > log.clientHeight) {
        // Preserve the scroll range before a fold can clamp scrollTop. Keep
        // the natural height separate so new rows first fill the freed space.
        const previous = parseFloat(getComputedStyle(track).height)
        const maxSpace = log.clientHeight - track.offsetTop - parseFloat(getComputedStyle(log).paddingBottom)
        // A reflow larger than the viewport would leave only blank space.
        track.style.minHeight = previous - height < maxSpace ? `${previous}px` : ''
        // Following never carries a card the reader just opened off the top: once it
        // would, the card's header is held there and the tail is theirs to return to.
        const card = opened.current?.isConnected ? opened.current : null
        const viewport = log.getBoundingClientRect()
        const room = card ? (card.getBoundingClientRect().top - viewport.top) * log.clientHeight / viewport.height - 8 : Infinity
        if (log.scrollHeight - log.clientHeight - log.scrollTop > room) {
          log.scrollTop += Math.max(0, Math.round(room))
          following.current = false
        } else log.scrollTop = log.scrollHeight
      }
      if (finished) syncRails('chat')
      finished = false
      ledgerHeight = height
      width = log.clientWidth
      dimensions.current = { height: log.scrollHeight, viewport: log.clientHeight }
    }
    const observer = new ResizeObserver(() => {
      // Measuring animated rows during resize delivery can trigger another layout in WebKit.
      resizeFrame ??= requestAnimationFrame(followResize)
    })
    observer.observe(log)
    observer.observe(column)
    // A run can start and finish between paints, or replace live text with
    // an equally tall saved reply that won't trigger the resize observer.
    const unsubscribe = useConsole.subscribe((state, previous) => {
      if (!previous.running || state.running || state.selThreadId !== threadId || state.selConversationId !== previous.selConversationId) return
      approval.current?.abort()
      revealing.current = null
      opened.current = null
      finished = true
      resizeFrame ??= requestAnimationFrame(followResize)
    })
    // A row that joins the tail of the ledger, or of an open group, unfolds, so what is
    // above it slides up to make room instead of jumping. A row swapped in for a taller
    // one, as when a lone call leaves its group, gives the difference back over the same
    // moment. History and older pages land as they are.
    const arrivals = new MutationObserver(records => {
      if (matchMedia('(prefers-reduced-motion: reduce)').matches) return
      const added = new Set(records.flatMap(record => [...record.addedNodes]))
      const tokens = getComputedStyle(log)
      const timing = { duration: parseFloat(tokens.getPropertyValue('--motion-base')), easing: tokens.getPropertyValue('--ease-out').trim() }
      const swapped: HTMLElement[] = []
      for (const list of new Set(records.map(record => record.target))) {
        if (!(list instanceof HTMLElement) || !list.matches('.trk-ledger-col, .trk-trace-items')) continue
        const rows = [...list.children].filter(row => row instanceof HTMLElement)
        const fresh = rows.filter(row => added.has(row))
        const removed = records.filter(record => record.target === list).flatMap(record => [...record.removedNodes]).filter(node => node instanceof HTMLElement).length
        // One row may have taken another's place; the rest must be new rows at the tail.
        const joining = fresh.slice(removed)
        const first = rows.indexOf(joining[0])
        if (removed > 1 || removed > fresh.length || joining.length > 8 || (joining.length && (first < 1 || rows.length - first !== joining.length))) continue
        swapped.push(...fresh.slice(0, removed))
        const gap = parseFloat(getComputedStyle(list).rowGap)
        for (const row of joining) {
          // The row keeps its own height while a shrinking margin and clip reveal it,
          // so text that streams in, or a fold that starts meanwhile, is never fought.
          row.animate([
            { offset: 0, marginTop: `${parseFloat(getComputedStyle(row).marginTop) - gap}px`, marginBottom: `${parseFloat(getComputedStyle(row).marginBottom) - row.offsetHeight}px`, opacity: 0, clipPath: 'inset(0 0 100% 0)' },
            { offset: 1, clipPath: 'inset(0)' },
          ], timing)
        }
      }
      const collapsed = swapped.length === 1 ? ledgerHeight - column.offsetHeight : 0
      if (collapsed > 2) swapped[0].animate([{ offset: 0, marginBottom: `${parseFloat(getComputedStyle(swapped[0]).marginBottom) + collapsed}px`, opacity: 0 }], timing)
    })
    arrivals.observe(column, { childList: true, subtree: true })
    arrivalsRef.current = arrivals
    const selectHistory = () => {
      approval.current?.abort()
      following.current = false
      revealing.current = null
    }
    log.addEventListener('ledger-jump', selectHistory)
    return () => {
      approval.current?.abort()
      unsubscribe()
      observer.disconnect()
      if (resizeFrame !== undefined) cancelAnimationFrame(resizeFrame)
      arrivals.disconnect()
      arrivalsRef.current = null
      track.style.minHeight = ''
      log.removeEventListener('ledger-jump', selectHistory)
    }
  }, [threadId])

  const cardMax = ['64%', '78%', '88%', '92%'][
    (sbFold ? 0 : 1) + (mgmtOpen ? 1 : 0) + (traceOn && !pvOpen ? 1 : 0)
  ]
  const ledger = detail?.ledger ?? []
  // Latest page first; scroll-top reveals earlier pages (loadOlder), reading
  // them off the relay once the ones in hand run out.
  const visible = ledger.slice(-ledgerN)
  const saved = new Set(ledger.map((item) => item.uid))
  const hidden = ledger.length - visible.length
  // Keep parallel calls in order while giving fast results time to arrive before the first paint.
  const [shownThrough, setShownThrough] = useState(0)
  let nextTrace: number | undefined
  const overlay = live.filter(item => {
    if (saved.has(item.uid)) return false
    if (item.kind !== 'tool' && item.kind !== 'think') return true
    if (item.kind === 'tool' && item.status === 'waiting') return true
    if (item.receivedAt === undefined || item.receivedAt <= shownThrough) return true
    if (item.kind === 'think' ? item.thinking : item.status === 'run') nextTrace ??= item.receivedAt
    return nextTrace === undefined
  })
  useEffect(() => {
    if (nextTrace === undefined) return
    const timer = setTimeout(setShownThrough, nextTrace + TRACE_REVEAL_DELAY - Date.now(), nextTrace)
    return () => clearTimeout(timer)
  }, [nextTrace])
  const items = chatRows(visible, overlay, notices
    .filter(notice => notice.position >= hidden)
    .map(notice => ({ ...notice, position: notice.position - hidden })))
  const context = searchContext?.filter(row => !items.some(item => item.uid === row.uid))
  const renderedRows = traceRows(items, running)
  const earlier = visible.length < ledger.length || detail?.earlier === true
  // Folded activity can leave the entire page in view, so an upward gesture fires no scroll event.
  const loadAtTop = (target: EventTarget) => {
    if (!earlier || ntOn || searchContext || logRef.current!.scrollTop > 1) return
    if (target instanceof Element && target.closest('.trk-trace-viewport')?.scrollTop) return
    loadOlder()
  }
  const blank = ntOn && live.length === 0
  let assistantLabel: string | undefined

  return (
    <div
      id="trk-chatlog"
      ref={logRef}
      className="lt-entry"
      onClickCapture={(event) => {
        if (!(event.target instanceof Element)) return
        if (event.target.closest('[data-approval-actions] .trk-action') && nearChatBottom()) {
          // A collapsing approval can restore an old scroll offset during the reply.
          // Keep following until the reader takes over in either pane.
          approval.current?.abort()
          const input = new AbortController()
          approval.current = input
          for (const type of ['wheel', 'pointerdown', 'keydown']) {
            window.addEventListener(type, () => input.abort(), { capture: true, passive: true, signal: input.signal })
          }
          opened.current = null
          return
        }
        const toggle = event.target.closest<HTMLElement>('button[aria-expanded], summary')
        if (!toggle) return
        revealing.current = null
        const card = toggle.closest<HTMLElement>('.trk-trace-row, details.trk-trace-group')
        const opening = toggle.tagName === 'SUMMARY' ? !card?.hasAttribute('open') : toggle.getAttribute('aria-expanded') === 'false'
        if (following.current) {
          // Keep the card's header visible while its details unfold.
          const watched = opening ? card ?? toggle.closest<HTMLElement>('.trk-ledger-col > *') : null
          opened.current = watched
          if (watched) window.setTimeout(() => { if (opened.current === watched) opened.current = null }, 600)
          return
        }
        if (!card || !opening) return
        const log = event.currentTarget
        revealing.current = card
        requestAnimationFrame(async () => {
          // The disclosure shares the native group's timing; its pseudo-element isn't exposed by getAnimations in every browser.
          const motion = card.querySelector(':scope > .lt-fold, :scope > summary > .lt-disclose')
          await Promise.allSettled((motion?.getAnimations() ?? []).map(animation => animation.finished))
          if (revealing.current !== card || !card.isConnected) return
          revealing.current = null
          const viewport = log.getBoundingClientRect()
          const bounds = card.getBoundingClientRect()
          if (bounds.bottom <= viewport.bottom) return
          const scale = viewport.height / log.clientHeight
          // Reveal the bottom when it fits; keep the header visible for taller cards.
          const distance = Math.min(bounds.bottom - viewport.bottom + 8 * scale, bounds.top - viewport.top - 8 * scale) / scale
          if (distance > 0) {
            const behavior = log.style.scrollBehavior
            log.style.scrollBehavior = matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth'
            // Round up in layout pixels to preserve the reveal gap under CSS zoom.
            log.scrollTop += Math.ceil(distance)
            log.style.scrollBehavior = behavior
          }
        })
      }}
      onWheelCapture={event => {
        revealing.current = null
        if (event.deltaY < 0 && !event.ctrlKey) loadAtTop(event.target)
      }}
      onTouchStartCapture={event => { touchY.current = event.touches[0].clientY }}
      onTouchMoveCapture={event => {
        revealing.current = null
        if (touchY.current === null || event.touches[0].clientY - touchY.current < 20) return
        touchY.current = null
        loadAtTop(event.target)
      }}
      onKeyDownCapture={(event) => {
        if (['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End'].includes(event.key)) revealing.current = null
        if (['ArrowUp', 'PageUp', 'Home'].includes(event.key)) loadAtTop(event.target)
      }}
      onScroll={(e) => {
        const log = e.currentTarget
        // Layout can fire a scroll before ResizeObserver updates the anchor.
        // Moving above both the old and new tail is still a scroll into history.
        const { height, viewport } = dimensions.current
        const resized = log.scrollHeight !== height || log.clientHeight !== viewport
        const leftTail = resized && log.scrollTop < height - viewport - 2 && !nearChatBottom(2)
        if (!log.hasAttribute('data-resizing-trace') && (!resized || leftTail)) {
          if (following.current && approval.current?.signal.aborted === false && !nearChatBottom(2)) log.scrollTop = log.scrollHeight
          following.current = nearChatBottom(2)
          const track = ledgerRef.current!.parentElement!
          // Don't subtract fractional scroll rounding on every animation frame.
          const gap = following.current ? 0 : Math.floor(log.scrollHeight - log.scrollTop - log.clientHeight)
          // Only the last viewport needs room for a collapsing card.
          const reserve = gap < log.clientHeight ? parseFloat(getComputedStyle(track).height) - gap : 0
          track.style.minHeight = reserve > 0 ? `${reserve}px` : ''
          dimensions.current.height = log.scrollHeight
        }
        onChatScroll(e.currentTarget.scrollTop)
      }}
      style={
        {
          '--trk-card-max': cardMax,
          position: 'relative',
          display: 'flex',
          flexDirection: 'column',
          flex: 1,
          minHeight: 0,
          overflowY: 'scroll',
          overscrollBehaviorY: 'none',
          overflowX: 'hidden',
        } as CSSProperties
      }
    >
      {!!context?.length && <div className="trk-ledger-col" aria-label="Search context" role="region">
        {context.map(item => <LedgerRow key={item.uid} item={item} cardMax={CARD_MAX} />)}
        <button type="button" className="trk-nav-button" style={{ ...statusNote, textAlign: 'center', color: 'var(--color-accent)' }}
          onClick={() => { useConsole.setState({ searchContext: undefined }); logRef.current?.scrollTo({ top: logRef.current.scrollHeight }) }}>
          Return to latest messages ↓
        </button>
      </div>}
      {ledger.length > 0 && !ntOn && !earlier && (
        <div style={{ textAlign: 'center', ...label(8.5), color: 'var(--fg-3)', padding: '2px 0' }}>
          // start of thread
        </div>
      )}
      {!ntOn && earlier && (
        <button type="button" className="trk-nav-button" onClick={loadOlder}
          style={{ textAlign: 'center', ...statusNote, color: 'var(--fg-3)', padding: '2px 0' }}>
          ↑ load earlier messages
        </button>
      )}
      <div style={{ flexShrink: 0 }}>
        <div ref={ledgerRef} className="trk-ledger-col">
          {blank && (
            <div
              className="lt-fade-in"
              style={{
                margin: 'auto',
                display: 'flex',
                flexDirection: 'column',
                alignItems: 'center',
                gap: 10,
                textAlign: 'center',
                padding: '30px 0',
              }}
            >
              <span style={{ ...label(8, '.22em'), color: 'var(--fg-3)' }}>// blank ledger</span>
              <span style={{ ...display(16, 600), color: 'var(--fg-1)' }}>New trunkline thread</span>
              <span style={{ ...mono(9), lineHeight: 1.8, color: 'var(--fg-3)', maxWidth: 340 }}>
                no session yet — the first directive registers the thread and summons{' '}
                <span style={{ color: 'var(--color-accent)', fontWeight: 700 }}>
                  {ntAgent} · {ntModel}
                </span>
                . set agent · model · effort in the input card below.
              </span>
            </div>
          )}
          {renderedRows.map((item, i) => {
            const first = item.kind === 'trace' ? item.items[0] : item.kind === 'annotated' ? item.item : item
            let heading
            if (first.kind === 'agent' || first.kind === 'stream' || first.kind === 'think' || first.kind === 'tool' || first.kind === 'sub' || first.kind === 'context') {
              const label = first.kind === 'agent' || first.kind === 'stream' ? first.label ?? botLabel(first.agentId) : botLabel(first.agentId)
              const author = (first.kind === 'agent' ? first.subagentId : undefined) ?? first.agentId ?? label
              if (author !== assistantLabel) {
                const agent = agents?.find(agent => agent.id === first.agentId)
                heading = <AgentLabel label={label} iconUrl={agent?.icon_url} subagent={first.kind === 'agent' && !!first.subagentId} />
              }
              assistantLabel = author
            } else if (first.kind === 'user' || first.kind === 'end' || first.kind === 'session-open') {
              assistantLabel = undefined
            }
            // The newest page enters first; earlier reveals stay calm.
            return <Fragment key={item.uid}>{heading}{item.kind === 'trace'
              ? <TraceGroupRow group={item} cardMax={CARD_MAX} />
              : item.kind === 'context' ? <MessageContext item={item} cardMax={CARD_MAX} />
              : <LedgerRow item={item.kind === 'annotated' ? item.item : item} cardMax={CARD_MAX} showAgentLabel={false} i={Math.min(renderedRows.length - 1 - i, 7)}>
                {item.kind === 'annotated' && item.after.map(context => <MessageContext key={context.uid} item={context} cardMax={CARD_MAX} />)}
              </LedgerRow>}</Fragment>
          })}
        </div>
      </div>
    </div>
  )
}
