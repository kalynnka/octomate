/**
 * Real octomate endpoints under /api. The dev server proxies /api
 * and /oauth to the FastAPI instance at 127.0.0.1:8000 (see vite.config.ts) so
 * requests stay same-origin — the backend ships no CORS middleware. In
 * production the console is mounted on that same app, so the paths hold as-is.
 *
 * Every request goes through `apiFetch`: the reads are private to the signed-in
 * account, and the writes must carry the same-origin header (see lib/api/auth).
 */
import { queryOptions, skipToken } from '@tanstack/react-query'
import { queryClient } from '../queryClient'
import { apiFetch, fetchMe, refuse, type ApiRequest } from './auth'
import type {
  ApiFile,
  ApiAgentChoice,
  ApiAgentInfo,
  ApiAgentOptions,
  ApiChannelInfo,
  ApiCommandCatalog,
  ApiConversation,
  ApiDeferredBatch,
  ApiMcp,
  ApiMcpAuthorization,
  ApiMcpAuthorizationResult,
  ApiMcpCatalogSummary,
  ApiMcpTentacle,
  ApiMessageSearchHit,
  ApiModelMessage,
  ApiPage,
  ApiPermissionModes,
  ApiProfileInfo,
  ApiProviderInfo,
  ApiProject,
  ApiProjectInfo,
  ApiRoute,
  ApiAgentRunBrief,
  ApiThread,
  ApiThreadMessage,
  ApiUsage,
  ApiUserPreferences,
  BatchResponseBody,
  ChannelAddress,
  CommandContextBody,
  CommandExecuteBody,
  CommandOutcomeEvent,
  DirectiveBody,
  GatewayRequest,
  ThreadOperations,
  McpInstallBody,
  OAuthFlowKind,
  ProjectCreateBody,
  ProjectUpdateBody,
  WireEvent,
} from './events'
import type { EffortStep } from './types'

export interface HealthState {
  ok: boolean
  /** false when the gateway could not be reached at all */
  reachable: boolean
}

export async function fetchHealth(): Promise<HealthState> {
  try {
    const res = await apiFetch('/api/system/health')
    // The dev proxy answers 5xx itself when the gateway is down.
    if (res.status >= 500) return { ok: false, reachable: false }
    if (!res.ok) return { ok: false, reachable: true }
    const body = (await res.json()) as { ok?: boolean }
    return { ok: body.ok === true, reachable: true }
  } catch {
    return { ok: false, reachable: false }
  }
}

async function getJson<T>(path: string, signal?: AbortSignal): Promise<T> {
  const res = await apiFetch(path, { signal })
  if (!res.ok) throw new Error(`GET ${path} → ${res.status}`)
  return (await res.json()) as T
}

export const uploadLimitsQuery = queryOptions({
  queryKey: ['upload-limits'],
  queryFn: () => getJson<{ max_files_per_message: number; max_file_size: number }>('/api/files/limits'),
  staleTime: 60_000,
  retry: false,
})

export const fileQuery = (id: string) => queryOptions({
  queryKey: ['file', id],
  queryFn: () => getJson<ApiFile>(`/api/files/${encodeURIComponent(id)}`),
  staleTime: Infinity,
})

export const attachmentTextQuery = (url: string | undefined) => queryOptions({
  queryKey: ['attachment-text', url],
  retry: false,
  queryFn: url === undefined ? skipToken : async ({ signal }) => {
    // Let synchronous unmounts cancel the preview before starting a download.
    await Promise.resolve()
    signal.throwIfAborted()
    const response = await apiFetch(url, { signal, cache: 'no-store' })
    if (!response.ok) return refuse(response)
    return response.text()
  },
})

export async function uploadFile(file: File, signal: AbortSignal, thumbnail: Blob | null): Promise<ApiFile> {
  const form = new FormData()
  form.append('file', file)
  if (thumbnail) form.append('thumbnail', thumbnail, 'thumbnail.webp')
  const response = await apiFetch('/api/files', { method: 'POST', form, signal })
  if (!response.ok) return refuse(response)
  const stored = await response.json() as ApiFile
  queryClient.setQueryData(fileQuery(stored.id).queryKey, stored)
  return stored
}

export function fetchChannels(): Promise<ApiChannelInfo[]> {
  return getJson<ApiChannelInfo[]>('/api/system/channels')
}

