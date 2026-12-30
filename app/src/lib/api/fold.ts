/**
 * Folds a thread's live socket (lib/api/events.ts) into ledger items — one
 * fold per run. The store hands it push/patch against the live overlay; the
 * fold keeps the per-run cursors (open text part, open thinking part, tool
 * cards by call id, the plan card, subagent cards) and maps every wire event
 * family onto the card language the comp defined.
 */
import type {
  ApiModelMessage,
  ApiUserProfile,
  CommandStreamEvent,
  ModelResponsePart,
  ModelRequestPart,
  NativeToolCallPart,
  NativeToolReturnPart,
  RetryPromptPart,
  ThinkingPart,
  ToolCallPart,
  ToolReturnPart,
  WireDeferredApproval,
  WireDeferredQuestion,
  WireSegment,
  TodoSnapshotEvent,
} from '@/lib/api/events'
import type { AgentBlock, AskAnswer, AskQuestion, CommandActivity, LedgerItem, LedgerItemDraft, RecordedEdit } from '@/lib/api/types'

/**
 * A batch's unanswered actions as feeler cards. Both sources reach this: the
 * live stream's `action_batch` event and GET /threads/{id}/batches, which
 * carry the same action shapes under different batch-id spellings. `uid` is
 * filled by the caller.
 */
/** An answer as one line of text, for showing it. */
export function answerText(answer: AskAnswer): string {
  return typeof answer === 'string' ? answer : answer.join(', ')
}

/** Native question tools are observations; only deferred batches can be answered here. */
function nativeQuestion(
  callId: string,
  name: string,
  args: string | Record<string, unknown> | null,
  agent: string,
): Extract<LedgerItemDraft, { kind: 'ask' }> | null {
  if (!['AskUserQuestion', 'ask_user_question', 'request_user_input', 'request_user_input_async'].includes(name)) return null
  let payload: unknown
  try {
    payload = typeof args === 'string' ? JSON.parse(args) : args
  } catch {
    return null
  }
  if (!payload || typeof payload !== 'object' || !('questions' in payload) || !Array.isArray(payload.questions)) return null
  const questions: AskQuestion[] = []
  const entries: unknown[] = payload.questions
  for (const question of entries) {
    if (!question || typeof question !== 'object') return null
    const body = name === 'request_user_input_async' && 'title' in question ? question.title
      : 'question' in question ? question.question : null
    if (typeof body !== 'string') return null
    const options: unknown = 'options' in question ? question.options : []
    if (!Array.isArray(options)) return null
    const choices: AskQuestion['options'] = []
    const rawOptions: unknown[] = options
    for (const option of rawOptions) {
      if (name === 'request_user_input_async' && typeof option === 'string') {
        choices.push({ label: option, sum: '', desc: '' })
      } else if (option && typeof option === 'object' && 'label' in option && typeof option.label === 'string') {
        choices.push({ label: option.label, sum: '', desc: 'description' in option && typeof option.description === 'string' ? option.description : '' })
      } else return null
    }
    const nativeId = 'id' in question && typeof question.id === 'string' ? question.id : undefined
    if ((name === 'ask_user_question' || name === 'request_user_input') && nativeId === undefined) return null
    questions.push({ body, options: choices, nativeId, multiSelect: ('multiSelect' in question && question.multiSelect === true) || ('multi_select' in question && question.multi_select === true) })
  }
  return questions.length ? {
    kind: 'ask', title: questions.length === 1 ? 'Question' : 'Questions',
    questions, tool: name, meta: `Answer in ${agent}`, state: 'waiting', nativeCallId: callId, nativeAgent: agent,
  } : null
}

/** DeepSeek uses the same answer batch in tool results and replies after a timeout. */
function deepseekAnswers(payload: unknown): { questionId: string; answer: string[] }[] | null {
  if (!payload || typeof payload !== 'object' || !('answers' in payload) || !Array.isArray(payload.answers)) return null
  const answers: { questionId: string; answer: string[] }[] = []
  const entries: unknown[] = payload.answers
  for (const item of entries) {
    if (!item || typeof item !== 'object' || !('id' in item) || typeof item.id !== 'string' || !('selected' in item) || !Array.isArray(item.selected) || !item.selected.every((value): value is string => typeof value === 'string')) return null
    if ('custom' in item && typeof item.custom !== 'string') return null
    const custom = 'custom' in item && typeof item.custom === 'string' ? [item.custom] : []
    answers.push({ questionId: item.id, answer: [...item.selected, ...custom] })
  }
  return answers
}

