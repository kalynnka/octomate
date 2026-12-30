// The Trunkline wire union — a 1:1 mirror of the backend's live socket payloads
// (WireEvent in octomate/capabilities/harness/events.py). Every event carries an
// `event_kind` discriminator; the pydantic-ai members serialize with their own
// native field names, so these types follow the Python schema exactly.
import type { ApiUser } from './auth'
import type { CommentNote } from './comments'
import type { AskAnswer, EffortStep } from './types'

export interface FileReference {
  path: string
  roles: string[]
  start_line: number | null
  end_line: number | null
  note: string | null
}

export interface MessageAnnotations {
  raw: string
  source: 'codex' | 'claude' | 'deepseek' | 'channel'
  quotes?: { id?: string | null; text: string; annotation?: string | null }[]
  /** who wrote the prompt when no person did */
  agent?: { id: string; name: string } | null
  contexts: { title: string; text: string; rollout_ids: string[] }[]
  references: FileReference[]
}

// ---- pydantic-ai response parts -------------------------------------------

export interface TextPart {
  part_kind: 'text'
  content: string
  id?: string | null
  provider_name?: string | null
  provider_details?: { annotations?: MessageAnnotations } | null
}

export interface ThinkingPart {
  part_kind: 'thinking'
  content: string
  id?: string | null
  signature?: string | null
  provider_name?: string | null
  provider_details?: { reasoning_format?: 'reasoning' | 'summary' } | null
}

export interface ToolCallPart {
  part_kind: 'tool-call'
  tool_name: string
  args: string | Record<string, unknown> | null
  tool_call_id: string
  tool_kind?: string | null
}

export interface NativeToolCallPart {
  part_kind: 'builtin-tool-call'
  tool_name: string
  args: string | Record<string, unknown> | null
  tool_call_id: string
  tool_kind?: string | null
}

export interface NativeToolReturnPart {
  part_kind: 'builtin-tool-return'
  tool_name: string
  content: unknown
  tool_call_id: string
  outcome?: 'success' | 'failed' | 'denied' | 'interrupted'
  timestamp?: string
}

export interface CompactionPart {
  part_kind: 'compaction'
  content: string | null
  id?: string | null
}

export interface FilePart {
  part_kind: 'file'
  content: unknown
  id?: string | null
}

export type ModelResponsePart =
  | TextPart
  | ThinkingPart
  | ToolCallPart
  | NativeToolCallPart
  | NativeToolReturnPart
  | CompactionPart
  | FilePart

export interface ToolReturnPart {
  part_kind: 'tool-return'
  tool_name: string
  content: unknown
  tool_call_id: string
  outcome?: 'success' | 'failed' | 'denied' | 'interrupted'
  timestamp?: string
}

export interface RetryPromptPart {
  part_kind: 'retry-prompt'
  content: string | Array<Record<string, unknown>>
  tool_name: string | null
  tool_call_id: string
  timestamp?: string
}

/** The request-side parts the console rebuilds cards from. A user prompt shows
 *  only when no chat row was bound to its request; the system prompt belongs to
 *  nobody, and arrives as a `part_kind` this ignores. */
export type ModelRequestPart =
  | ToolReturnPart
  | RetryPromptPart
  | { part_kind: 'user-prompt'; content: string | Array<string | { kind: string; content?: string; metadata?: { annotations?: MessageAnnotations } }> }
  | { part_kind: 'system-prompt' }

/** One persisted model message. This is the agent's own turn history, recorded
 *  under the run: the only place a finished thread's thinking and tool calls
 *  survive, since the chat ledger holds what was said and nothing else. */
/** What one exchange cost, as the provider reported it. Absent on a message
 *  whose source reported none. */
export interface ApiUsage {
  input_tokens?: number
  output_tokens?: number
  cache_read_tokens?: number
  cache_write_tokens?: number
}

/** The chat rows a model message is bound to: for a request, the ones it was
 *  built from, who said them and in their own words; for a response, the ones it
 *  was delivered as. */
