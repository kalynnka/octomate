import { useMemo } from 'react'
import { useIsFetching } from '@tanstack/react-query'
import { useAuth } from '@/state/auth'
import { detailKey, useConsole } from '@/state/console'
import { pathOf } from '@/state/url'
import { useThreadSummary } from '@/lib/api/hooks'
import { markdownText } from '@/lib/markdown'
import { answerText, botLabel } from '@/lib/api/fold'
import { messageText } from '@/features/chat/ledger'
import { toolHeader } from '@/features/chat/trace'
import type { ApiAgentRun, ApiConversation } from '@/lib/api/events'
import type { LedgerItem, SessionInfo, ThreadDetail, ToolDetail } from '@/lib/api/types'

export type TlKind =
  | 'turn'
  | 'msg'
  | 'think'
  | 'plan'
  | 'tool'
  | 'write'
  | 'ask'
  | 'sub'
  | 'card'
  | 'end'
  | 'cancel'
  | 'wait'

export interface TlEvent {
  k: TlKind
  title: string
  sub: string
  t: string
  /** the ledger card this row indexes — what the two rails sync on */
  uid: string
  /** ledger DOM id the row jumps to */
  tgt: string
  /** file name when the event opens the review panel */
  file?: string
  badge?: { label: string; tone: 'gold' | 'terra' }
  agentId?: string
  /** a still-running tool — dot and tag light accent */
  live?: boolean
  /** resolved feeler — dot and tag turn sage */
  resolved?: boolean
  /** a turn that is the summoning agent's brief rather than a user directive */
  chip?: 'brief'
}

/** A turn and the messages it drew; a run with no head holds what came before
 *  the conversation's first turn. */
export interface TlRun {
  head?: TlEvent
  events: TlEvent[]
}

/** One jumpable agent-run station projected from the shared timeline runs. */
export interface TimelineRun {
  index: number
  /** Stable identifier for bookmarks and React keys (`runId` when backed by an AgentRun, else card `uid`). */
  id: string
  uid: string
  tgt: string
  conversationId: string | null
  runId: string | null
  /** False when the run's prompt is not yet loaded locally and should be fetched lazily on hover. */
  briefLoaded: boolean
  prompt: string
  sender: string
  reply: string
  t: string
  timestamp: string | null
  route: string
  sessionNumber: string
  toolCount: number
  eventCount: number
  live: boolean
  attention: boolean
}

export type DialStation =
  | { kind: 'run'; key: string; run: TimelineRun }
  | { kind: 'group'; key: string; runs: TimelineRun[]; rangeLabel: string }

function toolSub(detail: ToolDetail): string {
  switch (detail.type) {
    case 'plain':
      return detail.res.split('\n')[0]
    case 'kv':
      return detail.heading
    case 'checks':
      return detail.rows.map((r) => `${r.name} ${r.verdict}`).join(' · ')
    case 'log':
      return detail.pre[0]?.text.split('\n')[0] ?? detail.heading
    case 'summon':
      return detail.rows.find((r) => r[0] === 'brief')?.[1] ?? detail.rows[0]?.[1] ?? ''
  }
}

/** Map one ledger/live item to a timeline event; null = not indexed. The uid is
 *  the item's own, and the caller stamps it. `operator` is who the thread's
 *  feelers wait on — the signed-in account, the thread being theirs alone. */
