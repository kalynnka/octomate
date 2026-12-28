import { useCallback, useEffect, useMemo, useState } from 'react'
import { skipToken, useInfiniteQuery, useQueries, useQuery, useQueryClient } from '@tanstack/react-query'
import { useConsole } from '@/state/console'
import { fetchApiKeys, fetchProfileAuthorizations } from './auth'
import { fetchAddresses, fetchCommandCatalog, fetchManagedProjects, fetchOpeningThreads, fetchThreadPage, runBrief, threadConversations, fetchThreadOperations, modelMessagePage, type ThreadPageFilters } from './client'
import type { ApiPage, ApiThread, CommandContextBody } from './events'
import { api } from './index'
import { liveThreadSummary, nestedSessions, resolveSpawnNames, type LiveSubagents, type UnnamedSpawn } from './live'

export const useChannels = () =>
  useQuery({ queryKey: ['channels'], queryFn: api.listChannels, staleTime: Infinity })

const threadsQuery = { queryKey: ['threads'], queryFn: fetchOpeningThreads, staleTime: Infinity }

export function useThreads(filters: ThreadPageFilters, projects: { id: string; open: boolean }[]) {
  const recent = useQuery(threadsQuery)
  const { query, archived, agents, channels, projectIds } = filters
  const filtered = Boolean(query || archived || agents.length || channels.length || projectIds.length)
  const [term, setTerm] = useState('')
  useEffect(() => {
    if (!query) return setTerm('')
    const timer = setTimeout(() => setTerm(query), 200)
    return () => clearTimeout(timer)
  }, [query])
  // The live subscription owns the first unfiltered page. Scrolling requests older pages.
  const cursor = !filtered && recent.data?.has_more ? recent.data.next_cursor : ''
  const pages = useInfiniteQuery({
    queryKey: ['thread-pages', filters, cursor],
    staleTime: Infinity,
    queryFn: ({ pageParam, signal }) => fetchThreadPage(filters, pageParam, signal),
    enabled: filtered && (!query || term === query),
    initialPageParam: cursor,
    getNextPageParam: page => page.has_more ? page.next_cursor : undefined,
    retry: false,
  })
  const [cursors, setCursors] = useState<Record<string, string[]>>({})
  const requests = projects.flatMap(({ id, open }) =>
    (cursors[id] ?? ['']).map(cursor => ({ id, open, cursor })))
  const client = useQueryClient()
  let slots = 4 - client.isFetching({ queryKey: ['project-threads'] })
  const projectPages = useQueries({
    queries: requests.map(({ id, open, cursor }) => {
      const queryKey = ['project-threads', id, cursor]
      const state = client.getQueryState(queryKey)
      const waiting = !state || (state.status === 'pending' && state.fetchStatus === 'idle')
      const enabled = open && (!waiting || slots > 0)
      if (enabled && waiting) slots--
      return {
        queryKey,
        queryFn: ({ signal }: { signal: AbortSignal }) => fetchThreadPage({ ...filters, projectIds: [id], limit: 5 }, cursor, signal),
        enabled,
        staleTime: Infinity,
        retry: false,
      }
    }),
    combine: results => ({
      items: results.flatMap(result => result.data?.items ?? []),
      pages: results.map(result => ({
        next: result.data?.has_more ? result.data.next_cursor : undefined,
        pending: result.isPending,
        loading: result.isFetching,
        retry: result.isError ? result.refetch : undefined,
      })),
    }),
  })
  const projectPaging = new Map(requests.map(({ id, cursor }, index) => {
    const { next, loading, retry, pending } = projectPages.pages[index]
    const loadMore = next && !loading ? () => setCursors(previous => {
      const loaded = previous[id] ?? ['']
      return loaded.includes(next) ? previous : { ...previous, [id]: [...loaded, next] }
    }) : undefined
    return [id, { loading, retry, loadMore, initial: !cursor && pending }]
  }))
  const listing = useMemo(() => {
    const rows = new Map(recent.data?.items.map(row => [row.id, row]))
    const hits = filtered ? new Set<string>() : undefined
    for (const page of pages.data?.pages ?? []) {
      for (const row of page.items) {
        hits?.add(row.id)
        if (!rows.has(row.id)) rows.set(row.id, row)
      }
    }
    for (const row of projectPages.items) {
      if (!rows.has(row.id)) rows.set(row.id, row)
    }
    return { threads: [...rows.values()].map(liveThreadSummary), hits, rows }
  }, [recent.data, pages.data, filtered, projectPages.items])
  return {
    ...listing,
    projectPaging,
    total: pages.data?.pages.at(-1)?.total ?? (filtered ? 0 : recent.data?.total ?? 0),
    isPending: filtered ? pages.isPending : recent.isPending,
    isRefetching: pages.isRefetching,
    isError: pages.isError || (!filtered && recent.isError),
    hasMore: pages.data ? pages.hasNextPage : Boolean(cursor),
    loadingMore: pages.isFetchingNextPage, loadMore: pages.fetchNextPage,
  }
}