/** Match results to their original questions, never treating acceptance or timeout as an answer. */
function nativeQuestionResult(
  card: Extract<LedgerItemDraft, { kind: 'ask' }>, result: string, failed: boolean,
): Extract<LedgerItemDraft, { kind: 'ask' }> {
  const callId = card.nativeCallId
  if (!callId) return card
  if (failed) return { ...card, state: 'failed', meta: result }
  if (card.tool === 'request_user_input_async') return card
  if (card.tool === 'AskUserQuestion') {
    const prefix = 'Your questions have been answered: '
    const suffix = '. You can now continue with these answers in mind.'
    if (!result.startsWith(prefix) || !result.endsWith(suffix)) return { ...card, meta: result }
    let remaining = result.slice(prefix.length, -suffix.length)
    const replies: NativeQuestionReply[] = []
    for (const [index, question] of card.questions.entries()) {
      const start = `"${question.body}"="`
      if (!remaining.startsWith(start)) return { ...card, meta: result }
      remaining = remaining.slice(start.length)
      const next = card.questions[index + 1]
      const end = next ? remaining.indexOf(`", "${next.body}"="`) : remaining.length - 1
      if (end < 0 || (!next && !remaining.endsWith('"'))) return { ...card, meta: result }
      replies.push({ callId, index, answer: remaining.slice(0, end) })
      remaining = remaining.slice(end + 3)
    }
    return nativeQuestionAnswered(card, replies)
  }
  let payload: unknown
  try { payload = JSON.parse(result) } catch { return { ...card, meta: result } }
  if (card.tool === 'ask_user_question') {
    const answers = deepseekAnswers(payload)
    return answers ? nativeQuestionAnswered(card, answers.map(answer => ({ ...answer, callId }))) : card
  }
  if (!payload || typeof payload !== 'object' || !('answers' in payload) || !payload.answers || typeof payload.answers !== 'object') return card
  const replies: NativeQuestionReply[] = []
  const entries: [string, unknown][] = Object.entries(payload.answers)
  for (const [questionId, item] of entries) {
    if (!item || typeof item !== 'object' || !('answers' in item) || !Array.isArray(item.answers) || !item.answers.every((answer: unknown): answer is string => typeof answer === 'string')) return card
    replies.push({ callId, questionId, answer: item.answers })
  }
  return nativeQuestionAnswered(card, replies)
}

export interface NativeQuestionReply {
  callId: string
  index?: number
  questionId?: string
  question?: string
  answer: AskAnswer
}

/** Only unwrap complete native reply envelopes. Other user text stays verbatim. */
export function nativeQuestionReplies(text: string): NativeQuestionReply[] | null {
  const match = text.trim().match(/^<send_user_message_question_reply>\s*([\s\S]*?)\s*<\/send_user_message_question_reply>$/)
  try {
    if (!match) {
      const payload: unknown = JSON.parse(text)
      if (!payload || typeof payload !== 'object' || !('kind' in payload) || payload.kind !== 'answer_to_pending_question' || !('tool' in payload) || payload.tool !== 'ask_user_question' || !('callId' in payload) || typeof payload.callId !== 'string') return null
      const callId = payload.callId
      const answers = deepseekAnswers(payload)
      if (!answers?.length) return null
      const card = nativeQuestion(callId, 'ask_user_question', payload, 'DeepSeek')
      return answers.map(answer => ({ ...answer, callId, question: card?.questions.find(q => q.nativeId === answer.questionId)?.body }))
    }
    const payload: unknown = JSON.parse(match[1])
    if (!Array.isArray(payload) || !payload.length) return null
    const replies: NativeQuestionReply[] = []
    const entries: unknown[] = payload
    for (const reply of entries) {
      if (!reply || typeof reply !== 'object' || !('questionItemId' in reply) || typeof reply.questionItemId !== 'string' || !('question' in reply) || typeof reply.question !== 'string' || !('answer' in reply) || typeof reply.answer !== 'string') return null
      const id: unknown = JSON.parse(reply.questionItemId)
      if (!Array.isArray(id) || id.length !== 3 || id[0] !== 'request_user_input_async' || typeof id[1] !== 'string' || typeof id[2] !== 'number' || !Number.isInteger(id[2]) || id[2] < 0) return null
      replies.push({ callId: id[1], index: id[2], question: reply.question, answer: reply.answer })
    }
    return replies
  } catch {
    // Malformed envelopes are still user messages; never lose their contents.
    return null
  }
}

/** A native answer can reach the ledger before the tool call is committed or paged in. */
export function replyCard(replies: NativeQuestionReply[]): Extract<LedgerItemDraft, { kind: 'ask' }> | undefined {
  if (!replies.length) return
  const questions: AskQuestion[] = []
  for (const reply of replies) {
    if (!reply.question || reply.callId !== replies[0].callId) return
    questions.push({ body: reply.question, options: [], multiSelect: false, answer: reply.answer })
  }
  const deepseek = replies[0].questionId !== undefined
  const nativeAgent = deepseek ? 'DeepSeek' : 'Codex'
  return {
    kind: 'ask', state: 'answered', title: questions.length === 1 ? 'Question' : 'Questions',
    tool: deepseek ? 'ask_user_question' : 'request_user_input_async', nativeAgent, meta: 'Answered in ' + nativeAgent, questions,
  }
}

export function nativeQuestionAnswered(
  card: Extract<LedgerItemDraft, { kind: 'ask' }>,
  replies: NativeQuestionReply[],
  matched?: Set<NativeQuestionReply>,
): Extract<LedgerItemDraft, { kind: 'ask' }> {
  const answers = replies.filter(reply => reply.callId === card.nativeCallId)
  if (!answers.length) return card
  const questions = card.questions.map((question, index) => {
    const answer = answers.findLast(reply => reply.index === index || (reply.questionId !== undefined && reply.questionId === question.nativeId))
    if (answer) matched?.add(answer)
    return answer ? { ...question, answer: answer.answer } : question
  })
  return { ...card, questions, state: questions.every(question => question.answer !== undefined) ? 'answered' : 'waiting' }
}

export function promptContent(content: Extract<ModelRequestPart, { part_kind: 'user-prompt' }>['content']) {
  if (typeof content === 'string') return { text: content }
  return {
    text: content.map(item => typeof item === 'string' ? item : item.kind === 'text-content' ? item.content ?? '' : '').filter(Boolean).join('\n'),
    annotations: content.flatMap(item => typeof item !== 'string' && item.kind === 'text-content' && item.metadata?.annotations ? [item.metadata.annotations] : [])[0],
  }
}

/** A reply envelope echoes the agent's question; only its answers are user text. */
export function promptText(text: string): string {
  return nativeQuestionReplies(text)?.map(reply => answerText(reply.answer) || 'Skipped').join('\n\n') ?? text
}

