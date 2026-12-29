/**
 * Translation from the live trunkline API payloads (events.ts) to the shapes
 * the console renders (types.ts). One direction only — the console never posts
 * these shapes back.
 */
import { readReview } from './comments'
import type {
  ApiAgentRun,
  ApiConversation,
  ApiDeferredBatch,
  ApiHandoff,
  ApiModelMessage,
  ApiPage,
  ApiProject,
  ApiThread,
  ApiThreadMessage,
  ApiUsage,
  SubagentConversation,
} from './events'
import { batchFeelers, botLabel, nativeQuestionAnswered, nativeQuestionReplies, replyCard, promptText, promptContent, replayRun, segmentText, sentBlocks, spawnTitle, toolReturns, type NativeQuestionReply, type ReplayChild } from './fold'
import type {
  ChannelMeta,
  LedgerItem,
  MessageReply,
  NestedSession,
  SessionInfo,
  ThreadDetail,
  ThreadSummary,
  ThreadUsage,
} from './types'

/**
 * Presentation metadata per known channel id — labels, taglines, brand inks
 * from the comp. The list itself is live (/api/system/channels); an
 * unknown id falls back to its own name in neutral ink.
 */
const CHANNEL_DISPLAY: Record<string, Omit<ChannelMeta, 'id'>> = {
  trunkline: { label: 'Trunkline', sub: 'mention-free', brand: 'var(--color-accent)' },
  discord: { label: 'Discord', sub: 'gateway', brand: '#5865F2' },
  slack: { label: 'Slack', sub: 'socket', brand: '#746576' },
  lark: { label: 'Lark', sub: 'webhook', brand: '#666D82' },
  napcat: { label: 'Napcat', sub: 'ws', brand: '#6A828B' },
  claude: { label: 'Claude', sub: 'hook · tail', brand: '#98796A' },
  codex: { label: 'Codex', sub: 'hook · tail', brand: '#677D73' },
  deepseek: { label: 'DeepSeek', sub: 'hook · gateway', brand: '#66709B' },
}

export function channelMeta(id: string): ChannelMeta {
  const display = CHANNEL_DISPLAY[id] ?? {
    label: id.charAt(0).toUpperCase() + id.slice(1), sub: '', brand: 'var(--fg-3)',
  }
  return { id, ...display, brand: `color-mix(in srgb, ${display.brand} 50%, var(--fg-1))` }
}

/** "deepseek:deepseek-v4-pro" → "deepseek-v4-pro" for tight route chips. */
export function shortModel(model: string): string {
  const cut = model.lastIndexOf(':')
  return cut >= 0 ? model.slice(cut + 1) : model
}

export function routeLabel(agent: string | null, model: string | null): string {
  if (!agent) return 'unrouted'
  return model ? `${agent} · ${shortModel(model)}` : agent
}

function clock(iso: string): string {
  const d = new Date(iso)
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
}

/**
 * The extension deep link that reopens a native session, read out of each
 * extension's own URI handler:
 *
 * - Claude routes `/open` to `claude-vscode.primaryEditor.open(session, prompt)`.
 * - Codex routes any path into its webview, whose thread route is `/local/<id>`.
 *
 * Both are keyed by the session id the relay files the native thread under. The dsh
 * extension registers no URI handler, so a tailed DeepSeek thread gets the
 * folder open only; its session waits in the extension's own list, which reads
 * the same shared daemon.
 */
function sessionLink(runtime: string, chatId: string): string | undefined {
  if (!chatId) return undefined
  const id = encodeURIComponent(chatId)
  if (runtime === 'claude') {
    return `vscode://anthropic.claude-code/open?session=${id}`
  }
  if (runtime === 'codex') return `vscode://openai.chatgpt/local/${id}`
  return undefined
}

/**
 * The current conversation owns an imported session; explicit handoffs can change its agent.
 */
function activeRoute(thread: ApiThread): {
  agent: string | null
  model: string | null
} {
  const last = thread.handoffs.at(-1)
  return {
    agent: last?.to_agent_tentacle_id ?? thread.active_agent_tentacle_id ?? null,
    model: thread.active_model ?? null,
  }
}