export function fetchRoutes(): Promise<ApiRoute[]> {
  return getJson<ApiRoute[]>('/api/agents/routes')
}

/** The projects a new thread can be filed under — enabled ones only. */
export function fetchProjects(cursor?: string, query = ''): Promise<ApiPage<ApiProjectInfo>> {
  return fetchManagedProjects({ enabled: true, cursor, query })
}

/** Allocate a new owner-scoped project backed by an empty persistent volume. */
export async function createProject(body: ProjectCreateBody): Promise<ApiProjectInfo> {
  const res = await apiFetch('/api/projects', { method: 'POST', json: body })
  if (!res.ok) return refuse(res)
  return (await res.json()) as ApiProjectInfo
}

/** Page owner-scoped projects for management, optionally filtered by enabled state. */
export function fetchManagedProjects(options: {
  cursor?: string
  limit?: number
  enabled?: boolean
  query?: string
} = {}): Promise<ApiPage<ApiProjectInfo>> {
  const params = new URLSearchParams()
  if (options.cursor) params.set('cursor', options.cursor)
  if (options.limit !== undefined) params.set('limit', String(options.limit))
  if (options.enabled !== undefined) params.set('enabled', String(options.enabled))
  if (options.query) params.set('query', options.query)
  const suffix = params.size ? `?${params}` : ''
  return getJson<ApiPage<ApiProjectInfo>>(`/api/projects${suffix}`)
}

/** Update a project's metadata or archive/restore it (`enabled`), retaining files. */
export async function updateProject(id: string, body: ProjectUpdateBody): Promise<ApiProjectInfo> {
  const res = await apiFetch(`/api/projects/${encodeURIComponent(id)}`, { method: 'PATCH', json: body })
  if (!res.ok) return refuse(res)
  return (await res.json()) as ApiProjectInfo
}

export async function archiveProjectThreads(id: string): Promise<void> {
  const res = await apiFetch(`/api/projects/${encodeURIComponent(id)}/archive-threads`, { method: 'POST' })
  if (!res.ok) return refuse(res)
}

export async function updateThreadStatus({ threadId, status }: { threadId: string; status: ApiThread['status'] }): Promise<void> {
  const res = await apiFetch(`/api/threads/${encodeURIComponent(threadId)}/status`, { method: 'PATCH', json: { status } })
  if (!res.ok) return refuse(res)
}

/** Permanently delete an archived project, its volume row, and managed files. */
export async function deleteProject(id: string): Promise<void> {
  const res = await apiFetch(`/api/projects/${encodeURIComponent(id)}`, { method: 'DELETE' })
  if (!res.ok) return refuse(res)
}

/** Each registered agent's approval vocabulary, in cycling order. */
export function fetchPermissionModes(): Promise<ApiPermissionModes> {
  return getJson<ApiPermissionModes>('/api/agents/permissions')
}

/** Every registered agent with its whole catalog — the Agents page's read. */
export function fetchAgents(): Promise<ApiAgentInfo[]> {
  return getJson<ApiAgentInfo[]>('/api/agents')
}

export function fetchAgentOptions() {
  return getJson<Record<string, ApiAgentOptions>>('/api/agents/options')
}

const preferencesPath = '/api/system/profile/preferences'

async function fetchPreferences(): Promise<ApiUserPreferences> {
  const response = await apiFetch(preferencesPath)
  if (!response.ok) return refuse(response)
  return response.json()
}

export const preferencesQuery = queryOptions({
  queryKey: ['profile-preferences'],
  queryFn: fetchPreferences,
  retryOnMount: false,
  staleTime: 60_000,
  retry: false,
})

export function agentOrder(available: string[], preferences?: ApiUserPreferences) {
  const first = preferences?.agent ?? available[0]
  const saved = Array.isArray(preferences?.agent_order) ? preferences.agent_order : []
  return [...new Set([first, ...saved, ...available])].filter(id => available.includes(id))
}

export type AgentUpdate = { id: string; changes: Partial<ApiAgentChoice> | null }