export function batchFeelers(
  batchId: string,
  questions: WireDeferredQuestion[],
  approvals: WireDeferredApproval[],
  closed = false,
): LedgerItemDraft[] {
  const items: LedgerItemDraft[] = []
  // A batch's questions are one card: answered together, they resume the run once.
  const ordered = [...questions].sort((a, b) => (a.position ?? 0) - (b.position ?? 0))
  if (ordered.length > 0) {
    const tool = ordered[0].tool_name
    items.push({
      kind: 'ask',
      title: ordered.length === 1 ? 'Question' : 'Questions',
      questions: ordered.map((q) => ({
        body: q.args.question,
        multiSelect: q.args.multi_select ?? false,
        options: (q.args.choices ?? []).map((choice) => ({
          label: choice,
          sum: choice,
          desc: '',
        })),
        actionId: q.id,
        answer: q.result ?? undefined,
        error: q.args.error,
      })),
      tool,
      meta: `${tool} · ${ordered.length === 1 ? 'answer resumes' : 'submitting every answer resumes'} the run`,
      state: closed ? ordered.every(q => q.status === 'answered') ? 'answered' : 'closed' : 'waiting',
      batchId,
    })
  }
  for (const a of approvals) {
    items.push({
      kind: 'approval',
      title: a.args.title || 'Permission required',
      desc: a.args.description ?? '',
      tool: a.args.tool_name,
      args: a.args.args ?? {},
      state: a.status === 'approved' ? 'approved' : a.status === 'denied' ? 'dismissed' : closed ? 'closed' : 'waiting',
      batchId,
      actionId: a.id,
    })
  }
  return items
}

export interface FoldSink {
  push(item: LedgerItemDraft & { uid?: string }): string
  patch(uid: string, patch: Partial<LedgerItem>): void
  /** called once when the run ends, after the closing items are pushed */
  done(): void
}

export function segmentText(segment: WireSegment): string {
  // Text-ish segments carry `text`; reply segments carry `content`.
  const text = segment.data.text ?? segment.data.content
  return typeof text === 'string' ? text : JSON.stringify(segment.data)
}

export function sentBlocks(segments: WireSegment[], messageId?: string | null): AgentBlock[] {
  return segments.flatMap<AgentBlock>((segment, index) => {
    const { type, data } = segment
    if (type === 'reply') return []
    if (type === 'at') return [{ type: 'p', text: `@${data.name || data.user_id}` }]
    if (type !== 'file') return [{ type: 'p', text: segmentText(segment) }]
    if (typeof data.file_id === 'string' && data.file_id) return [{ type: 'stored-file', fileId: data.file_id }]
    if (typeof data.relative_path === 'string' && data.relative_path) {
      return [{ type: 'live-file', messageId, index, name: data.relative_path.split('/').at(-1)! }]
    }
    // The workspace resolves agent paths and checks access when opened.
    if (typeof data.file === 'string' && data.file && !/^\w+:/.test(data.file) && !data.file.split('/').includes('..')) {
      return [{ type: 'workspace-file', path: data.file }]
    }
    return [{ type: 'unavailable-file', name: typeof data.name === 'string' ? data.name : undefined }]
  })
}

function argsText(args: string | Record<string, unknown> | null): string {
  if (args == null) return ''
  return typeof args === 'string' ? args : JSON.stringify(args)
}

function contentText(content: unknown): string {
  if (content == null) return ''
  if (typeof content === 'string') return content
  try {
    return JSON.stringify(content)
  } catch {
    return String(content)
  }
}

function toolOutcome(part: NativeToolReturnPart | ToolReturnPart | RetryPromptPart) {
  const failed = part.part_kind === 'retry-prompt' || (part.outcome !== undefined && part.outcome !== 'success')
  const outcome: { result: string; failed: boolean; edit?: RecordedEdit } = { result: contentText(part.content), failed }
  if (failed || part.tool_name !== 'codex_file_change') return outcome
  const data = part.content
  if (!data || typeof data !== 'object' || !('status' in data) || data.status !== 'completed'
    || !('completedAtMs' in data) || typeof data.completedAtMs !== 'number' || !Number.isFinite(new Date(data.completedAtMs).getTime())
    || !('changes' in data) || !Array.isArray(data.changes)) return outcome
  const files: RecordedEdit['files'] = []
  for (const change of data.changes) {
    const kind = change?.kind?.type
    if ((kind !== 'add' && kind !== 'update' && kind !== 'delete')
      || typeof change.path !== 'string' || typeof change.diff !== 'string') return outcome
    files.push({ path: change.path, kind, diff: change.diff })
  }
  if (files.length) outcome.edit = { id: part.tool_call_id, time: data.completedAtMs, files }
  return outcome
}

const TRUNC = 700

function clip(text: string): string {
  return text.length > TRUNC ? `${text.slice(0, TRUNC)} …` : text
}

function toolIcon(name: string): Extract<LedgerItem, { kind: 'tool' }>['icon'] {
  const tool = name.toLowerCase().split(/__|\./).at(-1)!
  if (tool === 'exec') return 'code'
  if (/^(bash|shell|shell_command|exec_command|codex_command_execution|write_stdin)$/.test(tool)) return 'terminal'
  if (/search|grep|find|glob|history/.test(tool)) return 'search'
  if (/edit|diff|write|apply|file_change/.test(tool)) return 'file-diff'
  if (/send|relay|message/.test(tool)) return 'send'
  if (/^(read|read_file|read_text_file|read_multiple_files)$/.test(tool)) return 'file'
  return 'wrench'
}