export function eventOf(item: LedgerItem, operator: string, agent?: string, searching = false): Omit<TlEvent, 'uid'> | null {
  const tgt = `pm-${item.uid}`
  switch (item.kind) {
    case 'user':
      return {
        k: 'turn',
        title: item.who,
        sub: (item.chips?.length ? `[${item.chips.length} note] ` : '') + markdownText(item.text),
        t: item.t,
        tgt,
      }
    case 'agent':
      return {
        k: 'msg',
        agentId: item.agentId ?? agent,
        title: item.label.split(' · ')[0],
        sub: markdownText(searching ? messageText(item) : item.blocks.find((b) => b.type === 'p')?.text ?? ''),
        t: item.label.match(/\d\d:\d\d/)?.[0] ?? '',
        tgt,
      }
    case 'think': {
      const format = !item.text.trim() && !item.thinking ? 'Unavailable' : item.format === 'summary' ? 'Summary' : ''
      return { k: 'think', title: ['thinking', format, item.dur].filter(Boolean).join(' · '), sub: markdownText(item.text), t: '', tgt }
    }
    case 'plan': {
      const active = item.steps.find((s) => s.status === 'active')
      return {
        k: 'plan',
        title: `plan · ${active?.n ?? '··'} / ${String(item.steps.length).padStart(2, '0')}`,
        sub: active ? `${active.text} — active` : '',
        t: '',
        tgt,
      }
    }
    case 'tool':
      return {
        k: 'tool',
        title: toolHeader(item).title,
        sub: item.status === 'run' ? 'running…' : item.status === 'waiting' ? 'waiting for input' : toolSub(item.detail),
        t: '',
        tgt,
        badge: item.badge,
        live: item.status === 'run',
      }
    case 'approval':
      return {
        k: 'write',
        title: item.title,
        resolved: item.state !== 'waiting',
        sub:
          item.state === 'waiting'
            ? `${item.tool} · waiting on ${operator}`
            : item.state === 'approved'
              ? `approved by ${operator} — ${item.tool} dispatched`
              : `dismissed by ${operator} — ${item.tool} dropped`,
        t: item.resolvedT ?? '',
        tgt,
      }
    case 'ask':
      return {
        k: 'ask',
        title: item.title,
        resolved: item.state === 'answered',
        sub:
          item.state === 'answered'
            ? `answered — ${item.questions.map((q) => (q.answer === undefined ? '' : answerText(q.answer))).join(' · ')}`
            : `ask feeler · ${item.questions.length === 1 ? `${item.questions[0].options.length} options` : `${item.questions.length} questions`} · waiting`,
        t: item.resolvedT ?? '',
        tgt,
      }
    case 'sub':
      return { k: 'sub', title: `${item.id} · ${item.route}`, sub: item.note, t: '', tgt }
    case 'file':
      return { k: 'card', title: item.name, sub: `${item.rev} · ${item.note}`, t: '', tgt, file: item.name }
    case 'end':
      if (item.outcome === 'cancelled') return { k: 'cancel', title: 'run cancelled', sub: item.label.replace(/^run cancelled(?: · )?/, ''), t: '', tgt }
      return { k: 'end', title: 'end of turn', sub: item.label.replace(/^End of turn · /, ''), t: '', tgt }
    case 'stream':
      return {
        k: 'msg',
        agentId: item.agentId ?? agent,
        title: item.label ?? botLabel(agent),
        sub: item.streaming && !searching ? 'reply streaming…' : markdownText(item.text),
        t: '',
        tgt,
      }
    default:
      return null
  }
}

