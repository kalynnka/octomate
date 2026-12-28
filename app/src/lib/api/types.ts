/**
 * Domain types for the Trunkline console.
 *
 * Shapes follow the octomate backend schemas (Thread / Handoff / Conversation /
 * DeferredAction / Project — see octomate/schemas/) flattened to what the
 * console renders. Mock adapters fill them today; real endpoints can replace
 * the adapters without touching the UI.
 */
import type { ThreadReads } from './live'
import type { CommentNote } from './comments'

import type { ApiThread, MessageAnnotations, RunEndedEvent } from './events'

export type ChannelId = string

export interface ChannelMeta {
  id: ChannelId
  kind?: string
  label: string
  /** short transport note shown beside the channel name, e.g. "socket" */
  sub: string
  /** brand color (CSS color) for channel labels */
  brand: string
}

/** Visual tone of a thread's status dot. */
export type ThreadTone = 'active' | 'idle' | 'native'

export interface ThreadSummary {
  ownerId?: string | null
  nestedCount: number
  id: string
  channelId: ChannelId
  /** the platform's own thread id — what a directive is addressed to, and the only
   *  handle the new-thread flow has for a thread before it knows the row. Empty for
   *  a surface that is not a thread */
  key: string
  /** the surface the thread is, which is all a listing knows to call it by —
   *  the relay serves threads without their messages */
  title: string
  tone: ThreadTone
  agentId: string | null
  projectId: string | null
  archived: boolean
  updatedAt: string
  /** owning route, e.g. "inkling → claude" or "codex · gpt-5.3" */
  agentLabel: string
  /** short display chip — the thread row id, which every read is keyed by */
  tag?: string
}

/** A subagent conversation nested under its thread in the sidebar. */
export interface NestedSession {
  /** the conversation it is */
  id: string
  agent: string
  /** 0 hangs off the thread; each level deeper hangs off the row above */
  depth: number
  title: string
  tag: string
  /** An open external run or a live start awaiting settlement. */
  running: boolean
  /** the runtime's identifier, shared with its ledger card */
  invocationId: string
  /** A commission or whisper may address the same child by a new tool call. */
  callId?: string
}

export type SessionKind = 'entry' | 'summon' | 'teleport' | 'ingest'
export type SessionTone = 'accent' | 'gold' | 'sage' | 'teal' | 'ghost'

export interface SessionInfo {
  n: string
  id: string
  /** the runtime's own name for this session; absent for one that names none */
  name?: string
  /** the conversation row this session is — what a posture switch is written to */
  conversationId: string
  route: string
  /** the agent that owns it, which says which approval vocabulary applies */
  agent: string
  /** the model it runs, as the agent's routes name it; null when no run says */
  model: string | null
  /** the level its runs ask for; null = nothing declared, the runtime decides */
  effort: EffortStep | null
  /** its approval posture; null = nothing declared, so the agent's own default
   *  decides, and an agent with no vocabulary is always null */
  mode: string | null
  kind: SessionKind
  t: string
  reason: string
  status: string
  tone: SessionTone
  /** mid-session surface hop note, e.g. a teleport record */
  hop?: string
  /** ledger anchor uid of the session's first item (for timeline jumps) */
  anchor?: string
}

/* ---------------------------------------------------------------------------
 * Ledger — the chat body of one thread. A discriminated union per rendered
 * item; feelers (approval / ask) are deferred actions awaiting the operator.
 * ------------------------------------------------------------------------- */

export interface QueueChip {
  qid: string
  kind: 'quote' | 'cmt'
  /** comment id when kind === 'cmt' */
  ref?: string
  label: string
  body: string
}

export interface DiffLine {
  tone: 'ctx' | 'add' | 'del'
  text: string
}

export interface DiffCard {
  file: string
  adds: number
  dels: number
  lines: DiffLine[]
}

/** One block of an agent message. Inline `code` spans use backtick markup. */
export type AgentBlock =
  | { type: 'p'; text: string; annotations?: MessageAnnotations | null }
  | { type: 'stored-file'; fileId: string }
  | { type: 'live-file'; messageId?: string | null; index: number; name: string }
  | { type: 'workspace-file'; path: string }
  | { type: 'unavailable-file'; name?: string }
  | { type: 'ul'; items: string[] }
  | { type: 'diff'; diff: DiffCard }

export type RecordedEdit = {
  id: string
  time: number
  files: { path: string; kind: 'add' | 'update' | 'delete'; diff: string }[]
}

export type ToolDetail =
  | { type: 'plain'; args: string; res: string }
  | { type: 'kv'; heading: string; rows: [string, string][] }
  | {
      type: 'checks'
      rows: { n: string; name: string; note?: string; verdict: 'PASS' | 'FAIL'; dur: string }[]
      summary: string
    }
  | {
      type: 'log'
      heading: string
      note: string
      pre: { text: string; tone?: 'error' | 'em' }[]
      spill?: { label: string; text: string }
    }
  | { type: 'summon'; rows: [string, string][] }

export type CommandActivity = 'read' | 'list' | 'search' | 'command'

export interface AskOption {
  label: string
  sum: string
  desc: string
}