interface ApiBound {
  thread_messages: ApiThreadMessage[]
  meta?: { todo_snapshot?: TodoSnapshotEvent; todo_snapshots?: TodoSnapshotEvent[] } | null
}

export type ApiModelMessage =
  | ({ id: string; run_id: string; kind: 'request'; parts: ModelRequestPart[]; timestamp: string | null } & ApiBound)
  | ({
      id: string
      run_id: string
      kind: 'response'
      parts: ModelResponsePart[]
      timestamp: string
      usage?: ApiUsage | null
    } & ApiBound)

export interface ApiMessageSearchHit {
  id: string
  model_id: string | null
  role: 'user' | 'assistant'
  excerpt: string
}

/** An Arcanus keyset page, newest first; `next_cursor` reads on from its last item. */
export interface ApiPage<T> {
  items: T[]
  total: number
  next_cursor: string
  has_more: boolean
}

export interface TextPartDelta {
  part_delta_kind: 'text'
  content_delta: string
  provider_name?: string | null
  provider_details?: { annotations?: MessageAnnotations } | null
}

export interface ThinkingPartDelta {
  part_delta_kind: 'thinking'
  content_delta: string | null
  signature_delta?: string | null
}

export interface ToolCallPartDelta {
  part_delta_kind: 'tool_call'
  tool_name_delta: string | null
  args_delta: string | Record<string, unknown> | null
  tool_call_id: string | null
}

export type ModelResponsePartDelta =
  | TextPartDelta
  | ThinkingPartDelta
  | ToolCallPartDelta

// ---- pydantic-ai stream events --------------------------------------------

export interface PartStartEvent {
  event_kind: 'part_start'
  index: number
  part: ModelResponsePart
  previous_part_kind?: ModelResponsePart['part_kind'] | null
}

export interface PartDeltaEvent {
  event_kind: 'part_delta'
  index: number
  delta: ModelResponsePartDelta
}

export interface PartEndEvent {
  event_kind: 'part_end'
  index: number
  part: ModelResponsePart
  next_part_kind?: ModelResponsePart['part_kind'] | null
}

export interface FinalResultEvent {
  event_kind: 'final_result'
  tool_name: string | null
  tool_call_id: string | null
}

export interface FunctionToolCallEvent {
  event_kind: 'function_tool_call'
  part: ToolCallPart
  args_valid?: boolean | null
}

export interface FunctionToolResultEvent {
  event_kind: 'function_tool_result'
  part: ToolReturnPart | RetryPromptPart
  content?: unknown
}

export interface OutputToolCallEvent {
  event_kind: 'output_tool_call'
  part: ToolCallPart
}

export interface OutputToolResultEvent {
  event_kind: 'output_tool_result'
  part: ToolReturnPart | RetryPromptPart
}

export interface DeferredToolRequestsEvent {
  event_kind: 'deferred_tool_requests'
  requests: unknown
}

export interface DeferredToolResultsEvent {
  event_kind: 'deferred_tool_results'
  results: unknown
}

export interface EnqueuedMessagesEvent {
  event_kind: 'enqueued_messages'
  enqueue_id: string
  messages: Array<
    | (Pick<Extract<ApiModelMessage, { kind: 'request' }>, 'kind' | 'parts' | 'timestamp'> & { metadata?: { attachment_ids?: string[] } | null })
    | Pick<Extract<ApiModelMessage, { kind: 'response' }>, 'kind' | 'parts' | 'timestamp'>
  >
}

// ---- octomate extension events --------------------------------------------

export interface WireSegment {
  type: string
  data: Record<string, unknown> & { annotations?: MessageAnnotations }
}

export interface ResultSegmentEvent {
  event_kind: 'result_segment'
  segment: WireSegment
}

export interface ResultTextDeltaEvent {
  event_kind: 'result_text_delta'
  delta: string
}

export interface TodoSnapshotEvent {
  event_kind: 'todo_snapshot'
  conversation_id: string
  checklist_id: string | null
  items: {
    ref: string | null
    content: string
    status: 'pending' | 'in_progress' | 'completed' | 'blocked'
    active_form: string
    parent_ref: string | null
  }[]
}