export function useThreadTimeline(searching = false) {
  const selThreadId = useConsole((s) => s.selThreadId)
  const selConversationId = useConsole((s) => s.selConversationId)
  const detail = useConsole((s) => s.detail)
  const thread = useThreadSummary(selThreadId)
  const threadKey = detail?.key ?? (thread?.key || thread?.tag) ?? '—'
  const live = useConsole((s) => s.live)
  const running = useConsole((s) => s.running)
  const ledgerN = useConsole((s) => s.ledgerN)
  const ledgerSkip = useConsole(s => searching ? 0 : s.ledgerSkip)
  const ntOn = useConsole((s) => s.ntOn)
  const ntStarted = useConsole((s) => s.ntStarted)
  const ntAgent = useConsole((s) => s.ntAgent)
  const ntModel = useConsole((s) => s.ntModel)
  const ntEffort = useConsole((s) => s.ntEffort)
  const ntPermissionMode = useConsole((s) => s.ntPermissionMode)
  const operator = useAuth((s) => s.user?.username ?? 'operator')
  const unresolved = useConsole(s => pathOf(s) === null)
  const openingThread = unresolved && (window.location.pathname === '/' || /^\/threads\/[^/]+/.test(window.location.pathname))
  const fetching = useIsFetching({ queryKey: detailKey(selThreadId, selConversationId), exact: true })
  const hasNotices = useConsole(s => s.notices.length > 0)
  const loading = openingThread || (fetching > 0 && !ntOn && !detail && !live.length && !hasNotices)

  // A booted new thread indexes its live session; before boot the skeleton shows.
  // Its conversation row is the relay's and unknown here until the thread is
  // reopened, so the id stays empty and the posture is the one the console holds.
  const sessions = useMemo<SessionInfo[]>(() => ntOn
    ? ntStarted
      ? [
          {
            n: '01',
            id: '',
            conversationId: '',
            route: `${ntAgent} · ${ntModel}`,
            agent: ntAgent,
            model: null,
            effort: null,
            mode: ntPermissionMode,
            kind: 'entry',
            t: '',
            reason: `entry route — trunkline console · effort ${ntEffort}`,
            status: 'active',
            tone: 'accent',
          },
        ]
      : []
    : (detail?.sessions ?? []), [ntOn, ntStarted, ntAgent, ntModel, ntPermissionMode, ntEffort, detail?.sessions])
  const route = ntOn ? `${ntAgent} · ${ntModel}` : sessions.at(-1)?.route ?? thread?.agentLabel ?? '—'

  const { runsBySession, runCount, eventCount, eventTally } = useMemo(
    () => indexTimeline(sessions, detail, live, ledgerN, ledgerSkip, operator, searching),
    [sessions, detail, live, ledgerN, ledgerSkip, operator, searching],
  )
  const dialRuns = projectTimelineRuns({
    runsBySession,
    sessions,
    route,
    running: running && !ledgerSkip,
    conversations: ntOn ? [] : (detail?.reads?.conversations ?? []),
    conversationId: selConversationId,
    liveUids: new Set(live.map((item) => item.uid)),
  })

  return {
    selThreadId,
    opening: openingThread,
    loading,
    threadKey,
    sessions,
    runsBySession,
    dialRuns,
    route,
    eventCount,
    eventTally,
    runCount,
    running: running && !ledgerSkip,
  }
}

// Paging preserves saved item identities. The dial and timeline can share
// their Markdown previews, while search needs the full message text.
const savedEvents = new WeakMap<LedgerItem, { operator: string; agent: string; event: ReturnType<typeof eventOf> }>()

function savedEvent(item: LedgerItem, operator: string, agent: string, searching: boolean) {
  if (searching) return eventOf(item, operator, agent, true)
  const cached = savedEvents.get(item)
  if (cached?.operator === operator && cached.agent === agent) return cached.event
  const event = eventOf(item, operator, agent)
  savedEvents.set(item, { operator, agent, event })
  return event
}

// Count cached messages without generating their Markdown previews. A turn is a heading.
const countedKinds = new Set<LedgerItem['kind']>(['agent', 'stream', 'think', 'tool', 'plan', 'approval', 'ask', 'file', 'sub', 'end'])

function indexTimeline(
  sessions: SessionInfo[], detail: ThreadDetail | null, live: LedgerItem[],
  ledgerN: number, ledgerSkip: number, operator: string, searching: boolean,
) {
  const buckets: TlEvent[][] = sessions.map(() => [])
  let indexed = 0
  if (detail && buckets.length) {
    // Only search needs previews outside the chat's mounted window.
    const page = searching ? 0 : Math.max(0, detail.ledger.length - ledgerN)
    // The ledger in hand may open mid-thread, after sessions whose cards are all
    // on older relay pages; it opens in the first session it holds a card of.
    let si = Math.max(0, sessions.findIndex((session) => session.anchor !== undefined))
    detail.ledger.forEach((item, index) => {
      const isOpen = item.kind === 'session-open'
      // A session starts at its own first card, whatever kind that is: the claim
      // that opened it, or — for a session nothing claimed — its first turn. The
      // walk covers the whole ledger, so a window opening mid-thread still knows
      // which session it opened in.
      const next = sessions.findIndex((session, k) => k > si && session.anchor === item.uid)
      const opening = next >= 0
      if (opening) si = next
      if (countedKinds.has(item.kind)) indexed++
      if (index < page || index >= detail.ledger.length - ledgerSkip) return
      const e = isOpen ? null : savedEvent(item, operator, sessions[si].route.split(' ')[0], searching)
      if (opening && isOpen && item.tone === 'summon') {
        const from = sessions[si - 1].route.split(' ')[0]
        buckets[si].push({
          k: 'turn',
          title: from,
          chip: 'brief',
          sub: 'findings so far + plan · thread ledger shared',
          t: sessions[si].t,
          uid: item.uid,
          tgt: `pm-${item.uid}`,
        })
      }
      if (e) buckets[si].push({ ...e, uid: item.uid })
    })
  }
  if (buckets.length && !ledgerSkip) {
    const agent = sessions[sessions.length - 1]?.route.split(' ')[0]
    for (const item of live) {
      const e = eventOf(item, operator, agent, searching)
      if (e) {
        buckets[buckets.length - 1].push({ ...e, uid: item.uid })
        if (e.k !== 'turn') indexed++
      }
    }
  }
  const eventCount = buckets.reduce((n, b) => n + b.filter((ev) => ev.k !== 'turn').length, 0)
  // What the window holds, over what the thread has, when they differ — an index
  // that silently showed 40 of a thousand would read as a short thread. Pages not
  // read off the relay yet are more again.
  const more = detail?.earlier ? '+' : ''
  const eventTally =
    eventCount === indexed && !more ? `${eventCount}` : `${eventCount}/${indexed}${more}`
  const runsBySession = buckets.map((events) => {
    const runs: TlRun[] = []
    for (const ev of events) {
      if (ev.k === 'turn') runs.push({ head: ev, events: [] })
      else if (runs.length) runs[runs.length - 1].events.push(ev)
      else runs.push({ events: [ev] })
    }
    return runs
  })
  const runCount = runsBySession.reduce((n, runs) => n + runs.length, 0)
  return { runsBySession, runCount, eventCount, eventTally }
}

