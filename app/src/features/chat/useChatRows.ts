import { createContext, useContext, useEffect, useMemo, useState } from 'react'
import { markdownText } from '@/lib/markdown'
import { useConsole } from '@/state/console'
import { chatRows } from './ledger'
import { toolSummary, traceRows, type TraceGroup } from './trace'

const TRACE_REVEAL_DELAY = 300

export function traceHeader(group: TraceGroup) {
  const tools = group.items.filter(item => item.kind === 'tool')
  const thinking = group.items.some(item => item.kind === 'think' && item.thinking)
  const provided = group.items.findLast(item => item.kind === 'think' && item.format === 'summary' && item.text.trim())
  const paragraphs = provided?.kind === 'think' ? provided.text.trim().split(/\n\s*\n/) : []
  const heading = paragraphs.findLast(text => /^(?:#{1,6} .+|\*\*.+\*\*|__.+__)$/.test(text))
  const summary = markdownText(heading ?? paragraphs[0] ?? '')
    || (tools.length ? toolSummary(tools) : thinking ? 'Thinking' : 'Thought')
  return { key: `trace-${group.uid}`, summary, hasTools: tools.length > 0, live: thinking || tools.some(item => item.status === 'run') }
}

/** Chat and timeline group the same visible page, including live arrivals and local notices. */
export function useChatPage() {
  const detail = useConsole((s) => s.detail)
  const live = useConsole((s) => s.live)
  const running = useConsole((s) => s.running)
  const notices = useConsole((s) => s.notices)
  const ledgerN = useConsole((s) => s.ledgerN)
  const ledgerSkip = useConsole(s => s.ledgerSkip)
  const [shownThrough, setShownThrough] = useState(0)
  const page = useMemo(() => {
    const ledger = detail?.ledger ?? []
    // Latest page first; scroll-top reveals earlier pages (loadOlder), reading
    // them off the relay once the ones in hand run out.
    const hidden = Math.max(0, ledger.length - ledgerN)
    const end = ledger.length - ledgerSkip
    const visible = ledger.slice(hidden, end)
    const saved = live.length && !ledgerSkip ? new Set(ledger.map(item => item.uid)) : null
    // Keep parallel calls in order while giving fast results time to arrive before the first paint.
    let nextTrace: number | undefined
    const overlay = ledgerSkip ? [] : live.filter(item => {
      if (saved?.has(item.uid)) return false
      if (item.kind !== 'tool' && item.kind !== 'think') return true
      if (item.kind === 'tool' && item.status === 'waiting') return true
      if (item.receivedAt === undefined || item.receivedAt <= shownThrough) return true
      if (item.kind === 'think' ? item.thinking : item.status === 'run') nextTrace ??= item.receivedAt
      return nextTrace === undefined
    })
    const items = chatRows(visible, overlay, notices
      .filter(notice => notice.position >= hidden && (!ledgerSkip || notice.position < end))
      .map(notice => ({ ...notice, position: notice.position - hidden })))
    const earlier = hidden > 0 || detail?.earlier === true
    const renderedRows = traceRows(items, running && !ledgerSkip)
    return { ledger, live, items, renderedRows, earlier, hidden, newer: ledgerSkip > 0, nextTrace }
  }, [detail, live, ledgerN, ledgerSkip, running, notices, shownThrough])
  const { nextTrace } = page
  useEffect(() => {
    if (nextTrace === undefined) return
    const timer = setTimeout(setShownThrough, nextTrace + TRACE_REVEAL_DELAY - Date.now(), nextTrace)
    return () => clearTimeout(timer)
  }, [nextTrace])
  return page
}

export const ChatRows = createContext<ReturnType<typeof useChatPage> | null>(null)

export function useChatRows() {
  const page = useContext(ChatRows)
  if (!page) throw new Error('useChatRows requires ChatRowsProvider')
  return page
}