export async function saveAgentPreferences(update: { agent: string | null; order?: string[] } | AgentUpdate) {
  // PUT replaces the entire document. Merge the edited fields into a fresh copy.
  const preferences = await fetchPreferences()
  if ('agent' in update) {
    if (update.agent === null) delete preferences.agent
    else preferences.agent = update.agent
    if (update.order) preferences.agent_order = update.order
    else delete preferences.agent_order
  } else {
    const { id, changes } = update
    const agents = preferences.agents ?? {}
    const next = changes ? { ...agents[id], ...changes } : {}
    for (const key of Object.keys(next) as (keyof ApiAgentChoice)[]) {
      if (next[key] === undefined) delete next[key]
    }
    if (Object.keys(next).length) agents[id] = next
    else delete agents[id]
    if (Object.keys(agents).length) preferences.agents = agents
    else delete preferences.agents
  }
  const response = await apiFetch(preferencesPath, { method: 'PUT', json: preferences })
  if (!response.ok) return refuse(response)
  await queryClient.cancelQueries(preferencesQuery)
  queryClient.setQueryData(preferencesQuery.queryKey, preferences)
  if ('id' in update) {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ['agents'] }),
      queryClient.invalidateQueries({ queryKey: ['routes'] }),
    ])
  }
}

export function fetchProviders() {
  return getJson<ApiProviderInfo[]>('/api/agents/providers')
}

/** This account's identity, channel profiles and OAuth MCP authorizations. */
export function fetchProfile(): Promise<ApiProfileInfo> {
  return getJson<ApiProfileInfo>('/api/system/profile')
}

export type TelemetryMode = 'off' | 'logfire' | 'otlp'

export interface ApiTelemetryInstrument {
  pydantic_ai: boolean
  httpx: boolean
  sqlalchemy: boolean
}

export interface ApiTelemetrySettings {
  mode: TelemetryMode
  service_name: string
  environment: string
  base_url: string | null
  otlp_endpoint: string | null
  has_logfire_token: boolean
  has_otlp_headers: boolean
  instrument: ApiTelemetryInstrument
  restart_required: boolean
}

export interface ApiTelemetryUpdate {
  mode: TelemetryMode
  service_name: string
  environment: string
  base_url: string | null
  otlp_endpoint: string | null
  logfire_token?: string | null
  clear_logfire_token?: boolean
  otlp_headers?: string | null
  clear_otlp_headers?: boolean
  instrument: ApiTelemetryInstrument
}

export function fetchTelemetrySettings(): Promise<ApiTelemetrySettings> {
  return getJson<ApiTelemetrySettings>('/api/desktop/telemetry')
}

export async function saveTelemetrySettings(body: ApiTelemetryUpdate): Promise<ApiTelemetrySettings> {
  const res = await apiFetch('/api/desktop/telemetry', { method: 'PUT', json: body })
  if (!res.ok) return refuse(res)
  return (await res.json()) as ApiTelemetrySettings
}

/** The MCP servers this account installed, enabled and disabled alike. */
export function fetchMcpServers(): Promise<ApiMcp[]> {
  return getJson<ApiMcp[]>('/api/mcp')
}

/** The configured tentacles that can supply an MCP, with their auth kind. */
export function fetchMcpTentacles(): Promise<ApiMcpTentacle[]> {
  return getJson<ApiMcpTentacle[]>('/api/mcp/tentacles')
}

export function fetchMcpCatalog(id: string): Promise<ApiMcpCatalogSummary> {
  return getJson<ApiMcpCatalogSummary>(`/api/mcp/${encodeURIComponent(id)}/catalog`)
}

export async function refreshMcpCatalog(id: string): Promise<ApiMcpCatalogSummary> {
  const res = await apiFetch(`/api/mcp/${encodeURIComponent(id)}/catalog/refresh`, { method: 'POST' })
  if (!res.ok) return refuse(res)
  return (await res.json()) as ApiMcpCatalogSummary
}

export async function installMcp(body: McpInstallBody): Promise<ApiMcp> {
  const res = await apiFetch('/api/mcp', { method: 'POST', json: body })
  if (!res.ok) return refuse(res)
  return (await res.json()) as ApiMcp
}

export async function renameMcpNamespace(id: string, namespace: string): Promise<ApiMcp> {
  const res = await apiFetch(`/api/mcp/${encodeURIComponent(id)}/namespace`, { method: 'PATCH', json: { namespace } })
  if (!res.ok) return refuse(res)
  return (await res.json()) as ApiMcp
}

export async function uninstallMcp(id: string): Promise<void> {
  const res = await apiFetch(`/api/mcp/${encodeURIComponent(id)}`, { method: 'DELETE' })
  if (!res.ok) return refuse(res)
}

