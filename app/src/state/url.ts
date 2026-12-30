/**
 * The console's address. It names what is open — a thread, a new thread being
 * composed, or a settings page — so a reload, a shared link, or signing back in
 * after a session lapsed opens where it points, and Back and Forward step
 * through what was opened.
 *
 * The store stays the source of truth: the address follows it, and is read back
 * into it only when the console mounts and when the browser moves through its
 * history.
 */
import { fetchOpeningThreads, fetchThread } from '@/lib/api/client'
import { isDesktopApp } from '@/lib/desktop'
import { queryClient } from '@/lib/queryClient'
import { settingsHints } from '@/features/settings/sections'
import { useAuth } from '@/state/auth'
import { useConsole, type SettingsSection } from '@/state/console'
import { threadTabId, useWorkbench, type WorkbenchTab } from '@/state/workbench'

type ConsoleState = ReturnType<typeof useConsole.getState>

const isSection = (name: string): name is Exclude<SettingsSection, ''> =>
  Object.hasOwn(settingsHints, name) && (name !== 'telemetry' || isDesktopApp()) &&
  (name !== 'config' || Boolean(globalThis.window?.octomateDesktop?.config))

/** The address of what the store has open; null while nothing is — signed out,
 *  or still opening — and the address is then left as it stands. */
export function pathOf(state: ConsoleState): string | null {
  if (state.mgmtSec) return `/settings/${state.mgmtSec}`
  if (!state.selChannel) return state.selThreadId ? null : '/threads'
  if (state.ntOn) return '/threads/new'
  return state.selThreadId ? `/threads/${state.selThreadId}${state.selConversationId ? `/conversations/${state.selConversationId}` : ''}` : null
}

/** The newest thread, or the new-thread flow on an empty or unreachable relay. */
async function openNewest(signal?: AbortSignal) {
  const { selectThread, startNewThread } = useConsole.getState().actions
  const first = (await fetchOpeningThreads().catch(() => undefined))?.items[0]
  if (signal?.aborted) return
  if (first) await selectThread(first.channel_tentacle_id, first.id)
  else startNewThread()
}

/**
 * Open what `path` names. Settings open without loading a thread; Back to chat
 * returns to the previous thread or a new draft. The root, or a thread this
 * account cannot open, opens the newest thread.
 */
export async function openPath(path: string, messageId?: string | null, signal?: AbortSignal) {
  const { selectThread, startNewThread, openSettings } = useConsole.getState().actions
  const [, head = '', tail = '', section, conversationId] = path.split('/')
  if (head === 'threads' && !tail) return selectThread()
  if (head === 'threads' && tail === 'new') {
    if (pathOf(useConsole.getState()) !== '/threads/new') startNewThread()
    return
  }
  if (head === 'settings' || head === 'control') {
    const name = tail === 'dash' ? 'dashboard'
      : head === 'control' && tail === 'settings' ? 'appearance' : tail || 'dashboard'
    if (isSection(name)) {
      if (pathOf(useConsole.getState()) === null) startNewThread()
      return openSettings(name)
    }
  }
  if (head === 'threads' && tail) {
    try {
      await selectThread('', tail, 'down', section === 'conversations' ? conversationId : undefined)
    } catch {
      if (!signal?.aborted && useConsole.getState().selThreadId === tail) await openNewest(signal)
      return
    }
    if (messageId && !signal?.aborted && window.location.pathname === path) {
      const { findMessage, reportThreadError } = useConsole.getState().actions
      const found = await findMessage(messageId, true)
      if (!found && !signal?.aborted && window.location.pathname === path) reportThreadError(tail, 'The linked message is unavailable.')
    }
    return
  }
  await openNewest(signal)
}

/** Keep the thread strip across a reload. Only the URL opens a conversation and reads its history. */
function rememberThreadTabs(userId: string) {
  const key = 'trk-thread-tabs:' + userId
  type Tab = Pick<Extract<WorkbenchTab, { kind: 'thread' }>, 'threadId' | 'channelId' | 'conversationId' | 'pane'>
  try {
    const saved = sessionStorage.getItem(key)
    if (saved && !useWorkbench.getState().tabs.length) {
      const { tabs, previewThread }: { tabs: Tab[]; previewThread: string | null } = JSON.parse(saved)
      useWorkbench.setState({
        tabs: tabs.map(({ threadId, channelId, conversationId, pane }) => ({
          kind: 'thread', id: threadTabId(threadId, conversationId), threadId, channelId, conversationId, pane,
        })),
        previewThread,
        split: tabs.some(tab => tab.pane === 'right'),
      })
      const current = window.location.pathname.split('/')[2]
      for (const id of new Set(tabs.map(tab => tab.threadId))) {
        if (id === current) continue
        void queryClient.prefetchQuery({ queryKey: ['opened-thread', id], queryFn: async () => {
          const thread = await fetchThread(id)
          if (!thread) throw new Error('Thread unavailable')
          return thread
        } })
      }
    }
  } catch {
    // The URL remains usable when session storage is unavailable.
  }
  return useWorkbench.subscribe(({ tabs, previewThread }, previous) => {
    if (tabs === previous.tabs && previewThread === previous.previewThread) return
    const saved = tabs.flatMap(tab => tab.kind === 'thread' && !tab.draft
      ? [{ threadId: tab.threadId, channelId: tab.channelId, conversationId: tab.conversationId, pane: tab.pane }] : [])
    try {
      sessionStorage.setItem(key, JSON.stringify({ tabs: saved, previewThread }))
    } catch {
      // Storage may be unavailable in this browser.
    }
  })
}

/**
 * Open what the address names, then keep the address on what the store has open
 * until the returned function stops it. A step into somewhere new is a history
 * entry of its own; an address read back from history, or one that was only on
 * its way somewhere — the root, or a new thread now saved — is replaced instead.
 */
export function followAddress(): () => void {
  const userId = useAuth.getState().user?.id
  const stopRemembering = userId && rememberThreadTabs(userId)
  let reading: AbortController | undefined
  let applying = false
  const read = () => {
    reading?.abort()
    const request = new AbortController()
    reading = request
    // Ignore intermediate selections made synchronously when opening a settings link.
    applying = true
    void openPath(window.location.pathname, new URLSearchParams(window.location.search).get('message'), request.signal).finally(() => {
      if (request.signal.aborted) return
      reading = undefined
      const path = pathOf(useConsole.getState())
      if (path !== null && path !== window.location.pathname) window.history.replaceState(null, '', path)
    })
    applying = false
  }
  const unsubscribe = useConsole.subscribe((state, previous) => {
    if (applying) return
    const path = pathOf(state)
    if (path === null || path === window.location.pathname) return
    const before = pathOf(previous)
    if (reading && path === before) return
    const replace = before === null || before === '/threads/new' || (reading && before !== window.location.pathname)
    reading?.abort()
    reading = undefined
    if (replace) window.history.replaceState(null, '', path)
    else window.history.pushState(null, '', path)
  })
  window.addEventListener('popstate', read)
  read()
  return () => {
    reading?.abort()
    if (stopRemembering) stopRemembering()
    unsubscribe()
    window.removeEventListener('popstate', read)
  }
}