export interface MessageSentEvent {
  thread_message_id?: string | null
  event_kind: 'message_sent'
  segments: WireSegment[]
  destination?: Record<string, unknown> | null
}

export interface OAuthAuthorizationEvent {
  event_kind: 'oauth_authorization' | 'oauth_device_authorization'
  connector_id: string
  label: string
  authorization_uri: string
  user_code?: string
}

export interface WireQuestionArgs {
  question: string
  choices?: string[] | null
  hint?: string
  /** several choices may be picked, and the answer lists the picks */
  multi_select?: boolean
  error?: string
}

export interface WireApprovalArgs {
  tool_name: string
  args?: Record<string, unknown>
  title?: string
  description?: string
}

export interface WireDeferredAction {
  id: string
  status: string
  tool_name: string
  tool_call_id: string
  position?: number
}

export interface WireDeferredQuestion extends WireDeferredAction {
  kind: 'question'
  args: WireQuestionArgs
  result?: AskAnswer | null
}

export interface WireDeferredApproval extends WireDeferredAction {
  kind: 'approval'
  args: WireApprovalArgs
  resolved_at?: string | null
}

export interface ActionBatchEvent {
  event_kind: 'action_batch'
  batch_id: string
  response_mode?: 'live' | 'resume' | null
  blocks_run?: boolean | null
  questions: WireDeferredQuestion[]
  approvals: WireDeferredApproval[]
}

// ---- transport events ------------------------------------------------------

export type SubagentConversation = Pick<ApiConversation, 'id' | 'thread_id' | 'agent_tentacle_id' | 'subagent_id' | 'name'> & {
  parent_conversation_id: string
}

export interface SubagentStartedEvent {
  event_kind: 'subagent_started'
  conversation: SubagentConversation | null
  invocation_id: string
  kind: 'commission' | 'whisper' | 'subagent'
  name: string
}

export interface SubagentSettledEvent {
  event_kind: 'subagent_settled'
  conversation: SubagentConversation | null
  invocation_id: string
  status: 'completed' | 'failed' | 'timed_out' | 'cancelled'
  detail?: string | null
  response: string
}

/** Another agent session's words reaching a native run as its prompt. */
export interface AgentMessageEvent {
  event_kind: 'agent_message'
  /** the ledger row the message is on */
  message_id: string
  agent: { id: string; name: string }
  text: string
}

/** A line the harness wrote into a native run in the person's place. */
export interface SystemMessageEvent {
  event_kind: 'system_message'
  /** the ledger row the line is on */
  message_id: string
  text: string
}

export interface RunUsage {
  requests: number
  tool_calls: number
  input_tokens: number
  output_tokens: number
  cache_read_tokens: number
  cache_write_tokens: number
}

/** An agent run beginning, before anything it streams: the thread it reports
 *  into — another than the one asked about when a move carried the turn there.
 *  A kick holds one run or several, one after another. */
export interface RunStartedEvent {
  event_kind: 'run_started'
  external?: boolean
  address: ChannelAddress
  sender?: ApiUserProfile | null
  agent_tentacle_id?: string | null
}

export interface HabitatPreparationEvent {
  event_kind: 'habitat_preparation'
  phase: 'preparing' | 'ready'
}

/** The harness has started executing and can receive an interruption. */
export interface RunReadyEvent {
  event_kind: 'run_ready'
}

export interface RunActivityChangedEvent {
  event_kind: 'run_activity_changed'
  activity: 'working' | 'thinking' | 'using_tools' | 'writing' | 'compacting'
  display_text?: string | null
}

export interface RunEndedEvent {
  external?: boolean
  thread_message_id?: string | null
  event_kind: 'run_ended'
  outcome?: 'completed' | 'failed' | 'cancelled' | 'deferred' | null
}

export interface RunResultEvent {
  event_kind: 'run_result'
  output: string | WireSegment[] | null
  usage: RunUsage
}