export async function connectMcp(id: string, flow: OAuthFlowKind): Promise<ApiMcpAuthorization> {
  const res = await apiFetch(`/api/mcp/${encodeURIComponent(id)}/connect?flow=${flow}`, { method: 'POST' })
  if (!res.ok) return refuse(res)
  return (await res.json()) as ApiMcpAuthorization
}

export function fetchMcpAuthorization(id: string): Promise<ApiMcpAuthorization | null> {
  return getJson<ApiMcpAuthorization | null>(`/api/mcp/${encodeURIComponent(id)}/authorization`)
}

export async function cancelMcpAuthorization(id: string): Promise<void> {
  const res = await apiFetch(`/api/mcp/${encodeURIComponent(id)}/authorization`, { method: 'DELETE' })
  if (!res.ok) return refuse(res)
}

export async function confirmMcp(id: string): Promise<ApiMcpAuthorizationResult> {
  const res = await apiFetch(`/api/mcp/${encodeURIComponent(id)}/confirm`, { method: 'POST' })
  if (!res.ok) return refuse(res)
  return (await res.json()) as ApiMcpAuthorizationResult
}

export async function enableMcp(id: string): Promise<ApiMcp> {
  const res = await apiFetch(`/api/mcp/${encodeURIComponent(id)}/enable`, { method: 'POST' })
  if (!res.ok) return refuse(res)
  return (await res.json()) as ApiMcp
}

/**
 * Switch one conversation's approval posture, answering with the row as it now
 * stands. The relay refuses a posture from another provider's vocabulary (422),
 * so a wrong-agent mode fails here rather than at the next run.
 */
export async function patchPermissionMode(
  conversationId: string,
  mode: string | null,
): Promise<ApiConversation> {
  const path = `/api/threads/conversations/${encodeURIComponent(conversationId)}/permission-mode`
  const res = await apiFetch(path, { method: 'PATCH', json: { permission_mode: mode } })
  if (!res.ok) throw new Error(`PATCH ${path} → ${res.status}`)
  return (await res.json()) as ApiConversation
}

const THREAD_PAGE_SIZE = 25
const THREAD_UUID = /^(?:[a-f0-9]{32}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})$/i

export interface ThreadPageFilters {
  query: string
  archived: boolean
  agents: string[]
  channels: string[]
  projectIds: string[]
  searchProjectIds?: string[]
  limit?: number
}

function threadSearch(query: string, projectIds: string[]) {
  const text = { contains: query }
  const missing = { is_null: true }
  const driven = { ne: 'native_thread' }
  const term = query.toLowerCase()
  return [
    { title: text },
    { title: missing, channel_thread_id: text },
    { title: missing, channel_thread_id: missing, chat_id: text },
    { active_agent_tentacle_id: text },
    { kind: driven, channel_tentacle_id: text },
    ...('web'.includes(term) ? [{ kind: driven, channel_tentacle_id: { eq: 'trunkline' } }] : []),
    ...('uploads'.includes(term) || 'native'.includes(term) ? [{ kind: { eq: 'native_thread' } }] : []),
    ...('recent'.includes(term) ? [{ kind: driven, project_id: missing }] : []),
    ...(projectIds.length ? [{ project_id: { in: projectIds } }] : []),
  ]
}

export function fetchThreadPage(
  filters: ThreadPageFilters | { address: ChannelAddress }, cursor = '', signal?: AbortSignal,
): Promise<ApiPage<ApiThread>> {
  const params = new URLSearchParams()
  if (cursor) {
    params.set('cursor', cursor)
  } else if ('address' in filters) {
    const { channel_tentacle_id, chat_type, chat_id, channel_thread_id } = filters.address
    params.set('limit', '1')
    params.set('parent_thread_id', JSON.stringify({ is_null: true }))
    params.set('channel_tentacle_id', JSON.stringify({ eq: channel_tentacle_id }))
    params.set('chat_type', JSON.stringify({ eq: chat_type }))
    params.set('chat_id', JSON.stringify({ eq: chat_id }))
    params.set('channel_thread_id', JSON.stringify(channel_thread_id === null ? { is_null: true } : { eq: channel_thread_id }))
  } else {
    params.set('limit', String(filters.limit ?? THREAD_PAGE_SIZE))
    params.append('order_by', '-updated_at')
    params.append('order_by', '-id')
    params.set('parent_thread_id', JSON.stringify({ is_null: true }))
    params.set('status', JSON.stringify({ eq: filters.archived ? 'archived' : 'active' }))
    if (THREAD_UUID.test(filters.query)) params.set('id', JSON.stringify({ eq: filters.query }))
    else if (filters.query) params.set('or', JSON.stringify(threadSearch(filters.query, filters.searchProjectIds ?? [])))
    if (filters.projectIds.length) params.set('project_id', JSON.stringify({ in: filters.projectIds }))
    if (filters.agents.length) params.set('active_agent_tentacle_id', JSON.stringify({ in: filters.agents }))
    if (filters.channels.length) {
      params.set('kind', JSON.stringify({ ne: 'native_thread' }))
      params.set('channel_tentacle_id', JSON.stringify({ in: filters.channels }))
    }
  }
  return getJson(`/api/threads?${params}`, signal)
}