/** A question's answer: the text typed or the one option picked, or a
 *  multi-select question's picks. */
export type AskAnswer = string | string[]

/** One question of a batch, and its answer once the batch is answered. */
export interface AskQuestion {
  body: string
  options: AskOption[]
  /** several options may be picked together */
  multiSelect: boolean
  answer?: AskAnswer
  error?: string
  /** live deferred-action id; present when the card answers a real batch */
  actionId?: string
  /** The harness's question id, used to match a native tool result. */
  nativeId?: string
}

export interface MessageReply {
  who?: string
  text: string
}

export type LedgerItem =
  | { kind: 'artifact'; uid: string; artifactId: string }
  | { kind: 'divider'; uid: string; label: string }
  | { kind: 'system'; uid: string; text: string; tone?: 'info' }
  | {
      kind: 'session-open'
      uid: string
      sessionId: string
      text: string
      tone: 'plain' | 'summon'
    }
  | { kind: 'user'; attachmentIds?: string[]; uid: string; messageId?: string; t: string; who: string; userId?: string | null; text: string; reviews?: CommentNote[]; annotations?: MessageAnnotations | null; workspace?: string; reply?: MessageReply; chips?: QueueChip[] }
  | { kind: 'agent'; uid: string; messageId?: string; agentId?: string; subagentId?: string; label: string; blocks: AgentBlock[]; workspace?: string; reply?: MessageReply }
  | { kind: 'code'; uid: string; lang: string; lines: string[] }
  /** `thinking` is false once the part closed — the card folds itself then,
   *  the way `stream.streaming` marks a reply as settled.
   *  `startedAt` is the browser timestamp (ms) of the first live thinking delta. */
  | { kind: 'think'; uid: string; agentId?: string; dur: string; receivedAt?: number; startedAt?: number; text: string; thinking: boolean; format?: 'reasoning' | 'summary' }
  | {
      kind: 'plan'
      uid: string
      steps: { n: string; text: string; status: 'done' | 'active' | 'idle' }[]
    }
  | {
      kind: 'tool'
      uid: string
      agentId?: string
      name: string
      icon: 'search' | 'file-diff' | 'summon' | 'send' | 'file' | 'code' | 'terminal' | 'wrench'
      dur?: string
      status: 'run' | 'waiting' | 'done'
      /** Browser time (ms) when a new live call reached the chat. */
      receivedAt?: number
      /** A deferred call can resume on a later run or socket. */
      toolCallId?: string
      badge?: { label: string; tone: 'gold' | 'terra' }
      detail: ToolDetail
      edit?: RecordedEdit
      /** Command classifications supplied by the harness, before display arguments are clipped. */
      activities?: CommandActivity[]
      /** Recorded action and target, extracted before display arguments are clipped. */
      action?: { kind: CommandActivity | 'edit' | 'code' | 'load'; target: string }
      defaultOpen?: boolean
    }
  | { kind: 'file'; uid: string; name: string; rev: string; note: string }
  | {
      kind: 'sub'
      uid: string
      agentId?: string
      invocationId?: string
      id: string
      route: string
      /** one line for the timeline: its state, or what it handed back */
      note: string
      status?: 'running' | 'completed' | 'failed' | 'cancelled'
      /** what the parent called the task, and the prompt it gave */
      brief?: string
      prompt?: string
      /** what the subagent handed back */
      report?: string
    }
  | {
      kind: 'approval'
      uid: string
      title: string
      desc: string
      /** the tool the approval is for — "Edit", "Bash" */
      tool: string
      args: Record<string, unknown>
      state: 'waiting' | 'approved' | 'dismissed' | 'closed'
      resolvedT?: string
      /** live deferred-action ids; present when the card answers a real batch */
      batchId?: string
      actionId?: string
    }
  | {
      kind: 'ask'
      uid: string
      title: string
      /** one batch's questions, in order; answered and sent together */
      questions: AskQuestion[]
      /** the tool that asked */
      tool: string
      /** e.g. "ask_human · answer resumes the run" */
      meta: string
      state: 'waiting' | 'answered' | 'failed' | 'closed'
      via?: string
      resolvedT?: string
      /** live deferred-action batch; present when the card answers a real batch */
      batchId?: string
      /** An observed native question; answered in its harness, never through a deferred batch. */
      nativeCallId?: string
      /** The native runtime's display label, supplied by the run's context. */
      nativeAgent?: string
    }
  | {
      kind: 'oauth'
      uid: string
      /** integration label — "GitHub" */
      label: string
      uri: string
      /** device-flow one-time code the user types on the page; absent for an
       *  authorization-code flow, whose callback finishes the connection */
      code?: string
      connectorId: string
    }
  | { kind: 'dots'; uid: string; label: string; attention?: boolean }
  | { kind: 'stream'; uid: string; messageId?: string; agentId?: string; text: string; restoredLength?: number; annotations?: MessageAnnotations | null; workspace?: string; streaming: boolean; label?: string }
  | {
      kind: 'end'
      uid: string
      label: string
      /** The run's terminal outcome, when supplied by the lifecycle event. */
      outcome?: RunEndedEvent['outcome']
    }
  | { kind: 'notice'; uid: string; text: string; tone?: 'error' | 'warning' | 'info'; traceId?: string }