export interface RunErrorEvent {
  event_kind: 'run_error'
  message: string
  trace_id?: string | null
}

/** A batch's actions answered, from whichever surface answered them; every
 *  console still showing the batch's cards marks them. */
export interface ActionBatchAnsweredEvent {
  event_kind: 'action_batch_answered'
  batch_id: string
  approvals: Record<string, boolean>
  answers: Record<string, AskAnswer>
}

export interface ActionBatchUpdatedEvent {
  event_kind: 'action_batch_updated'
  batch_id: string
  closed: boolean
  questions: WireDeferredQuestion[]
  approvals: WireDeferredApproval[]
}

/** A kick's first word: the reflex woken, before anything it does. */
export interface ReflexAwakeEvent {
  event_kind: 'reflex_awake'
}

/** A kick's last word, the counterpart of `ReflexAwakeEvent`: the reflex
 *  asleep again, every run and move of the kick over, finished or failed. The
 *  thread's socket carries it last. */
export interface ReflexAsleepEvent {
  event_kind: 'reflex_asleep'
  outcome?: 'completed' | 'failed' | 'cancelled' | 'deferred' | 'handed_off' | null
}

export interface ReflexPhaseChangedEvent {
  event_kind: 'reflex_phase_changed'
  phase: 'preparing' | 'routing' | 'moving' | 'finalizing'
  spell?: 'summon' | 'scheme' | 'teleport' | null
}

/** What a channel adds to an address to show it. `inside` marks a place to
 *  open — pass it back to list what it holds — rather than one to land in;
 *  `barred` says why a thread cannot land in one. */
export interface AddressMetadata {
  name?: string
  inside?: string
  barred?: string
  server?: string
}

export interface ChannelAddress {
  channel_tentacle_id: string
  chat_type: 'dm' | 'group' | 'thread'
  chat_id: string
  user_id: string
  channel_thread_id: string | null
  shared: boolean
  metadata?: AddressMetadata
}

/** Where a streamed turn ended, when a spell carried it to another thread: the
 *  console's own operation, or one the agent cast itself mid-turn. */
export interface GatewayEvent {
  event_kind: 'gateway'
  action: 'teleport' | 'summon' | 'scheme'
  destination: ChannelAddress
  /** The line the move leaves where the conversation was, if any. */
  announcement: string | null
}

export interface ArtifactAvailableEvent {
  event_kind: 'artifact_available'
  message_id: string
  artifact_id: string
}

export type ThreadEvent =
  | { event_kind: 'thread_title_changed'; thread_id: string; title: string | null; updated_at: string }
  | { event_kind: 'thread_status_changed'; thread_id: string; status: ApiThread['status'] }
  | { event_kind: 'thread_project_bound'; thread_id: string; project_id: string; updated_at: string }
  | { event_kind: 'thread_handoff_recorded'; thread_id: string; handoff: ApiHandoff }
  | { event_kind: 'thread_message_recorded'; thread_id: string; message_id: string; updated_at: string }
  | { event_kind: 'thread_command_outcome_recorded'; thread_id: string; receipt_id: string; outcome: CommandOutcome; updated_at: string }

export type WireEvent =
  | ArtifactAvailableEvent
  | ThreadEvent
  | PartStartEvent
  | PartDeltaEvent
  | PartEndEvent
  | FinalResultEvent
  | FunctionToolCallEvent
  | FunctionToolResultEvent
  | OutputToolCallEvent
  | OutputToolResultEvent
  | DeferredToolRequestsEvent
  | DeferredToolResultsEvent
  | EnqueuedMessagesEvent
  | ResultSegmentEvent
  | ResultTextDeltaEvent
  | TodoSnapshotEvent
  | MessageSentEvent
  | OAuthAuthorizationEvent
  | ActionBatchEvent
  | ActionBatchAnsweredEvent
  | ActionBatchUpdatedEvent
  | SubagentStartedEvent
  | SubagentSettledEvent
  | AgentMessageEvent
  | SystemMessageEvent
  | RunStartedEvent
  | RunReadyEvent
  | HabitatPreparationEvent
  | RunActivityChangedEvent
  | RunEndedEvent
  | RunResultEvent
  | RunErrorEvent
  | GatewayEvent
  | ReflexAwakeEvent
  | ReflexPhaseChangedEvent
  | ReflexAsleepEvent