export const fetchRecentThreads = () => fetchThreadPage({ query: '', archived: false, agents: [], channels: [], projectIds: [] })

/** Share only the in-flight read between navigation and the sidebar. The live
 *  subscription replaces the sidebar query without cancelling navigation. */
export function fetchOpeningThreads() {
  return queryClient.fetchQuery({
    queryKey: ['opening-threads'],
    queryFn: fetchRecentThreads,
    gcTime: 0,
    networkMode: 'always',
  })
}

/**
 * One read under a thread. Every /threads/{id} sub-resource 404s together —
 * an id the relay does not know is not an empty ledger — so a missing thread
 * comes back as null once, here, rather than four times at the call sites.
 */
async function threadRead<T>(id: string, suffix: string, request: ApiRequest = {}): Promise<T | null> {
  const path = `/api/threads/${encodeURIComponent(id)}${suffix}`
  const res = await apiFetch(path, request)
  if (res.status === 404) return null
  if (!res.ok) throw new Error(`${request.method ?? 'GET'} ${path} → ${res.status}`)
  return (await res.json()) as T
}

export const fetchThread = (id: string) => threadRead<ApiThread>(id, '')

export function fetchThreadDetail(id: string, conversationId?: string) {
  const params = messageParams(undefined, MESSAGE_PAGE_SIZE)
  if (conversationId) params.set('conversation_id', conversationId)
  return threadRead<{
    thread: ApiThread
    conversations: ApiConversation[]
    projects: ApiProject[]
    batches: ApiDeferredBatch[]
    usage: ApiUsage
    model: ApiPage<ApiModelMessage>
    unbound: ApiPage<ApiThreadMessage> | null
  }>(id, `/detail?${params}`)
}

export async function searchTimeline(id: string, conversationId: string | undefined, query: string, before: string, cursor: string, signal: AbortSignal) {
  const page = await threadRead<ApiPage<ApiMessageSearchHit>>(id, '/messages/search', {
    method: 'POST', json: { conversation_id: conversationId, query, before, cursor }, signal,
  })
  if (!page) throw new Error('This conversation is no longer available.')
  return page
}

const MESSAGE_PAGE_SIZE = 40

export type ForwardPosition = { after: string } | { from: string }
type MessagePosition = string | ForwardPosition | { through: string }

/** A cursor already carries its filters and ordering. Only a new catch-up read starts at +id. */
function messageParams(position: MessagePosition | undefined, limit: number, unbound = false) {
  const params = new URLSearchParams(unbound ? { unbound: 'true' } : {})
  if (typeof position === 'string') params.set('cursor', position)
  else if (position && 'through' in position) params.set('id', JSON.stringify({ le: position.through }))
  else if (position) {
    params.set('id', JSON.stringify('from' in position ? { ge: position.from } : { gt: position.after }))
    params.set('order_by', '+id')
  }
  params.set('limit', String(limit))
  return params
}

/** Model messages with the chat rows bound to them, optionally scoped to one conversation. */
export const modelMessagePage = (id: string, position?: MessagePosition, conversationId?: string, limit = MESSAGE_PAGE_SIZE) => {
  const params = messageParams(position, limit)
  return queryOptions({
    queryKey: ['model-messages', id, conversationId, position, limit],
    queryFn: () => threadRead<ApiPage<ApiModelMessage>>(
      id,
      `/conversations${conversationId === undefined ? '' : `/${encodeURIComponent(conversationId)}`}/messages?${params}`,
    ),
  })
}

