import type { InfiniteData } from '@tanstack/react-query'
import { fetchThread, invalidateThreadConversations, updateProject } from '@/lib/api/client'
import type { ApiPage, ApiThread, ThreadEvent, WireEvent } from '@/lib/api/events'
import { api } from '@/lib/api'
import type { LiveSubagents } from '@/lib/api/live'
import { WorkspaceClient } from '@/lib/api/workspace'
import { queryClient } from '@/lib/queryClient'
import { useConsole } from '@/state/console'

export async function refreshArchivedThreads(target: { threadId: string; status: ApiThread['status'] } | { projectId: string; deleted?: boolean }) {
  const status = 'threadId' in target ? target.status : 'archived'
  const deleted = 'deleted' in target && target.deleted
  const matches = (thread: ApiThread) => 'threadId' in target ? thread.id === target.threadId : thread.project_id === target.projectId
  const affected = new Set<string>()
  if ('threadId' in target) {
    // The status notification and the PATCH response can arrive in either order.
    if (queryClient.getQueryData<ApiThread>(['opened-thread', target.threadId])?.status === status) return
    affected.add(target.threadId)
  }
  // An open tab can outlive both the opening page and the search that found it.
  queryClient.setQueriesData<ApiThread>({ queryKey: ['opened-thread'] }, thread => {
    if (!thread || !matches(thread) || (thread.status === status && !deleted)) return thread
    affected.add(thread.id)
    return { ...thread, status, project_id: deleted ? null : thread.project_id }
  })
  const removeDeparted = (page: ApiPage<ApiThread>) => {
    const items = page.items.filter(thread => thread.status === status || !matches(thread))
    return items.length === page.items.length ? page : { ...page, items }
  }
  queryClient.setQueryData<ApiPage<ApiThread>>(['threads'], page => page && removeDeparted(page))
  queryClient.setQueriesData<ApiPage<ApiThread>>({ queryKey: ['project-threads'] }, page => page && removeDeparted(page))
  queryClient.setQueriesData<InfiniteData<ApiPage<ApiThread>>>({ queryKey: ['thread-pages'] }, data => data && ({
    ...data, pages: data.pages.map(removeDeparted),
  }))
  await Promise.all([
    useConsole.getState().actions.refreshThreadStatus(affected, status),
    queryClient.invalidateQueries({ queryKey: ['threads'] }),
    queryClient.invalidateQueries({ queryKey: ['thread-pages'] }),
    queryClient.invalidateQueries({ queryKey: ['project-threads'] }),
  ])
}

export async function setProjectEnabled(id: string, enabled: boolean) {
  const updated = await updateProject(id, { enabled })
  if (!enabled) {
    const state = useConsole.getState()
    if (state.ntOn && !state.ntStarted && state.ntProjects.some(project => project.id === id)) {
      state.actions.setNtProjects(state.ntProjects.filter(project => project.id !== id))
    }
    await refreshArchivedThreads({ projectId: id })
  }
  void queryClient.invalidateQueries({ queryKey: ['projects'] })
  void queryClient.invalidateQueries({ queryKey: ['managed-projects'] })
  return updated
}

/** A row already read can include the change that announced it. */
function changedThread(thread: ApiThread, event: Exclude<ThreadEvent, { event_kind: 'thread_status_changed' }>): ApiThread {
  if (event.event_kind === 'thread_handoff_recorded') {
    if (thread.handoffs.some(handoff => handoff.id === event.handoff.id)) return thread
    const handoffs = [...thread.handoffs, event.handoff].sort((a, b) => a.id.localeCompare(b.id))
    if (handoffs.at(-1) !== event.handoff) return { ...thread, handoffs }
    return { ...thread, handoffs, active_agent_tentacle_id: event.handoff.to_agent_tentacle_id, active_model: event.handoff.to_model }
  }
  if (Date.parse(event.updated_at) < Date.parse(thread.updated_at)) return thread
  const updated = { ...thread, updated_at: event.updated_at }
  if (event.event_kind === 'thread_title_changed') updated.title = event.title
  if (event.event_kind === 'thread_project_bound') updated.project_id = event.project_id
  return updated
}

/** Watch the signed-in user's topic before taking a snapshot. Events received
 *  during a read are applied afterwards; an unseen row is read only by its id. */
