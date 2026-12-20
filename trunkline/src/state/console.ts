/**
 * Console state — a faithful port of the design comp's logic class. One store
 * drives selection, panel layout, the live ledger, feelers, the review
 * dossier, and the turn flows. Trunkline threads run live over /api/trunkline
 * (`runLive` + `lib/api/fold.ts`); threads on channels without an API yet
 * keep the comp's review-dossier demo turn (`sendReview`).
 */
import { create } from 'zustand'
import { flushSync } from 'react-dom'
import { WorkspaceClient } from '@/lib/api/workspace'
import type { CommentNote } from '@/lib/api/comments'
import type {
  AskAnswer,
  DocLine,
  EffortStep,
  LedgerItem,
  MessageReply,
  QueueChip,
  ReviewComment,
  ReviewDoc,
  ThreadDetail,
} from '@/lib/api/types'
import { api, resolveBatch, sendDirective } from '@/lib/api'
import { castGateway, executeCommand, interruptThread, invalidateThreadConversations, invalidateThreadRunBriefs, fetchThreadProjects, fetchThreadPage, watchThread } from '@/lib/api/client'
import type {
  ActionBatchAnsweredEvent,
  ActionBatchUpdatedEvent,
  ApiCommandDescriptor,
  ApiProjectInfo,
  ApiThread,
  BatchResponseBody,
  ChannelAddress,
  CommandContextBody,
  CommandOutcomeEvent,
  CommandStreamEvent,
  GatewayEvent,
  GatewayRequest,
  SelectedProject,
  WireEvent,
} from '@/lib/api/events'
import { queryClient } from '@/lib/queryClient'
import { batchFeelers, TurnFold } from '@/lib/api/fold'
import { holdingBack, liveThreadDetail, withOlderPage, type OlderPage } from '@/lib/api/live'
import { useAuth } from '@/state/auth'
import { threadTabId, useWorkbench } from '@/state/workbench'
import { COMMAND_CONTROLS } from '@/features/chat/commands'
import { chatRows, type ChatMessage, type LocalNotice } from '@/features/chat/ledger'
import { moveLedgerEdge } from '@/features/chat/trace'
import { withArtifact } from '@/features/artifacts/ledger'

export type SettingsSection = '' | 'projects' | 'agents' | 'mcp' | 'skills' | 'profile' | 'keys' | 'dashboard' | 'habitats' | 'appearance'
export type ThemeMode = 'light' | 'dark' | 'auto'
export type InterfaceSize = 'small' | 'standard' | 'large'
export type RailKey = 'sb' | 'mgmt' | 'trace' | 'pv'

interface SidebarPrefs {
  collapsed: string[]
  pinnedProjects: string[]
  pinnedThreads: string[]
  groupOrder?: Record<string, string[]>
}

export function toggleSidebarIds(ids: string[], id: string, targets: Iterable<string> = [id]) {
  const next = new Set(ids)
  const remove = next.has(id)
  for (const target of targets) {
    if (remove) next.delete(target)
    else next.add(target)
  }
  return [...next]
}

const loadSidebarPrefs = (): SidebarPrefs => {
  const empty = { collapsed: [], pinnedProjects: [], pinnedThreads: [] }
  try {
    const raw = JSON.parse(localStorage.getItem('trk-thread-sidebar') ?? '{}') as Partial<SidebarPrefs>
    return { ...empty, ...raw }
  } catch {
    return empty
  }
}

const loadTheme = (): ThemeMode => {
  try {
    const t = localStorage.getItem('trk-theme')
    return t === 'light' || t === 'dark' || t === 'auto' ? t : 'auto'
  } catch {
    return 'auto'
  }
}

const loadInterfaceSize = (): InterfaceSize => {
  try {
    const size = localStorage.getItem('trk-interface-size')
    return size === 'small' || size === 'large' ? size : 'standard'
  } catch {
    return 'standard'
  }
}

export const applyThemeAttr = (dark: boolean) => {
  const el = document.documentElement
  if (dark) el.setAttribute('data-theme', 'dark')
  else el.removeAttribute('data-theme')
}

// Deferred a frame: callers scroll right after a set(), before React commits
// the new rows — measuring scrollHeight now would stop short of the bottom.
const scrollChatBottom = (smooth?: boolean) => {
  requestAnimationFrame(() => {
    const outsideWindow = useConsole.getState().ledgerSkip > 0
    if (outsideWindow) flushSync(() => useConsole.setState({ ledgerN: LEDGER_PAGE, ledgerSkip: 0 }))
    const el = document.getElementById('trk-chatlog')
    if (el) el.scrollTo({ top: el.scrollHeight, behavior: smooth && !outsideWindow ? 'smooth' : 'instant' })
    if (outsideWindow) syncRails('chat')
  })
}

export const nearChatBottom = (distance = 120) => {
  if (useConsole.getState().ledgerSkip) return false
  if (jumpMotion && !jumpMotion.signal.aborted) return false
  const el = document.getElementById('trk-chatlog')
  return el === null || el.scrollHeight - el.scrollTop - el.clientHeight < distance
}

/** Where a synced row lands under its pane's header — the offset ledger jumps
 *  already use, so scrolling to a row and syncing to it agree. */
const RAIL_LEAD = 46

let railFrame: number | undefined
let railMotion: number | undefined
let railFollower: { pane: HTMLElement; sourceTop: number; top: number; target: number; position: number; velocity: number } | undefined

/**
 * Hold the ledger and the timeline on the same moment. Both index the same
 * cards — a timeline row carries the uid of the chat card it points at — so
 * whichever one the reader scrolls, the other follows its progress between
 * matching rows. The ends map too, so neither pane jumps on reaching its tail.
 */
export const syncRails = (trigger: 'chat' | 'timeline' | 'live', wasAtTimelineEnd = false) => {
  const log = document.getElementById('trk-chatlog')
  const rail = document.getElementById('trk-timeline')
  if (log === null || rail === null) return
  // Filtered results scroll independently until the reader picks a message.
  if (rail.hasAttribute('data-searching')) {
    cancelAnimationFrame(railFrame ?? 0)
    cancelAnimationFrame(railMotion ?? 0)
    railMotion = undefined
    railFollower = undefined
    return
  }
  // A reader can scroll up in the timeline even when the chat fits on screen.
  if (trigger === 'live' && (!nearChatBottom(2) || (railFollower?.pane === log && !wasAtTimelineEnd))) return
  const source = trigger === 'live' ? 'chat' : trigger
  const [from, to] = source === 'chat' ? [log, rail] : [rail, log]

  // A fold can clamp the last offset we wrote. Don't feed that layout
  // adjustment back to the pane the reader is scrolling.
  if (trigger !== 'live' && railFollower?.pane === from) {
    if (Math.abs(from.scrollTop - railFollower.top) < 1) return
    const max = from.scrollHeight - from.clientHeight
    if (railFollower.top > max && Math.abs(from.scrollTop - max) < 2) {
      railFollower.top = from.scrollTop
      return
    }
  }
  const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches
  const sourceTop = from.scrollTop
  const previous = railFollower?.pane === to ? railFollower.sourceTop : railFollower?.top ?? sourceTop
  const delta = sourceTop - previous
  // The prepend already adjusted both panes, including the timeline driving chat.
  if (source === 'timeline' && railFollower?.pane === log && !delta) return
  const snap = reduced || (source === 'chat' && Math.abs(delta) > log.clientHeight && !nearChatBottom(2))
  const catchUp = delta !== 0 && railFollower?.pane === to && Math.abs(railFollower.target - railFollower.top) > 2 * to.clientHeight
  cancelAnimationFrame(railFrame ?? 0)
  if (railFollower?.pane !== to || catchUp || snap) {
    cancelAnimationFrame(railMotion ?? 0)
    railMotion = undefined
  }
  if (railFollower?.pane !== to) {
    const top = to.scrollTop
    railFollower = { pane: to, sourceTop, top, target: top, position: top, velocity: 0 }
  }
  const follower = railFollower
  follower.sourceTop = sourceTop
  const align = () => {
    railFrame = undefined
    if (!from.isConnected || !to.isConnected || !from.clientHeight || !to.clientHeight) return
    const fromBounds = from.getBoundingClientRect()
    const toBounds = to.getBoundingClientRect()
    const fromScale = fromBounds.height / from.clientHeight
    const toScale = toBounds.height / to.clientHeight
    if (!fromScale || !toScale) return
    const fromMax = from.scrollHeight - from.clientHeight
    const toMax = to.scrollHeight - to.clientHeight
    if (toMax <= 0 || (fromMax <= 0 && source === 'timeline')) return
    const position = from.scrollTop
    // A folded timeline can have one row left while chat still has several
    // screens. Interpolate the final half-screen to the end in both directions.
    const fromTail = fromMax - Math.min(fromMax, from.clientHeight) / 2
    const toTail = toMax - Math.min(toMax, to.clientHeight) / 2
    let before = { from: 0, to: 0 }
    let after = { from: fromMax, to: toMax }
    // Both panes are in ledger order. Bisect around the reading position,
    // skipping indexed events without a mounted chat card.
    const rows = position <= 0 || position >= fromMax ? [] : rail.querySelectorAll<HTMLElement>('[data-uid]:not([data-folded] *)')
    // Spread the travel across short tool rows and long replies together.
    // Count from the tail so prepending history never shifts these anchors.
    const stride = source === 'chat' && !snap && (!jumpMotion || jumpMotion.signal.aborted) ? 4 : 1
    const first = (rows.length - 1) % stride
    const rowAt = (index: number) => rows[first + index * stride]
    const cardAt = (index: number) => document.getElementById(`pm-${rowAt(index).dataset.uid}`)
    let low = 0
    let high = Math.ceil(rows.length / stride)
    while (low < high) {
      const mid = Math.floor((low + high) / 2)
      let index = mid
      let target = cardAt(index)
      while (!target && ++index < high) target = cardAt(index)
      if (!target) {
        high = mid
        continue
      }
      const group = target.closest<HTMLDetailsElement>('details.trk-trace-group')
      const pane = group?.querySelector('.trk-trace-viewport')
      const card = group && (!group.open || (pane && pane.scrollHeight > pane.clientHeight)) ? group : target
      const fromRow = source === 'chat' ? card : rowAt(index)
      const start = position + (fromRow.getBoundingClientRect().top - fromBounds.top) / fromScale - RAIL_LEAD
      const next = index + 1
      // A collapsed or independently scrolling trace maps to its first event.
      if (source === 'chat' && card === group) {
        while (index > 0 && group.contains(cardAt(index - 1))) index--
      }
      const toRow = source === 'chat' ? rowAt(index) : card
      const end = to.scrollTop + (toRow.getBoundingClientRect().top - toBounds.top) / toScale - RAIL_LEAD
      if (start >= fromTail || end >= toTail) {
        high = mid
      } else if (end > 0 && start > position) {
        high = mid
        if (start < after.from) after = { from: start, to: end }
      } else {
        low = next
        if (start > before.from && end > 0) before = { from: start, to: end }
      }
    }
    const progress = fromMax <= 0 ? 1 : Math.max(0, Math.min(1, (position - before.from) / (after.from - before.from)))
    const top = position >= fromMax - 1 ? toMax : before.to + (after.to - before.to) * progress
    follower.target = top
    if (railMotion !== undefined) return
    follower.top = to.scrollTop
    follower.position = follower.top
    follower.velocity = 0
    const move = (next: number, maximum: number) => {
      // At fractional zoom WebKit can round the computed maximum short of the bottom.
      to.scrollTo({ top: next >= maximum ? to.scrollHeight : next, behavior: 'instant' })
      follower.top = to.scrollTop
    }
    const distance = Math.abs(top - follower.top)
    if (distance < 1) return
    if (snap || catchUp || (source === 'chat' && distance > 3 * to.clientHeight)) {
      move(top, toMax)
      return
    }
    const duration = getComputedStyle(to).getPropertyValue(source === 'chat' ? '--motion-base' : '--motion-entry').trim()
    const frequency = 8 / (parseFloat(duration) * (duration.endsWith('ms') ? 1 : 1000))
    let at = performance.now()
    const follow = (now: number) => {
      railMotion = undefined
      if (!from.isConnected || !to.isConnected || Math.abs(to.scrollTop - follower.top) >= 1) return
      const maximum = to.scrollHeight - to.clientHeight
      const target = Math.min(follower.target, maximum)
      // A slow history commit must not skip a large part of the follow motion.
      const elapsed = Math.min(now - at, 32)
      const offset = follower.position - target
      const decay = Math.exp(-frequency * elapsed)
      const impulse = (follower.velocity + frequency * offset) * elapsed
      // Critical damping keeps velocity continuous as the destination moves.
      // Retain subpixel progress separately from the browser's rounded offset.
      follower.position = target + (offset + impulse) * decay
      follower.velocity = (follower.velocity - frequency * impulse) * decay
      const settled = Math.abs(target - follower.position) < 0.5 && Math.abs(follower.velocity) < 0.01
      move(settled ? target : follower.position, maximum)
      at = now
      if (!settled) railMotion = requestAnimationFrame(follow)
    }
    railMotion = requestAnimationFrame(follow)
  }
  railFrame = requestAnimationFrame(align)
  // A folded timeline can cross a whole page before chat catches up.
  if (source === 'timeline' && delta < 0 && sourceTop < rail.clientHeight * 0.5 &&
    (log.scrollHeight <= log.clientHeight + 1 || !nearChatBottom(2))) useConsole.getState().actions.loadOlder()
  if (source === 'timeline' && delta > 0 && rail.scrollHeight - sourceTop < rail.clientHeight * 1.5) useConsole.getState().actions.loadNewer()
}