/**
 * What a thread goes by in the sidebar. The row carries a name — the runtime's
 * own where it grabbed one, else the line the thread opened with — and falls
 * back to the surface it lives on for a thread nothing has been said in: the
 * platform thread key, or the chat when the surface is not a thread (a DM, a
 * native session's own id).
 */
function threadLabel(t: ApiThread): string {
  return t.title || t.channel_thread_id || t.chat_id || threadTag(t.id)
}

export function liveThreadSummary(t: ApiThread): ThreadSummary {
  const channel = channelMeta(t.channel_tentacle_id)
  const { agent, model } = activeRoute(t)
  return {
    id: t.id,
    ownerId: t.owner_id,
    channelId: t.channel_tentacle_id,
    key: t.channel_thread_id ?? '',
    title: threadLabel(t),
    agentId: agent ?? (t.kind === 'native_thread' ? t.channel_tentacle_id : null),
    projectId: t.project_id,
    archived: t.status === 'archived',
    updatedAt: t.updated_at,
    nestedCount: t.nested_session_count ?? 0,
    tone: t.kind === 'native_thread' ? 'native' : t.status === 'active' ? 'active' : 'idle',
    // Nothing routed a native session — the runtime it ran in is its agent, and
    // "unrouted" would read as a routing decision that never happened.
    agentLabel:
      agent === null && t.kind === 'native_thread'
        ? `${channel.label.toLowerCase()} · native`
        : routeLabel(agent, model),
    tag: threadTag(t.id),
  }
}

/** The 6-hex chip a thread goes by, off the tail of the row id — the head of a
 *  uuid7 is a clock, so every thread of the same few hours shares it. */
function threadTag(threadId: string): string {
  return `#${threadId.replaceAll('-', '').slice(-6)}`
}

/** The 4-hex chip a session goes by, off the tail of the conversation it is. */
function sessionTag(conversationId: string): string {
  return `SES-${conversationId.replaceAll('-', '').slice(-4).toUpperCase()}`
}

export interface UnnamedSpawn {
  id: string
  scope?: string
  run: string
  call: string
}

/** Match both IDs: tool-call IDs can repeat across parent runs. */
export function resolveSpawnNames(messages: ApiModelMessage[], pending: UnnamedSpawn[], titles: Record<string, string>) {
  for (const message of messages) {
    if (message.kind !== 'response') continue
    const inRun = pending.filter(target => target.run === message.run_id)
    if (!inRun.length) continue
    for (const part of message.parts) {
      if (part.part_kind !== 'tool-call' && part.part_kind !== 'builtin-tool-call') continue
      const match = inRun.find(target => target.call === part.tool_call_id)
      if (!match) continue
      const title = spawnTitle(part.tool_name, part.args)
      if (title) titles[match.id] = title
      pending = pending.filter(target => target !== match && !titles[target.id])
    }
  }
  return pending
}

export type LiveSubagents = Record<string, SubagentConversation & { running: boolean; invocationId: string }>

/** Keep events received during a snapshot read, including children absent from that read. */
export function nestedSessions(conversations: ApiConversation[], names?: Record<string, string>, live?: LiveSubagents): NestedSession[] {
  const children = new Map<string, LiveSubagents[string]>()
  for (const child of conversations) {
    if (!child.parent_conversation_id) continue
    children.set(child.id, {
      ...child,
      parent_conversation_id: child.parent_conversation_id,
      running: child.runs.some(run => run.kind === 'external' && run.end_offset == null),
      invocationId: child.subagent_id,
    })
  }
  for (const child of Object.values(live ?? {})) {
    children.set(child.id, { ...child, name: child.name || children.get(child.id)?.name || null })
  }
  const ordered = [...children.values()].sort((a, b) => a.id.localeCompare(b.id))
  const rows: NestedSession[] = []
  const spawnedBy = (parent: string, depth: number) => {
    for (const child of ordered) {
      if (child.parent_conversation_id !== parent) continue
      rows.push({
        id: child.id,
        agent: child.agent_tentacle_id,
        depth,
        title: child.name || names?.[child.id] || 'subagent',
        tag: child.subagent_id.slice(-6).toUpperCase(),
        running: child.running,
        invocationId: child.subagent_id,
        callId: child.invocationId,
      })
      spawnedBy(child.id, depth + 1)
    }
  }
  for (const parent of new Set(ordered.map(child => child.parent_conversation_id))) {
    if (!children.has(parent)) spawnedBy(parent, 0)
  }
  return rows
}