function clockOf(iso: string | null | undefined): string {
  if (!iso) return ''
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return ''
  return `${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`
}

/** Decode a UUID7 timestamp prefix when `started_at` is absent so driven and external runs interleave cleanly. */
function runSortTime(run: ApiAgentRun): number {
  if (run.started_at) {
    const parsed = Date.parse(run.started_at)
    if (!Number.isNaN(parsed)) return parsed
  }
  const hex = run.id.replaceAll('-', '')
  if (/^[0-9a-f]{12}7[0-9a-f]{19}$/i.test(hex)) {
    return Number.parseInt(hex.slice(0, 12), 16)
  }
  return 0
}

/** Project dial bars directly from `conversations`'s `AgentRun` metadata (no
 *  message scanning). Brief details for persisted runs are fetched lazily when
 *  a bar or group is hovered; in-flight live runs stay inline until saved. */
export function projectTimelineRuns({
  runsBySession,
  sessions,
  route,
  running,
  conversations = [],
  conversationId,
  liveUids = new Set<string>(),
}: {
  runsBySession: TlRun[][]
  sessions: SessionInfo[]
  route: string
  running: boolean
  conversations?: ApiConversation[]
  conversationId?: string
  liveUids?: Set<string>
}): TimelineRun[] {
  const loadedHeaded: {
    uid: string
    tgt: string
    conversationId: string | null
    prompt: string
    sender: string
    reply: string
    t: string
    route: string
    sessionNumber: string
    toolCount: number
    eventCount: number
    live: boolean
    attention: boolean
  }[] = []
  let trailingHeadless: {
    uid: string
    tgt: string
    conversationId: string | null
    content: string
    reply: string
    t: string
    route: string
    sessionNumber: string
    toolCount: number
    eventCount: number
    live: boolean
    attention: boolean
  } | null = null

  for (let sessionIndex = 0; sessionIndex < runsBySession.length; sessionIndex++) {
    const runs = runsBySession[sessionIndex]
    const session = sessions[sessionIndex]
    const sessionConversationId = session?.conversationId || null
    const sessionRoute = session?.route ?? route
    const sessionNumber = session?.n ?? String(sessionIndex + 1).padStart(2, '0')
    for (let runIndex = 0; runIndex < runs.length; runIndex++) {
      const run = runs[runIndex]
      const replyEvent = [...run.events].reverse().find((ev) => ev.k === 'msg' && ev.sub.trim())
      const fallbackEvent = replyEvent ?? [...run.events].reverse().find((ev) => ev.k !== 'end' && ev.k !== 'cancel' && ev.sub.trim())
      const isLastRun = sessionIndex === runsBySession.length - 1 && runIndex === runs.length - 1
      const toolCount = run.events.filter((ev) => ev.k === 'tool' || ev.k === 'write' || ev.k === 'ask' || ev.k === 'sub').length
      const eventCount = run.events.filter((ev) => ev.k !== 'end' && ev.k !== 'cancel').length
      const liveRun = (isLastRun && running) || run.events.some((ev) => ev.live)
      const attention = run.events.some((ev) => (ev.k === 'write' || ev.k === 'ask') && !ev.resolved)
      const reply = replyEvent?.sub.trim()
        || (fallbackEvent ? fallbackEvent.sub.trim() : '')
        || (isLastRun && running ? 'transmitting…' : '')

      if (run.head) {
        if (run.head.chip === 'brief') continue
        const prompt = run.head.sub.trim()
        if (!prompt) continue
        loadedHeaded.push({
          uid: run.head.uid,
          tgt: run.head.tgt,
          conversationId: sessionConversationId,
          prompt,
          sender: run.head.title,
          reply,
          t: run.head.t || replyEvent?.t || '',
          route: sessionRoute,
          sessionNumber,
          toolCount,
          eventCount,
          live: liveRun,
          attention,
        })
        continue
      }

      if (!isLastRun) continue
      const contentEvent = replyEvent ?? fallbackEvent
      if (!contentEvent) continue
      const content = contentEvent.sub.trim()
      if (!content && !liveRun) continue
      trailingHeadless = {
        uid: contentEvent.uid,
        tgt: contentEvent.tgt,
        conversationId: sessionConversationId,
        content,
        reply: contentEvent === replyEvent ? '' : reply,
        t: contentEvent.t || '',
        route: sessionRoute,
        sessionNumber,
        toolCount,
        eventCount,
        live: liveRun,
        attention,
      }
    }
  }

  const scopedConversations = conversations.filter((conversation) =>
    conversationId ? conversation.id === conversationId : !conversation.subagent_id,
  )
  const orderedRuns = scopedConversations
    .flatMap((conversation) =>
      conversation.runs.map((run) => ({ run, conversationId: conversation.id })),
    )
    .sort((a, b) => runSortTime(a.run) - runSortTime(b.run) || a.run.id.localeCompare(b.run.id))

  if (orderedRuns.length > 0) {
    const sessionByConversation = new Map(
      sessions.filter((session) => session.conversationId).map((session) => [session.conversationId, session] as const),
    )
    const entries: TimelineRun[] = orderedRuns.map(({ run, conversationId: convId }, index) => {
      const session = sessionByConversation.get(convId)
      return {
        index: index + 1,
        id: run.id,
        uid: '',
        tgt: '',
        conversationId: convId,
        runId: run.id,
        briefLoaded: false,
        prompt: '',
        sender: '',
        reply: '',
        t: clockOf(run.started_at),
        timestamp: run.started_at,
        route: session?.route ?? route,
        sessionNumber: session?.n ?? '',
        toolCount: 0,
        eventCount: 0,
        live: false,
        attention: false,
      }
    })

    // Append any in-flight live run whose AgentRun row hasn't been persisted into `conversations` yet.
    for (const run of loadedHeaded) {
      if (!liveUids.has(run.uid)) continue
      entries.push({
        index: entries.length + 1,
        id: run.uid,
        uid: run.uid,
        tgt: run.tgt,
        conversationId: run.conversationId,
        runId: null,
        briefLoaded: true,
        prompt: run.prompt,
        sender: run.sender,
        reply: run.reply,
        t: run.t,
        timestamp: null,
        route: run.route,
        sessionNumber: run.sessionNumber,
        toolCount: run.toolCount,
        eventCount: run.eventCount,
        live: run.live,
        attention: run.attention,
      })
    }

    if (trailingHeadless && entries.length > 0) {
      const owner = trailingHeadless.conversationId
        ? entries.findLast((entry) => entry.conversationId === trailingHeadless.conversationId)
        : undefined
      const target = owner ?? entries[entries.length - 1]
      if (trailingHeadless.live) target.live = true
      if (trailingHeadless.attention) target.attention = true
    }
    return entries
  }

  const entries: TimelineRun[] = loadedHeaded.map((run, index) => ({
    index: index + 1,
    id: run.uid,
    uid: run.uid,
    tgt: run.tgt,
    conversationId: run.conversationId,
    runId: null,
    briefLoaded: true,
    prompt: run.prompt,
    sender: run.sender,
    reply: run.reply,
    t: run.t,
    timestamp: null,
    route: run.route,
    sessionNumber: run.sessionNumber,
    toolCount: run.toolCount,
    eventCount: run.eventCount,
    live: run.live,
    attention: run.attention,
  }))
  if (entries.length === 0 && trailingHeadless && trailingHeadless.content) {
    entries.push({
      index: 1,
      id: trailingHeadless.uid,
      uid: trailingHeadless.uid,
      tgt: trailingHeadless.tgt,
      conversationId: trailingHeadless.conversationId,
      runId: null,
      briefLoaded: true,
      prompt: trailingHeadless.content,
      sender: '',
      reply: trailingHeadless.reply,
      t: trailingHeadless.t,
      timestamp: null,
      route: trailingHeadless.route,
      sessionNumber: trailingHeadless.sessionNumber,
      toolCount: trailingHeadless.toolCount,
      eventCount: trailingHeadless.eventCount,
      live: trailingHeadless.live,
      attention: trailingHeadless.attention,
    })
  }
  return entries
}