export function watchThreads(onError: (message: string) => void, onReady?: () => void, reconnect = false): () => void {
  const scheme = location.protocol === 'https:' ? 'wss' : 'ws'
  const socket = new WebSocket(`${scheme}://${location.host}/api/live/user`)
  let stopped = false
  let updates = Promise.resolve()

  const stop = () => {
    stopped = true
    socket.close()
    void queryClient.cancelQueries({ queryKey: ['threads'] })
  }
  const fail = (error: unknown) => {
    if (stopped) return
    stop()
    onError(error instanceof Error ? error.message : String(error))
  }

  socket.onopen = () => {
    if (stopped) return
    if (reconnect) {
      void queryClient.resetQueries({ queryKey: ['live-subagents'] })
      void queryClient.invalidateQueries({ queryKey: ['thread-conversations'] })
    }
    // A mounted list may have started reading before the subscription existed.
    updates = queryClient.cancelQueries({ queryKey: ['threads'] }).then(async () => {
      if (stopped) return
      await queryClient.fetchQuery({ queryKey: ['threads'], queryFn: api.listThreads, staleTime: 0, retry: false })
      if (!stopped) onReady?.()
    }).catch(fail)
  }
  socket.onmessage = (message) => {
    const event = JSON.parse(String(message.data)) as WireEvent
    switch (event.event_kind) {
      case 'subagent_started':
      case 'subagent_settled': {
        const child = event.conversation
        if (stopped || !child) return
        queryClient.setQueryData<LiveSubagents>(['live-subagents', child.thread_id], previous => ({
          ...previous,
          [child.id]: {
            ...child, name: child.name || previous?.[child.id]?.name || null,
            running: event.event_kind === 'subagent_started', invocationId: event.invocation_id,
          },
        }))
        void invalidateThreadConversations(child.thread_id)
        if (event.event_kind === 'subagent_settled') useConsole.getState().actions.refreshSubagent(child.thread_id, child.id)
        break
      }
      case 'thread_status_changed':
        updates = updates.then(() => {
          if (!stopped) return refreshArchivedThreads({ threadId: event.thread_id, status: event.status })
        }).catch(fail)
        break
      case 'thread_title_changed':
      case 'thread_project_bound':
      case 'thread_handoff_recorded':
      case 'thread_message_recorded':
      case 'thread_command_outcome_recorded':
        updates = updates.then(async () => {
          if (stopped) return
          if (queryClient.getQueryData<ApiThread>(['opened-thread', event.thread_id])?.status === 'archived') return
          let thread = queryClient.getQueryData<ApiPage<ApiThread>>(['threads'])?.items.find(row => row.id === event.thread_id)
          if (!thread) thread = await fetchThread(event.thread_id) ?? undefined
          if (stopped || !thread || thread.status === 'archived') return
          const updated = changedThread(thread, event)
          if (event.event_kind === 'thread_project_bound' || updated.active_agent_tentacle_id !== thread.active_agent_tentacle_id) {
            WorkspaceClient.reset(event.thread_id)
          }
          queryClient.setQueryData<ApiPage<ApiThread>>(['threads'], page => page && ({
            ...page,
            items: [...page.items.filter(row => row.id !== updated.id), updated]
              .sort((a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at) || b.id.localeCompare(a.id)),
          }))
          if (event.event_kind === 'thread_title_changed' || event.event_kind === 'thread_project_bound' || event.event_kind === 'thread_handoff_recorded') {
            void queryClient.invalidateQueries({ queryKey: ['thread-pages'] })
            void queryClient.invalidateQueries({ queryKey: ['project-threads'] })
          }
          if (event.event_kind === 'thread_message_recorded' || event.event_kind === 'thread_handoff_recorded') {
            await invalidateThreadConversations(event.thread_id, event.event_kind === 'thread_handoff_recorded' ? 'active' : 'none')
          }
          if (event.event_kind === 'thread_project_bound') await useConsole.getState().actions.refreshThreadProject(event.thread_id)
        }).catch(fail)
    }
  }
  socket.onerror = () => fail(new Error('Thread-list updates could not connect.'))
  socket.onclose = () => fail(new Error('Thread-list updates disconnected.'))
  return stop
}