/**
 * The sessions a thread had — one per conversation, which is the stretch of the
 * thread one agent owned. The thread is ours: a channel thread crosses agents as
 * summons move it, and each agent's own line through it is its conversation.
 *
 * A handoff opens a session and says why. A handoff back to an agent that already
 * has a conversation here re-claims that session rather than starting another,
 * because the agent resumes the context it left. A thread nothing routed is a
 * native runtime's session tailed in through the hooks: one conversation, whose
 * `native_session_id` is the runtime's own session id, and no handoff at all.
 */
function liveSessions(
  thread: ApiThread,
  conversations: ApiConversation[],
  anchors: Map<string, string>,
): SessionInfo[] {
  const openedBy = new Map<string, ApiHandoff>()
  for (const handoff of thread.handoffs) {
    const target = handoff.target_conversation_id
    if (target !== null && !openedBy.has(target)) openedBy.set(target, handoff)
  }
  return conversations
    .map((conversation) => {
      const handoff = openedBy.get(conversation.id)
      return {
        conversation,
        handoff,
        // When the session opened: the claim that opened it, or — for one nothing
        // claimed — the first turn its runtime wrote.
        when: handoff?.created_at ?? conversation.runs[0]?.started_at ?? null,
      }
    })
    .sort((a, b) => (a.when ? Date.parse(a.when) : 0) - (b.when ? Date.parse(b.when) : 0))
    .map(({ conversation, handoff, when }, index) => {
      const turns = conversation.runs.length
      const latest = conversation.runs.at(-1)
      const model = conversation.model ?? (thread.kind === 'native_thread'
        ? conversation.runs.findLast((run) => run.model_name)?.model_name ?? null
        : null)
      // An ingest is a session nothing claimed whose turns were rebuilt from a
      // runtime's own transcript. Unclaimed alone is not enough: a channel that
      // dispatches by config records no handoff either, and that session was
      // still ours to run.
      const ingested = handoff === undefined && conversation.runs[0]?.kind === 'external'
      return {
        n: `S${index + 1}`,
        id: sessionTag(conversation.id),
        name: conversation.name ?? undefined,
        conversationId: conversation.id,
        route: routeLabel(conversation.agent_tentacle_id, model),
        agent: conversation.agent_tentacle_id,
        model,
        effort: conversation.effort,
        // A driven run records its effective permissions, not a choice for the next turn.
        mode: conversation.permission_mode ?? (thread.kind === 'native_thread' ? latest?.permission_mode ?? null : null),
        kind: ingested ? 'ingest' : index === 0 ? 'entry' : 'summon',
        t: when ? clock(when) : '',
        reason: ingested
          ? `${turns} turn${turns === 1 ? '' : 's'} tailed from the session's own transcript`
          : handoff?.reason || 'route claimed',
        status: ingested ? 'ingested' : conversation.status,
        tone: ingested ? 'teal' : index === 0 ? 'accent' : 'gold',
        anchor: anchors.get(conversation.id),
      }
    })
}

/** One thread as the console reads it: the row, the newest stretch of its
 *  two paged reads, and the sub-resources that hang off it, each its own request. */
export interface ThreadReads {
  thread: ApiThread
  /** The selected conversation, or all parent conversations when absent. */
  conversationId?: string
  /** the model messages of the thread's own conversations read so far, oldest first */
  modelMessages: ApiModelMessage[]
  /** its chat rows no model message carries, read so far, oldest first */
  unbound: ApiThreadMessage[]
  /** where each read goes on from; null once it has reached the thread's start */
  cursors: Record<ThreadRead, string | null>
  /** how many rows each read holds on the relay */
  totals: Record<ThreadRead, number>
  conversations: ApiConversation[]
  projects: ApiProject[]
  batches: ApiDeferredBatch[]
  usage: ApiUsage
}

export type ThreadRead = 'model' | 'unbound'

