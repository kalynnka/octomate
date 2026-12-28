/**
 * The console's data source — live against /api, no mock
 * stand-ins. An unreachable relay surfaces as an error state (empty ledger,
 * `relay offline` in the status bar). Surfaces whose endpoints do not exist
 * yet (control, status) render their empty states; see
 * README.md's gap list.
 */
import {
  fetchAgents,
  fetchChannels,
  fetchHealth,
  fetchMcpServers,
  fetchMcpTentacles,
  fetchPermissionModes,
  fetchProfile,
  fetchProjects,
  fetchRoutes,
  fetchThread,
  fetchThreadBatches,
  fetchThreadDetail,
  threadConversations,
  invalidateThreadConversations,
  modelMessagePage,
  fetchThreadProjects,
  fetchThreadUnbound,
  fetchThreadUsage,
  fetchRecentThreads,
  patchEffort,
  patchPermissionMode,
} from './client'
import { queryClient } from '../queryClient'
import type { ForwardPosition, HealthState } from './client'
import type {
  ApiConversation,
  ApiMessageSearchHit,
  ApiPage,
  ApiPermissionModes,
  ApiProjectInfo,
  ApiRoute,
} from './events'
import { channelMeta, liveThreadDetail, threadMetrics, type OlderPage, type ThreadRead, type ThreadReads } from './live'
import type { ChannelMeta, EffortStep, ThreadDetail } from './types'

export interface RoutesResult {
  routes: ApiRoute[]
}

/**
 * A surface whose relay endpoint does not exist yet (README gap list): typed
 * as absent data so the consuming feature keeps its empty state honest, and
 * lights up by swapping this for a fetch — never by editing the feature.
 */
export function awaitingEndpoint<T>(): T | undefined {
  return undefined
}

async function latestMessages<T extends { id: string }>(
  start: ForwardPosition | undefined,
  load: (position?: string | ForwardPosition) => Promise<ApiPage<T> | null>,
  settling: boolean,
): Promise<(ApiPage<T> & { append?: boolean }) | null> {
  let page = await load(start)
  if (!page) return null
  // A relay that ignored the filter already returned a newest-first snapshot.
  if (start && page.items.some(item => 'after' in start ? item.id <= start.after : item.id < start.from)) return page
  // Keep an observed turn contiguous even when it spans pages. Reopening a
  // thread after an arbitrary gap still starts at the newest page.
  if (!page.has_more) return start ? { ...page, append: true } : page
  if (!settling) return start ? load() : page
  const items = [...page.items]
  while (page.has_more) {
    page = await load(page.next_cursor)
    if (!page) return null
    items.push(...page.items)
  }
  return { ...page, items, append: !!start }
}