let flashTimer: ReturnType<typeof setTimeout> | undefined
let jumpTarget: HTMLElement | null = null
let jumpMotion: AbortController | undefined
export const goLedgerTarget = async (tgt?: string) => {
  jumpMotion?.abort()
  const log = document.getElementById('trk-chatlog')
  if (!log) return
  const target = tgt ? (document.getElementById(tgt) ?? document.getElementById(`pm-${tgt}`)) : null
  if (!target) {
    scrollChatBottom(!useConsole.getState().running && !matchMedia('(prefers-reduced-motion: reduce)').matches)
    return
  }
  log.dispatchEvent(new Event('ledger-jump'))
  const motion = new AbortController()
  jumpMotion = motion
  if (window.matchMedia('(max-width: 599px), (max-height: 519px) and (max-width: 999px)').matches) {
    useConsole.getState().actions.closeOverlays()
  }
  const group = target.closest<HTMLDetailsElement>('details.trk-trace-group')
  if (group && !group.open) flushSync(() => useConsole.getState().actions.toggleCardOpen(group.dataset.traceKey!, false))
  // Expanding an unread group replaces the anchor with its full card.
  const el = target.isConnected ? target : document.getElementById(target.id)
  if (!el) {
    motion.abort()
    return
  }
  const previous = jumpTarget
  jumpTarget = el
  const closingCard = previous !== null && previous !== el && previous.isConnected
    && previous.querySelector(':scope > :is(.trk-tool-toggle, .trk-thinking-toggle)[aria-expanded="true"]') !== null
  if (closingCard) useConsole.getState().actions.toggleCardOpen(previous.id.slice(3), true)
  if (previous !== el) previous?.classList.remove('trk-flash')
  const openingCard = el.querySelector(':scope > :is(.trk-tool-toggle, .trk-thinking-toggle)[aria-expanded="false"]') !== null
  if (openingCard) useConsole.getState().actions.toggleCardOpen(el.id.slice(3))
  const started = await new Promise<number>(resolve => requestAnimationFrame(resolve))
  if (!el.isConnected || motion.signal.aborted) {
    motion.abort()
    return
  }
  const pane = el.closest<HTMLElement>('.trk-trace-viewport')
  pane?.dispatchEvent(new CustomEvent('trace-reveal', { detail: el }))
  const folds = [previous?.querySelector(':scope > .lt-fold'), group?.querySelector(':scope > summary > .lt-disclose'), el.querySelector(':scope > .lt-fold')]
  const duration = matchMedia('(prefers-reduced-motion: reduce)').matches ? 0 : Math.max(
    parseFloat(getComputedStyle(log).getPropertyValue('--motion-entry')),
    ...folds.flatMap(fold => fold?.getAnimations() ?? []).map(animation => {
      const end = animation.effect?.getComputedTiming().endTime ?? 0
      return typeof end === 'number' ? end : end.to('ms').value
    }),
  )
  el.tabIndex = -1
  el.classList.remove('trk-flash')
  void el.offsetWidth
  el.classList.add('trk-flash')
  clearTimeout(flashTimer)
  flashTimer = setTimeout(() => el.classList.remove('trk-flash'), 1500)
  for (const event of ['wheel', 'touchmove', 'pointerdown', 'keydown']) {
    log.addEventListener(event, () => motion.abort(), { once: true, passive: true, signal: motion.signal })
  }
  let easedBefore = 0
  await new Promise<void>(resolve => {
    const locate = (now: number) => {
      if (motion.signal.aborted || !el.isConnected || !log.isConnected) return resolve()
      if (pane) {
        const bounds = pane.getBoundingClientRect()
        const row = el.getBoundingClientRect()
        const zoom = bounds.height / pane.clientHeight
        const gap = row.top < bounds.top || row.height > bounds.height
          ? row.top - bounds.top : Math.max(0, row.bottom - bounds.bottom)
        // WebKit can round a subpixel correction in the opposite direction under CSS zoom.
        if (Math.abs(gap) >= 1) pane.scrollBy(0, gap / zoom)
      }
      const viewport = log.getBoundingClientRect()
      const target = log.scrollTop + (el.getBoundingClientRect().top - viewport.top) / (viewport.height / log.clientHeight) - RAIL_LEAD
      const progress = duration ? Math.min((now - started) / duration, 1) : 1
      const eased = progress * progress * (3 - 2 * progress)
      // Follow the header while folds move it. Relative steps also preserve
      // the scroll offset when an older history page is inserted mid-motion.
      const step = progress === 1 ? 1 : (eased - easedBefore) / (1 - easedBefore)
      log.scrollTo({ top: log.scrollTop + (target - log.scrollTop) * step, behavior: 'instant' })
      syncRails('chat')
      easedBefore = eased
      if (progress < 1) requestAnimationFrame(locate)
      else resolve()
    }
    requestAnimationFrame(locate)
  })
  if (!motion.signal.aborted && el.isConnected) el.focus({ preventScroll: true })
  motion.abort()
}

/** Replay entry animations on the chat surfaces after a view switch. */
export const replayView = (direction = 'down') => {
  requestAnimationFrame(() => {
    for (const id of ['trk-chatlog', 'trk-page']) {
      const el = document.getElementById(id)
      if (el) {
        el.style.setProperty('--entry-rise', direction === 'up' ? '-8px' : '8px')
        el.style.animation = 'none'
        void el.offsetWidth
        el.style.animation = ''
      }
    }
  })
}

interface LiveDirective {
  sendKey: string
  messageId: string
  text: string
  attachmentIds: string[]
  reviews?: CommentNote[]
  quote: ConsoleState['quote']
}

export interface ConsoleActions {
  /** Clear the selection without opening a replacement tab. */
  selectThread(): Promise<void>
  selectThread(chId: string, thId: string, direction?: 'up' | 'down', conversationId?: string): Promise<void>
  resumeLiveUpdates(): Promise<void>
  refreshThreadProject(thId: string): Promise<void>
  refreshThreadStatus(ids: Set<string>, status: ApiThread['status']): Promise<void>
  findMessage(id: string, reveal?: boolean): Promise<ChatMessage | undefined>
  /** Lazily page back until a turn/ledger card `uid` (or `${uid}.*`) is mounted, then jump to it. */
  revealLedgerUid(uid: string): Promise<boolean>
  preloadOlder(): void
  loadOlder(): void
  loadNewer(): void
  onChatScroll(scrollTop: number): void
  setSysDark(dark: boolean): void
  isDark(): boolean
  toggleTheme(): void
  setTheme(theme: ThemeMode): void
  setInterfaceSize(size: InterfaceSize): void
  toggleSidebar(): void
  toggleSidebarItem(list: Exclude<keyof SidebarPrefs, 'groupOrder'>, id: string, targets?: Iterable<string>): void
  setSidebarOrder(userId: string, order: string[]): void
  toggleSettings(): void
  setSettingsSection(sec: SettingsSection): void
  /** show a settings page, whatever was open: the address names it */
  openSettings(sec: Exclude<SettingsSection, ''>): void
  goChat(): void
  toggleTrace(): void
  /** fold/unfold panels when the window crosses width breakpoints */
  applyViewport(width: number): void
  /** dismiss the touch layout's overlays; an open settings page keeps its rail */
  closeOverlays(): void
  setRailWidth(key: RailKey, w: number): void
  setRailDrag(key: RailKey | null): void
  toggleCardOpen(uid: string, def?: boolean): void
  toggleTimelineFold(id: string): void
  reportThreadError(threadId: string, message: string): void
  gateway(threadId: string, request: GatewayRequest): Promise<void>
  setGatewayMode(mode: ConsoleState['gatewayMode']): void
  vsOpen(): void
  resolveApproval(uid: string, verdict: 'approved' | 'dismissed'): void
  answerAsk(uid: string, answers: AskAnswer[], via: string): void
  reviewTabs(): string[]
  togglePv(): void
  openFile(name: string): void
  closeTab(name: string): void
  setView(view: 'diff' | 'clean'): void
  lineDown(i: number): void
  lineOver(i: number): void
  endSelection(): void
  plusLine(i: number): void
  clearSelection(): void
  docNums(doc: ReviewDoc): string[]
  docRange(doc: ReviewDoc, a: number, b: number): string
  quoteSelection(keep: boolean): void
  nextCommentId(): string
  setDraftText(text: string): void
  cancelDraft(): void
  queueComment(): void
  removeQueued(qid: string): void
  toggleComment(id: string): void
  applyRev(ids: string[]): void
  setComposer(text: string): void
  sendDirective(text: string, attachmentIds?: string[], options?: {
    reviews?: CommentNote[]
    delivery?: 'steer' | 'queue'
    accepted?: () => void
  }): void
  sendNext(threadId: string): void
  removeDirective(threadId: string, messageId: string): void
  interruptRun(): Promise<void>
  sendReview(text: string): void
  startNewThread(project?: SelectedProject): void
  setNtRoute(
    patch: Partial<Pick<ConsoleState, 'ntAgent' | 'ntModel' | 'ntEffort' | 'ntRouteId'>>,
  ): void
  setNtMenu(menu: ConsoleState['ntMenu'], pos?: { top: number; right: number }): void
  /** file the thread being created under a project, or under none */
  setNtProjects(projects: SelectedProject[]): void
  /** prepare persistent Git worktree checkouts for the selected projects */
  setNtWorktree(worktree: boolean): void
  /** step the working agent's approval posture one along its own vocabulary */
  cyclePermissionMode(): Promise<void>
  /** choose a mode for the draft or persist it on the current conversation */
  setPermissionMode(mode: string): Promise<void>
  /** set the level the current conversation's runs ask for; null = the runtime's default */
  setEffort(effort: EffortStep | null): Promise<void>
  /** Open a shared client control, or stream a runtime command into the ledger. */
  runCommand(context: CommandContextBody, command: ApiCommandDescriptor, args: string): Promise<void>
  closeNtMenu(): void
  sendNewThread(text: string, attachmentIds?: string[]): void
  /** drop what the last operator left open — the next one boots into their own */
  signedOut(): void
}

interface ConsoleState {
  // selection
  selChannel: string
  selThreadId: string
  /** A conversation opened in its own workspace within selThreadId. */
  selConversationId?: string
  detail: ThreadDetail | null
  /** live overlay items appended by the running turn */
  live: LedgerItem[]
  replayVersion: number
  running: boolean
  queuedDirectives: Record<string, LiveDirective[]>
  /** Threads whose executing harness has acknowledged it can receive a stop. */
  readyThreads: string[]
  /** Threads awaiting the live confirmation that their interrupted run ended. */
  interruptingThreads: string[]
  /** Both edges count from the newest saved item, so prepending to the cache leaves them stable. */
  ledgerN: number
  ledgerSkip: number
  loadingOlder: boolean
  /** A bounded window around an older search hit, separate from the continuous history. */
  searchContext?: ChatMessage[]
  notices: LocalNotice[]

  // theme
  theme: ThemeMode
  sysDark: boolean
  interfaceSize: InterfaceSize

  // panels
  sbFold: boolean
  sidebarPrefs: SidebarPrefs
  mgmtOpen: boolean
  mgmtSec: SettingsSection
  editingProject?: ApiProjectInfo
  traceOn: boolean | null
  widths: Partial<Record<RailKey, number>>
  railDrag: RailKey | null

  gatewayPending: { threadId: string; action: GatewayRequest['action'] } | null
  /** the gateway op the composer is expanded for, and the thread it was opened on */
  gatewayMode: { threadId: string; action: GatewayRequest['action'] } | null
  vsLaunch: boolean

  // review panel
  pvOpen: boolean
  tabs: string[] | null
  activeFile: string
  view: 'diff' | 'clean'
  docs: Record<string, ReviewDoc> | null
  cmts: ReviewComment[] | null
  cmtOpen: Record<string, boolean>
  sel: { a: number; b: number } | null
  selecting: boolean
  selMoved: boolean
  draft: { text: string } | null
  queue: QueueChip[]
  quote: (MessageReply & { id: string }) | null
  composer: string

  // fold state for chat cards, keyed by uid
  open: Record<string, boolean>
  tlFold: Record<string, boolean>

  // new thread flow
  ntOn: boolean
  ntStarted: boolean
  ntTitle: string
  ntAgent: string
  ntModel: string
  ntEffort: string
  /** exact route id ("agent:model") for the wire; null = relay default */
  ntRouteId: string | null
  /** the project a new thread will be filed under; null is a real answer —
   *  the thread is then a chat, in no project at all */
  ntProjects: SelectedProject[]
  /** whether the first directive asks for persistent Git worktree checkouts */
  ntWorktree: boolean
  /** the approval posture a new thread's first directive carries; null declares
   *  nothing and leaves the agent's configured default deciding. Held here only
   *  while the thread has no conversation row to hold it */
  ntPermissionMode: string | null
  /** the new-thread menus the relay honors: the composer's route picker, and
   *  the strip's project picker */
  ntMenu: 'sel' | 'proj' | 'perm' | null
  ntMenuPos: { top: number; right: number }

  actions: ConsoleActions
}

function newThreadDraft(state: ConsoleState) {
  const { ntStarted, ntTitle, ntProjects, ntWorktree, ntPermissionMode, ntAgent, ntModel, ntRouteId, ntEffort, live } = state
  return { ntStarted, ntTitle, ntProjects, ntWorktree, ntPermissionMode, ntAgent, ntModel, ntRouteId, ntEffort, live }
}

export type NewThreadDraft = ReturnType<typeof newThreadDraft>

/** Card fold defaults for the CI story (matches the comp's `open` state). */
const defaultOpen: Record<string, boolean> = {
  cithink: true,
  ciplan: true,
  cit1: false,
  cit2: true,
  cit3: true,
  'diff-cimsg1-2': true,
}

let timers: ReturnType<typeof setTimeout>[] = []
let streamInterval: ReturnType<typeof setInterval> | undefined
let uidN = 0
const nextUid = () => `v${++uidN}`
const deliveryId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('')

/** Ledger items rendered per page — the latest page first, earlier pages on scroll-top. */
const LEDGER_PAGE = 40
const HISTORY_BATCH = LEDGER_PAGE * 2
const WINDOW_ROWS = 80
const WINDOW_STEP = 12

function historyWindow(ledger: LedgerItem[], start: number) {
  const end = moveLedgerEdge(ledger, start, WINDOW_ROWS)
  return { ledgerN: ledger.length - start, ledgerSkip: ledger.length - end }
}