/** The thread's chat rows no model message carries, including notices and chat room talk. */
export const fetchThreadUnbound = (id: string, position?: MessagePosition, limit = MESSAGE_PAGE_SIZE) => {
  const params = messageParams(position, limit, true)
  return threadRead<ApiPage<ApiThreadMessage>>(id, `/messages?${params}`)
}

/** What the thread's own conversations spent, summed by the relay — the pages
 *  in hand are never the whole thread. */
export const fetchThreadUsage = (id: string, conversationId?: string) => threadRead<ApiUsage>(
  id,
  `${conversationId === undefined ? '' : `/conversations/${encodeURIComponent(conversationId)}`}/usage`,
)

/** Lightweight briefs for specific agent runs in this thread, fetched lazily on hover or jump. */
export const fetchRunBriefs = (id: string, runIds: string[]) => threadRead<ApiAgentRunBrief[]>(id, '/runs/briefs', {
  method: 'POST', json: { run_ids: runIds },
})

const pendingRunBriefs = new Map<string, {
  runIds: string[]
  promise: Promise<ApiAgentRunBrief[] | null>
}>()

/** Cache each run independently; combine cache misses within 30 ms per thread. */
export const runBrief = (threadId: string, runId: string) => queryOptions({
  queryKey: ['thread-run-briefs', threadId, runId] as const,
  staleTime: Infinity,
  retry: false,
  queryFn: async () => {
    let batch = pendingRunBriefs.get(threadId)
    if (!batch || batch.runIds.length === 200) {
      const runIds: string[] = []
      const promise = new Promise<ApiAgentRunBrief[] | null>((resolve, reject) => {
        setTimeout(() => {
          if (pendingRunBriefs.get(threadId)?.runIds === runIds) pendingRunBriefs.delete(threadId)
          fetchRunBriefs(threadId, runIds).then(resolve, reject)
        }, 30)
      })
      batch = { runIds, promise }
      pendingRunBriefs.set(threadId, batch)
    }
    batch.runIds.push(runId)
    const briefs = await batch.promise
    return briefs?.find(brief => brief.run_id === runId) ?? null
  },
})

export function invalidateThreadRunBriefs(id: string) {
  return queryClient.invalidateQueries({ queryKey: ['thread-run-briefs', id] })
}

/** The thread's conversations, each carrying its runs. */
export const threadConversations = (id: string) => ({
  queryKey: ['thread-conversations', id],
  queryFn: async () => await threadRead<ApiConversation[]>(id, '/conversations') ?? [],
  staleTime: 60_000,
})

export function invalidateThreadConversations(id: string, refetchType: 'none' | 'active' = 'none') {
  return queryClient.invalidateQueries({ queryKey: threadConversations(id).queryKey, refetchType })
}

/** Saved project selection, primary first; empty for an unbound thread. */
export const fetchThreadProjects = (id: string) =>
  threadRead<ApiProject[]>(id, '/projects')

/** Pending actions and recorded approval decisions. */
export const fetchThreadBatches = (id: string) =>
  threadRead<ApiDeferredBatch[]>(id, '/batches')

/**
 * Open the thread's live socket, which carries its wire events for as long as
 * it is open, the run's settling last. Resolves once the relay has accepted
 * it, so a request sent after that misses nothing. With `replay` it starts with
 * what a kick still awake has said since its last run ended, so a thread read
 * after that has every run in the read or on the socket. `closed` settles when
 * the relay closes the socket, which a run outliving the console never does.
 */
export async function watchThread(
  thread: ({ id: string } | { key: string }) & { replay?: (events: WireEvent[]) => void },
  onEvent: (event: WireEvent) => void,
  signal?: AbortSignal,
): Promise<{ close: () => void; closed: Promise<void> }> {
  const query = (thread.replay ? 'replay=batch&' : '') + ('id' in thread
    ? `thread_id=${encodeURIComponent(thread.id)}`
    : `thread_key=${encodeURIComponent(thread.key)}`)
  try {
    return await openThreadSocket(query, onEvent, signal, thread.replay)
  } catch (error) {
    if (signal?.aborted) throw error
    // Browsers hide a rejected handshake's HTTP status; check the cookie session.
    await fetchMe()
    signal?.throwIfAborted()
    return openThreadSocket(query, onEvent, signal, thread.replay)
  }
}