/** A command's saved outcome. During a live run its feedback streams before
 *  command_outcome, so that terminal event must not display it again. */
export type CommandOutcome =
  | { status: 'completed'; segments: WireSegment[] }
  | { status: 'unsupported' | 'unknown' | 'stale' | 'busy' | 'unavailable' | 'failed'; message: string }

export interface CommandOutcomeEvent {
  event_kind: 'command_outcome'
  outcome: CommandOutcome
}

/** What a command's stream carries: the channel's run events, then its outcome. */
export type CommandStreamEvent = WireEvent | CommandOutcomeEvent

// ---- REST payloads ---------------------------------------------------------

export interface ApiChannelInfo {
  id: string
  kind: string // tentacle class name — SlackTentacle, …
}

export interface ApiRoute {
  id: string // opaque — model names may embed ':', never split this
  agent: string
  model: string | null
}

/** One model an agent can be routed to, with its model description.
 *  `efforts` empty means the route takes no effort levels — not that it takes
 *  every one of them. `default_effort` is what a run with no effort set runs
 *  at, null when the runtime decides and does not say. */
export interface ApiAgentRoute {
  agent_id: string
  model: string
  meta: {
    description: string
    efforts: EffortStep[]
    default_effort: EffortStep | null
  }
}

export interface ApiProviderInfo {
  name: string
  agent_id?: string
  display_name?: string
  type: string
  api_format: 'openai-responses' | 'responses' | 'openai-chat' | 'chat' | 'anthropic-messages' | 'gemini-generate-content' | 'converse' | null
  source: 'operator' | 'personal'
  description?: string | null
  auth_type: 'api_key' | 'oauth' | 'subscription' | null
  base_url: string | null
}

export interface ApiAgentChoice {
  model?: string
  permission_mode?: string
  efforts?: Record<string, string>
  provider?: string
  habitat: { name: string; mode: 'native' | 'workspace' | 'hosted' }
}

export interface ApiUnavailableChoice extends ApiAgentChoice {
  reason: string
}

export interface ApiAgentOptions {
  default: ApiAgentChoice
  catalogs: {
    choices: ApiAgentChoice[]
    unavailable: ApiUnavailableChoice[]
    default_model: string | null
    routes: ApiAgentRoute[]
  }[]
  agent_provider?: string
  model_providers?: string[]
}

export interface ApiUserPreferences {
  agent?: string
  agent_order?: string[]
  agents?: Record<string, Partial<ApiAgentChoice> & Record<string, unknown>>
  [key: string]: unknown
}

/** One registered agent, as the Agents page reads it. `/agents/routes` answers the
 *  composer's narrower question and keeps only the entry agent's default; this
 *  keeps every model, and adds what no route id carries. */
export interface ApiAgentInfo {
  id: string
  icon_url?: string | null
  description: string
  gateway: boolean
  default_model: string | null
  permission_modes: ApiPermissionMode[]
  default_permission_mode: string | null
  routes: ApiAgentRoute[]
  /** live runs this instance is driving on the agent's runtime */
  driven_sessions: number
  /** native transcript streams attached to it — read, not driven */
  native_sessions: number
}

export type McpAuthKind = 'none' | 'bearer' | 'oauth'
export type OAuthFlowKind = 'device' | 'authorization_code'

/** OAuthStartResult, returned only to the user starting authorization. */
export type ApiMcpAuthorization = { operation_id: string; expires_at: string } & (
  | { authorization_uri: string }
  | { verification_uri: string; verification_uri_complete: string | null; user_code: string; interval_seconds: number }
)

/** McpAuthorizationResult from the confirmation endpoint. */
export type ApiMcpAuthorizationResult =
  | { status: 'active' | 'invalid' | null }
  | { status: 'pending_browser' }
  | { status: 'pending_device'; retry_after_seconds: number }