/** One more page of either read, newest first as the relay serves it. */
export type OlderPage =
  | { read: 'model'; page: ApiPage<ApiModelMessage> }
  | { read: 'unbound'; page: ApiPage<ApiThreadMessage> }

/**
 * The read holding the other back: of those with more to give, the one whose
 * oldest row in hand is newest. Nothing older than that row can show yet — the
 * other read may still hold rows newer than it — and it is the one to page next.
 */
export function holdingBack(reads: ThreadReads): ThreadRead | null {
  const model = reads.cursors.model === null ? undefined : reads.modelMessages[0]?.id
  const unbound = reads.cursors.unbound === null ? undefined : reads.unbound[0]?.id
  if (model === undefined) return unbound === undefined ? null : 'unbound'
  return unbound === undefined || model > unbound ? 'model' : 'unbound'
}

export function liveThreadDetail(reads: ThreadReads, consumedReplies?: Set<string>): ThreadDetail {
  const { thread, modelMessages, unbound, conversations, projects, batches, usage: spent } = reads
  const project = projects[0] ?? null
  const messages = [...unbound, ...modelMessages.flatMap((message) => message.thread_messages)]
  const profiles = new Map(messages.flatMap(({ sender }) => sender
    ? [[sender.channel_user_id, sender.name] as const] : []))
  const targets = new Map(messages.filter((message) => message.platform_message_id)
    .map((message) => [`${message.thread_id}:${message.platform_message_id}`, message]))
  for (const message of messages) targets.set(`${message.thread_id}:${message.id}`, message)
  const senderOf = (message: ApiThreadMessage): string | undefined => {
    return message.actor_kind === 'agent' ? botLabel(message.agent_tentacle_id) : message.sender?.name
  }
  const textOf = (message: ApiThreadMessage): string => {
    if (!message.segments.some((segment) => segment.type === 'at' || segment.type === 'file')) return message.message_text ?? ''
    return message.segments.map((segment) => {
      if (segment.type === 'at') {
        const id = String(segment.data.user_id)
        return `@${segment.data.name || profiles.get(id) || id}`
      }
      return segment.type === 'text' || segment.type === 'markdown' ? segmentText(segment) : ''
    }).join('')
  }
  const replyOf = (message: ApiThreadMessage): MessageReply | undefined => {
    const segment = message.segments.find((segment) => segment.type === 'reply')
    const id = message.reply_id || segment?.data.id
    if (!id) return undefined
    const target = targets.get(`${message.thread_id}:${id}`)
    if (target) return { who: senderOf(target), text: textOf(target) || 'Attachment' }
    return {
      who: typeof segment?.data.user_id === 'string' ? profiles.get(segment.data.user_id) : undefined,
      text: typeof segment?.data.content === 'string' && segment.data.content ? segment.data.content : 'Earlier message',
    }
  }

  // Order by persisted row IDs, using native model IDs for bound prompts. A
  // card's uid comes from the row it was read off, so reading further back never
  // renames the cards already shown. `session` is the conversation the card
  // belongs to, which is what the timeline buckets on.
  type Keyed = { key: string; item: LedgerItem; session?: string }
  const keyed: Keyed[] = []

  thread.handoffs.filter(handoff => !reads.conversationId || handoff.target_conversation_id === reads.conversationId).forEach((handoff, index) => {
    const opened = handoff.target_conversation_id
    keyed.push({
      key: handoff.id,
      session: opened ?? undefined,
      item: {
        kind: 'session-open',
        uid: handoff.id,
        // The session the claim opened, not the claim — a re-summon reopens a
        // session that already has this tag, and says so by carrying it.
        sessionId: sessionTag(opened ?? handoff.id),
        text: routeLabel(handoff.to_agent_tentacle_id, handoff.to_model),
        tone: index === 0 ? 'plain' : 'summon',
      },
    })
  })

  // The agent's own conversations: a subagent's runs surface through the
  // parent's tool call, not as the thread's own history — the spawn call each
  // child run names is what the replay renders as its subagent card.
  const own = conversations.filter((conversation) => reads.conversationId ? conversation.id === reads.conversationId : !conversation.subagent_id)
  // A child that handed its report back as a message of its own left the call's
  // result only pointing at it.
  const reports = new Map(messages.flatMap((message) => {
    const agent = message.segments.find(segment => segment.data.annotations)?.data.annotations?.agent
    return agent ? [[agent.id, message.message_text ?? ''] as const] : []
  }))
  const children = new Map<string, ReplayChild>()
  for (const conversation of conversations) {
    if (!conversation.subagent_id) continue
    for (const run of conversation.runs) {
      if (run.parent_tool_call_id) {
        children.set(run.parent_tool_call_id, { agentId: conversation.subagent_id, name: conversation.name, report: reports.get(conversation.subagent_id) })
      }
    }
  }
  const ranIn = new Map(
    own.flatMap((conversation) => conversation.runs.map((run) => [run.id, conversation] as const)),
  )
  const runWorkspaces = new Map(own.flatMap(conversation => conversation.runs.map(run => [run.id, run.cwd ?? undefined] as const)))
  const nativeRuns = new Set(own.flatMap(conversation => conversation.runs.filter(run => run.kind === 'external').map(run => run.id)))

  // Native model history is saved at run completion; its bound prompts must use
  // that same ordering. Channel inbounds keep their original ledger write order.
  // An agent's outbound row is already represented by its model response.
  const boundArtifacts = new Set(modelMessages.flatMap(message => message.thread_messages
    .filter(row => row.kind === 'artifact').map(row => row.id)))
  const said = [
    ...unbound.filter(message => !boundArtifacts.has(message.id)).map((message) => ({ key: message.id, message, session: undefined, workspace: undefined })),
    ...modelMessages.flatMap((request) =>
      request.kind !== 'request'
        ? []
        : request.thread_messages
            .filter((message) => message.direction === 'inbound')
            .map((message) => ({ key: nativeRuns.has(request.run_id) ? request.id : message.id, message, session: ranIn.get(request.run_id)?.id, workspace: runWorkspaces.get(request.run_id) })),
    ),
  ]
  const replyRows = new Map<string, NativeQuestionReply[]>()
  for (const { key, message, session, workspace } of said) {
    if (message.kind === 'artifact') {
      keyed.push({ key, session, item: { kind: 'artifact', uid: message.id, artifactId: message.artifact_id } })
      continue
    }
    const text = textOf(message)
    const reply = replyOf(message)
    const annotations = message.segments.find(segment => segment.data.annotations)?.data.annotations
    if (message.direction === 'inbound' && message.actor_kind === 'human') {
      const review = readReview(text, message.segments)
      const replies = nativeQuestionReplies(text)
      if (replies) replyRows.set(message.id, replies)
      const quotes = message.segments.flatMap(({ type, data }) => type === 'quote' && typeof data.text === 'string'
        ? [{ text: data.text, id: typeof data.id === 'string' ? data.id : null, annotation: typeof data.annotation === 'string' ? data.annotation : null }]
        : [])
      keyed.push({
        key,
        session,
        item: {
          kind: 'user',
          uid: message.id,
          messageId: thread.channel_tentacle_id === 'trunkline' ? message.platform_message_id ?? message.id : message.id,
          t: clock(message.happened_at),
          who: message.sender?.name || 'operator',
          userId: message.sender?.user_id,
          ...(review ?? { text: promptText(text) }),
          attachmentIds: message.segments.flatMap(segment => segment.type === 'file' && typeof segment.data.file_id === 'string' ? [segment.data.file_id] : []),
          ...(annotations && { annotations: quotes.length ? { ...annotations, quotes } : annotations, workspace }),
          ...(reply && { reply }),
        },
      })
    } else if (annotations?.agent) {
      // Another agent session's message is that agent's, not this thread's.
      keyed.push({ key, session, item: { kind: 'agent', uid: message.id, subagentId: annotations.agent.id, label: annotations.agent.name, blocks: [{ type: 'p', text }] } })
    } else if (message.actor_kind === 'system') {
      // Each paragraph gets one bullet; line breaks within it stay together.
      for (const [n, paragraph] of text.split(/\n\s*\n/).map((part) => part.trim()).filter(Boolean).entries()) {
        keyed.push({
          key,
          session,
          item: { kind: 'system', uid: `${message.id}.${n}`, text: paragraph, tone: n === 0 ? 'info' : undefined },
        })
      }
    } else {
      keyed.push({
        key,
        item: {
          kind: 'agent',
          uid: message.id,
          agentId: message.agent_tentacle_id ?? undefined,
          label: botLabel(message.agent_tentacle_id),
          blocks: message.direction === 'outbound' && message.segments.some(segment => segment.type === 'file')
            ? sentBlocks(message.segments, message.id) : [{ type: 'p', text }],
          ...(reply && { reply }),
        },
      })
    }
    if (message.kind === 'command' && message.outcome) {
      const outcome = message.outcome
      const feedback = outcome.status === 'completed' ? outcome.segments.map(segmentText) : [outcome.message]
      if (feedback.length) keyed.push({
        key,
        session,
        item: {
          kind: 'agent',
          uid: `${message.id}.outcome`,
          agentId: message.agent_tentacle_id ?? undefined,
          label: botLabel(message.agent_tentacle_id),
          blocks: feedback.map((text) => ({ type: 'p', text })),
        },
      })
    }
  }
  // A request nothing was bound to speaks for itself — a turn whose chat row was
  // never tied to it.
  for (const request of modelMessages) {
    if (request.kind !== 'request' || request.thread_messages.some((m) => m.direction === 'inbound')) continue
    for (const [n, part] of request.parts.entries()) {
      if (part.part_kind !== 'user-prompt') continue
      const { text, annotations } = promptContent(part.content)
      const replies = nativeQuestionReplies(text)
      if (replies) replyRows.set(`${request.id}.${n}`, replies)
      keyed.push({
        key: request.id,
        session: ranIn.get(request.run_id)?.id,
        item: { kind: 'user', uid: `${request.id}.${n}`, t: request.timestamp ? clock(request.timestamp) : '', who: 'operator', text: promptText(text), ...(annotations && { annotations, workspace: runWorkspaces.get(request.run_id) }) },
      })
    }
  }

  // The work between a prompt and its answer, and the answer, rebuilt from what
  // each run recorded — as much of it as the pages in hand reach.
  const returns = toolReturns(modelMessages, ranIn)
  const pendingCalls = new Set(batches.filter(batch => batch.status === 'pending').flatMap(batch =>
    [...batch.questions, ...batch.approvals].map(action => `${batch.conversation_id}:${action.tool_call_id}`)))
  const recorded = new Map<string, ApiModelMessage[]>()
  for (const message of modelMessages) {
    const run = recorded.get(message.run_id)
    if (run === undefined) recorded.set(message.run_id, [message])
    else run.push(message)
  }
  for (const [runId, messages] of recorded) {
    const conversation = ranIn.get(runId)
    const agent = conversation?.agent_tentacle_id ?? 'agent'
    const native = nativeRuns.has(runId)
    const deliveries = new Map(messages.flatMap((message) => {
      const outbound = message.thread_messages.find((row) => row.direction === 'outbound' && row.kind !== 'artifact')
      return outbound ? [[message.id, {
        id: outbound.id,
        lastText: message.parts.findLastIndex(part => part.part_kind === 'text' && !!part.content),
        label: botLabel(outbound.agent_tentacle_id ?? conversation?.agent_tentacle_id),
        reply: replyOf(outbound),
      }] as const] : []
    }))
    for (const card of replayRun(messages, agent, children, native, returns)) {
      if (card.item.kind === 'tool' && card.item.status === 'run' && card.item.toolCallId && pendingCalls.has(`${conversation?.id}:${card.item.toolCallId}`)) {
        card.item.status = 'waiting'
      }
      if ((card.item.kind === 'agent' && card.item.blocks.some(block => block.type === 'p' && block.annotations)) || (card.item.kind === 'stream' && card.item.annotations)) {
        card.item.workspace = runWorkspaces.get(runId)
      }
      const delivery = deliveries.get(card.message)
      if ((card.item.kind === 'agent' || card.item.kind === 'stream') && delivery && card.id === `${card.message}.${delivery.lastText}`) card.item.messageId = delivery.id
      if (card.item.kind === 'agent' && delivery) {
        card.item = { ...card.item, label: delivery.label ?? card.item.label, ...(delivery.reply && { reply: delivery.reply }) }
        deliveries.set(card.message, { ...delivery, reply: undefined })
      }
      keyed.push({ key: card.message, item: { ...card.item, uid: card.id } as LedgerItem, session: conversation?.id })
    }
  }

  for (const message of modelMessages) {
    for (const artifact of message.thread_messages) {
      if (artifact.kind !== 'artifact') continue
      keyed.push({
        key: message.id,
        session: ranIn.get(message.run_id)?.id,
        item: { kind: 'artifact', uid: artifact.id, artifactId: artifact.artifact_id },
      })
    }
  }

  const waiting: LedgerItem[] = []
  for (const batch of batches) {
    if (reads.conversationId && batch.conversation_id !== reads.conversationId) continue
    const closed = batch.status !== 'pending'
    const cards = batchFeelers(batch.id, closed ? [] : batch.questions, batch.approvals, closed)
    for (const [n, card] of cards.entries()) {
      const item = { ...card, uid: `${batch.id}.${n}` }
      if (!closed) {
        waiting.push(item)
        continue
      }
      if (item.kind !== 'approval' || item.state === 'closed') continue
      const at = batch.approvals[n].resolved_at
      if (at) item.resolvedT = clock(at)
      keyed.push({ key: batch.id, session: batch.conversation_id, item })
    }
  }

  // Stable sort, so the cards of one message keep the order of its parts. Rows
  // older than what the read holding the other back has reached wait for it.
  const back = holdingBack(reads)
  const horizon = back === null ? '' : back === 'model' ? modelMessages[0].id : unbound[0].id
  keyed.sort((a, b) => (a.key < b.key ? -1 : a.key > b.key ? 1 : 0))
  const replies = [...replyRows.values()].flat()
  const matched = new Set<NativeQuestionReply>()
  for (const row of keyed) {
    if (row.key >= horizon && row.item.kind === 'ask' && row.item.nativeCallId) {
      row.item = { ...nativeQuestionAnswered(row.item, replies, matched), uid: row.item.uid }
    }
  }
  const shown = new Set<string>()
  const ledger: LedgerItem[] = []
  // Where each session starts in the ledger — its first card, which the timeline
  // jumps to and splits its buckets on.
  const anchors = new Map<string, string>()
  for (const { key, item, session } of keyed) {
    if (key < horizon || shown.has(item.uid)) continue
    shown.add(item.uid)
    if (item.kind === 'user' || item.kind === 'agent' || item.kind === 'stream') item.messageId ??= item.uid
    const answers = replyRows.get(item.uid)
    if (answers && item.kind === 'user' && !item.attachmentIds?.length && !item.annotations && !item.reply) {
      const remaining = answers.filter(reply => !matched.has(reply))
      if (!remaining.length) {
        consumedReplies?.add(item.uid)
        continue
      }
      const fallback = thread.kind === 'native_thread' && replyCard(remaining)
      ledger.push(fallback ? { ...fallback, uid: item.uid } : item)
    } else ledger.push(item)
    if (session !== undefined && !anchors.has(session)) anchors.set(session, item.uid)
  }
  ledger.push(...waiting)

  // The agent's own line, oldest first. Each conversation arrives sorted;
  // merging two of them is what needs the sort — and a run whose source
  // reported no start sorts first, never against a timestamp.
  const startedAt = (run: ApiAgentRun) => (run.started_at ? Date.parse(run.started_at) : 0)
  const runs = own
    .flatMap((conversation) => conversation.runs)
    .sort((a, b) => startedAt(a) - startedAt(b))

  // Only imported sessions open the recorded directory. Live threads resolve
  // their directory in the habitat, even when a run has no recorded cwd.
  const dir = project?.root || runs[0]?.cwd || undefined
  let vscode: ThreadDetail['vscode']
  if (thread.kind === 'native_thread') {
    if (dir) vscode = {
      kind: 'local', dir, folder: `vscode://file${dir}`,
      session: sessionLink(runs.findLast(run => run.kind === 'external')?.name ?? thread.channel_tentacle_id, thread.chat_id),
    }
  } else if (thread.active_agent_tentacle_id && thread.project_id) {
    vscode = { kind: 'workspace', threadId: thread.id, dir }
  }

  return {
    key: reads.conversationId ? sessionTag(reads.conversationId) : thread.channel_thread_id || threadTag(thread.id),
    kind: thread.kind,
    live: true,
    channel: thread.channel_tentacle_id,
    project:
      project === null
        ? undefined
        : { name: project.name, path: project.root, ...(thread.worktree && { worktree: true }) },
    cwd: runs.at(-1)?.cwd ?? undefined,
    vscode,
    // Directives only go to the console's own channel; anything else is a
    // read-only view of that channel's thread.
    sendKey:
      thread.status === 'active' && !reads.conversationId && thread.kind !== 'native_thread' && thread.channel_tentacle_id === 'trunkline'
        ? (thread.channel_thread_id ?? undefined)
        : undefined,
    msgCount: reads.totals.model + reads.totals.unbound,
    earlier: reads.cursors.model !== null || reads.cursors.unbound !== null,
    reads,
    sessions: liveSessions(thread, own, anchors),
    ledger,
    ...threadMetrics(own, spent, reads.conversationId),
  }
}