/** `Omit<LedgerItem, 'uid'>` distributed over the union, so a draft keeps its
 * per-kind shape (plain Omit would collapse to the common keys only). */
export type LedgerItemDraft = LedgerItem extends infer T
  ? T extends LedgerItem
    ? Omit<T, 'uid'>
    : never
  : never

/* ---------------------------------------------------------------------------
 * Review dossier — a plan file pinned to a thread, marked up line by line.
 * ------------------------------------------------------------------------- */

export type DocLineKind =
  | 'meta'
  | 'blank'
  | 'h1'
  | 'h2'
  | 'p'
  | 'li'
  | 'num'
  | 'quote'
  | 'code'
  | 'hr'

export interface DocLine {
  id: string
  k: DocLineKind
  t: string
  mark: '' | 'add' | 'del'
  lang?: string
}

export interface ReviewDoc {
  rev: string
  lines: DocLine[]
}

export type CommentStatus = 'queued' | 'sent' | 'outdated'

export interface ReviewComment {
  id: string
  file: string
  /** DocLine id the comment folds under */
  anchor: string
  range: string
  who: string
  t: string
  status: CommentStatus
  appliedIn?: string
  text: string
}

export interface ArtifactRef {
  name: string
  ses: string
  note: string
}

/* ---------------------------------------------------------------------------
 * Projects — the working tree a thread's session ran in. Read-only: the relay
 * learns a project from where a native session runs and freezes it on the
 * thread, so nothing here is ever sent back.
 * ------------------------------------------------------------------------- */

export interface ProjectRef {
  name: string
  path: string
  /** whether this thread uses persistent Git worktree checkouts */
  worktree?: boolean
  /** git state has no relay endpoint yet; unset means unknown, not "no git" */
  git?: boolean
  branch?: string
  stat?: string
  dirty?: boolean
  /** "also filed here: THR-0142 · slack …" */
  also?: string
}

/** Only imported sessions have local links. Resolve live workspaces when opened. */
export type VsCodeTarget =
  | { kind: 'local'; dir: string; folder: string; session?: string }
  | { kind: 'workspace'; threadId: string; dir?: string }

export interface ThreadDetail {
  key: string
  /** Persisted thread kind; native sessions are observed rather than driven. */
  kind?: ApiThread['kind']
  /** true when this detail was hydrated from the live trunkline API */
  live?: boolean
  /** owning channel tentacle id (live threads) */
  channel?: string
  /** trunkline directive key; absent = read-only (another channel's thread) */
  sendKey?: string
  /** chat messages in the ledger pages read so far */
  msgCount: number
  /** older ledger pages remain on the relay */
  earlier?: boolean
  /** the relay's reads this detail was folded from, which an older page folds onto */
  reads?: ThreadReads
  sessions: SessionInfo[]
  ledger: LedgerItem[]
  project?: ProjectRef
  /** Working directory reported by the latest run. */
  cwd?: string
  vscode?: VsCodeTarget
  artifacts?: ArtifactRef[]
  docs?: Record<string, ReviewDoc>
  comments?: ReviewComment[]
  /** what this thread has cost, summed over every response its runs recorded */
  usage: ThreadUsage
  /** the context the last turn ran with, in kilotokens; 0 when none reported one */
  ctxK: number
  /** harness-reported context capacity in tokens; null or absent when unknown */
  contextWindow?: number | null
}

export interface ThreadUsage {
  input: number
  output: number
  cacheRead: number
  cacheWrite: number
  /** share of the read tokens that came from cache, 0–1; null when nothing was read */
  cacheRate: number | null
}

/* ---------------------------------------------------------------------------
 * Control plane — dashboard and settings.
 *
 * The Agents, MCP and Profile pages read the relay directly and take the wire
 * rows as they come (`ApiAgentInfo`, `ApiMcp`, `ApiProfileInfo` in events.ts).
 * What is left here is the two pages whose endpoints do not exist yet.
 * ------------------------------------------------------------------------- */

/** An effort ID from the selected harness's model catalog. */
export type EffortStep = string

export interface ProviderRow {
  name: string
  status: string
  tone: 'sage' | 'teal' | 'ghost'
  src: string
}

export interface KvRow {
  k: string
  v: string
  tone: 'ink' | 'sage' | 'ghost'
}

export interface StatTile {
  k: string
  v: string
  sub: string
}

export interface FeedRow {
  t: string
  verb: string
  text: string
}

export interface BarDatum {
  label: string
  value: number
}

export interface ControlData {
  providers: ProviderRow[]
  hookRows: KvRow[]
  obsRows: KvRow[]
  stats: StatTile[]
  feed: FeedRow[]
  verbBars: BarDatum[]
}

export interface StatusChip {
  t: string
  tip: string
  dot?: 'teal' | 'gold' | 'red'
}

export interface StatusData {
  left: StatusChip[]
  right: StatusChip[]
}

/** GET /api/configure — the one real config endpoint today. */
export interface ConfigureModel {
  id: string
  name: string
}
