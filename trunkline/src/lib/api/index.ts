/**
 * The console's data source — live against /api/trunkline, no mock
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
import type { HealthState } from './client'
import type {
  ApiConversation,
  ApiMessageSearchHit,
  ApiPage,
  ApiPermissionModes,
  ApiProject,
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
  after: string | undefined,
  load: (position?: { after: string }) => Promise<ApiPage<T> | null>,
): Promise<(ApiPage<T> & { append?: boolean }) | null> {
  if (!after) return load()
  const page = await load({ after })
  // A relay that ignored the filter already returned a newest-first snapshot.
  if (!page || page.items.some(item => item.id <= after)) return page
  // A filtered cursor cannot page back across a gap. Start a contiguous window instead.
  if (page.has_more) return load()
  return { ...page, append: true }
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
  projects(cursor?: string, query = ''): Promise<ApiPage<ApiProject>> {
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

  /**
   * One thread, read as the relay shapes it: the row, the latest page of its own
   * model messages and of the chat rows none of them carries, its conversations,
   * its project, its action batches and what it cost. Seven requests in parallel
   * rather than one fat payload — the two pages are the only large ones, and they
   * come a page at a time.
   */
  async getThreadDetail(id: string, conversationId?: string, resume?: () => ThreadReads | undefined): Promise<ThreadDetail> {
    const previous = resume?.()
    const [thread, model, unbound, conversations, projects, batches, usage] = await Promise.all([
      fetchThread(id),
      latestMessages(previous?.modelMessages.at(-1)?.id, position => queryClient.fetchQuery(modelMessagePage(id, position, conversationId))),
      conversationId ? { items: [], total: 0, has_more: false, next_cursor: '', append: false }
        : latestMessages(previous?.unbound.at(-1)?.id, position => fetchThreadUnbound(id, position)),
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
    const priorChat = unbound.append && current
    const modelMessages = priorModel ? priorModel.modelMessages.concat(model.items) : [...model.items].reverse()
    let chat = priorChat ? priorChat.unbound.concat(unbound.items) : [...unbound.items].reverse()
    let chatTotal = priorChat ? priorChat.totals.unbound + unbound.items.length : unbound.total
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