/** Usage totals and the context of the newest parent run, without reading message pages. */
export function threadMetrics(conversations: ApiConversation[], spent: ApiUsage, conversationId?: string): Pick<ThreadDetail, 'usage' | 'ctxK' | 'contextWindow'> {
  const usage: ThreadUsage = {
    input: spent.input_tokens ?? 0, output: spent.output_tokens ?? 0,
    cacheRead: spent.cache_read_tokens ?? 0, cacheWrite: spent.cache_write_tokens ?? 0,
    cacheRate: null,
  }
  usage.cacheRate = usage.input > 0 ? usage.cacheRead / usage.input : null
  const latest = conversations.filter(conversation => conversationId ? conversation.id === conversationId : !conversation.subagent_id).flatMap(conversation => conversation.runs)
    .sort((a, b) => (a.started_at ? Date.parse(a.started_at) : 0) - (b.started_at ? Date.parse(b.started_at) : 0)).at(-1)
  return { usage, ctxK: Math.round((latest?.context_used ?? 0) / 1000), contextWindow: latest?.context_window ?? null }
}

/**
 * `detail` with one more page of either read folded on. The cards it already
 * shows stay as they are — an answer marked on a feeler survives — and the new
 * ones go above them: a page only reaches further back, and a row waits until
 * both reads are past it. Sessions keep what was changed on them and take their
 * anchors afresh, since a session's first card may be on this page.
 */