export interface ApiMcpCatalogSummary {
  mcp_id: string
  status: 'not_refreshed' | 'incomplete' | 'success' | 'partial_failure' | 'failure'
  available: boolean
  profiles: {
    mode: 'auto' | 'legacy'
    mcp_app: boolean
    available: boolean
    revision: string | null
    refreshed_at: string | null
    last_refresh: ({ attempted_at: string; completed_at: string } & (
      | { status: 'success' }
      | { status: 'failure'; error: string }
    )) | null
  }[]
}

/** One MCP server this user installed (`GET /api/mcp`). */
export interface ApiMcp {
  id: string
  name: string
  namespace: string
  url: string
  instructions: string
  /** the configured tentacle supplying it and its auth, or null for a plain endpoint */
  tentacle_id: string | null
  enabled: boolean
  auth_kind: McpAuthKind
  created_at: string
  updated_at: string
}

/** McpInstallRequest: a custom endpoint or a configured tentacle. */
export type McpInstallBody = Pick<ApiMcp, 'name' | 'namespace' | 'url'> & (
  | { auth: { kind: 'none' | 'oauth' } | { kind: 'bearer'; token: string }; tentacle_id?: never }
  | { tentacle_id: string; auth?: never }
)

/** A configured tentacle that can supply an MCP (`GET /api/mcp/tentacles`). */
export interface ApiMcpTentacle {
  id: string
  name: string
  url: string
  auth_kind: McpAuthKind
}

/** One channel identity bound to an account. */
export interface ApiUserProfile {
  id: string
  channel_tentacle_id: string
  channel_user_id: string
  name: string
  nickname: string | null
  gender: string | null
  age: number | null
  title: string | null
  user_id: string | null
}

/** McpServerSummary from octomate/schemas/mcp.py. */
export interface ApiMcpServerSummary {
  id: string
  namespace: string
  name: string
  enabled: boolean
  auth_kind: McpAuthKind
  oauth: {
    flows: OAuthFlowKind[]
    status: ApiMcpAuthorizationResult['status']
  } | null
}

/** `GET /api/system/profile` — who the console is signed in as, where else
 *  they are, and what they have connected. */
export interface ApiProfileInfo {
  user: ApiUser
  profiles: ApiUserProfile[]
  mcps: ApiMcpServerSummary[]
}

/*
 * The REST reads are the backend transmuters themselves (octomate/schemas/),
 * not a console-shaped copy — so these mirror the rows field for field. One
 * relation never arrives: a thread's `messages` are their own request. A run's
 * model messages do arrive, under the run and only there — they are where a
 * finished thread's thinking and tool calls are.
 */

/** One handoff: the point an agent-model route took the thread over. */
export interface ApiHandoff {
  id: string
  thread_id: string
  source_agent_tentacle_id: string | null
  to_agent_tentacle_id: string
  to_model: string | null
  reason: string
  hint: string
  brief: string
  /** the conversation this handed the thread to — the session it opened, or
   *  re-claimed when that agent already had one in the thread */
  target_conversation_id: string | null
  source_conversation_id: string | null
  created_at: string
}

export interface ApiThread {
  owner_id?: string | null
  nested_session_count?: number
  /** Derived from an explicit handoff or the thread’s own conversation. */
  active_agent_tentacle_id?: string | null
  active_model?: string | null
  /** thread row id (uuid) — the read key for every /threads/{id} read */
  id: string
  kind: 'dm' | 'group' | 'thread' | 'native_thread'
  chat_type: string
  /** the chat as its channel names it; for a native session, its session id */
  chat_id: string
  channel_tentacle_id: string
  /** the platform's own thread id; for trunkline threads, the directive key */
  channel_thread_id: string | null
  /** what the thread goes by: the runtime's own name for the session, else the
   *  line the thread opened with. Null until anything has been said in it */
  title: string | null
  /** Primary project; the complete selection is read from /threads/{id}/projects. */
  project_id: string | null
  /** Whether this thread uses persistent Git worktrees for its selected projects. */
  worktree?: boolean
  status: 'active' | 'archived'
  created_at: string
  updated_at: string
  /** oldest first — the last one owns the thread */
  handoffs: ApiHandoff[]
}