const DIAL_MAX_TICKS = 28
const DIAL_TAIL_SINGLES = 18
const DIAL_GROUP_TARGET = 20

function formatGroupRange(runs: TimelineRun[]): string {
  const dated = runs
    .map((run) => (run.timestamp ? new Date(run.timestamp) : null))
    .filter((date): date is Date => date !== null && !Number.isNaN(date.getTime()))
  if (dated.length > 0) {
    const first = dated[0]
    const last = dated[dated.length - 1]
    const clock = (date: Date) =>
      `${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`
    const day = (date: Date) =>
      date.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
    const sameDay =
      first.getFullYear() === last.getFullYear()
      && first.getMonth() === last.getMonth()
      && first.getDate() === last.getDate()
    if (sameDay) {
      const start = clock(first)
      const end = clock(last)
      return start === end ? `${day(first)}, ${start}` : `${day(first)}, ${start} – ${end}`
    }
    return `${day(first)} ${clock(first)} – ${day(last)} ${clock(last)}`
  }
  const times = runs.map((run) => run.t).filter(Boolean)
  if (times.length >= 2 && times[0] !== times[times.length - 1]) {
    return `${times[0]} – ${times[times.length - 1]}`
  }
  if (times.length >= 1) return times[0]
  return `Runs ${runs[0].index} – ${runs[runs.length - 1].index}`
}