function toolPresentation(name: string, args: ToolCallPart['args']): Pick<Extract<LedgerItem, { kind: 'tool' }>, 'icon' | 'activities' | 'action'> {
  const tool = name.toLowerCase().split(/__|\./).at(-1)!
  const presentation: ReturnType<typeof toolPresentation> = { icon: toolIcon(name) }
  if (tool === 'exec') presentation.action = { kind: 'code', target: 'code' }
  if (tool === 'apply_patch') presentation.action = { kind: 'edit', target: 'files' }
  let payload: unknown
  try { payload = typeof args === 'string' ? JSON.parse(args) : args } catch { return presentation }
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) return presentation
  const fields = payload as Record<string, unknown>
  const path = [fields.file_path, fields.path, fields.filePath].find((value): value is string => typeof value === 'string')
  const query = [fields.query, fields.pattern].find((value): value is string => typeof value === 'string')
  const command = [fields.command, fields.cmd].find((value): value is string => typeof value === 'string')
  if (/^(read|read_file|read_text_file|read_multiple_files)$/.test(tool)) {
    const paths = Array.isArray(fields.paths) ? fields.paths.filter((value): value is string => typeof value === 'string') : path ? [path] : []
    presentation.action = { kind: 'read', target: paths.map(value => value.split(/[\\/]/).at(-1)).join(', ') || 'files' }
  } else if (/^(bash|shell|shell_command|exec_command|codex_command_execution)$/.test(tool)) {
    presentation.action = { kind: 'command', target: command || 'a command' }
  } else if (/^(search|web_search|codex_web_search|grep|glob)$/.test(tool)) {
    presentation.action = { kind: 'search', target: query || '' }
  } else if (/^(edit|write|write_file|edit_file|apply_patch|codex_file_change)$/.test(tool)) {
    const paths = Array.isArray(fields.changes) ? fields.changes.flatMap(change =>
      change && typeof change.path === 'string' ? [change.path] : []) : path ? [path] : []
    presentation.action = { kind: 'edit', target: paths.map(value => value.split(/[\\/]/).at(-1)).join(', ') || 'files' }
  } else if (/^(toolsearch|tool_search|tool_search_tool_regex|search_tools|list_tools|mcp_list_tools)$/.test(tool)) {
    presentation.action = { kind: 'load', target: query ? `tools: ${query}` : 'tools' }
  }
  if (tool === 'codex_command_execution' && Array.isArray(fields.commandActions)) {
    const actions = fields.commandActions.filter((value): value is Record<string, unknown> => !!value && typeof value === 'object' && !Array.isArray(value))
    const activities = new Set<CommandActivity>()
    for (const action of actions) {
      if (action.type === 'read') activities.add('read')
      if (action.type === 'search') activities.add('search')
      if (action.type === 'listFiles' || action.type === 'list_files') activities.add('list')
      if (action.type === 'unknown') activities.add('command')
    }
    if (activities.size) presentation.activities = [...activities]
    if (activities.size === 1) {
      const kind = [...activities][0]
      const targets = actions.map(action => kind === 'read' ? action.name ?? action.path : kind === 'search' ? action.query : kind === 'list' ? action.path : action.cmd)
        .filter((value): value is string => typeof value === 'string' && value.trim().length > 0)
        .map(value => kind === 'read' ? value.split(/[\\/]/).at(-1)! : value)
      presentation.action = { kind, target: [...new Set(targets)].join(kind === 'command' ? '; ' : ', ') || (kind === 'command' ? command || 'a command' : kind === 'search' ? '' : 'files') }
      presentation.icon = kind === 'read' || kind === 'list' ? 'file' : kind === 'search' ? 'search' : 'terminal'
    }
  }
  if (presentation.action) presentation.action.target = clip(presentation.action.target.replace(/\s+/g, ' ').trim())
  return presentation
}

/** The task label on a spawning call in a legacy conversation's parent history. */
export function spawnTitle(name: string, args: ToolCallPart['args']): string | undefined {
  let input: unknown = args
  if (typeof args === 'string') {
    try { input = JSON.parse(args) } catch { return undefined }
  }
  if (!input || typeof input !== 'object') return undefined
  const key = name === 'spawn_agent' ? 'task_name' : name === 'Skill' ? 'skill' : name === 'commission' ? 'name' : 'description'
  const value: unknown = Reflect.get(input, key)
  return typeof value === 'string' ? value.trim() || undefined : undefined
}

/** A child run reachable from a parent's spawn call, keyed by that call's id —
 * how the replay knows a tool card is really a subagent card. */
export interface ReplayChild {
  agentId: string
  name?: string | null
  /** What the child handed back as a message of its own; the call's result then only points at it. */
  report?: string
}

function planSteps(event: TodoSnapshotEvent) {
  return event.items.map((todo, index) => ({
    n: String(index + 1).padStart(2, '0'),
    text: todo.content,
    status:
      todo.status === 'completed'
        ? ('done' as const)
        : todo.status === 'in_progress'
          ? ('active' as const)
          : ('idle' as const),
  }))
}

/** One replayed card with the message that produced it, which is where it sorts:
 * message ids are uuid7 and a run is only appended to, so their order is the
 * order a live stream would have delivered. `id` names the message and part it
 * came from, the same on every replay. */
export interface ReplayCard {
  id: string
  message: string
  item: LedgerItemDraft
}

function thinkingFormat(part: ThinkingPart): 'reasoning' | 'summary' {
  return part.provider_details?.reasoning_format ?? (part.provider_name === 'anthropic' ? 'summary' : 'reasoning')
}

export function botLabel(id?: string | null): string {
  if (!id || id === 'agent' || id === 'relay') return 'Octomate'
  const name = /^(deepseek|dsh)$/i.test(id) ? 'Dsh' : id.charAt(0).toUpperCase() + id.slice(1)
  return `Octomate(${name})`
}