/* Width lines the shell folds at: below TRACE_BREAK the timeline gives its
   column to the chat, below SIDEBAR_BREAK the thread tree collapses to the
   letter-rail, below PANEL_BREAK the dossier and settings rail fold. */
const TRACE_BREAK = 1360
const SIDEBAR_BREAK = 1120
const PANEL_BREAK = 880
let lastViewportWidth: number | null = null

const at = (ms: number, fn: () => void) => {
  timers.push(setTimeout(fn, ms))
}
const clearTurnTimers = () => {
  timers.forEach(clearTimeout)
  timers = []
  clearInterval(streamInterval)
}

const nowClock = () =>
  new Date().toLocaleTimeString('en-GB', { hour12: false })

/** Who a card the console writes is from: the signed-in account, by the name
 *  the relay files its messages under. */
const operator = () => useAuth.getState().user?.name ?? 'operator'

export const detailKey = (threadId: string, conversationId?: string) => conversationId
  ? ['thread-detail', threadId, conversationId] : ['thread-detail', threadId]

export const useConsole = create<ConsoleState>()((set, get) => {
  let threadSelection = 0
  let revealRequest = 0

  const showDetail = (detail: ThreadDetail) => {
    const recorded = new Set(detail.ledger.map(item => item.uid))
    set(s => ({ detail, live: s.live.filter(item => !recorded.has(item.uid)) }))
  }

  const push = (item: Omit<LedgerItem, 'uid'> & { uid?: string }, replay?: Map<string, LedgerItem>) => {
    const withUid = { ...item, uid: item.uid ?? nextUid() } as LedgerItem
    if (withUid.kind === 'user' && withUid.userId === undefined) withUid.userId = useAuth.getState().user?.id
    if (get().detail?.ledger.some(item => item.uid === withUid.uid)) return withUid.uid
    if (replay) {
      replay.set(withUid.uid, withUid)
      return withUid.uid
    }
    if ((withUid.kind === 'tool' && withUid.status === 'run') || (withUid.kind === 'think' && withUid.thinking)) {
      withUid.receivedAt = Date.now()
    }
    set((s) => ({ live: [...s.live, withUid] }))
    return withUid.uid
  }

  const patchLive = (fn: (item: LedgerItem) => LedgerItem) => {
    set((s) => ({ live: s.live.map(fn) }))
  }

  const stream = (text: string, done?: () => void) => {
    const words = text.split(' ')
    let i = 0
    const uid = push({ kind: 'stream', text: '', streaming: true } as LedgerItem)
    clearInterval(streamInterval)
    streamInterval = setInterval(() => {
      i += 2
      const t = words.slice(0, i).join(' ')
      patchLive((x) => (x.uid === uid && x.kind === 'stream' ? { ...x, text: t } : x))
      if (i >= words.length) {
        clearInterval(streamInterval)
        patchLive((x) => (x.uid === uid && x.kind === 'stream' ? { ...x, streaming: false } : x))
        done?.()
      }
    }, 90)
  }

  const docsOf = (s: ConsoleState) => s.docs ?? s.detail?.docs ?? {}
  const cmtsOf = (s: ConsoleState) => s.cmts ?? s.detail?.comments ?? []

  // A new selection can revisit the same thread before its old request lands.
  let paging: { selection: number; pending: Promise<void>; waiting: boolean } | undefined
  let ahead: { read: OlderPage['read']; cursor: string; request: Promise<OlderPage> } | undefined
  let olderFrame: number | undefined
  let prependTop: number | undefined
  let lastChatTop = Infinity

  const nearHistory = () => {
    const { ntOn, searchContext, traceOn, pvOpen } = get()
    const log = document.getElementById('trk-chatlog')
    if (!log || ntOn || searchContext) return false
    if (log.scrollTop < log.clientHeight * 2) return true
    const rail = document.getElementById('trk-timeline')
    return traceOn !== false && !pvOpen && !!rail?.clientHeight && !rail.hasAttribute('data-searching') &&
      rail.scrollTop < rail.clientHeight * (railFollower?.pane === log ? 1 : 0.25)
  }

  const commitHistory = (patch: ReturnType<typeof historyWindow>) => {
    const sliding = patch.ledgerSkip || get().ledgerSkip
    const held = ['trk-chatlog', 'trk-timeline'].flatMap(id => {
      const pane = document.getElementById(id)
      if (!pane || pane.hasAttribute('data-searching')) return []
      const anchor = pane.style.overflowAnchor
      pane.style.overflowAnchor = 'none'
      // A sliding window can remove as much height at the far end as it adds
      // here. Measure a retained card, not the change in total scroll height.
      const initial = { pane, height: pane.scrollHeight, top: pane.scrollTop, anchor }
      if (!pane.clientHeight || !sliding) return [{ ...initial, scale: 1, row: undefined, y: undefined }]
      const bounds = pane.getBoundingClientRect()
      const scale = bounds.height / pane.clientHeight
      const rows = pane.querySelectorAll<HTMLElement>(id === 'trk-chatlog'
        ? '.trk-ledger-col > [id^="pm-"], .trk-ledger-col > details[data-trace-key]'
        : '[data-uid]:not([data-folded] *)')
      const row = Array.from(rows).find(el => el.getBoundingClientRect().bottom > bounds.top + bounds.height / 3)
      return [{ ...initial, scale, row, y: row?.getBoundingClientRect().top }]
    })
    // Commit and compensate before paint, using the position at insertion
    // time so input received while the page was loading is never rewound.
    flushSync(() => set({ ...patch, loadingOlder: false }))
    for (const { pane, height, top, anchor, scale, row, y } of held) {
      const retained = row?.isConnected ? row : row?.dataset.uid
        ? pane.querySelector<HTMLElement>(`[data-uid="${CSS.escape(row.dataset.uid)}"]`) : null
      const shift = retained && y !== undefined && scale
        ? (retained.getBoundingClientRect().top - y) / scale
        : top + pane.scrollHeight - height - pane.scrollTop
      if (Math.abs(shift) >= 1) pane.scrollBy({ top: shift, behavior: 'instant' })
      const added = pane.scrollTop - top
      if (pane.id === 'trk-chatlog' && (added || sliding)) {
        lastChatTop = prependTop = pane.scrollTop
        pane.dispatchEvent(new CustomEvent('ledger-prepend', { detail: { height, top } }))
      }
      pane.style.overflowAnchor = anchor
      if (!railFollower) continue
      if (railFollower.pane !== pane) {
        railFollower.sourceTop = pane.scrollTop
        continue
      }
      railFollower.top = pane.scrollTop
      railFollower.position += added
      railFollower.target += added
    }
  }

  /** Fold one more page onto the open thread — of the read holding the other back. */
  const pageBack = (thId: string, limit?: number, mode?: 'preload' | 'scroll') => {
    const selection = threadSelection
    const conversationId = get().selConversationId
    const reads = get().detail?.reads
    const read = reads === undefined ? null : holdingBack(reads)
    const cursor = read === null ? null : reads?.cursors[read]
    if (paging?.selection === selection) return paging.pending
    if (get().selThreadId !== thId || read === null || !cursor) return
    // A speculative read must not advance either cursor or change the search window.
    const request = ahead?.read === read && ahead.cursor === cursor
      ? ahead.request : api.olderPage(thId, read, cursor, conversationId, limit)
    if (mode === 'preload') {
      if (ahead?.request === request) return
      ahead = { read, cursor, request }
      void request.catch(() => { if (ahead?.request === request) ahead = undefined })
      return
    }
    ahead = undefined
    const timer = mode === 'scroll' ? setTimeout(() => {
      if (selection !== threadSelection || paging?.selection !== selection) return
      paging.waiting = true
      if (nearHistory()) set({ loadingOlder: true })
    }, 90) : undefined
    const pending = request.then(older => {
      const current = get().detail
      // A reader who moved on, or a refresh that replaced the pages, has no use for it.
      if (selection !== threadSelection || get().selThreadId !== thId || get().selConversationId !== conversationId || !current?.reads || current.reads.cursors[read] !== cursor) return
      const detail = withOlderPage(current, current.reads, older)
      set(s => ({
        ledgerN: Math.min(s.ledgerN, current.ledger.length),
        notices: s.notices.map(notice => ({ ...notice, position: notice.position + detail.ledger.length - current.ledger.length })),
      }))
      showDetail(detail)
      queryClient.setQueryData(detailKey(thId, conversationId), detail)
      // Reveal the page before the reader reaches the scroll boundary.
      if (mode === 'scroll' && (get().loadingOlder || nearHistory())) actions.loadOlder()
    }).catch((error: unknown) => {
      if (selection !== threadSelection) return
      const reason = error instanceof Error ? error.message : String(error)
      actions.reportThreadError(thId, `earlier messages did not load — ${reason}`)
    }).finally(() => {
      clearTimeout(timer)
      if (selection === threadSelection && get().loadingOlder) set({ loadingOlder: false })
      if (paging?.selection === selection) paging = undefined
    })
    paging = { selection, pending, waiting: false }
    return pending
  }

  /**
   * Snap the new-thread picker to the relay's default route (routes[0], the
   * channel's entry agent). Without this the chip shows the mock default and
   * ntRouteId stays null — a first directive would silently fall to the relay
   * default while the chip claims something else.
   */
  const seedRoutePicker = () => {
    void queryClient
      .fetchQuery({ queryKey: ['routes'], queryFn: api.routes, staleTime: 60_000 })
      .then(({ routes }) => {
        const first = routes[0]
        if (!first) return
        const s = get()
        if (!s.ntOn || s.ntRouteId !== null) return
        set({
          ntAgent: first.agent,
          ntModel: first.model ?? 'Harness default',
          ntRouteId: first.id,
        })
      })
  }

  // Runs streaming into each thread right now. Answering a feeler opens a second
  // one while the run that raised it is still holding the first, so a thread's
  // `running` lifts when the last of them closes rather than the first.
  const streamingOn = new Map<string, Set<AbortController>>()
  const archived = (id: string) => queryClient.getQueryData<ApiThread>(['opened-thread', id])?.status === 'archived'
  const readOnly = () => get().detail?.kind === 'native_thread' || archived(get().selThreadId)
  const setRunReady = (thId: string, ready: boolean) => set(s => ({
    readyThreads: ready ? [...s.readyThreads.filter(id => id !== thId), thId] : s.readyThreads.filter(id => id !== thId),
  }))
  const streamStart = (thId: string, controller: AbortController) => {
    const streams = streamingOn.get(thId) ?? new Set<AbortController>()
    streamingOn.set(thId, streams.add(controller))
    // The run's own socket carries the thread meanwhile; a watch would carry it twice.
    if (viewing?.thId === thId) {
      viewing.close()
      viewing = undefined
    }
  }
  const streamEnd = (thId: string, controller: AbortController) => {
    const streams = streamingOn.get(thId)
    if (streams?.delete(controller) && !streams.size) {
      streamingOn.delete(thId)
      setRunReady(thId, false)
    }
  }
  // The live overlay of a thread a run still streams into while another is open,
  // handed back when the reader returns to it.
  const parked = new Map<string, LedgerItem[]>()

  /** Find the exact destination even when it is outside the recent page. */
  const landedThread = async (from: string, address: ChannelAddress) => {
    await queryClient.invalidateQueries({ queryKey: ['thread-detail', from] })
    const [landed] = (await fetchThreadPage({ address })).items
    if (landed) {
      queryClient.setQueryData(['opened-thread', landed.id], landed)
      await queryClient.invalidateQueries({ queryKey: ['thread-detail', landed.id] })
    }
    return landed
  }

  /** The cards a batch's answer settles, marked wherever they were answered — in
   *  this console, another one, or on the batch's own channel. */
  const answeredBy = (event: ActionBatchAnsweredEvent) => (it: LedgerItem): LedgerItem => {
    if ((it.kind !== 'approval' && it.kind !== 'ask') || it.state !== 'waiting' || it.batchId !== event.batch_id) return it
    const t = nowClock().slice(0, 5)
    if (it.kind === 'approval') {
      if (it.actionId === undefined || !(it.actionId in event.approvals)) return it
      return { ...it, state: event.approvals[it.actionId] ? 'approved' : 'dismissed', resolvedT: t }
    }
    const questions = it.questions.map((q) => (q.actionId !== undefined && q.actionId in event.answers ? { ...q, answer: event.answers[q.actionId] } : q))
    return { ...it, state: 'waiting', questions, resolvedT: t }
  }
  const markAnswered = (thId: string, event: ActionBatchAnsweredEvent) => {
    const mark = answeredBy(event)
    if (get().selThreadId === thId) {
      set((s) => ({ detail: s.detail && { ...s.detail, ledger: s.detail.ledger.map(mark) }, live: s.live.map(mark) }))
    }
    const kept = parked.get(thId)
    if (kept) parked.set(thId, kept.map(mark))
  }
  const updateBatch = (thId: string, event: ActionBatchUpdatedEvent) => {
    const cards = batchFeelers(event.batch_id, event.questions, event.approvals, event.closed)
    const update = (item: LedgerItem): LedgerItem => {
      if ((item.kind !== 'ask' && item.kind !== 'approval') || item.batchId !== event.batch_id) return item
      const card = cards.find(card => card.kind === item.kind && (card.kind !== 'approval' || item.kind !== 'approval' || card.actionId === item.actionId))
      return card ? { ...item, ...card } as LedgerItem : item
    }
    if (get().selThreadId === thId) {
      set(s => ({ detail: s.detail && { ...s.detail, ledger: s.detail.ledger.map(update) }, live: s.live.map(update) }))
    }
    const kept = parked.get(thId)
    if (kept) parked.set(thId, kept.map(update))
  }

  // The socket on the open thread, of whichever channel: it carries a run kicked
  // from anywhere else — the thread's own channel, another tab — into the
  // overlay. A run this console asked for streams over its own socket instead,
  // and the watch steps aside until that run ends.
  let viewing: { thId: string; conversationId?: string; close: () => void } | undefined
  let interruptedTurn: { thId: string; items: Set<string> } | undefined
  // Pending while a watch the relay closed waits to be opened again.
  let rewatch: ReturnType<typeof setTimeout> | undefined
  import.meta.hot?.dispose(() => {
    viewing?.close()
    viewing = undefined
    clearTimeout(rewatch)
    clearTurnTimers()
  })

  type ThreadReadMode = 'refresh' | 'catch-up' | 'settle'
  /** The thread as the relay holds it now. A read already under way may have
   *  begun before what prompted this one, so it finishes and the thread is read again. */
  const readThread = async (thId: string, conversationId?: string, mode: ThreadReadMode = 'refresh') => {
    const queryKey = detailKey(thId, conversationId)
    const currentReads = () => {
      // The opening query can finish before its result reaches the screen.
      const cached = queryClient.getQueryData<ThreadDetail>(queryKey)?.reads
      if (cached) return cached
      const reads = get().detail?.reads
      return reads?.thread.id === thId && reads.conversationId === conversationId ? reads : undefined
    }
    const queryFn = () => {
      if (mode === 'refresh' || !currentReads()) return api.getThreadDetail(thId, conversationId)
      return api.getThreadDetail(thId, conversationId, currentReads, mode)
    }
    const query = { queryKey, queryFn, staleTime: 0, retry: false }
    if (queryClient.isFetching({ queryKey: query.queryKey, exact: true })) await queryClient.fetchQuery(query)
    return queryClient.fetchQuery(query)
  }

  /** Keep observed native turns in place when they settle. Driven turns also
   *  record inbound messages outside the stream, so they still read the ledger,
   *  as does a native turn whose opening was missed. The socket starts with what
   *  a kick still awake has said since its last run ended. With `again` the thread
   *  is read once the socket is held, and what was read or folded before gives way
   *  to that read and the socket: a thread being opened is read while its socket
   *  opens, and one already shown may have lost its socket. A watch the relay
   *  closes is opened again that way shortly after. */
  const watchOpen = async (thId = '', again?: 'catch-up' | 'refresh') => {
    clearTimeout(rewatch)
    if (thId && archived(thId)) thId = ''
    const conversationId = get().selConversationId
    if (viewing?.thId === thId && viewing.conversationId === conversationId) return
    if (interruptedTurn?.thId !== thId || conversationId) interruptedTurn = undefined
    if (viewing && !viewing.conversationId) setRunReady(viewing.thId, false)
    viewing?.close()
    viewing = undefined
    if (!thId) return
    // A run this console started already carries the thread; its end watches it again.
    if (!conversationId && streamingOn.has(thId)) return
    if (!conversationId) setRunReady(thId, false)
    let socket: Awaited<ReturnType<typeof watchThread>> | undefined
    const controller = new AbortController()
    const watching = { thId, conversationId, close: () => controller.abort() }
    // Reserve the watch before connecting so overlapping opens share it.
    viewing = watching
    let fold: TurnFold | undefined
    const turnItems = new Set<string>()
    let restoring: Map<string, LedgerItem> | undefined
    let reflex = false
    let joined = false
    const shown = () => viewing === watching && get().selThreadId === thId && get().selConversationId === conversationId && (Boolean(conversationId) || !streamingOn.has(thId))
    const makeFold = (event: WireEvent) => new TurnFold({
      push: (item) => {
        if (!shown()) return 'stale'
        const uid = push(item as LedgerItem, restoring)
        turnItems.add(uid)
        return uid
      },
      patch: (uid, patchObj) => {
        if (!shown()) return
        const draft = restoring?.get(uid)
        if (draft) {
          Object.assign(draft, patchObj)
          return
        }
        const patch = (item: LedgerItem) => item.uid === uid ? { ...item, ...patchObj } as LedgerItem : item
        if (get().detail?.ledger.some(item => item.uid === uid)) {
          set(s => ({ detail: s.detail && { ...s.detail, ledger: s.detail.ledger.map(patch) } }))
        } else patchLive(patch)
      },
      done: () => {},
    }, get().detail?.sessions.at(-1)?.agent ?? (event.event_kind === 'run_started' ? event.address.channel_tentacle_id : undefined), [...(get().detail?.ledger ?? []), ...get().live])
    const reading = () => queryClient.isFetching({ queryKey: detailKey(thId, conversationId), exact: true }) > 0
    /** Read the thread again: the ledger takes over every card but the unfinished
     *  turn's and the artifacts, and those too where it holds the same card. */
    const reload = async (mode: ThreadReadMode = 'settle') => {
      const detail = await readThread(thId, conversationId, mode)
      if (!shown()) return
      const saved = new Set(detail.ledger.map((item) => item.uid))
      const { ledgerN, ledgerSkip, detail: previous } = get()
      const added = mode !== 'refresh' && previous ? Math.max(0, detail.ledger.length - previous.ledger.length) : 0
      // New arrivals leave a historical window in place. At the tail, retire old rows as needed.
      const depth = ledgerN + added
      const cap = added && !ledgerSkip && depth > WINDOW_ROWS
        ? detail.ledger.length - moveLedgerEdge(detail.ledger, detail.ledger.length, -WINDOW_ROWS) : depth
      set((s) => ({
        detail,
        ledgerN: Math.min(depth, cap),
        ledgerSkip: ledgerSkip ? ledgerSkip + added : 0,
        live: s.live.filter((item) => !saved.has(item.uid) && (turnItems.has(item.uid) || item.kind === 'artifact' || item.kind === 'notice')),
        running: fold !== undefined,
        readyThreads: fold ? s.readyThreads : s.readyThreads.filter(id => id !== thId),
        interruptingThreads: fold ? s.interruptingThreads : s.interruptingThreads.filter(id => id !== thId),
      }))
    }
    const onEvent = (event: WireEvent) => {
      if (!shown()) return
      if (event.event_kind === 'subagent_started' || event.event_kind === 'subagent_settled') {
        void invalidateThreadConversations(thId, 'active')
      } else if (event.event_kind === 'run_ended' || event.event_kind === 'reflex_asleep') {
        void invalidateThreadConversations(thId)
        void invalidateThreadRunBriefs(thId)
        void queryClient.invalidateQueries({ queryKey: ['workspace-review', thId] })
      }
      if (conversationId) {
        if (event.event_kind === 'subagent_settled' || event.event_kind === 'run_ended' || event.event_kind === 'reflex_asleep') {
          void reload()
        }
        return
      }
      if (event.event_kind === 'run_ready') {
        setRunReady(thId, true)
        return
      }
      if (['reflex_awake', 'run_started', 'run_ended', 'reflex_asleep'].includes(event.event_kind)) setRunReady(thId, false)
      // A native background child can finish after its parent's turn closed.
      if (!fold && (event.event_kind === 'subagent_started' || event.event_kind === 'subagent_settled')) {
        makeFold(event).feed(event)
        return
      }
      const joining = fold === undefined && ['enqueued_messages', 'part_start', 'part_delta', 'function_tool_call', 'output_tool_call'].includes(event.event_kind)
      if (event.event_kind === 'artifact_available') {
        set((s) => ({ live: withArtifact(s.live, event, s.detail?.ledger) }))
      } else if (event.event_kind === 'reflex_awake' && fold && !reflex) {
        // Native catch-up can deliver the prompt before the live reflex takes over the same turn.
        reflex = true
      } else if (joining || event.event_kind === 'reflex_awake' || (event.event_kind === 'run_started' && !reflex)) {
        // A replay replaces only the unfinished turn, keeping earlier turns mounted.
        if (fold) set(s => ({ live: s.live.filter(item => !turnItems.has(item.uid)) }))
        turnItems.clear()
        reflex = event.event_kind === 'reflex_awake'
        joined = joining
        fold = makeFold(event)
        set(s => ({ running: true, notices: [], live: s.live.filter(item => item.kind !== 'notice') }))
        if (!reflex) fold.feed(event)
      } else if (event.event_kind === 'reflex_asleep' || (event.event_kind === 'run_ended' && !reflex)) {
        set(s => ({ interruptingThreads: s.interruptingThreads.filter(id => id !== thId) }))
        // A read under way may already hold the turn, so it does not stay in place.
        if (fold && !reflex && !joined && !reading()) {
          fold.feed(event)
          set({ running: false })
        } else {
          turnItems.clear()
          void reload().then(() => {
            if (event.event_kind === 'reflex_asleep' && event.outcome === 'completed' && shown() && !fold) actions.sendNext(thId)
          })
        }
        fold = undefined
        reflex = false
      } else if (event.event_kind === 'run_ended' && reading()) {
        // The kick goes on, and a read under way may already hold this run:
        // the thread is read again and the run's cards give way to it.
        fold?.feed(event)
        turnItems.clear()
        void reload()
      } else if (event.event_kind === 'action_batch_answered') {
        markAnswered(thId, event)
      } else if (event.event_kind === 'action_batch_updated') {
        updateBatch(thId, event)
      } else {
        fold?.feed(event)
      }
    }
    const replay = (events: WireEvent[]) => {
      if (!shown()) return
      const interrupted = interruptedTurn?.items
      interruptedTurn = undefined
      if (interrupted?.size) set(s => ({ live: s.live.filter(item => !interrupted.has(item.uid)) }))
      // Fold retained deltas into unpublished rows. Events that edit the ledger
      // directly must see the rows preceding them in the same replay.
      const rows = new Map<string, LedgerItem>()
      const flush = () => {
        if (!rows.size) return
        for (const item of rows.values()) {
          if (item.kind === 'stream' && item.streaming) item.restoredLength = item.text.length
        }
        set(s => ({ live: [...s.live, ...rows.values()], replayVersion: s.replayVersion + 1 }))
        rows.clear()
      }
      restoring = rows
      try {
        for (const event of events) {
          if (['artifact_available', 'action_batch_answered', 'action_batch_updated', 'run_started', 'reflex_awake'].includes(event.event_kind)) flush()
          onEvent(event)
        }
        flush()
      } finally {
        restoring = undefined
      }
    }
    try {
      socket = await watchThread({ id: thId, replay }, onEvent, controller.signal)
      if (!shown()) {
        socket.close()
        return
      }
      void socket.closed.then(() => {
        if (viewing !== watching) return
        interruptedTurn = fold ? { thId, items: turnItems } : undefined
        // The relay closed it or the connection dropped: release the watch and
        // open it again shortly, as returning to the tab does at once.
        viewing = undefined
        rewatch = setTimeout(() => void actions.resumeLiveUpdates(), 2_000)
      })
    } catch (error) {
      if (viewing !== watching) return
      viewing = undefined
      const reason = error instanceof Error ? error.message : String(error)
      actions.reportThreadError(thId, `live updates did not connect — ${reason}`)
      return
    }
    if (again) await reload(again)
  }

  /**
   * Drive one live run: open the thread's socket, send the request, fold what
   * the socket carries into the live overlay, drop the dispatch dots on the
   * first real event, and settle `running` when the run settles. While the
   * reader is on another thread the fold keeps writing into this thread's
   * parked overlay, so returning mid-run shows the whole run so far. A turn the
   * agent moved elsewhere opens where it landed, as an operation does: at once
   * when a run starts there, else once the run settles — unless the reader is
   * elsewhere, when the run just follows it there.
   */
  const runLive = async (
    from: string,
    // The socket to watch: a Trunkline thread by the key its directives carry,
    // which a thread being composed has before it has a row, any other by its row.
    watch: { id: string } | { key: string },
    request: () => Promise<CommandOutcomeEvent | void>,
    options: {
      // What a turn that sent nothing back says; null says nothing.
      quietClose?: string | null
      // Sees every event first, and keeps the ones it answers true for.
      intercept?: (event: WireEvent) => boolean | void
      // The request may reach a run already awake, as an answer does the run
      // waiting on it, rather than wake one of its own.
      joinsAwake?: boolean
    } = {},
  ) => {
    const controller = new AbortController()
    const { quietClose = 'the run settled without a result', intercept, joinsAwake = false } = options
    // The thread the run streams into, until a run starts in another.
    let selId = from
    if (!joinsAwake && get().selThreadId === selId) set(s => ({ notices: [], live: s.live.filter(item => item.kind !== 'notice') }))
    streamStart(selId, controller)
    if (!joinsAwake) setRunReady(selId, false)
    const here = () => get().selThreadId === selId && !get().selConversationId
    // The run's overlay: the open panel's while its thread is shown, else parked.
    const edit = (fn: (live: LedgerItem[]) => LedgerItem[]) => {
      if (here()) set((s) => ({ live: fn(s.live) }))
      else parked.set(selId, fn(parked.get(selId) ?? []))
    }
    const add = (item: LedgerItem) => {
      if (here()) return push(item)
      const withUid = { ...item, uid: item.uid ?? nextUid() } as LedgerItem
      edit((live) => [...live, withUid])
      return withUid.uid
    }
    const moveTo = (thId: string) => {
      parked.delete(selId)
      streamEnd(selId, controller)
      selId = thId
      streamStart(thId, controller)
    }
    const dotsUid = add({ kind: 'dots', label: 'relay · dispatching' } as LedgerItem)
    const clearDots = () => edit((live) => live.filter((it) => it.uid !== dotsUid))
    let received = 0
    let terminal = false
    let landing: ChannelAddress | undefined
    let summoning = get().gatewayPending?.action === 'summon'
    const turnFold = () => new TurnFold({
      push: (item) => {
        clearDots()
        return add(item as LedgerItem)
      },
      patch: (uid, patchObj) => {
        const patched = (x: LedgerItem) => (x.uid === uid ? ({ ...x, ...patchObj } as LedgerItem) : x)
        if (joinsAwake && 'status' in patchObj && here() && get().detail?.ledger.some(item => item.uid === uid)) {
          set(s => ({ detail: s.detail && { ...s.detail, ledger: s.detail.ledger.map(patched) } }))
        } else edit(live => live.map(patched))
      },
      // The graph releases its active turn after the result, before stream EOF.
      done: () => {},
    },
      get().ntOn ? get().ntAgent : get().detail?.sessions.at(-1)?.agent,
      joinsAwake && here() ? [...(get().detail?.ledger ?? []), ...get().live] : [],
    )
    let fold = turnFold()
    const feed = (event: CommandStreamEvent) => {
      if (event.event_kind === 'run_ready') {
        setRunReady(selId, true)
        return
      }
      if (event.event_kind === 'run_ended') setRunReady(selId, false)
      received++
      if (event.event_kind === 'subagent_started' || event.event_kind === 'subagent_settled') void invalidateThreadConversations(selId, 'active')
      if (event.event_kind === 'run_activity_changed' || event.event_kind === 'reflex_phase_changed') clearDots()
      if (event.event_kind === 'artifact_available') {
        clearDots()
        edit((live) => withArtifact(live, event, here() ? get().detail?.ledger : undefined))
        return
      }
      if (event.event_kind === 'run_result' || event.event_kind === 'run_error' || event.event_kind === 'command_outcome') {
        terminal = true
      }
      fold.feed(event)
    }
    // Opening the thread a run started in; what streams meanwhile waits for it.
    let following: Promise<void> | undefined
    const held: CommandStreamEvent[] = []
    const openSummon = async () => {
      terminal = false
      await invalidateThreadConversations(selId)
      const detail = await api.getThreadDetail(selId)
      if (controller.signal.aborted) return
      if (here()) {
        const opening = detail.ledger.findLast((item) => item.kind === 'session-open')
        const anchor = opening ? push({ ...opening, uid: nextUid() }) : undefined
        set((s) => ({ detail: {
          ...detail,
          ledger: s.detail?.ledger ?? [],
          sessions: detail.sessions.map((session) => session.id === opening?.sessionId ? { ...session, anchor } : session),
        } }))
      }
      fold = turnFold()
      following = undefined
      held.splice(0).forEach(feed)
    }
    const follow = async (address: ChannelAddress) => {
      const landed = await landedThread(selId, address)
      if (controller.signal.aborted) return
      if (landed && address.channel_tentacle_id === 'trunkline' && address.channel_thread_id === selId) {
        const detail = here() ? await api.getThreadDetail(landed.id) : null
        const active = here()
        useWorkbench.getState().registerThread(selId, landed.id)
        moveTo(landed.id)
        if (active && detail) {
          // The live overlay already owns this panel's prompt and feedback.
          set({ selThreadId: selId, detail: { ...detail, ledger: [] }, ntOn: false, ntStarted: false, ntMenu: null, ntRouteId: null })
          void watchOpen(selId)
        } else fold = turnFold()
      } else if (landed && !here()) {
        // The reader is elsewhere: the run streams on where it landed, parked.
        moveTo(landed.id)
        fold = turnFold()
      } else if (landed) {
        await actions.selectThread(landed.channel_tentacle_id, landed.id)
        if (controller.signal.aborted) return
        moveTo(landed.id)
        set({ running: true })
        fold = turnFold()
      }
      following = undefined
      held.splice(0).forEach(feed)
    }
    // The reflex falling asleep, which the socket carries last.
    let settle!: () => void
    const settled = new Promise<void>((resolve) => { settle = resolve })
    // A thread holds one reflex at a time, so the run's is the first the socket
    // sees wake: anything before it ends a reflex that woke before the socket.
    let woke = joinsAwake
    let completed = false
    const onEvent = (event: WireEvent) => {
      if (event.event_kind === 'artifact_available' && !following) {
        feed(event)
        return
      }
      if (event.event_kind === 'reflex_awake') {
        setRunReady(selId, false)
        clearDots()
        woke = true
        return
      }
      if (!woke) return
      if (event.event_kind === 'reflex_asleep') {
        completed = event.outcome === 'completed'
        setRunReady(selId, false)
        set(s => ({ interruptingThreads: s.interruptingThreads.filter(id => id !== selId) }))
        settle()
        return
      }
      if (event.event_kind === 'action_batch_answered') {
        markAnswered(selId, event)
        return
      }
      if (event.event_kind === 'action_batch_updated') {
        updateBatch(selId, event)
        return
      }
      if (intercept?.(event)) return
      if (event.event_kind === 'gateway') {
        landing = event.destination
        summoning = event.action === 'summon'
        return
      }
      if (following) {
        held.push(event)
        return
      }
      if (event.event_kind === 'run_started') {
        setRunReady(selId, false)
        const { channel_tentacle_id, channel_thread_id } = event.address
        const detail = here() ? get().detail : queryClient.getQueryData<ThreadDetail>(detailKey(selId))
        if (summoning) {
          summoning = false
          following = openSummon()
        } else if (channel_tentacle_id !== 'trunkline' || channel_thread_id !== detail?.sendKey) {
          following = follow(event.address)
        }
        return
      }
      feed(event)
    }
    let socket: Awaited<ReturnType<typeof watchThread>> | undefined
    // Whether the run was still going when its socket closed.
    let outlived = false
    try {
      socket = await watchThread(watch, onEvent, controller.signal)
      if (controller.signal.aborted) return false
      const outcome = await request()
      if (controller.signal.aborted) return false
      if (outcome) feed(outcome)
      // The relay closing the socket first means the run outlived what carried it here.
      const carried = await Promise.race([settled.then(() => true), socket.closed.then(() => false)])
      outlived = !carried
      await following
      if (controller.signal.aborted) return false
      const closing = !carried
        ? 'the live socket closed — the run continues on the relay'
        : received === 0 ? quietClose : 'the run settled without a result'
      if (closing !== null) fold.abort(closing, carried && received === 0 ? 'info' : 'warning')
      if (landing && here()) {
        const landed = await landedThread(selId, landing)
        if (landed && landed.id !== selId && here()) await actions.selectThread(landed.channel_tentacle_id, landed.id)
      }
      if (carried && here() && get().detail && !get().ntOn) {
        const recorded = await api.getThreadMetrics(selId)
        if (here()) set((s) => ({ detail: s.detail && { ...s.detail, usage: recorded.usage, ctxK: recorded.ctxK, contextWindow: recorded.contextWindow } }))
      }
      return true
    } catch (err) {
      if (controller.signal.aborted) return false
      const message = `relay error — ${err instanceof Error ? err.message : String(err)}`
      if (terminal) actions.reportThreadError(selId, message)
      else fold.abort(message, 'error')
      return false
    } finally {
      socket?.close()
      streamEnd(selId, controller)
      if (!controller.signal.aborted) clearDots()
      // The thread's last run settles it; one parked meanwhile is in the ledger now.
      if (!controller.signal.aborted && !streamingOn.has(selId)) {
        const next = completed && get().queuedDirectives[selId]?.length
        if (here()) {
          set((s) => ({ running: Boolean(next), live: s.live.map((item) => item.kind === 'stream' && item.streaming ? { ...item, streaming: false } : item) }))
          // The run's socket is gone: a thread with a row is watched again, and
          // read again when the run is still going there.
          if (!get().ntOn && !next) void watchOpen(selId, outlived ? 'refresh' : undefined)
        } else if (!next) parked.delete(selId)
        if (next) actions.sendNext(selId)
      }
      void queryClient.invalidateQueries({ queryKey: ['thread-operations', selId] })
      void invalidateThreadRunBriefs(selId)
      void queryClient.invalidateQueries({ queryKey: ['workspace-review', selId] })
    }
  }

  const sendLiveDirective = async (selId: string, directive: LiveDirective, delivery: 'send' | 'steer' | 'queued', accepted?: () => void) => {
    // No route on the wire: an owned thread's route is fixed (a mid-thread
    // model switch busts the KV cache); the pick only rides a thread's first
    // directive, in sendNewThread.
    const { sendKey, messageId, text, reviews, attachmentIds, quote } = directive
    const here = () => get().selThreadId === selId && !get().selConversationId
    const item: LedgerItem = { kind: 'user', uid: nextUid(), t: nowClock(), who: operator(), text, reviews, attachmentIds, messageId, reply: quote ?? undefined }
    let posted = false
    const post = async () => {
      await sendDirective(sendKey, { text, reviews, attachment_ids: attachmentIds.length ? attachmentIds : undefined, message_id: messageId, ...(quote && { reply: { id: quote.id, content: quote.text } }) })
      posted = true
      if (delivery === 'queued') actions.removeDirective(selId, messageId)
      accepted?.()
    }
    if (here()) {
      if (delivery !== 'steer') set({ running: true })
      if (delivery !== 'queued') set({ composer: '', quote: null })
      push(item)
      scrollChatBottom()
    } else parked.set(selId, [...(parked.get(selId) ?? []), item])

    if (delivery === 'steer') {
      try {
        await post()
      } catch (error) {
        actions.reportThreadError(selId, error instanceof Error ? error.message : String(error))
      }
    } else await runLive(selId, { key: sendKey }, post)
    if (posted || (!accepted && delivery === 'send')) return
    if (here()) set(s => ({
      live: s.live.filter(row => row.uid !== item.uid),
      quote: delivery === 'queued' ? s.quote : s.quote ?? quote,
    }))
    else if (parked.has(selId)) parked.set(selId, parked.get(selId)!.filter(row => row.uid !== item.uid))
  }

  /** Resolve a deferred batch and fold the resumed run into the ledger. An
   *  answer to a run still going carries nothing back; its card says it was sent. */
  const resolveLive = (batchId: string, body: BatchResponseBody) => {
    const s = get()
    // A run still streaming into the thread carries on once answered, over the
    // socket already folding it; only a run the answer resumes streams anew.
    if (s.running) {
      void resolveBatch(batchId, body).catch((error: unknown) => {
        const reason = error instanceof Error ? error.message : String(error)
        actions.reportThreadError(s.selThreadId, `the answer did not go through — ${reason}`)
      })
      return
    }
    set({ running: true })
    // A thread being composed is watched by the key its directives carry.
    const watch = s.ntOn ? { key: s.selThreadId } : { id: s.selThreadId }
    void runLive(s.selThreadId, watch, () => resolveBatch(batchId, body), { quietClose: null, joinsAwake: true })
  }

  const saveSidebarPrefs = (sidebarPrefs: SidebarPrefs) => {
    set({ sidebarPrefs })
    try {
      localStorage.setItem('trk-thread-sidebar', JSON.stringify(sidebarPrefs))
    } catch {
      // Storage may be unavailable. Keep the preference for this session.
    }
  }

  const shiftHistory = (step: number) => {
    if (olderFrame !== undefined) return
    const selection = threadSelection
    const reveal = () => {
      olderFrame = undefined
      const { detail, ledgerN, ledgerSkip, searchContext } = get()
      if (selection !== threadSelection || !detail || searchContext) return
      // Keep the native drag range fixed. Release rechecks the current position.
      if (document.getElementById('trk-chatlog')?.hasAttribute('data-dragging-thumb')) return
      const ledger = detail.ledger
      const edge = ledger.length - (step < 0 ? ledgerN : ledgerSkip)
      const next = moveLedgerEdge(ledger, Math.max(0, edge), step)
      const start = step < 0 ? next : moveLedgerEdge(ledger, next, -WINDOW_ROWS)
      commitHistory(historyWindow(ledger, start))
    }
    // A landing page and its loading indicator change in the same paint.
    if (step < 0 && paging?.selection === selection) reveal()
    else olderFrame = requestAnimationFrame(reveal)
  }

  const revealItem = (uid: string, index: number) => {
    const { detail, ledgerN, ledgerSkip } = get()
    if (index < 0 && ledgerSkip) flushSync(() => set({ ledgerN: LEDGER_PAGE, ledgerSkip: 0 }))
    if (index >= 0 && detail) {
      const depth = detail.ledger.length - index
      if (depth > ledgerN || depth <= ledgerSkip) {
        const start = moveLedgerEdge(detail.ledger, index, -WINDOW_STEP)
        flushSync(() => set(historyWindow(detail.ledger, start)))
      }
    }
    return goLedgerTarget(uid)
  }

  const actions: ConsoleActions = {
    async resumeLiveUpdates() {
      const { selThreadId, ntOn } = get()
      if (selThreadId && !ntOn) await watchOpen(selThreadId, 'catch-up')
    },
    async refreshThreadStatus(ids, status) {
      for (const id of ids) {
        queryClient.removeQueries({ queryKey: ['thread-detail', id], fetchStatus: 'idle' })
        if (status !== 'archived') continue
        for (const controller of streamingOn.get(id) ?? []) controller.abort()
        streamingOn.delete(id)
        parked.delete(id)
        setRunReady(id, false)
      }
      const { selThreadId, selConversationId } = get()
      if (status === 'archived') {
        const { tabs, close } = useWorkbench.getState()
        const threads = tabs.filter(tab => tab.kind === 'thread')
        const current = threads.findIndex(tab => tab.id === threadTabId(selThreadId, selConversationId))
        for (const tab of threads) {
          if (ids.has(tab.threadId)) close(tab.id)
        }
        if (!ids.has(selThreadId)) return
        const next = threads.find((tab, index) => index > current && !ids.has(tab.threadId))
          ?? threads.findLast(tab => !ids.has(tab.threadId))
        return next ? actions.selectThread(next.channelId, next.threadId, 'down', next.conversationId) : actions.selectThread()
      }
      if (!ids.has(selThreadId)) return
      threadSelection++
      ahead = undefined
      prependTop = undefined
      set({ loadingOlder: false, ledgerSkip: 0, ledgerN: LEDGER_PAGE })
      return watchOpen(selThreadId, 'refresh')
    },
    async refreshThreadProject(thId: string) {
      const queryKey = ['thread-detail', thId]
      if (!queryClient.getQueryState(queryKey) && get().selThreadId !== thId) return
      if (queryClient.isFetching({ queryKey, exact: true })) {
        await queryClient.fetchQuery({ queryKey, queryFn: () => api.getThreadDetail(thId), staleTime: 0, retry: false })
      }
      const projects = await fetchThreadProjects(thId) ?? []
      const update = (detail: ThreadDetail | undefined): ThreadDetail | undefined => {
        if (!detail?.reads) return detail
        const reads = { ...detail.reads, projects, thread: { ...detail.reads.thread, project_id: projects[0]?.id ?? null } }
        const fresh = liveThreadDetail(reads)
        return { ...detail, reads, project: fresh.project, vscode: fresh.vscode }
      }
      queryClient.setQueryData<ThreadDetail>(queryKey, detail => {
        const current = get().selThreadId === thId && !get().selConversationId ? get().detail : null
        return update(detail ?? current ?? undefined)
      })
      if (get().selThreadId === thId) set(s => ({ detail: update(s.detail ?? undefined) ?? null }))
    },
    /* ---------------------------------------------------- selection ------ */
    async selectThread(chId: string = '', thId: string = '', direction: 'up' | 'down' = 'down', conversationId?: string) {
      const selection = ++threadSelection
      lastChatTop = Infinity
      ahead = undefined
      prependTop = undefined
      const previous = get()
      if (previous.ntOn && previous.selThreadId !== thId) {
        useWorkbench.setState(state => ({ tabs: state.tabs.map(tab =>
          tab.kind === 'thread' && tab.id === previous.selThreadId ? { ...tab, draft: newThreadDraft(previous) } : tab) }))
      }
      const id = threadTabId(thId, conversationId)
      const tab = useWorkbench.getState().tabs.find(item => item.id === id)
      const draft = tab?.kind === 'thread' ? tab.draft : undefined
      useWorkbench.getState().open(thId ? tab ?? { kind: 'thread', id, threadId: thId, channelId: chId, conversationId } : null)
      // A run still streaming into the thread left its overlay parked; it comes
      // back over the ledger it was built on, which a refetch would duplicate.
      const resuming = !conversationId && parked.has(thId) && queryClient.getQueryData(detailKey(thId, conversationId)) !== undefined
      clearTurnTimers()
      const leaving = get().selThreadId
      if (!get().selConversationId && (leaving !== thId || conversationId) && streamingOn.has(leaving)) parked.set(leaving, get().live)
      const live = conversationId ? [] : parked.get(thId) ?? draft?.live ?? []
      if (!conversationId) parked.delete(thId)
      set((s) => ({
        selChannel: chId,
        selThreadId: thId,
        selConversationId: conversationId,
        detail: thId ? queryClient.getQueryData<ThreadDetail>(detailKey(thId, conversationId)) ?? null : null,
        running: !conversationId && streamingOn.has(thId),
        interruptingThreads: s.interruptingThreads.filter(id => id !== thId || streamingOn.has(thId)),
        ledgerN: LEDGER_PAGE,
        ledgerSkip: 0,
        loadingOlder: false,
        searchContext: undefined,
        notices: [],
        gatewayMode: null,
        ntOn: Boolean(draft),
        ntMenu: null,
        ntStarted: false,
        ntRouteId: null,
        ...draft,
        live,
        mgmtOpen: false,
        mgmtSec: '',
        pvOpen: false,
        sbFold: s.pvOpen ? false : s.sbFold,
        tabs: null,
        activeFile: 'REGISTRY_CUTOVER.md',
        view: 'diff',
        docs: null,
        cmts: null,
        cmtOpen: {},
        sel: null,
        draft: null,
        queue: [],
        open: { ...defaultOpen },
        tlFold: {},
        composer: '',
        quote: null,
      }))
      scrollChatBottom()
      replayView(direction)
      if (!thId || draft) {
        void watchOpen()
        if (draft && !draft.ntRouteId) seedRoutePicker()
        return
      }
      const watched = watchOpen(thId, 'catch-up')
      if (resuming) return
      // Read history while its live socket opens; a superseded selection cannot replace the current thread.
      const opened = readThread(thId, conversationId).then(detail => {
        if (selection !== threadSelection || get().selThreadId !== thId || get().selConversationId !== conversationId) return
        showDetail(detail)
        scrollChatBottom()
      })
      await Promise.all([opened, watched])
    },

    async findMessage(id, reveal = false) {
      const selection = threadSelection
      const thread = get().selThreadId
      while (selection === threadSelection && get().selThreadId === thread) {
        const { detail, live } = get()
        if (!detail) return
        const matches = (item: LedgerItem): item is ChatMessage =>
          (item.kind === 'user' || item.kind === 'agent' || item.kind === 'stream') && item.messageId === id
        const index = detail.ledger.findIndex(matches)
        const item = index < 0 ? live.find(matches) : detail.ledger[index]
        if (item && matches(item)) {
          if (reveal) await revealItem(item.uid, index)
          return item
        }
        if (!detail.earlier) return
        await pageBack(thread)
        if (detail.reads === get().detail?.reads) return
      }
    },

    async revealLedgerUid(uid) {
      const request = ++revealRequest
      const selection = threadSelection
      const thread = get().selThreadId
      const conversationId = get().selConversationId
      const matches = (item: LedgerItem) =>
        item.uid === uid || (item.kind === 'user' && item.uid.startsWith(`${uid}.`))
      while (
        request === revealRequest
        && selection === threadSelection
        && get().selThreadId === thread
        && get().selConversationId === conversationId
      ) {
        const { detail, live } = get()
        const liveItem = live.find(matches)
        if (liveItem) {
          await revealItem(liveItem.uid, -1)
          return true
        }
        if (!detail) return false
        const index = detail.ledger.findIndex(matches)
        if (index >= 0) {
          await revealItem(detail.ledger[index].uid, index)
          return true
        }
        if (!detail.earlier) return false
        await pageBack(thread, 500)
        if (detail.reads === get().detail?.reads) return false
      }
      return false
    },

    preloadOlder() {
      const s = get()
      if (!s.detail?.earlier || s.ledgerN + HISTORY_BATCH < s.detail.ledger.length) return
      // Keep the opening request small. Once reading back, refill three chunks
      // while two are still available, revealing one at a time.
      const limit = s.ledgerN > LEDGER_PAGE ? HISTORY_BATCH + LEDGER_PAGE : HISTORY_BATCH
      void pageBack(s.selThreadId, limit, 'preload')
    },

    loadOlder() {
      const s = get()
      if (!s.detail) return
      if (s.ledgerN >= s.detail.ledger.length) {
        void pageBack(s.selThreadId, HISTORY_BATCH, 'scroll')
        return
      }
      shiftHistory(-WINDOW_STEP)
    },

    loadNewer() {
      if (get().ledgerSkip) shiftHistory(WINDOW_STEP)
    },

    onChatScroll(scrollTop: number) {
      // Both panes were already rebased. Replaying the compensating scroll
      // starts a second alignment from the browser's rounded offsets.
      const compensated = scrollTop === prependTop
      const delta = scrollTop - lastChatTop
      lastChatTop = scrollTop
      prependTop = undefined
      if (compensated) return
      syncRails('chat')
      const s = get()
      if (s.ntOn || s.searchContext) return
      const log = document.getElementById('trk-chatlog')
      if (paging?.selection === threadSelection && paging.waiting) {
        const loadingOlder = nearHistory()
        if (loadingOlder !== s.loadingOlder) set({ loadingOlder })
      }
      if (!log) return
      if (delta <= 0 && !nearChatBottom(2) && scrollTop < log.clientHeight * 2) actions.loadOlder()
      else if (delta >= 0 && s.ledgerSkip && railFollower?.pane !== log && log.scrollHeight - scrollTop < log.clientHeight * 2) actions.loadNewer()
    },

    /* ---------------------------------------------------- theme ---------- */
    setSysDark(dark: boolean) {
      set({ sysDark: dark })
      const s = get()
      applyThemeAttr(s.theme === 'dark' || (s.theme === 'auto' && dark))
    },
    isDark() {
      const s = get()
      return s.theme === 'dark' || (s.theme === 'auto' && s.sysDark)
    },
    toggleTheme() {
      actions.setTheme(actions.isDark() ? 'light' : 'dark')
    },
    setTheme(theme: ThemeMode) {
      try {
        localStorage.setItem('trk-theme', theme)
      } catch {
        // non-persistent theme is fine
      }
      set({ theme })
      applyThemeAttr(theme === 'dark' || (theme === 'auto' && get().sysDark))
    },
    setInterfaceSize(size: InterfaceSize) {
      try {
        localStorage.setItem('trk-interface-size', size)
      } catch {
        // Match theme preferences when browser storage is unavailable.
      }
      set({ interfaceSize: size })
    },

    /* ---------------------------------------------------- panels --------- */
    toggleSidebar: () => set((s) => ({ sbFold: !s.sbFold })),
    toggleSidebarItem(list, id, targets) {
      const prefs = get().sidebarPrefs
      saveSidebarPrefs({ ...prefs, [list]: toggleSidebarIds(prefs[list], id, targets) })
    },
    setSidebarOrder(userId, order) {
      const prefs = get().sidebarPrefs
      saveSidebarPrefs({ ...prefs, groupOrder: { ...prefs.groupOrder, [userId]: order } })
    },
    toggleSettings() {
      set((s) => {
        const opening = !s.mgmtOpen
        const narrow = window.innerWidth < 1200
        return {
          mgmtOpen: opening,
          mgmtSec: opening ? s.mgmtSec || 'dashboard' : '',
          traceOn: opening && narrow ? false : s.traceOn,
        }
      })
    },
    setSettingsSection(sec: SettingsSection) {
      set((s) => ({ mgmtSec: s.mgmtSec === sec ? '' : sec }))
      replayView()
    },
    openSettings(sec: Exclude<SettingsSection, ''>) {
      set({ mgmtOpen: window.innerWidth >= PANEL_BREAK, mgmtSec: sec })
      replayView()
    },
    goChat() {
      set({ mgmtSec: '', mgmtOpen: false })
      setTimeout(() => {
        scrollChatBottom()
        replayView()
      }, 40)
    },
    applyViewport(width: number) {
      // Crossing-based, not absolute: each downward crossing folds, each
      // upward crossing restores the default — so a user's manual toggle
      // survives resizes until the window actually crosses a line again.
      const before = lastViewportWidth
      lastViewportWidth = width
      if (before === null) {
        // First measurement: fold whatever the initial window cannot fit.
        if (width < TRACE_BREAK) set({ traceOn: false })
        if (width < SIDEBAR_BREAK) set({ sbFold: true })
        if (width < PANEL_BREAK) set({ pvOpen: false, mgmtOpen: false })
        return
      }
      const crossedDown = (line: number) => before >= line && width < line
      const crossedUp = (line: number) => before < line && width >= line
      if (crossedDown(TRACE_BREAK)) set({ traceOn: false })
      if (crossedUp(TRACE_BREAK)) set({ traceOn: null })
      if (crossedDown(SIDEBAR_BREAK)) set({ sbFold: true })
      if (crossedUp(SIDEBAR_BREAK)) set({ sbFold: false })
      // Dossier and settings rails are explicit opens; a wider window does not
      // reopen them on the user's behalf.
      if (crossedDown(PANEL_BREAK)) set({ pvOpen: false, mgmtOpen: false })
    },
    closeOverlays() {
      set((s) => ({
        sbFold: true,
        traceOn: false,
        mgmtOpen: s.mgmtSec ? s.mgmtOpen : false,
      }))
    },
    toggleTrace() {
      set((s) => {
        const opening = !(s.traceOn ?? true)
        const narrow = window.innerWidth < 1200
        return { traceOn: opening, mgmtOpen: opening && narrow ? false : s.mgmtOpen }
      })
    },
    setRailWidth(key: RailKey, w: number) {
      set((s) => ({ widths: { ...s.widths, [key]: w } }))
    },
    setRailDrag: (key: RailKey | null) => set({ railDrag: key }),
    toggleCardOpen(uid: string, def = false) {
      set((s) => ({ open: { ...s.open, [uid]: !(s.open[uid] ?? def) } }))
    },
    toggleTimelineFold(id: string) {
      set((s) => ({ tlFold: { ...s.tlFold, [id]: !s.tlFold[id] } }))
    },

    /* ---------------------------------------------------- surfaces ------- */
    reportThreadError(threadId, message) {
      const s = get()
      if (s.selThreadId !== threadId || s.ntOn) return
      set({ notices: [...s.notices, { kind: 'notice', uid: nextUid(), text: message, tone: 'error', position: chatRows(s.detail?.ledger ?? [], s.live).length }] })
      scrollChatBottom(true)
    },
    setGatewayMode: (mode) => set({ gatewayMode: mode }),
    async gateway(threadId, request) {
      if (get().gatewayPending || get().running || get().selThreadId !== threadId || archived(threadId)) return
      set({ gatewayPending: { threadId, action: request.action }, gatewayMode: null, running: true })
      try {
        // The operation's own move confirms it; the last move says where it ended.
        const completion: { confirmed?: boolean; landing?: GatewayEvent; error?: string; started?: boolean } = {}
        const completed = await runLive(threadId, { id: threadId }, () => castGateway(threadId, request), {
          intercept: (event) => {
            if (event.event_kind === 'gateway') {
              completion.confirmed ||= event.action === request.action
              completion.landing = event
              return true
            }
            if (event.event_kind === 'run_started') completion.started = true
            // Once a run starts where the move landed, a failure is that run's, shown there.
            else if (event.event_kind === 'run_error' && !completion.started) {
              completion.error = event.message
              return true
            }
          },
        })
        if (completion.error) throw new Error(completion.error)
        if (!completed) return
        if (!completion.confirmed || !completion.landing) {
          throw new Error('The run settled without confirming a destination. Check the thread before retrying.')
        }
        const landed = await landedThread(threadId, completion.landing.destination)
        if (!landed) {
          throw new Error(`${request.action} completed, but its destination is not visible in your thread list.`)
        }
        if (get().selThreadId === threadId && landed.id !== threadId) await actions.selectThread(landed.channel_tentacle_id, landed.id)
      } catch (error) {
        actions.reportThreadError(threadId, error instanceof Error ? error.message : String(error))
      } finally {
        set({ gatewayPending: null })
        void queryClient.invalidateQueries({ queryKey: ['thread-operations', threadId] })
      }
    },
    /**
     * Open this thread's directory in VS Code, then reopen the native session
     * in its own extension.
     *
     * Two links, in that order and spaced apart: the extension one is handled by
     * whichever window is frontmost, so the folder has to have arrived first.
     * `location.href` rather than a click on an anchor — the browser hands a
     * custom scheme to the OS either way, and this needs no element.
     */
    vsOpen() {
      const target = get().detail?.vscode
      if (target?.kind !== 'local' || get().vsLaunch) return
      set({ vsLaunch: true })
      window.location.href = target.folder
      if (target.session) {
        const session = target.session
        // Long enough for a window that has to be opened cold, not only focused.
        at(1200, () => {
          window.location.href = session
        })
      }
      at(2200, () => set({ vsLaunch: false }))
    },

    /* ---------------------------------------------------- feelers -------- */
    resolveApproval(uid: string, verdict: 'approved' | 'dismissed') {
      if (readOnly()) return
      const card = [...(get().detail?.ledger ?? []), ...get().live].find(
        (it) => it.uid === uid,
      )
      // The card's own state is what says whether it can still be answered. A
      // run streaming is not: an agent that suspends inside a tool call holds
      // its stream open until the answer arrives, so waiting for the stream to
      // end is waiting for the thing the answer is what unblocks.
      if (card?.kind !== 'approval' || card.state !== 'waiting') return
      const t = nowClock().slice(0, 5)
      const mark = (it: LedgerItem): LedgerItem =>
        it.uid === uid && it.kind === 'approval' ? { ...it, state: verdict, resolvedT: t } : it
      set((s) => ({
        detail: s.detail && { ...s.detail, ledger: s.detail.ledger.map(mark) },
        live: s.live.map(mark),
      }))
      if (card.batchId && card.actionId) {
        resolveLive(card.batchId, {
          approvals: { [card.actionId]: verdict === 'approved' },
        })
      }
    },
    answerAsk(uid: string, answers: AskAnswer[], via: string) {
      if (readOnly()) return
      const card = [...(get().detail?.ledger ?? []), ...get().live].find(
        (it) => it.uid === uid,
      )
      if (card?.kind !== 'ask' || card.state !== 'waiting' || card.nativeCallId) return
      const t = nowClock().slice(0, 5)
      const questions = card.questions.map((q, index) => ({ ...q, answer: answers[index] }))
      const mark = (it: LedgerItem): LedgerItem =>
        it.uid === uid && it.kind === 'ask'
          ? { ...it, state: card.batchId ? 'waiting' : 'answered', questions, via, resolvedT: t }
          : it
      set((s) => ({
        detail: s.detail && { ...s.detail, ledger: s.detail.ledger.map(mark) },
        live: s.live.map(mark),
      }))
      // The whole batch in one response, so the run resumes once.
      if (card.batchId) {
        resolveLive(card.batchId, {
          answers: Object.fromEntries(
            questions.flatMap((q) => (q.actionId ? [[q.actionId, q.answer ?? '']] : [])),
          ),
        })
      }
    },

    /* ---------------------------------------------------- review --------- */
    reviewTabs(): string[] {
      const s = get()
      return s.tabs ?? (s.detail?.artifacts?.map((a) => a.name) ?? [])
    },
    togglePv() {
      set((s) => {
        const opening = !s.pvOpen
        return { pvOpen: opening, sbFold: opening }
      })
    },
    openFile(name: string) {
      const tabs = actions.reviewTabs().slice()
      if (!tabs.includes(name)) tabs.push(name)
      set({ tabs, activeFile: name, pvOpen: true, sbFold: true, sel: null, draft: null })
    },
    closeTab(name: string) {
      const tabs = actions.reviewTabs().filter((t) => t !== name)
      set((s) => ({
        tabs,
        sel: null,
        draft: null,
        activeFile: s.activeFile === name ? (tabs[0] ?? name) : s.activeFile,
        ...(tabs.length ? {} : { pvOpen: false, sbFold: false }),
      }))
    },
    setView: (view: 'diff' | 'clean') => set({ view }),
    lineDown: (i: number) => set({ sel: { a: i, b: i }, selecting: true, selMoved: false, draft: null }),
    lineOver(i: number) {
      const s = get()
      if (!s.selecting || !s.sel) return
      set({ sel: { a: s.sel.a, b: i }, selMoved: s.selMoved || i !== s.sel.a })
    },
    endSelection() {
      const s = get()
      if (!s.selecting) return
      const moved = s.selMoved
      set({ selecting: false, selMoved: false })
      if (moved) actions.quoteSelection(true)
    },
    plusLine(i: number) {
      const s = get()
      const within = s.sel && i >= Math.min(s.sel.a, s.sel.b) && i <= Math.max(s.sel.a, s.sel.b)
      set({
        sel: within && s.sel ? s.sel : { a: i, b: i },
        selecting: false,
        selMoved: false,
        draft: { text: '' },
      })
    },
    clearSelection: () => set({ sel: null, draft: null }),
    docNums(doc: ReviewDoc): string[] {
      let n = 0
      return doc.lines.map((l) => (l.mark === 'del' ? '·' : String(++n).padStart(2, '0')))
    },
    docRange(doc: ReviewDoc, a: number, b: number): string {
      const ns = actions.docNums(doc)
      const lo = Math.min(a, b)
      const hi = Math.max(a, b)
      const va = ns[lo] === '·' ? String(lo + 1).padStart(2, '0') : ns[lo]
      const vb = ns[hi] === '·' ? String(hi + 1).padStart(2, '0') : ns[hi]
      return lo === hi ? `L${va}` : `L${va}–L${vb}`
    },
    quoteSelection(keep: boolean) {
      const s = get()
      if (!s.sel) return
      const doc = docsOf(s)[s.activeFile]
      if (!doc) return
      const lo = Math.min(s.sel.a, s.sel.b)
      const hi = Math.max(s.sel.a, s.sel.b)
      const first = doc.lines
        .slice(lo, hi + 1)
        .map((l) => l.t)
        .find((t) => t.trim()) ?? '—'
      const body = first.slice(0, 88) + (first.length > 88 || hi > lo ? ' …' : '')
      const q: QueueChip = {
        qid: `q${Date.now()}`,
        kind: 'quote',
        label: `❝ ${s.activeFile} · ${actions.docRange(doc, lo, hi)}`,
        body,
      }
      set((x) => ({ queue: [...x.queue, q], sel: keep ? x.sel : null }))
    },
    nextCommentId() {
      return `CMT_${String(cmtsOf(get()).length + 1).padStart(2, '0')}`
    },
    setDraftText: (text: string) => set((s) => (s.draft ? { draft: { ...s.draft, text } } : {})),
    cancelDraft: () => set({ draft: null }),
    queueComment() {
      const s = get()
      if (!s.sel || !s.draft || !s.draft.text.trim()) return
      const doc = docsOf(s)[s.activeFile]
      if (!doc) return
      const hi = Math.max(s.sel.a, s.sel.b)
      const id = actions.nextCommentId()
      const range = actions.docRange(doc, s.sel.a, s.sel.b)
      const line = doc.lines[hi]
      if (!line) return
      const c: ReviewComment = {
        id,
        file: s.activeFile,
        anchor: line.id,
        range,
        who: operator(),
        t: `14:0${cmtsOf(s).length + 5}`,
        status: 'queued',
        text: s.draft.text.trim(),
      }
      set((x) => ({
        cmts: [...cmtsOf(x), c],
        queue: [...x.queue, { qid: id, kind: 'cmt', ref: id, label: `${id} · ${range}`, body: c.text }],
        sel: null,
        draft: null,
      }))
    },
    removeQueued(qid: string) {
      set((s) => ({
        queue: s.queue.filter((q) => q.qid !== qid),
        cmts: cmtsOf(s).filter((c) => !(c.id === qid && c.status === 'queued')),
      }))
    },
    toggleComment(id: string) {
      set((s) => {
        const c = cmtsOf(s).find((x) => x.id === id)
        const def = !!c && c.status !== 'outdated'
        return { cmtOpen: { ...s.cmtOpen, [id]: !(s.cmtOpen[id] ?? def) } }
      })
    },

    /** Fold queued notes into REV_03 — ported verbatim from the comp. */
    applyRev(ids: string[]) {
      set((s) => {
        const docs = structuredClone(docsOf(s))
        const d = docs['REGISTRY_CUTOVER.md']
        if (!d) return {}
        const remap: Record<string, string | null> = {}
        let prev: DocLine | null = null
        const kept: DocLine[] = []
        d.lines.forEach((l) => {
          if (l.mark === 'del') {
            remap[l.id] = prev ? prev.id : null
          } else {
            l.mark = ''
            kept.push(l)
            prev = l
          }
        })
        d.lines = kept
        const edits: { at: string; adds: DocLine[] }[] = [
          {
            at: 'a20',
            adds: [
              {
                id: 'c1',
                k: 'p',
                t: 'Window opens 02:00Z Saturday with a hard stop at 04:00Z — past the stop the flip aborts and reads stay pinned to legacy.',
                mark: 'add',
              },
            ],
          },
          {
            at: 'a23',
            adds: [
              {
                id: 'c2',
                k: 'li',
                t: 'hold writes dual for two full cycles, then retire the shim behind registry_mirror',
                mark: 'add',
              },
              {
                id: 'c3',
                k: 'li',
                t: 'post-flip: relay pins this thread to slack/#cutover until parity seals',
                mark: 'add',
              },
            ],
          },
        ]
        edits.forEach((e) => {
          const i = d.lines.findIndex((l) => l.id === e.at)
          if (i < 0) return
          const target = d.lines[i]
          if (target) target.mark = 'del'
          d.lines.splice(i + 1, 0, ...e.adds)
        })
        d.rev = 'REV_03'
        const first = d.lines[0]
        if (first) first.t = 'rev: REV_03 · owner: claude · opus[1m] · thread THR-0195'
        const fix = (a: string) => (remap[a] !== undefined ? (remap[a] ?? a) : a)
        const cmts = cmtsOf(s).map((c) =>
          ids.includes(c.id)
            ? { ...c, status: 'outdated' as const, appliedIn: 'REV_03', anchor: fix(c.anchor) }
            : { ...c, anchor: fix(c.anchor) },
        )
        return {
          docs,
          cmts,
          view: 'diff' as const,
          sel: null,
          draft: null,
          activeFile: 'REGISTRY_CUTOVER.md',
          pvOpen: true,
        }
      })
      const dc = document.getElementById('mdv-doc')
      const tg = document.getElementById('ln-c1')
      if (dc && tg) dc.scrollTo({ top: Math.max(0, tg.offsetTop - 130), behavior: 'smooth' })
    },

    /* ---------------------------------------------------- sending -------- */
    setComposer: (text: string) => set({ composer: text }),

    async interruptRun() {
      const { selThreadId, selConversationId, detail, running, ntOn, readyThreads, interruptingThreads } = get()
      if (!running || !readyThreads.includes(selThreadId) || ntOn || selConversationId || !detail?.live || detail.kind === 'native_thread' || interruptingThreads.includes(selThreadId)) return
      set(s => ({ interruptingThreads: [...s.interruptingThreads, selThreadId] }))
      try {
        await interruptThread(selThreadId)
      } catch (error) {
        set(s => ({ interruptingThreads: s.interruptingThreads.filter(id => id !== selThreadId) }))
        actions.reportThreadError(selThreadId, `could not interrupt the run — ${error instanceof Error ? error.message : String(error)}`)
      }
    },

    removeDirective(threadId, messageId) {
      set(s => ({ queuedDirectives: { ...s.queuedDirectives, [threadId]: s.queuedDirectives[threadId].filter(item => item.messageId !== messageId) } }))
    },
    sendNext(threadId) {
      const next = get().queuedDirectives[threadId]?.[0]
      if (!next || streamingOn.has(threadId)) return
      void sendLiveDirective(threadId, next, 'queued')
    },
    sendDirective(text, attachmentIds = [], { reviews, delivery, accepted } = {}) {
      const s = get()
      if (s.selConversationId || s.interruptingThreads.includes(s.selThreadId)) return
      if (s.running && (!delivery || !s.readyThreads.includes(s.selThreadId))) return
      if (s.ntOn) {
        actions.sendNewThread(text, attachmentIds)
        return
      }
      if (readOnly()) return
      if (s.detail?.live) {
        const live = text.trim()
        if (!live && !attachmentIds.length && !reviews?.length) return
        if (s.detail.sendKey) {
          const id = s.selThreadId
          const directive = { sendKey: s.detail.sendKey, messageId: deliveryId(), text: live, attachmentIds, reviews, quote: s.quote }
          if (s.running && delivery === 'queue') {
            set({ queuedDirectives: { ...s.queuedDirectives, [id]: [...(s.queuedDirectives[id] ?? []), directive] }, composer: '', quote: null })
            accepted?.()
          } else void sendLiveDirective(id, directive, s.running ? 'steer' : 'send', accepted)
        } else {
          push({
            kind: 'notice',
            text: `read-only view — this thread lives on ${s.detail.channel ?? 'another channel'}; reply there`,
            tone: 'warning',
          } as LedgerItem)
        }
        return
      }
      if (s.pvOpen) {
        actions.sendReview(text)
        return
      }
    },

    sendReview(text: string) {
      const s = get()
      if (s.running) return
      const q = s.queue
      const body = text.trim()
      if (!q.length && !body) return
      const hasC = q.some((x) => x.kind === 'cmt')
      const ids = q.filter((x) => x.kind === 'cmt').map((x) => x.ref ?? '')
      const chips = q.map((x) => ({ ...x }))
      set((x) => ({
        running: true,
        composer: '',
        queue: [],
        sel: null,
        draft: null,
        cmts: cmtsOf(x).map((c) => (ids.includes(c.id) ? { ...c, status: 'sent' as const } : c)),
      }))
      push({
        kind: 'user',
        t: nowClock(),
        who: operator(),
        text: body || (hasC ? 'Fold these into the next rev.' : 'Pinned for reference.'),
        chips,
      } as LedgerItem)
      scrollChatBottom()
      at(400, () => push({ kind: 'dots', label: 'SES-0530 · claude · opus[1m] · working' } as LedgerItem))
      if (hasC) {
        at(1500, () => {
          set((x) => ({ live: x.live.filter((it) => it.kind !== 'dots') }))
          push({
            kind: 'think',
            dur: '1.3s',
            thinking: false,
            text: 'Notes anchor on the cutover window. Strike the loose lines, fold a hard stop and a longer shim hold into §03, stamp the notes outdated at their anchors, cut REV_03.',
          } as LedgerItem)
        })
        at(2300, () =>
          push({
            kind: 'tool',
            name: 'plan.apply_edits',
            icon: 'send',
            status: 'run',
            defaultOpen: true,
            detail: {
              type: 'plain',
              args: `file: "REGISTRY_CUTOVER.md"\nnotes: ${ids.join(', ') || '—'} · keep anchors`,
              res: '',
            },
          } as LedgerItem),
        )
        at(3500, () =>
          patchLive((x) =>
            x.kind === 'tool' && x.status === 'run'
              ? {
                  ...x,
                  status: 'done',
                  detail: {
                    type: 'plain',
                    args: `file: "REGISTRY_CUTOVER.md"\nnotes: ${ids.join(', ') || '—'} · keep anchors`,
                    res: `REV_03 applied · +3 −2\n${ids.join(', ') || 'notes'} → outdated · folded at anchor`,
                  },
                }
              : x,
          ),
        )
        at(3650, () =>
          push({
            kind: 'sub',
            id: 'SES-0534',
            route: 'diff-audit · haiku',
            note: 'strike map verified · sealed',
          } as LedgerItem),
        )
        at(3700, () => actions.applyRev(ids))
        at(4100, () =>
          push({
            kind: 'file',
            name: 'REGISTRY_CUTOVER.md',
            rev: 'REV_03',
            note: '+3 −2 vs REV_02 · notes folded · struck lines show last turn',
          } as LedgerItem),
        )
        at(4600, () =>
          stream(
            'REV_03 folded in — the window now carries a 04:00Z hard stop and the shim holds for two full cycles. Your notes are stamped outdated at their anchors; struck lines are last turn’s diff. Flip to Clean to read it straight, then mark up the next round.',
            () => {
              push({ kind: 'end', label: 'End of turn · REV_03 · +3 −2 · notes folded' } as LedgerItem)
              set({ running: false })
            },
          ),
        )
      } else {
        at(1500, () => set((x) => ({ live: x.live.filter((it) => it.kind !== 'dots') })))
        at(1550, () =>
          stream(
            'Pinned. Those lines are held as context for the next pass — leave a comment on them when you want an edit, and it lands as the next rev.',
            () => {
              push({ kind: 'end', label: 'End of turn · quoted lines pinned · no rev cut' } as LedgerItem)
              set({ running: false })
            },
          ),
        )
      }
    },

    /* ---------------------------------------------------- new thread ----- */
    startNewThread(project) {
      const id = `trunkline-${Math.random().toString(36).slice(2, 10)}`
      const draft = newThreadDraft(useConsole.getInitialState())
      if (project) draft.ntProjects = [project]
      useWorkbench.getState().open({ kind: 'thread', id, threadId: id, channelId: 'trunkline', draft })
      void actions.selectThread('trunkline', id)
    },
    setNtRoute(
      patch: Partial<Pick<ConsoleState, 'ntAgent' | 'ntModel' | 'ntEffort' | 'ntRouteId'>>,
    ) {
      // A posture is one provider's word, so switching agents drops it rather
      // than sending Claude's vocabulary to Codex on the first directive.
      const dropped = patch.ntAgent !== undefined && patch.ntAgent !== get().ntAgent
      const modelChanged = patch.ntModel !== undefined && patch.ntModel !== get().ntModel
      set({ ...(dropped || modelChanged ? { ntEffort: 'auto' } : {}), ...patch, ...(dropped ? { ntPermissionMode: null } : {}) })
    },
    setNtMenu(menu: ConsoleState['ntMenu'], pos?: { top: number; right: number }) {
      set((s) => ({ ntMenu: s.ntMenu === menu ? null : menu, ...(pos ? { ntMenuPos: pos } : {}) }))
    },
    closeNtMenu: () => set({ ntMenu: null }),
    setNtProjects: (projects: SelectedProject[]) =>
      set((s) => ({ ntProjects: projects, ntWorktree: projects.length > 0 ? s.ntWorktree : false })),
    setNtWorktree: (worktree: boolean) =>
      set((s) => ({ ntWorktree: worktree && s.ntProjects.length > 0 })),

    /**
     * Step the working agent's approval posture one along its own vocabulary —
     * the ⇧⇥ shortcut.
     *
     * Two places hold a posture, because a thread being composed has no row to
     * hold one: before the first directive the pick lives here and rides that
     * directive, and afterwards it lives on the conversation and is written
     * there. When nothing is declared, cycling starts from the agent's default.
     *
     * An agent with no vocabulary (a native session's runtime, which is observed
     * rather than driven) cycles to nothing at all.
     */
    async cyclePermissionMode() {
      if (!get().ntOn && readOnly()) return
      const vocabularies = await queryClient.fetchQuery({
        queryKey: ['permission-modes'],
        queryFn: api.permissionModes,
        staleTime: 60_000,
      })
      const s = get()
      const session = s.detail?.sessions.at(-1)
      const agent = s.ntOn ? s.ntAgent : session?.agent
      if (!agent) return
      const vocabulary = vocabularies[agent]?.modes.map((mode) => mode.value) ?? []
      if (!vocabulary.length) return
      const declared = s.ntOn ? s.ntPermissionMode : (session?.mode ?? null)
      const current = declared ?? vocabularies[agent]?.default
      const next = vocabulary[(vocabulary.indexOf(current ?? '') + 1) % vocabulary.length]
      await actions.setPermissionMode(next)
    },
    async setPermissionMode(mode: string) {
      const s = get()
      if (s.ntOn) {
        set({ ntPermissionMode: mode })
        return
      }
      if (readOnly()) return
      const session = s.detail?.sessions.at(-1)
      if (!session) return
      await api.setPermissionMode(session.conversationId, mode)
      // The write is the relay's; this only keeps the chip in step with it. A
      // reader who has moved on since is left alone — their detail is another
      // thread's, and the posture they are looking at is not the one that moved.
      if (get().selThreadId !== s.selThreadId) return
      set((x) =>
        x.detail === null
          ? {}
          : {
              detail: {
                ...x.detail,
                sessions: x.detail.sessions.map((each) =>
                  each.conversationId === session.conversationId
                    ? { ...each, mode }
                    : each,
                ),
              },
            },
      )
    },
    async setEffort(effort: EffortStep | null) {
      const s = get()
      if (s.running || readOnly()) return
      if (s.ntOn) {
        set({ ntEffort: effort ?? 'auto' })
        return
      }
      const session = s.detail?.sessions.at(-1)
      if (!session) return
      const stored = await api.setEffort(session.conversationId, effort).catch((err: unknown) => {
        actions.reportThreadError(s.selThreadId, `effort not set — ${err instanceof Error ? err.message : String(err)}`)
        return null
      })
      if (stored === null || get().selThreadId !== s.selThreadId) return
      set((x) =>
        x.detail === null
          ? {}
          : {
              detail: {
                ...x.detail,
                sessions: x.detail.sessions.map((each) =>
                  each.conversationId === session.conversationId ? { ...each, effort: stored.effort } : each,
                ),
              },
              notices: [
                ...x.notices,
                { kind: 'notice', uid: nextUid(), text: `effort → ${stored.effort ?? 'auto'} · ${session.route}`, tone: 'info', position: chatRows(x.detail.ledger, x.live).length },
              ],
            },
      )
      scrollChatBottom(true)
    },
    async runCommand(context: CommandContextBody, command: ApiCommandDescriptor, args: string) {
      const s = get()
      if (s.running || readOnly()) return
      const control = COMMAND_CONTROLS.get(command.id)?.action
      if (!control && (command.unavailable_reason || (!context.conversation_id && command.requires_conversation !== false))) return
      if (control) {
        if (args.trim()) return
        const result = await queryClient.fetchQuery({ queryKey: ['routes'], queryFn: api.routes, staleTime: 60_000 }).catch((error: unknown) => {
          actions.reportThreadError(s.selThreadId, `control unavailable — ${error instanceof Error ? error.message : String(error)}`)
          return null
        })
        if (!result || get().selThreadId !== s.selThreadId || get().ntRouteId !== s.ntRouteId || get().running) return
        const { routes } = result
        const route = routes.find((one) => one.agent === context.agent_id && one.model === context.model)
          ?? routes.find((one) => one.agent === context.agent_id)
        if (!route) {
          actions.reportThreadError(s.selThreadId, `No Trunkline route is available for ${context.agent_id}.`)
          return
        }
        const projects = s.ntOn ? s.ntProjects : s.detail?.reads?.projects ?? []
        if (!s.ntOn || s.ntStarted || control === 'new_thread') actions.startNewThread()
        set({
          ntMenu: control === 'model' ? 'sel' : control === 'new_thread' ? null : 'proj',
          ntProjects: control === 'new_thread' ? [] : projects,
          ntWorktree: control === 'worktree' && projects.length > 0,
          ntAgent: route.agent,
          ntModel: route.model ?? 'Harness default',
          ntRouteId: route.id,
        })
        return
      }
      set({ running: true, composer: '' })
      push({ kind: 'user', t: nowClock(), who: operator(), text: `/${command.name}${args && ` ${args}`}` } as LedgerItem)
      const body = {
        ...context,
        command_id: command.id,
        // Opaque to the relay, which only dedupes on it; getRandomValues, unlike
        // randomUUID, is there on a plain-http origin too.
        delivery_id: deliveryId(),
        arguments: args,
      }
      // A command on the composer, before its thread has a row, answers on the
      // key of the thread it would start: none, which the relay reads as such.
      const watch = context.address.channel_tentacle_id === 'trunkline'
        ? { key: context.address.channel_thread_id ?? '' }
        : { id: s.selThreadId }
      void runLive(s.selThreadId, watch, () => executeCommand(body), { quietClose: 'command closed without an outcome' })
        .finally(() => { void queryClient.invalidateQueries({ queryKey: ['command-catalog', context.agent_id] }) })
    },
    sendNewThread(text: string, attachmentIds: string[] = []) {
      const s = get()
      const body = text.trim()
      if ((!body && !attachmentIds.length) || s.running) return
      const { ntStarted: started } = s
      const title = body.length > 46 ? `${body.slice(0, 46).trimEnd()}…` : body

      const threadId = s.selThreadId
      set({
        running: true,
        ntMenu: null,
        composer: '',
        ntStarted: true,
        ntTitle: started ? s.ntTitle : title || 'Attachments',
        selConversationId: undefined,
      })
      const messageId = deliveryId()
      push({ kind: 'user', t: nowClock(), who: operator(), text: body, attachmentIds, messageId } as LedgerItem)
      scrollChatBottom()
      // The pick is honored only on the first directive; after that the
      // thread's route is fixed.
      const routeId = started ? undefined : (s.ntRouteId ?? undefined)
      // Same rule for the project: a thread's is frozen when the row is written,
      // so only the directive that creates it carries one.
      const projects = started ? undefined : s.ntProjects.map(project => project.id)
      const worktree = !started && s.ntWorktree && s.ntProjects.length > 0 ? true : undefined
      // The posture is not frozen — it rides every directive of this flow, since
      // the console holds it until the thread is reopened and its conversation
      // starts answering for it.
      const posture = s.ntPermissionMode ?? undefined
      const effort = !started && s.ntEffort !== 'auto' ? s.ntEffort : undefined
      void runLive(threadId, { key: threadId }, () =>
        sendDirective(threadId, { text: body, attachment_ids: attachmentIds.length ? attachmentIds : undefined, message_id: messageId, model: routeId, projects, worktree, permission_mode: posture, effort }),
      )

    },

    /* ---------------------------------------------------- session -------- */
    signedOut() {
      WorkspaceClient.reset()
      clearTurnTimers()
      useWorkbench.getState().reset()
      set({
        selChannel: 'trunkline',
        selThreadId: '',
        selConversationId: undefined,
        detail: null,
        live: [],
        running: false,
        queuedDirectives: {},
        readyThreads: [],
        interruptingThreads: [],
        notices: [],
        ntOn: false,
        ntStarted: false,
        ntProjects: [],
        ntWorktree: false,
        mgmtOpen: false,
        mgmtSec: '',
        editingProject: undefined,
        pvOpen: false,
        queue: [],
        quote: null,
        composer: '',
      })
    },
  }

  return {
    selChannel: 'trunkline',
    selThreadId: '',
    selConversationId: undefined,
    detail: null,
    live: [],
    replayVersion: 0,
    running: false,
    queuedDirectives: {},
    readyThreads: [],
    interruptingThreads: [],
    ledgerN: LEDGER_PAGE,
    ledgerSkip: 0,
    loadingOlder: false,
    notices: [],
    theme: loadTheme(),
    sysDark: false,
    interfaceSize: loadInterfaceSize(),
    sbFold: false,
    sidebarPrefs: loadSidebarPrefs(),
    mgmtOpen: false,
    mgmtSec: '',
    traceOn: null,
    widths: {},
    railDrag: null,
    gatewayPending: null,
    gatewayMode: null,
    vsLaunch: false,
    pvOpen: false,
    tabs: null,
    activeFile: 'REGISTRY_CUTOVER.md',
    view: 'diff',
    docs: null,
    cmts: null,
    cmtOpen: {},
    sel: null,
    selecting: false,
    selMoved: false,
    draft: null,
    queue: [],
    quote: null,
    composer: '',
    open: { ...defaultOpen },
    tlFold: {},
    ntOn: false,
    ntStarted: false,
    ntTitle: '',
    ntProjects: [],
    ntWorktree: false,
    ntPermissionMode: null,
    ntAgent: 'claude',
    ntModel: 'opus-4.1',
    ntRouteId: null,
    ntEffort: 'auto',
    ntMenu: null,
    ntMenuPos: { top: 0, right: 0 },
    actions,
  }
})
