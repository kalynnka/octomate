import { pageOf, threadDetail } from './threadDetail'
import { test, expect, type WebSocketRoute } from '@playwright/test'
import type { ApiConversation, ApiModelMessage, ApiThread, WireEvent } from '../../src/lib/api/events'

for (const selected of [true, false]) test(`running ${selected ? 'selected' : 'background'} conversations receive child names without polling`, async ({ page }) => {
  await page.clock.install()
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await page.setViewportSize({ width: 1280, height: 900 })
  const timestamp = '2026-11-18T00:00:00Z'
  const thread: ApiThread = {
    id: 'thread', kind: 'thread', chat_type: 'thread', channel_tentacle_id: 'trunkline',
    chat_id: 'owner', channel_thread_id: 'thread-key', title: 'Active review', status: 'active',
    project_id: null, handoffs: [], created_at: timestamp, updated_at: timestamp, nested_session_count: 1,
  }
  const other = { ...thread, id: 'other', channel_thread_id: 'other-key', title: 'Other thread', nested_session_count: 0 }
  const parent: ApiConversation = {
    id: 'parent', external_id: null, thread_id: thread.id, agent_tentacle_id: 'claude', subagent_id: '',
    parent_conversation_id: null, name: null, status: 'active', permission_mode: null, effort: null, allowed_tools: [], runs: [],
  }
  const child: ApiConversation = {
    ...parent, id: 'child', subagent_id: 'child-agent', parent_conversation_id: parent.id,
    runs: [{ id: 'child-turn', kind: 'external', conversation_id: 'child', name: null, model_name: null,
      permission_mode: null, cwd: null, parent_run_id: 'turn', parent_tool_call_id: 'spawn', started_at: null }],
  }
  const history: ApiModelMessage[] = [{
    id: 'spawn-message', run_id: 'turn', kind: 'response', timestamp, thread_messages: [],
    parts: [{ part_kind: 'tool-call', tool_name: 'Agent', tool_call_id: 'spawn', args: { description: 'Review the diff' } }],
  }]
  const openingReads: string[] = []
  let metadataReads = 0
  let historyReads = 0
  let olderReads = 0
  let live: WebSocketRoute | undefined
  let activity: WebSocketRoute | undefined
  let user: WebSocketRoute | undefined
  let watching = false
  await page.routeWebSocket(/\/api\/live/, socket => {
    const url = new URL(socket.url())
    if (url.searchParams.get('thread_id') === thread.id) live = socket
    if (url.pathname.endsWith('/activity')) {
      activity = socket
      socket.onMessage(message => {
        const request = JSON.parse(String(message)) as { thread_keys: string[] }
        watching = request.thread_keys.includes('thread-key')
      })
    }
    if (url.pathname.endsWith('/user')) user = socket
  })
  await page.route(url => url.pathname.startsWith('/api/'), route => {
    const { pathname: path, searchParams } = new URL(route.request().url())
    if (path === '/api/auth/me') return route.fulfill({ json: { id: 'owner', username: 'owner' } })
    if (path.startsWith('/api/threads/') && !searchParams.has('cursor') && !path.endsWith('/operations')) openingReads.push(path)
    if (path.endsWith('/other/detail')) return route.fulfill({ json: threadDetail(other) })
    if (path.endsWith('/thread/detail')) return route.fulfill({ json: threadDetail(thread, {
      conversations: [parent, child], model: pageOf([{ ...history[0], id: 'initial', run_id: 'unrelated' }], 2, 'older'),
    }) })
    if (path.endsWith('/threads/thread')) return route.fulfill({ json: thread })
    if (path.endsWith('/threads/other')) return route.fulfill({ json: other })
    if (path.endsWith('/threads')) return route.fulfill({ json: { items: [thread, other], total: 2, has_more: false, next_cursor: '' } })
    if (path.endsWith('/threads/other/conversations')) return route.fulfill({ json: [] })
    if (path.endsWith('/conversations')) {
      metadataReads++
      return route.fulfill({ json: [parent, child] })
    }
    if (path.endsWith('/threads/thread/conversations/messages')) {
      if (searchParams.has('id')) {
        return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: null } })
      }
      const older = searchParams.has('cursor')
      if (older) olderReads++
      else historyReads++
      const items = [{ ...history[0], id: older ? 'earlier' : 'initial', run_id: 'unrelated' }]
      return route.fulfill({ json: { items, total: 2, has_more: !older, next_cursor: older ? null : 'older' } })
    }
    if (path.endsWith('/messages')) return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: null } })
    if (path.endsWith('/config')) return route.fulfill({ json: { path: '/artifacts' } })
    if (path.endsWith('/projects')) return route.fulfill({ json: [] })
    if (path.endsWith('/operations')) return route.fulfill({ json: { source: null, barred: {}, teleport: { destinations: [], routes: {} }, summon: { destinations: [], routes: {} } } })
    if (path.endsWith('/usage') || path.endsWith('/permissions')) return route.fulfill({ json: {} })
    if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
    return route.fulfill({ json: [] })
  })
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  await page.goto(selected ? '/threads/thread' : '/threads/other')
  const row = page.locator('[data-thread-id="child"]')
  await expect.poll(() => Boolean(watching && user && (!selected || live))).toBe(true)
  if (selected) live!.send(JSON.stringify({ event_kind: 'reflex_awake' } satisfies WireEvent))
  activity!.send(JSON.stringify({ key: 'key:thread-key', event: { event_kind: 'run_activity_changed', activity: 'working' }, attention: false }))
  await expect(page.locator('[data-thread-id="thread"]')).toHaveAttribute('data-running')
  await expect(row).toContainText('subagent')
  // Opening a chat preloads one older page. Child events must not fetch another.
  if (selected) await expect.poll(() => olderReads).toBe(1)
  await page.clock.runFor(1_000)
  const initial = { metadataReads, historyReads }
  if (selected) expect(openingReads).toEqual(['/api/threads/thread/detail'])
  await page.clock.fastForward(10_000)
  expect({ metadataReads, historyReads }).toEqual(initial)

  user!.send(JSON.stringify({
    event_kind: 'subagent_started', invocation_id: child.subagent_id, kind: 'subagent', name: 'Explore',
    conversation: {
      id: child.id, thread_id: thread.id, parent_conversation_id: parent.id,
      agent_tentacle_id: child.agent_tentacle_id, subagent_id: child.subagent_id, name: 'Review the diff',
    },
  } satisfies WireEvent))
  await expect(row).toContainText('Review the diff')
  await page.clock.fastForward(5_000)
  expect({ metadataReads, historyReads }).toEqual(initial)

  if (selected) expect(openingReads).toEqual(['/api/threads/thread/detail'])
  if (selected) live!.send(JSON.stringify({ event_kind: 'reflex_asleep' } satisfies WireEvent))
  activity!.send(JSON.stringify({ key: 'key:thread-key', event: { event_kind: 'reflex_asleep' }, attention: false }))
  await expect(page.locator('[data-thread-id="thread"]')).not.toHaveAttribute('data-running')
  await page.clock.runFor(1_000)
  const settled = { metadataReads, historyReads }
  await page.clock.fastForward(10_000)
  expect({ metadataReads, historyReads }).toEqual(settled)
  expect(olderReads).toBe(selected ? 1 : 0)
  expect(errors).toEqual([])
})