/** A deferred result can arrive in another run. Pair it with the preceding
 * call in its conversation, keeping repeated IDs in later turns independent. */
export function toolReturns(messages: ApiModelMessage[], conversations?: Map<string, { id: string }>) {
  const pending = new Map<string, ToolCallPart | NativeToolCallPart>()
  const returns = new Map<ToolCallPart | NativeToolCallPart, ReturnType<typeof toolOutcome>>()
  for (const message of messages.toSorted((a, b) => a.id.localeCompare(b.id))) {
    const scope = conversations?.get(message.run_id)?.id ?? message.run_id
    for (const part of message.parts) {
      if (part.part_kind === 'tool-call' || part.part_kind === 'builtin-tool-call') {
        pending.set(`${scope}:${part.tool_call_id}`, part)
        continue
      }
      if (part.part_kind !== 'tool-return' && part.part_kind !== 'builtin-tool-return' && part.part_kind !== 'retry-prompt') continue
      const key = `${scope}:${part.tool_call_id}`
      const call = pending.get(key)
      if (!call) continue
      returns.set(call, toolOutcome(part))
      pending.delete(key)
    }
  }
  return returns
}

/**
 * A finished run's thinking, text, and tool cards, rebuilt from the model
 * messages the run recorded. This is the reload path: what a live stream showed
 * of the run, read back.
 *
 * The narration between tool calls renders as the run's own text; what follows
 * its last real work is its answer, and renders as `agent`'s message. Returns are
 * indexed first so each tool card is born settled; one with no return stays
 * `run`, which is what a run that died mid-call actually left behind. A call a
 * `children` entry names is a subagent spawn and renders as a subagent card
 * instead of a tool.
 *
 * `messages` may be only the run's newest stretch, since its messages are paged
 * back from the end; both rules hold on one, as a return follows its call and
 * the answer closes the run.
 */
export function replayRun(
  messages: ApiModelMessage[],
  agent: string,
  children?: Map<string, ReplayChild>,
  native = false,
  returns = toolReturns(messages),
): ReplayCard[] {
  const toolCard = (part: ToolCallPart | NativeToolCallPart): LedgerItemDraft => {
    const { tool_call_id: callId, tool_name: name, args } = part
    const settled = returns.get(part)
    const question = native ? nativeQuestion(callId, name, args, agent) : null
    if (question) return settled ? nativeQuestionResult(question, settled.result, settled.failed) : question
    const clipped = clip(argsText(args))
    if (settled === undefined) {
      return {
        kind: 'tool',
        name,
        ...toolPresentation(name, args),
        status: 'run',
        toolCallId: callId,
        detail: { type: 'plain', args: clipped, res: '' },
      }
    }
    return {
      kind: 'tool',
      name,
      ...toolPresentation(name, args),
      status: 'done',
      toolCallId: callId,
      edit: settled.edit,
      badge: settled.failed ? { label: 'failed', tone: 'terra' } : undefined,
      detail: {
        type: 'plain',
        args: clipped,
        res: clip(settled.result) || '(no output)',
      },
    }
  }

  const subCard = (part: ToolCallPart | NativeToolCallPart, child: ReplayChild): LedgerItemDraft => {
    const { tool_name: name, args } = part
    const settled = returns.get(part)
    const said = (key: string) =>
      typeof args === 'object' && args !== null && typeof args[key] === 'string' ? args[key] : undefined
    // A harness may hand prose back as a list of text blocks.
    let report = child.report ?? settled?.result
    try {
      const blocks: unknown = JSON.parse(report ?? '')
      if (Array.isArray(blocks) && blocks.every(block => typeof block === 'string')) report = blocks.join('\n').trim()
    } catch { /* plain text already */ }
    return {
      kind: 'sub',
      invocationId: child.agentId,
      id: child.agentId.slice(-6).toUpperCase(),
      route: said('subagent_type') ?? name,
      status: settled === undefined ? 'running' : settled.failed ? 'failed' : 'completed',
      brief: child.name || spawnTitle(name, args),
      prompt: said('prompt'),
      report: report && clip(report),
      note:
        settled === undefined
          ? 'running'
          : clip(report ?? '') || '(no output)',
    }
  }

  // Everything after the last real work is the answer; text before that mark is
  // the run's own narration between its tool calls.
  let lastWork = -1
  let index = 0
  for (const message of messages) {
    if (message.kind !== 'response') continue
    for (const part of message.parts) {
      if (part.part_kind !== 'text' && part.part_kind !== 'file') lastWork = index
      index += 1
    }
  }

  const cards: ReplayCard[] = []
  const checklist = messages.findLast(message => message.meta?.todo_snapshot)
  index = 0
  for (const message of messages) {
    if (message === checklist && message.meta?.todo_snapshot?.items.length) {
      cards.push({ id: `${message.id}.plan`, message: message.id, item: { kind: 'plan', steps: planSteps(message.meta.todo_snapshot) } })
    }
    for (const snapshot of message.meta?.todo_snapshots ?? []) {
      cards.push({ id: `${message.id}.plan.${JSON.stringify(snapshot.checklist_id)}`, message: message.id, item: { kind: 'plan', steps: planSteps(snapshot) } })
    }
    if (message.kind !== 'response') continue
    for (const [n, part] of message.parts.entries()) {
      const push = (item: LedgerItemDraft) => {
        if (item.kind === 'agent' || item.kind === 'stream' || item.kind === 'think' || item.kind === 'tool' || item.kind === 'sub') item.agentId = agent
        cards.push({ id: `${message.id}.${n}`, message: message.id, item })
      }
      switch (part.part_kind) {
        case 'thinking':
          // No duration survives the row, and a made-up one would be a claim.
          // Signed or encrypted reasoning can arrive without readable text;
          // keep its place in history and let the card explain its absence.
          push({ kind: 'think', dur: '', text: part.content, thinking: false, format: thinkingFormat(part) })
          break
        case 'tool-call':
        case 'builtin-tool-call': {
          const child = children?.get(part.tool_call_id)
          push(child === undefined ? toolCard(part) : subCard(part, child))
          break
        }
        case 'builtin-tool-return':
          break
        case 'compaction':
          push({ kind: 'divider', label: 'context compacted' })
          break
        case 'text':
          if (!part.content) break
          push(
            index < lastWork
              ? { kind: 'stream', text: part.content, ...(part.provider_details?.annotations && { annotations: part.provider_details?.annotations }), streaming: false, label: botLabel(agent) }
              : { kind: 'agent', label: botLabel(agent), blocks: [{ type: 'p', text: part.content, ...(part.provider_details?.annotations && { annotations: part.provider_details?.annotations }) }] },
          )
          break
        case 'file':
          break
      }
      index += 1
    }
  }
  return cards
}