export const api = {
  health(): Promise<HealthState> {
    return fetchHealth()
  },

  /** The channels this instance actually connected — drives the sidebar rail. */
  async listChannels(): Promise<ChannelMeta[]> {
    return (await fetchChannels()).map(channel => ({ ...channelMeta(channel.id), kind: channel.kind }))
  },

  /** The agent-model routes the composer picker offers. */
  async routes(): Promise<RoutesResult> {
    return { routes: await fetchRoutes() }
  },

  /** The projects a new thread can be filed under; empty is a normal answer. */
  projects(cursor?: string, query = ''): Promise<ApiPage<ApiProjectInfo>> {
    return fetchProjects(cursor, query)
  },

  /** Each agent's approval postures, in the order the switcher steps through. */
  permissionModes(): Promise<ApiPermissionModes> {
    return fetchPermissionModes()
  },

  agents: fetchAgents,
  profile: fetchProfile,
  mcpServers: fetchMcpServers,
  mcpTentacles: fetchMcpTentacles,

  /** Switch one conversation's posture; the answer is the row as it now stands. */
  async setPermissionMode(conversationId: string, mode: string | null): Promise<ApiConversation> {
    const stored = await patchPermissionMode(conversationId, mode)
    await invalidateThreadConversations(stored.thread_id)
    return stored
  },

  /** Set the level one conversation's runs ask for; null hands it back to the runtime. */
  async setEffort(conversationId: string, effort: EffortStep | null): Promise<ApiConversation> {
    const stored = await patchEffort(conversationId, effort)
    await invalidateThreadConversations(stored.thread_id)
    return stored
  },

  listThreads: fetchRecentThreads,

  async getThreadMetrics(id: string): Promise<Pick<ThreadDetail, 'usage' | 'ctxK' | 'contextWindow'>> {
    const [conversations, usage] = await Promise.all([queryClient.fetchQuery({ ...threadConversations(id), staleTime: 0 }), fetchThreadUsage(id)])
    return threadMetrics(conversations, usage ?? {})
  },

  /** Open with one snapshot. Subsequent catch-ups keep the pages already on screen. */
  async getThreadDetail(
    id: string, conversationId?: string, resume?: () => ThreadReads | undefined, mode: 'catch-up' | 'settle' = 'catch-up',
  ): Promise<ThreadDetail> {
    const previous = resume?.()
    if (!previous) {
      const snapshot = await fetchThreadDetail(id, conversationId)
      if (!snapshot) throw new Error(`thread ${id} not found on the relay`)
      const { model, unbound, ...metadata } = snapshot
      queryClient.setQueryData(['opened-thread', id], metadata.thread)
      queryClient.setQueryData(modelMessagePage(id, undefined, conversationId).queryKey, model)
      queryClient.setQueryData(threadConversations(id).queryKey, metadata.conversations)
      return liveThreadDetail({
        ...metadata,
        conversationId,
        modelMessages: model.items.toReversed(),
        unbound: unbound?.items.toReversed() ?? [],
        cursors: {
          model: model.has_more ? model.next_cursor : null,
          unbound: unbound?.has_more ? unbound.next_cursor : null,
        },
        totals: { model: model.total, unbound: unbound?.total ?? 0 },
      })
    }
    const settling = mode === 'settle'
    const lastModel = previous.modelMessages.at(-1)
    const lastChat = previous.unbound.at(-1)
    // Command outcomes are written back to their original rows.
    const pending = previous.unbound.find(row => row.kind === 'command' && !row.outcome)
    const chatStart = pending ? { from: pending.id } : lastChat && { after: lastChat.id }
    const [thread, model, unbound, conversations, projects, batches, usage] = await Promise.all([
      fetchThread(id),
      latestMessages(lastModel && { after: lastModel.id }, position => queryClient.fetchQuery(modelMessagePage(id, position, conversationId)), settling),
      conversationId ? { items: [], total: 0, has_more: false, next_cursor: '', append: false }
        : latestMessages(chatStart, position => fetchThreadUnbound(id, position), settling),
      queryClient.fetchQuery(threadConversations(id)),
      fetchThreadProjects(id),
      fetchThreadBatches(id),
      fetchThreadUsage(id, conversationId),
    ])
    if (thread === null || model === null || unbound === null) {
      throw new Error(`thread ${id} not found on the relay`)
    }
    // Deep links and search hits can be outside the latest sidebar page.
    queryClient.setQueryData(['opened-thread', id], thread)
    // An older page may have landed while the socket was catching up.
    const current = resume?.() ?? previous
    const priorModel = model.append && current
    const priorChat = unbound.append ? current : undefined
    const modelMessages = priorModel ? priorModel.modelMessages.concat(model.items) : [...model.items].reverse()
    const kept = pending ? priorChat?.unbound.filter(row => row.id < pending.id) : priorChat?.unbound
    let chat = kept ? kept.concat(unbound.items) : [...unbound.items].reverse()
    let chatTotal = priorChat ? priorChat.totals.unbound + chat.length - priorChat.unbound.length : unbound.total
    if (priorChat && model.items.length) {
      const bound = new Set(model.items.flatMap(message => message.thread_messages.map(row => row.id)))
      const remaining = chat.filter(row => !bound.has(row.id))
      chatTotal -= chat.length - remaining.length
      chat = remaining
    }
    return liveThreadDetail({
      thread,
      conversationId,
      modelMessages,
      unbound: chat,
      cursors: {
        model: priorModel ? priorModel.cursors.model : model.has_more ? model.next_cursor : null,
        unbound: priorChat ? priorChat.cursors.unbound : unbound.has_more ? unbound.next_cursor : null,
      },
      totals: {
        model: priorModel ? priorModel.totals.model + model.items.length : model.total,
        unbound: chatTotal,
      },
      conversations,
      projects: projects ?? [],
      batches: batches ?? [],
      usage: usage ?? {},
    })
  },

  /** Read a small window around a search hit without moving either history cursor. */
  async searchContext(reads: ThreadReads, hit: ApiMessageSearchHit) {
    const id = reads.thread.id
    const anchor = hit.model_id ?? hit.id
    const [before, after, chatBefore, chatAfter] = await Promise.all([
      queryClient.fetchQuery(modelMessagePage(id, { through: anchor }, reads.conversationId, 6)),
      queryClient.fetchQuery(modelMessagePage(id, { after: anchor }, reads.conversationId, 5)),
      reads.conversationId ? null : fetchThreadUnbound(id, { through: anchor }, 6),
      reads.conversationId ? null : fetchThreadUnbound(id, { after: anchor }, 5),
    ])
    if (!before || !after || (!reads.conversationId && (!chatBefore || !chatAfter))) {
      throw new Error('This thread is no longer available.')
    }
    return liveThreadDetail({
      ...reads,
      modelMessages: [...before.items].reverse().concat(after.items),
      unbound: [...(chatBefore?.items ?? [])].reverse().concat(chatAfter?.items ?? []),
      cursors: { model: null, unbound: null },
      batches: [],
    }).ledger
  },

  /** The next page of one of a thread's reads; `withOlderPage` folds it on. */
  async olderPage(id: string, read: ThreadRead, cursor: string, conversationId?: string, limit?: number): Promise<OlderPage> {
    if (read === 'model') {
      const page = await queryClient.fetchQuery(modelMessagePage(id, cursor, conversationId, limit))
      if (page !== null) return { read, page }
    } else {
      const page = await fetchThreadUnbound(id, cursor, limit)
      if (page !== null) return { read, page }
    }
    throw new Error(`thread ${id} not found on the relay`)
  },
}

export { resolveBatch, sendDirective } from './client'
export type { HealthState }