/** One snapshot plus the owner's live child events, shared across all views. */
export function useNestedSessions(threadId: string, enabled: boolean, lookup?: 'latest' | 'history') {
  const client = useQueryClient()
  const opening = useConsole(state => state.selThreadId === threadId && !state.detail)
  const metadata = useQuery({
    ...threadConversations(threadId),
    enabled: enabled && !opening,
    retry: false,
  })
  const live = useQuery<LiveSubagents>({
    queryKey: ['live-subagents', threadId], queryFn: skipToken,
  })
  const targets = useMemo(() => {
    const rows = metadata.data ?? []
    const children = rows.filter(row => row.subagent_id)
    const childIds = new Set(children.map(child => child.id))
    const missing: UnnamedSpawn[] = []
    for (const child of children) {
      if (child.name || live.data?.[child.id]) continue
      const parent = child.parent_conversation_id
      const scope = parent && childIds.has(parent) ? parent : undefined
      for (const run of child.runs) {
        if (run.parent_run_id && run.parent_tool_call_id) {
          missing.push({ id: child.id, scope, run: run.parent_run_id, call: run.parent_tool_call_id })
        }
      }
    }
    return missing
  }, [metadata.data, live.data])
  const searchHistory = lookup === 'history'
  const names = useQuery<Record<string, string>>({
    queryKey: ['subagent-titles', threadId, targets, searchHistory],
    enabled: enabled && !!lookup && targets.length > 0,
    staleTime: Infinity,
    queryFn: async ({ signal }) => {
      const titles: Record<string, string> = {}
      for (const scope of new Set(targets.map(target => target.scope))) {
        let pending = targets.filter(target => target.scope === scope)
        let cursor: string | undefined
        while (pending.length && !signal.aborted) {
          const query = modelMessagePage(threadId, cursor, scope)
          // Only explicit expansion may request older pages for legacy subagent names.
          const page = cursor && !searchHistory
            ? client.getQueryData(query.queryKey)
            : await client.fetchQuery({ ...query, staleTime: Infinity })
          if (!page) break
          pending = resolveSpawnNames(page.items, pending, titles)
          if (!page.has_more) break
          cursor = page.next_cursor
        }
      }
      return titles
    },
  })
  const data = useMemo(() => nestedSessions(metadata.data ?? [], names.data, live.data), [metadata.data, names.data, live.data])
  return { data, hasData: metadata.data !== undefined || !!live.data, loading: metadata.isLoading, refetch: metadata.refetch }
}

export function useThreadSummary(threadId: string) {
  const select = useCallback((page: ApiPage<ApiThread>) => {
    const thread = threadId && page.items.find(row => row.id === threadId)
    return thread ? liveThreadSummary(thread) : undefined
  }, [threadId])
  const recent = useQuery({ ...threadsQuery, select }).data
  const opened = useQuery({ queryKey: ['opened-thread', threadId], queryFn: skipToken, select: liveThreadSummary })
  return recent ?? opened.data
}

/** Lazy agent-run briefs fetched only for the hovered dial bar or group. */
export const useRunBriefs = (threadId: string, runIds: string[]) => useQueries({
  queries: runIds.map(runId => ({ ...runBrief(threadId, runId), enabled: Boolean(threadId) })),
  combine: results => ({
    data: results.flatMap(result => result.data ? [result.data] : []),
    isPending: results.some(result => result.isPending),
    isFetching: results.some(result => result.isFetching),
  }),
})