export function withOlderPage(detail: ThreadDetail, reads: ThreadReads, older: OlderPage): ThreadDetail {
  const cursor = older.page.has_more ? older.page.next_cursor : null
  const cursors = { ...reads.cursors, [older.read]: cursor }
  const totals = { ...reads.totals, [older.read]: older.page.total }
  const consumedReplies = new Set<string>()
  const fresh = liveThreadDetail(
    older.read === 'model'
      ? { ...reads, cursors, totals, modelMessages: [...older.page.items].reverse().concat(reads.modelMessages) }
      : { ...reads, cursors, totals, unbound: [...older.page.items].reverse().concat(reads.unbound) },
    consumedReplies,
  )
  const shown = new Set(detail.ledger.map((item) => item.uid))
  const refreshed = new Map(fresh.ledger.map((item) => [item.uid, item]))
  return {
    ...detail,
    msgCount: fresh.msgCount,
    earlier: fresh.earlier,
    reads: fresh.reads,
    ledger: [...fresh.ledger.filter((item) => !shown.has(item.uid)), ...detail.ledger.filter(item => !consumedReplies.has(item.uid)).map((item) => {
      const updated = refreshed.get(item.uid)
      if (item.kind === 'user' && updated?.kind === 'user') return { ...item, text: updated.text, ...(updated.reply && { reply: updated.reply }) }
      if (item.kind === 'agent' && updated?.kind === 'agent' && updated.reply) return { ...item, reply: updated.reply }
      return item
    })],
    sessions: detail.sessions.map((session) => ({
      ...session,
      anchor: fresh.sessions.find((each) => each.conversationId === session.conversationId)?.anchor,
    })),
  }
}