export interface ApiUserProfile {
  id: string
  channel_tentacle_id: string
  channel_user_id: string
  name: string
  nickname: string | null
}

export type ApiThreadMessage = {
  id: string
  thread_id: string
  platform_message_id: string | null
  reply_id: string
  /** when it happened, and what the ledger orders on */
  happened_at: string
  direction: 'inbound' | 'outbound'
  actor_kind: 'human' | 'agent' | 'bot' | 'system'
  agent_tentacle_id: string | null
  sender: ApiUserProfile | null
  segments: WireSegment[]
  message_text: string | null
  created_at: string
} & (
  | { kind: 'message' }
  | { kind: 'command'; outcome: CommandOutcome | null }
  | { kind: 'artifact'; artifact_id: string }
)

/** One recorded run. `kind` tells an Octomate-driven run from one rebuilt out
 *  of an external runtime's transcript. */
export interface ApiAgentRun {
  id: string
  kind: 'octomate' | 'external'
  conversation_id: string
  name: string | null
  model_name: string | null
  /** context capacity reported by this run's harness; null when unknown */
  context_window?: number | null
  /** context occupancy reported by the harness or copied from its last request */
  context_used?: number | null
  permission_mode: string | null
  /** the directory this run ran in; null when its source reported none */
  cwd: string | null
  parent_run_id: string | null
  parent_tool_call_id: string | null
  started_at: string | null
  native_session_id?: string | null
  /** where an external run's transcript ended; null while the run is open */
  end_offset?: number | null
}

/** One lightweight agent-run brief from `/threads/{id}/runs/briefs`. */
export interface ApiAgentRunBrief {
  run_id: string
  conversation_id: string
  uid: string
  prompt: string
  reply: string
  timestamp: string | null
}

export interface ApiConversation {
  id: string
  external_id: string | null
  thread_id: string
  agent_tentacle_id: string
  /** "" for the agent's own conversation; a subagent's identity otherwise */
  subagent_id: string
  parent_conversation_id: string | null
  name: string | null
  status: string
  model?: string | null
  /** the agent's own approval vocabulary — `agent_tentacle_id` says which;
   *  null is nothing declared, and the agent's configured default decides */
  permission_mode: string | null
  /** the level its runs ask for; null is nothing declared, and the runtime's
   *  own default decides */
  effort: EffortStep | null
  allowed_tools: string[]
  /** oldest first, by start time */
  runs: ApiAgentRun[]
}

/** Owner-facing project metadata returned by `/api/projects` (`ProjectInfo`). */
export interface ApiProjectInfo {
  id: string
  volume_id: string
  name: string
  description: string | null
  /** false when archived; its volume and existing thread bindings are retained */
  enabled: boolean
}

/** A project read from `/threads/{id}/projects`,
 *  which includes the resolved host volume `root`. */
export interface ApiProject extends Omit<ApiProjectInfo, 'volume_id'> {
  volume_id?: string
  root: string
}

/** A selectable project in the new-thread flow — paged or created via `/api/projects`,
 *  or seeded from a thread's `/projects` (which carries `root`). */
export type SelectedProject = Omit<ApiProject, 'root'> & { root?: string }

export interface ProjectCreateBody {
  name: string
  description?: string | null
}

export interface ProjectUpdateBody {
  name?: string
  description?: string | null
  enabled?: boolean
}

/** Pending actions and past approval decisions share the live event shapes. */
export interface ApiDeferredBatch {
  id: string
  conversation_id: string
  agent_tentacle_id: string
  status: string
  questions: WireDeferredQuestion[]
  approvals: WireDeferredApproval[]
  created_at: string
}