export const useHealth = () =>
  useQuery({
    queryKey: ['health'],
    queryFn: api.health,
    // Chase recovery while the gateway is down or still booting; relax once healthy.
    refetchInterval: (query) => (query.state.data?.ok ? 15_000 : 2_000),
  })

export const useRoutes = () =>
  useQuery({ queryKey: ['routes'], queryFn: api.routes, staleTime: 60_000 })

export const useProjects = (query = '') =>
  useInfiniteQuery({
    queryKey: ['projects', query],
    queryFn: ({ pageParam }) => api.projects(pageParam, query),
    initialPageParam: '',
    getNextPageParam: page => page.has_more ? page.next_cursor : undefined,
    staleTime: 60_000,
  })

export type ProjectFilter = 'active' | 'archived' | 'all'

export const useManagedProjects = (filter: ProjectFilter, query = '', enabled = true) =>
  useInfiniteQuery({
    queryKey: ['managed-projects', filter, query],
    queryFn: ({ pageParam }) => fetchManagedProjects({
      cursor: pageParam || undefined,
      enabled: filter === 'all' ? undefined : filter === 'active',
      query,
    }),
    initialPageParam: '',
    getNextPageParam: page => page.has_more ? page.next_cursor : undefined,
    enabled,
    staleTime: 30_000,
  })

export const usePermissionModes = () =>
  useQuery({
    queryKey: ['permission-modes'],
    queryFn: api.permissionModes,
    staleTime: 60_000,
  })

/** The signed-in account's API keys, revoked ones included. */
export const useApiKeys = () => useQuery({ queryKey: ['api-keys'], queryFn: fetchApiKeys })

export const useProfileAuthorizations = () =>
  useQuery({ queryKey: ['profile-authorizations'], queryFn: fetchProfileAuthorizations })

// The control page polls live counts; composers reuse its cached model capabilities.
export const useAgents = (enabled = true, live = true) =>
  useQuery({ queryKey: ['agents'], queryFn: api.agents, staleTime: 60_000, refetchInterval: live ? 15_000 : false, enabled })

export const useProfile = () =>
  useQuery({ queryKey: ['profile'], queryFn: api.profile, refetchInterval: 15_000 })

// The agent's own management tools install, enable
// and disable them mid-session, so this page can go stale behind its own console.
export const useMcpServers = () =>
  useQuery({ queryKey: ['mcp-servers'], queryFn: api.mcpServers, refetchInterval: 15_000 })

export const useMcpTentacles = () =>
  useQuery({ queryKey: ['mcp-tentacles'], queryFn: api.mcpTentacles, staleTime: 60_000 })

/** What Teleport and Summon can do from one thread. The header keeps it fresh;
 *  the composer reads the same entry with `enabled` off. */
export const useThreadOperations = (threadId: string, enabled: boolean) =>
  useQuery({
    queryKey: ['thread-operations', threadId],
    queryFn: () => fetchThreadOperations(threadId),
    enabled,
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  })

/** The commands the selected agent offers in the current context. Discovery that
 *  was cut short answers `loading`, so that answer is asked again. */
export const useCommandCatalog = (context: CommandContextBody | null) =>
  useQuery({
    queryKey: ['command-catalog', context?.agent_id, context],
    queryFn: () => fetchCommandCatalog(context!),
    enabled: context !== null,
    retry: false,
    staleTime: 60_000,
    refetchInterval: (query) => (query.state.data?.status === 'loading' ? 2_000 : false),
  })

/** One level of a channel's destinations, fetched when that level is opened. */
export const useAddresses = (threadId: string, channelId: string | undefined, inside: string | undefined) =>
  useQuery({
    queryKey: ['thread-addresses', threadId, channelId, inside ?? null],
    queryFn: () => fetchAddresses(threadId, channelId!, inside),
    enabled: channelId !== undefined,
    retry: false,
    staleTime: 60_000,
  })