export class TurnFold {
  private sink: FoldSink
  private streamUid: string | null = null
  private lastTextUid: string | null = null
  private streamIndex: number | null = null
  private streamText = ''
  private thinkIndex: number | null = null
  private thinkParts = new Map<number, { uid: string; text: string; started: number | null }>()
  private toolUids = new Map<string, { uid: string; args: string }>()
  private planUids = new Map<string, string>()
  private subUids = new Map<string, string>()
  private sawReply = false
  resultEnd: { uid: string; usage: string } | undefined
  private ended = false
  private sender: ApiUserProfile | null = null
  private questions = new Map<string, Extract<LedgerItem, { kind: 'ask' }>>()

  private nativeAgent?: string

  constructor(sink: FoldSink, nativeAgent?: string, history: LedgerItem[] = []) {
    this.sink = sink
    this.nativeAgent = nativeAgent
    for (const item of history) {
      if (item.kind === 'tool' && item.status === 'waiting' && item.toolCallId && item.detail.type === 'plain' && item.agentId === nativeAgent) {
        this.toolUids.set(item.toolCallId, { uid: item.uid, args: item.detail.args })
      }
      if (item.kind === 'sub' && item.invocationId) this.subUids.set(item.invocationId, item.uid)
      if (item.kind === 'ask' && item.nativeCallId) this.questions.set(item.nativeCallId, item)
    }
  }

  private closeStream() {
    if (this.streamUid !== null) {
      this.sink.patch(this.streamUid, { streaming: false })
      this.streamUid = null
      this.streamIndex = null
    }
  }

  private closeThink(index = this.thinkIndex) {
    if (index === null) return
    const part = this.thinkParts.get(index)
    if (!part || this.thinkIndex !== index) return
    const elapsed = part.started === null ? null : Date.now() - part.started
    this.sink.patch(part.uid, { dur: elapsed === null ? '' : elapsed < 1000 ? '<1s' : `${Math.round(elapsed / 1000)}s`, thinking: false })
    if (this.thinkIndex === index) this.thinkIndex = null
  }

  private appendReply(text: string) {
    if (!text) return
    this.sawReply = true
    if (this.streamUid === null) {
      this.streamText = text
      this.streamUid = this.sink.push({
        kind: 'stream',
        agentId: this.nativeAgent,
        label: botLabel(this.nativeAgent),
        text,
        streaming: true,
      })
      this.lastTextUid = this.streamUid
      return
    }
    this.streamText += text
    this.sink.patch(this.streamUid, { text: this.streamText })
  }

  private openPart(part: ModelResponsePart, index: number) {
    switch (part.part_kind) {
      case 'text':
        this.closeThink()
        this.closeStream()
        this.streamIndex = index
        this.appendReply(part.content)
        if (this.streamUid !== null && part.provider_details?.annotations) this.sink.patch(this.streamUid, { annotations: part.provider_details?.annotations })
        break
      case 'thinking': {
        this.closeStream()
        this.closeThink()
        const uid = this.sink.push({
          kind: 'think',
          agentId: this.nativeAgent,
          dur: '…',
          text: part.content,
          thinking: true,
          format: thinkingFormat(part),
        })
        this.thinkIndex = index
        this.thinkParts.set(index, { uid, text: part.content, started: null })
        break
      }
      case 'builtin-tool-call':
        this.openTool(part.tool_call_id, part.tool_name, part.args)
        break
      case 'builtin-tool-return':
        this.settleTool(part)
        break
      case 'compaction':
        this.sink.push({ kind: 'divider', label: 'context compacted' })
        break
      case 'tool-call':
      case 'file':
        break
    }
  }

  private openTool(callId: string, name: string, args: ToolCallPart['args']) {
    // Reply text after the tool belongs to a new block, not the pre-tool one.
    this.closeStream()
    const existing = this.toolUids.get(callId)
    if (existing) {
      this.sink.patch(existing.uid, { status: 'run' })
      return
    }
    const question = this.nativeAgent !== undefined ? nativeQuestion(callId, name, args, this.nativeAgent) : null
    if (question) {
      const uid = this.sink.push(question)
      this.questions.set(callId, { ...question, uid })
      return
    }
    const clipped = clip(argsText(args))
    const uid = this.sink.push({
      kind: 'tool',
      agentId: this.nativeAgent,
      name,
      ...toolPresentation(name, args),
      status: 'run',
      toolCallId: callId,
      detail: { type: 'plain', args: clipped, res: '' },
    })
    this.toolUids.set(callId, { uid, args: clipped })
  }