/** Keep the dial within the viewport height: threads up to `maxTicks` show one
 *  tick per run; longer threads keep the newest `tailSingles` unpacked and fold
 *  earlier runs into balanced cluster stations at the top of the rail. */
export function groupDialRuns(
  runs: TimelineRun[],
  maxTicks = DIAL_MAX_TICKS,
  tailSingles = DIAL_TAIL_SINGLES,
  targetGroupSize = DIAL_GROUP_TARGET,
): DialStation[] {
  if (runs.length <= maxTicks) {
    return runs.map((run) => ({ kind: 'run', key: run.id, run }))
  }
  const singles = Math.max(1, Math.min(tailSingles, maxTicks - 1))
  const older = runs.slice(0, runs.length - singles)
  const tail = runs.slice(runs.length - singles)
  const maxGroups = Math.max(1, maxTicks - singles)
  const groupCount = Math.min(maxGroups, Math.max(1, Math.ceil(older.length / targetGroupSize)))
  const baseSize = Math.floor(older.length / groupCount)
  const remainder = older.length % groupCount

  const stations: DialStation[] = []
  let offset = 0
  for (let i = 0; i < groupCount; i++) {
    const size = baseSize + (i < remainder ? 1 : 0)
    const slice = older.slice(offset, offset + size)
    offset += size
    if (slice.length === 1) {
      stations.push({ kind: 'run', key: slice[0].id, run: slice[0] })
    } else if (slice.length > 1) {
      stations.push({
        kind: 'group',
        key: `group:${slice[0].id}:${slice[slice.length - 1].id}`,
        runs: slice,
        rangeLabel: formatGroupRange(slice),
      })
    }
  }
  for (const run of tail) {
    stations.push({ kind: 'run', key: run.id, run })
  }
  return stations
}