/**
 * GET /agents/permissions — each registered agent's approval vocabulary, in the
 * order a picker steps through it, keyed by agent tentacle id. The vocabularies
 * do not overlap: a posture only means something under the agent that reads it,
 * and an agent absent here is one the console cannot switch — either it answers
 * to no posture, or it is a runtime Octomate tails rather than drives.
 */
export interface ApiPermissionMode {
  value: string
  name: string
  description: string | null
}

export interface ApiAgentPostures {
  modes: ApiPermissionMode[]
  /** what a conversation declaring nothing of its own runs under, which is what
   *  a null `permission_mode` means rather than "no posture" */
  default: string
}

export type ApiPermissionModes = Record<string, ApiAgentPostures>

export interface DirectiveBody {
  reviews?: CommentNote[]
  attachment_ids?: string[]
  reply?: { id: string; content: string }
  text: string
  /** Native effort selection for the first run; omission leaves the runtime default. */
  effort?: string
  message_id?: string
  model?: string
  /** Owned project IDs, primary first; bound on the first directive only. */
  projects?: string[]
  /** On creation, prepare persistent Git worktree checkouts for the selected projects. */
  worktree?: boolean
  /** a posture from /agents/permissions, in the picked agent's own vocabulary —
   *  how a thread with no row yet gets one; an owned thread's is PATCHed */
  permission_mode?: string
}

export interface ApiFile {
  id: string
  thumbnail_id: string | null
  name: string
  media_type: string
  size: number
  created_at: string
}

export interface BatchResponseBody {
  /** a question's text, or a multi-select question's picks */
  answers?: Record<string, string | string[]>
  approvals?: Record<string, boolean>
  allow_session?: boolean
}

export interface OperationAvailability {
  /** suggested addresses; a browsed one is submitted the same way */
  destinations: ChannelAddress[]
  /** this conversation, when Summon may hand it over in place */
  here: ChannelAddress | null
  /** what the op can run on each connected channel, keyed by its id: the other
   *  agents for Summon, this conversation's own for Teleport */
  routes: Record<string, ApiAgentRoute[]>
  reason: string | null
}

export interface ThreadOperations {
  /** the surface this conversation is on; its `shared` against a destination's warns of exposure */
  source: ChannelAddress | null
  teleport: OperationAvailability
  summon: OperationAvailability
  /** connected channels where no conversation can land, with why */
  barred: Record<string, string>
}

export interface TeleportBody {
  destination: ChannelAddress
  hint: string
  /** sent to the Trunkline thread the move lands in, as your next message */
  prompt?: string
}

/** Summon hands this conversation to another agent where it is. */
export interface SummonBody {
  agent_id: string
  model: string
  brief: string
  hint: string
  effort?: EffortStep | null
}

export type GatewayRequest =
  | { action: 'teleport'; body: TeleportBody }
  | { action: 'summon'; body: SummonBody }

/** One command an agent's runtime offers (`CommandDescriptor`). */
export interface ApiCommandDescriptor {
  /** opaque; what an execution names, never shown */
  id: string
  name: string
  description: string
  /** the runtime's own free-form hint for the argument, when it gives one */
  argument_hint: string | null
  requires_conversation: boolean
  unavailable_reason: string | null
  /** Whether the reason describes missing context or unimplemented runtime support. */
  unavailable_kind?: 'context' | 'unsupported'
  accepts_attachments: boolean | null
}

/** An agent's commands in one context, and how discovering them went. */
export interface ApiCommandCatalog {
  descriptors: ApiCommandDescriptor[]
  status: 'ready' | 'loading' | 'unsupported' | 'unavailable' | 'failed'
  /** why there is no catalog, when there is none */
  message: string | null
  limitations: string[]
}

/** Who a command is for: the agent, the surface it answers on, and the
 *  conversation it runs in. */
export interface CommandContextBody {
  agent_id: string
  address: ChannelAddress
  conversation_id?: string | null
  model?: string | null
  permission_mode?: string | null
}

export interface CommandExecuteBody extends CommandContextBody {
  command_id: string
  /** names this delivery; a retry reuses it */
  delivery_id: string
  /** raw, passed to the runtime as typed */
  arguments: string
}