  private settleTool(part: NativeToolReturnPart | ToolReturnPart | RetryPromptPart) {
    const callId = part.tool_call_id
    const { result, failed, edit } = toolOutcome(part)
    const question = this.questions.get(callId)
    if (question) {
      const answered = { ...nativeQuestionResult(question, result, failed), uid: question.uid }
      this.questions.set(callId, answered)
      this.sink.patch(question.uid, answered)
      return
    }
    const open = this.toolUids.get(callId)
    if (open === undefined) return
    this.toolUids.delete(callId)
    this.sink.patch(open.uid, {
      status: 'done',
      edit,
      badge: failed ? { label: 'failed', tone: 'terra' } : undefined,
      detail: {
        type: 'plain',
        args: open.args,
        res: clip(result) || '(no output)',
      },
    })
  }

  private refreshPlan(event: TodoSnapshotEvent) {
    const key = JSON.stringify([event.conversation_id, event.checklist_id])
    const uid = this.planUids.get(key)
    const steps = planSteps(event)
    if (uid !== undefined) {
      this.sink.patch(uid, { steps })
    } else if (steps.length) {
      this.planUids.set(key, this.sink.push({ kind: 'plan', steps }))
    }
  }

  feed(event: CommandStreamEvent) {
    // No early return on `ended`: the suspend path emits its action_batch
    // after run_result, and those feeler cards must still land.
    switch (event.event_kind) {
      case 'run_started':
        this.lastTextUid = null
        this.sender = event.sender ?? null
        break
      case 'run_ended': {
        if (this.lastTextUid && event.thread_message_id) this.sink.patch(this.lastTextUid, { messageId: event.thread_message_id })
        this.closeThink()
        this.closeStream()
        if (!event.outcome) break
        const outcome = event.outcome === 'completed' ? 'complete' : event.outcome
        const label = `run ${outcome}${this.resultEnd?.usage ?? ''}`
        if (this.resultEnd) this.sink.patch(this.resultEnd.uid, { label, outcome: event.outcome })
        else this.sink.push({ kind: 'end', label, outcome: event.outcome })
        this.resultEnd = undefined
        if (!this.ended) {
          this.ended = true
          this.sink.done()
        }
        break
      }
      case 'enqueued_messages': {
        const requests = event.messages.filter(message => message.kind === 'request')
        const prompts = requests.flatMap(message => message.parts.filter(part => part.part_kind === 'user-prompt'))
        if (!prompts.length) break
        this.closeThink()
        this.closeStream()
        const timestamp = requests[0]?.timestamp
        const at = timestamp ? new Date(timestamp) : null
        const contents = prompts.map(part => promptContent(part.content))
        const attachmentIds = requests.flatMap(message => message.metadata?.attachment_ids ?? [])
        const text = contents.map(content => content.text).join('\n')
        const replies = nativeQuestionReplies(text) ?? []
        const matched = new Set<NativeQuestionReply>()
        for (const reply of replies) {
          const card = this.questions.get(reply.callId)
          if (!card) continue
          const answered = { ...nativeQuestionAnswered(card, [reply], matched), uid: card.uid }
          this.questions.set(reply.callId, answered)
          this.sink.patch(card.uid, answered)
        }
        if (replies.length && !attachmentIds.length && !contents.some(content => content.annotations)) {
          if (matched.size === replies.length) break
          const fallback = this.nativeAgent && replyCard(replies.filter(reply => !matched.has(reply)))
          if (fallback) {
            this.sink.push({ ...fallback, uid: event.enqueue_id })
            break
          }
        }
        this.sink.push({
          kind: 'user', uid: event.enqueue_id, messageId: event.enqueue_id, who: this.sender?.name || 'operator', userId: this.sender?.user_id,
          text: promptText(text),
          ...(attachmentIds.length > 0 && { attachmentIds }),
          ...(contents.length === 1 && contents[0].annotations && { annotations: contents[0].annotations }),
          t: at ? `${String(at.getHours()).padStart(2, '0')}:${String(at.getMinutes()).padStart(2, '0')}` : '',
        })
        break
      }
      case 'part_start':
        this.openPart(event.part, event.index)
        break
      case 'part_delta':
        switch (event.delta.part_delta_kind) {
          case 'text':
            this.appendReply(event.delta.content_delta)
            if (this.streamUid !== null && event.delta.provider_details?.annotations) this.sink.patch(this.streamUid, { annotations: event.delta.provider_details?.annotations })
            break
          case 'thinking': {
            const part = this.thinkParts.get(event.index)
            if (part && event.delta.content_delta) {
              part.started ??= Date.now()
              part.text += event.delta.content_delta
              this.sink.patch(part.uid, { text: part.text, startedAt: part.started })
            }
            break
          }
          case 'tool_call':
            break
        }
        break
      case 'part_end':
        if (event.part.part_kind === 'thinking') {
          const part = this.thinkParts.get(event.index)
          if (part) this.sink.patch(part.uid, { text: event.part.content, format: thinkingFormat(event.part) })
          this.closeThink(event.index)
          this.thinkParts.delete(event.index)
        } else if (event.part.part_kind === 'text' && this.streamUid !== null && this.streamIndex === event.index) {
          this.sink.patch(this.streamUid, { text: event.part.content, ...(event.part.provider_details?.annotations && { annotations: event.part.provider_details?.annotations }) })
          this.closeStream()
        }
        break
      case 'function_tool_call': {
        const part: ToolCallPart = event.part
        this.closeThink()
        this.openTool(part.tool_call_id, part.tool_name, part.args)
        break
      }
      case 'function_tool_result':
        this.settleTool(event.part)
        break
      case 'result_segment':
        if (event.segment.type === 'file') break
        this.appendReply(
          (this.streamUid !== null ? '\n\n' : '') + segmentText(event.segment),
        )
        break
      case 'result_text_delta':
        this.appendReply(event.delta)
        break
      case 'todo_snapshot':
        this.refreshPlan(event)
        break
      case 'message_sent':
        this.closeStream()
        this.sink.push({
          ...(!event.destination && event.thread_message_id && { messageId: event.thread_message_id }),
          kind: 'agent',
          agentId: this.nativeAgent,
          label: botLabel(this.nativeAgent),
          blocks: sentBlocks(event.segments, event.thread_message_id),
        })
        break
      case 'oauth_authorization':
      case 'oauth_device_authorization':
        this.closeStream()
        this.closeThink()
        this.sink.push({
          kind: 'oauth',
          label: event.label,
          uri: event.authorization_uri,
          code: event.user_code,
          connectorId: event.connector_id,
        })
        break
      case 'action_batch':
        this.closeStream()
        this.closeThink()
        for (const action of [...event.approvals, ...event.questions]) {
          const tool = this.toolUids.get(action.tool_call_id)
          if (tool) this.sink.patch(tool.uid, { status: 'waiting' })
        }
        for (const item of batchFeelers(
          event.batch_id,
          event.questions,
          event.approvals,
        )) {
          this.sink.push(item)
        }
        break
      case 'subagent_started': {
        const running = { status: 'running', note: event.kind === 'subagent' ? 'running' : `${event.name} · running` } as const
        // A card already on show is the same subagent, started again or announced twice.
        const known = this.subUids.get(event.invocation_id)
        if (known !== undefined) {
          this.sink.patch(known, running)
          break
        }
        this.subUids.set(
          event.invocation_id,
          this.sink.push({
            kind: 'sub',
            agentId: this.nativeAgent,
            invocationId: event.invocation_id,
            id: event.invocation_id.slice(-6).toUpperCase(),
            route: event.kind === 'subagent' ? event.name : event.kind,
            ...running,
          }),
        )
        break
      }
      case 'subagent_settled': {
        const uid = this.subUids.get(event.invocation_id)
        if (uid !== undefined) {
          this.sink.patch(uid, {
            status: event.status === 'timed_out' ? 'failed' : event.status,
            note: event.detail || event.status,
            ...(event.response ? { report: event.response } : {}),
          })
        }
        break
      }
      case 'agent_message': {
        this.closeThink()
        this.closeStream()
        this.sink.push({ kind: 'agent', uid: event.message_id, messageId: event.message_id, subagentId: event.agent.id, label: event.agent.name, blocks: [{ type: 'p', text: event.text }] })
        // What a subagent hands back is also its card's report, as a reload reads it.
        const card = this.subUids.get(event.agent.id)
        if (card !== undefined) this.sink.patch(card, { report: event.text })
        break
      }
      case 'system_message':
        this.closeThink()
        this.closeStream()
        // The row reads back as one bullet per paragraph, keyed the same way.
        for (const [n, paragraph] of event.text.split(/\n\s*\n/).map((part) => part.trim()).filter(Boolean).entries()) {
          this.sink.push({ kind: 'system', uid: `${event.message_id}.${n}`, text: paragraph, tone: n === 0 ? 'info' : undefined })
        }
        break
      case 'run_result': {
        if (this.ended) break
        this.closeThink()
        if (Array.isArray(event.output) && event.output.some(segment => segment.type === 'file')) {
          // Render file links alongside the final text. run_ended supplies the message id.
          const reply = { kind: 'agent' as const, agentId: this.nativeAgent, label: botLabel(this.nativeAgent), blocks: sentBlocks(event.output) }
          if (this.streamUid) this.sink.patch(this.streamUid, reply)
          else this.lastTextUid = this.sink.push(reply)
        } else if (!this.sawReply && event.output !== null) {
          const text =
            typeof event.output === 'string'
              ? event.output
              : event.output.map(segmentText).join('\n\n')
          this.appendReply(text)
        }
        this.closeStream()
        const u = event.usage
        const usage = ` · ${u.requests} ${u.requests === 1 ? 'request' : 'requests'}` +
          ` · ${u.input_tokens.toLocaleString('en-US')} tokens in · ${u.output_tokens.toLocaleString('en-US')} out`
        const uid = this.sink.push({ kind: 'end', label: `run complete${usage}` })
        this.resultEnd = { uid, usage }
        this.ended = true
        this.sink.done()
        break
      }
      case 'run_error': {
        this.closeThink()
        this.closeStream()
        const traceId = event.trace_id && !/^0+$/.test(event.trace_id) ? event.trace_id : undefined
        this.sink.push({ kind: 'notice', text: `run failed — ${event.message}`, tone: 'error', traceId })
        if (this.ended) break
        this.ended = true
        this.sink.done()
        break
      }
      // A command's feedback, refusal included, has already streamed as a channel
      // message; its outcome only says the command is done.
      case 'command_outcome':
        if (this.ended) break
        this.closeThink()
        this.closeStream()
        this.ended = true
        this.sink.done()
        break
      case 'final_result':
      case 'output_tool_call':
      case 'output_tool_result':
      case 'deferred_tool_requests':
      case 'deferred_tool_results':
        break
    }
  }

  /** The stream closed without a terminal event (transport drop). */
  abort(message: string, tone?: Extract<LedgerItem, { kind: 'notice' }>['tone']) {
    if (this.ended) return
    this.closeThink()
    this.closeStream()
    this.sink.push({ kind: 'notice', text: message, tone })
    this.ended = true
    this.sink.done()
  }
}