function openThreadSocket(
  query: string,
  onEvent: (event: WireEvent) => void,
  signal?: AbortSignal,
  replay?: (events: WireEvent[]) => void,
): Promise<{ close: () => void; closed: Promise<void> }> {
  const scheme = location.protocol === 'https:' ? 'wss' : 'ws'
  const socket = new WebSocket(`${scheme}://${location.host}/api/live?${query}`)
  return new Promise((resolve, reject) => {
    const close = () => {
      socket.onmessage = null
      socket.onopen = null
      socket.close()
      reject(new Error('The live socket was closed.'))
    }
    const closed = new Promise<void>((done) => {
      socket.onclose = () => {
        socket.onmessage = null
        socket.onopen = null
        socket.onerror = null
        signal?.removeEventListener('abort', close)
        reject(new Error('The live socket could not be opened.'))
        done()
      }
    })
    socket.onmessage = (message) => {
      const data = JSON.parse(String(message.data)) as WireEvent | WireEvent[]
      if (Array.isArray(data)) replay?.(data)
      else onEvent(data)
    }
    socket.onerror = close
    socket.onopen = () => resolve({ close, closed })
    signal?.addEventListener('abort', close, { once: true })
    if (signal?.aborted) close()
  })
}

/** Send a directive; the relay answers at once, and the run shows on the socket. */
export async function sendDirective(threadKey: string, body: DirectiveBody): Promise<void> {
  const res = await apiFetch(`/api/threads/${encodeURIComponent(threadKey)}/messages`, { method: 'POST', json: body })
  if (!res.ok) return refuse(res)
}

/** Answer a feeler; the resumed run shows on the socket. */
export async function resolveBatch(batchId: string, body: BatchResponseBody): Promise<void> {
  const res = await apiFetch(`/api/threads/batches/${batchId}/resolve`, { method: 'POST', json: body })
  if (!res.ok) return refuse(res)
}

/** The commands an agent offers in one conversation. Discovery starts no turn. */
export async function fetchCommandCatalog(context: CommandContextBody): Promise<ApiCommandCatalog> {
  const res = await apiFetch('/api/commands/catalog', { method: 'POST', json: context })
  if (!res.ok) return refuse(res)
  return res.json() as Promise<ApiCommandCatalog>
}

/** Run one command; what it says on the channel shows on the socket, and the
 *  answer is its outcome, once cleanup and persistence are done. */
export async function executeCommand(body: CommandExecuteBody): Promise<CommandOutcomeEvent> {
  const res = await apiFetch('/api/commands/execute', { method: 'POST', json: body })
  if (!res.ok) return refuse(res)
  return res.json() as Promise<CommandOutcomeEvent>
}

export async function patchEffort(conversationId: string, effort: EffortStep | null): Promise<ApiConversation> {
  const res = await apiFetch(`/api/threads/conversations/${encodeURIComponent(conversationId)}/effort`, {
    method: 'PATCH',
    json: { effort },
  })
  if (!res.ok) return refuse(res)
  return res.json() as Promise<ApiConversation>
}

export async function fetchThreadOperations(threadId: string): Promise<ThreadOperations> {
  const res = await apiFetch(`/api/threads/${encodeURIComponent(threadId)}/operations`)
  if (!res.ok) return refuse(res)
  return res.json() as Promise<ThreadOperations>
}

/** One level of a connected channel's destinations; `inside` opens a listed place. */
export async function fetchAddresses(threadId: string, channelId: string, inside?: string): Promise<ChannelAddress[]> {
  const query = inside === undefined ? '' : `?inside=${encodeURIComponent(inside)}`
  const res = await apiFetch(
    `/api/threads/${encodeURIComponent(threadId)}/channels/${encodeURIComponent(channelId)}/addresses${query}`,
  )
  if (!res.ok) return refuse(res)
  return res.json() as Promise<ChannelAddress[]>
}

/** Cast a teleport or summon from a thread; the move and what follows it show
 *  on the socket. */
export async function castGateway(threadId: string, request: GatewayRequest): Promise<void> {
  const res = await apiFetch(
    `/api/threads/${encodeURIComponent(threadId)}/${request.action}`,
    { method: 'POST', json: request.body },
  )
  if (!res.ok) return refuse(res)
}

export async function interruptThread(threadId: string): Promise<void> {
  const res = await apiFetch(`/api/threads/${encodeURIComponent(threadId)}/interrupt`, { method: 'POST' })
  if (!res.ok) return refuse(res)
}
