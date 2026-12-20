import assert from 'node:assert/strict'
import { after, afterEach, before, beforeEach, mock, test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { createServer, createServerModuleRunner, type ViteDevServer } from 'vite'
import type { ApiThread, ApiThreadMessage, WireDeferredQuestion, WireEvent } from '../src/lib/api/events.ts'
import type { OlderPage } from '../src/lib/api/live.ts'
import type { LedgerItem, ThreadDetail } from '../src/lib/api/types.ts'
import { LiveSocket, installLiveSocket } from './liveSocket.ts'
import { chatRows } from '../src/features/chat/ledger.ts'

let server: ViteDevServer
let api: typeof import('../src/lib/api/index.ts').api
let batchFeelers: typeof import('../src/lib/api/fold.ts').batchFeelers
let liveThreadDetail: typeof import('../src/lib/api/live.ts').liveThreadDetail
let queryClient: typeof import('../src/lib/queryClient.ts').queryClient
let useConsole: typeof import('../src/state/console.ts').useConsole
let refreshArchivedThreads: typeof import('../src/state/threads.ts').refreshArchivedThreads
let useWorkbench: typeof import('../src/state/workbench.ts').useWorkbench
let useAuth: typeof import('../src/state/auth.ts').useAuth
const originalGlobals = ['document', 'window', 'requestAnimationFrame', 'WebSocket', 'location'].map((key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)] as const)
const detail: ThreadDetail = {
  key: 'thread-a', msgCount: 0, sessions: [], ledger: [], ctxK: 0,
  usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, cacheRate: null },
}
const result: WireEvent = { event_kind: 'run_result', output: 'Hello back', usage: { requests: 1, tool_calls: 0, input_tokens: 1, output_tokens: 1, cache_read_tokens: 0, cache_write_tokens: 0 } }
const tick = () => new Promise((resolve) => setTimeout(resolve, 0))

/** The live socket opened on `query`, once the console has opened it. */
async function socketOn(query: string): Promise<LiveSocket> {
  for (let at = 0; at < 200; at++) {
    const socket = LiveSocket.opened.find((one) => one.url.endsWith(query) && !one.closed)
    if (socket) return socket
    await tick()
  }
  throw new Error(`no live socket opened on ${query}`)
}

before(async () => {
  server = await createServer({
    root: fileURLToPath(new URL('../', import.meta.url)),
    server: { middlewareMode: true, watch: null, ws: false }, appType: 'custom',
  })
  ;({ api } = await server.ssrLoadModule('/src/lib/api/index.ts'))
  ;({ batchFeelers } = await server.ssrLoadModule('/src/lib/api/fold.ts'))
  ;({ liveThreadDetail } = await server.ssrLoadModule('/src/lib/api/live.ts'))
  ;({ queryClient } = await server.ssrLoadModule('/src/lib/queryClient.ts'))
  ;({ useConsole } = await server.ssrLoadModule('/src/state/console.ts'))
  ;({ refreshArchivedThreads } = await server.ssrLoadModule('/src/state/threads.ts'))
  ;({ useWorkbench } = await server.ssrLoadModule('/src/state/workbench.ts'))
  ;({ useAuth } = await server.ssrLoadModule('/src/state/auth.ts'))
})
beforeEach(() => {
  Object.defineProperty(globalThis, 'document', { configurable: true, value: {
    getElementById: () => null,
    startViewTransition() { throw new Error('Thread switches must not snapshot the fixed headers') },
  } })
  Object.defineProperty(globalThis, 'window', { configurable: true, value: { matchMedia: () => ({ matches: false }) } })
  Object.defineProperty(globalThis, 'requestAnimationFrame', { configurable: true, value: () => 0 })
  installLiveSocket()
  mock.method(api, 'getThreadMetrics', async () => detail)
  useConsole.setState({ selThreadId: 'other', detail: null, mgmtSec: '' })
  useWorkbench.getState().reset()
})
afterEach(() => {
  mock.restoreAll()
  queryClient.clear()
  for (const [key, descriptor] of originalGlobals) {
    if (descriptor) Object.defineProperty(globalThis, key, descriptor)
    else Reflect.deleteProperty(globalThis, key)
  }
})
after(async () => { await server?.close() })

test('revisiting a thread displays cached detail before its refresh finishes', async () => {
  let resolve!: (value: ThreadDetail) => void
  const response = new Promise<ThreadDetail>((done) => { resolve = done })
  mock.method(api, 'getThreadDetail', () => response)
  queryClient.setQueryData(['thread-detail', 'thread-a'], detail)
  const switching = useConsole.getState().actions.selectThread('codex', 'thread-a')
  assert.deepEqual(useConsole.getState().detail, detail)
  resolve({ ...detail, msgCount: 2 })
  await switching
  assert.equal(useConsole.getState().detail?.msgCount, 2)
  assert.equal(queryClient.getQueryData<ThreadDetail>(['thread-detail', 'thread-a'])?.msgCount, 2)
})

test('a first visit selects the thread without waiting for data', async () => {
  let resolve!: (value: ThreadDetail) => void
  const response = new Promise<ThreadDetail>((done) => { resolve = done })
  mock.method(api, 'getThreadDetail', () => response)
  const switching = useConsole.getState().actions.selectThread('codex', 'thread-a')
  assert.equal(useConsole.getState().selThreadId, 'thread-a')
  assert.equal(useConsole.getState().detail, null)
  resolve(detail)
  await switching
  assert.deepEqual(useConsole.getState().detail, detail)
})

test('clearing the thread hides workspace files and ignores late opens until the thread returns', async () => {
  mock.method(api, 'getThreadDetail', async () => detail)
  const { selectThread } = useConsole.getState().actions
  const file = { kind: 'file', threadId: 'thread-a', id: 'thread-a:/a', path: '/a', name: 'a' } as const
  await selectThread('codex', file.threadId)
  useWorkbench.getState().open(file)
  await selectThread()
  useWorkbench.getState().open({ ...file, id: 'thread-a:/b', path: '/b', name: 'b' })
  assert.equal(useWorkbench.getState().activeFile, null)
  assert.equal(useWorkbench.getState().split, false)
  await selectThread('codex', file.threadId)
  assert.equal(useWorkbench.getState().shownFile.right, file.id)
  assert.equal(useWorkbench.getState().split, true)
})

test('a thread is shown while its socket opens, and read again once the socket is held', async () => {
  LiveSocket.autoOpen = false
  const id = 'opening-socket'
  let reads = 0
  // A run is saved between the first read and the socket.
  mock.method(api, 'getThreadDetail', async () => ({ ...detail, key: id, msgCount: ++reads }))
  const switching = useConsole.getState().actions.selectThread('codex', id)
  const socket = await socketOn(`thread_id=${id}`)
  for (let at = 0; at < 200 && useConsole.getState().detail?.key !== id; at++) await tick()
  assert.equal(useConsole.getState().detail?.msgCount, 1)
  assert.equal(reads, 1)
  socket.onopen?.()
  await switching
  assert.equal(useConsole.getState().detail?.msgCount, 2)
  assert.equal(reads, 2)
})

test('a turn that settles while the thread is being read has it read again', async () => {
  const id = 'settles-mid-read'
  let land!: (value: ThreadDetail) => void
  const early = new Promise<ThreadDetail>((done) => { land = done })
  let reads = 0
  mock.method(api, 'getThreadDetail', () => reads++ === 0 ? early : Promise.resolve({ ...detail, key: id, msgCount: 2 }))
  const switching = useConsole.getState().actions.selectThread('trunkline', id)
  const watching = await socketOn(`thread_id=${id}`)
  for (let at = 0; at < 200 && reads === 0; at++) await tick()
  watching.deliver({ event_kind: 'reflex_awake' }, result, { event_kind: 'reflex_asleep' })
  // The read under way began before the run was saved.
  land({ ...detail, key: id })
  await switching
  for (let at = 0; at < 200 && useConsole.getState().detail?.msgCount !== 2; at++) await tick()
  assert.equal(useConsole.getState().detail?.msgCount, 2)
  assert.equal(reads, 2)
  assert.deepEqual(useConsole.getState().live, [])
  assert.equal(useConsole.getState().running, false)
})

for (const awake of [true, false]) {
  test(`a run that ends while the thread is being read gives way to that read, ${awake ? 'under its reflex' : 'replayed from a later run'}`, async () => {
    const id = `ends-mid-read-${awake}`
    let land!: (value: ThreadDetail) => void
    const opening = new Promise<ThreadDetail>((done) => { land = done })
    const saved = { ...detail, key: id, msgCount: 2, ledger: [{ kind: 'user', uid: 'first-prompt', text: 'First', who: 'Owner', t: '10:00' }] satisfies LedgerItem[] }
    let reads = 0
    mock.method(api, 'getThreadDetail', () => reads++ === 0 ? opening : Promise.resolve(saved))
    const switching = useConsole.getState().actions.selectThread('trunkline', id)
    const watching = await socketOn(`thread_id=${id}`)
    for (let at = 0; at < 200 && reads === 0; at++) await tick()
    const started: WireEvent = { event_kind: 'run_started', address: {
      channel_tentacle_id: 'trunkline', chat_type: 'thread', chat_id: id, user_id: 'owner', channel_thread_id: null, shared: false,
    } }
    if (awake) watching.deliver({ event_kind: 'reflex_awake' })
    watching.deliver(started, { ...result, output: 'Saved reply' }, { event_kind: 'run_ended' })
    // The read under way already holds the run.
    land(saved)
    await switching
    watching.deliver(started, { event_kind: 'part_start', index: 0, part: { part_kind: 'text', content: 'Hello back' } })
    for (let at = 0; at < 200 && reads < 2; at++) await tick()
    await tick()
    assert.equal(reads, 2)
    assert.equal(useConsole.getState().detail?.msgCount, 2)
    assert.deepEqual(useConsole.getState().live.flatMap(item => item.kind === 'stream' ? [item.text] : []), ['Hello back'])
    assert.equal(useConsole.getState().running, true)
  })
}

test('superseding a pending read keeps the newly selected thread', async () => {
  let resolve!: (value: ThreadDetail) => void
  const first = new Promise<ThreadDetail>((done) => { resolve = done })
  mock.method(api, 'getThreadDetail', (id: string) => id === 'thread-a' ? first : Promise.resolve({ ...detail, key: id }))
  const switching = useConsole.getState().actions.selectThread('codex', 'thread-a')
  await useConsole.getState().actions.selectThread('codex', 'thread-b')
  resolve(detail)
  await switching
  assert.equal(useConsole.getState().selThreadId, 'thread-b')
  assert.equal(useConsole.getState().detail?.key, 'thread-b')
})

test('a new thread adopts its saved identity without a transition or replacing its live messages', async () => {
  mock.method(api, 'getThreadMetrics', async () => ({ usage: { input: 1, output: 1, cacheRead: 0, cacheWrite: 0, cacheRate: 0 }, ctxK: 0 }))
  let sendKey = ''
  const saved: ApiThread = {
    id: 'saved-thread', kind: 'thread', chat_type: 'thread', chat_id: 'owner',
    channel_tentacle_id: 'trunkline', channel_thread_id: null, title: 'hello',
    project_id: null, status: 'active', created_at: '', updated_at: '', handoffs: [],
  }
  const fetch = mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method !== 'POST') return Response.json({ items: [{ ...saved, channel_thread_id: sendKey }], total: 1, has_more: false, next_cursor: '' })
    sendKey ||= useConsole.getState().selThreadId
    const events: WireEvent[] = [
      { event_kind: 'reflex_awake' },
      { event_kind: 'run_started', address: {
        channel_tentacle_id: 'trunkline', chat_type: 'thread', chat_id: 'owner', user_id: 'owner', channel_thread_id: sendKey, shared: false,
      } },
      { event_kind: 'run_result', output: 'Hello back', usage: { requests: 1, tool_calls: 0, input_tokens: 1, output_tokens: 1, cache_read_tokens: 0, cache_write_tokens: 0 } },
      { event_kind: 'reflex_asleep' },
    ]
    queueMicrotask(() => LiveSocket.last().deliver(...events))
    return new Response(null, { status: 202 })
  })
  mock.method(api, 'getThreadDetail', async () => ({
    ...detail, key: 'saved-thread', live: true, sendKey,
    usage: { input: 1, output: 1, cacheRead: 0, cacheWrite: 0, cacheRate: 0 },
    sessions: [{ n: '1', id: 'session', conversationId: 'conversation', route: 'codex', agent: 'codex', model: null, effort: 'high', mode: null, kind: 'entry', t: '', reason: '', status: 'active', tone: 'accent' }],
    ledger: [{ kind: 'user', uid: 'persisted-prompt', text: 'hello', t: '', who: 'operator' }],
  } satisfies ThreadDetail))
  const transition = mock.method(document, 'startViewTransition')
  const actions = useConsole.getState().actions
  queryClient.setQueryData(['routes'], { routes: [] })
  useWorkbench.getState().open({ kind: 'thread', id: 'preview', threadId: 'preview', channelId: 'trunkline' })
  actions.startNewThread()
  actions.setNtRoute({ ntRouteId: 'codex:', ntEffort: 'high' })
  const draft = useConsole.getState().selThreadId
  useWorkbench.getState().move(draft, 'right', null)
  actions.sendDirective('hello')
  const prompt = useConsole.getState().live.find((item) => item.kind === 'user')
  for (let at = 0; at < 200 && useConsole.getState().running; at++) await new Promise((resolve) => setTimeout(resolve, 0))
  assert.equal(useConsole.getState().running, false)
  assert.equal(transition.mock.callCount(), 0)
  assert.equal(useConsole.getState().ntOn, false)
  assert.equal(useConsole.getState().selThreadId, saved.id)
  assert.equal(useWorkbench.getState().threadId, saved.id)
  assert.equal(sendKey, draft)
  assert.deepEqual(useWorkbench.getState().tabs.map(tab => tab.id), ['preview', saved.id])
  assert.equal(useWorkbench.getState().tabs[1]?.pane, 'right')
  assert.equal(useWorkbench.getState().previewThread, 'preview')
  assert.equal(useConsole.getState().detail?.sessions[0].conversationId, 'conversation')
  assert.equal(useConsole.getState().detail?.sessions[0].effort, 'high')
  assert.equal(useConsole.getState().detail?.usage.input, 1)
  assert.deepEqual(useConsole.getState().detail?.ledger, [])
  assert.equal(useConsole.getState().live.find((item) => item.kind === 'user'), prompt)
  assert.equal(useConsole.getState().live.filter((item) => item.kind === 'stream').length, 1)

  actions.sendDirective('continue')
  for (let at = 0; at < 200 && useConsole.getState().running; at++) await new Promise((resolve) => setTimeout(resolve, 0))
  const sent = fetch.mock.calls.filter((call) => call.arguments[1]?.method === 'POST')
  assert.equal(sent.length, 2)
  assert.equal(String(sent[0].arguments[0]), String(sent[1].arguments[0]))
  // Both turns were watched on the key the thread was composed under, before and after it had a row;
  // once it had one, the open thread was watched by it between turns and after them.
  const byKey = `ws://console.test/api/trunkline/live?thread_key=${sendKey}`
  // The watch asks for what an awake kick has not saved yet; a run's own socket reads from then on.
  const byId = 'ws://console.test/api/trunkline/live?replay=batch&thread_id=saved-thread'
  assert.deepEqual(LiveSocket.opened.map((socket) => socket.url), [byKey, byId, byKey, byId])
  assert.equal(transition.mock.callCount(), 0)
  assert.deepEqual(useConsole.getState().live.filter((item) => item.kind === 'user').map((item) => item.text), ['hello', 'continue'])
  assert.equal(useConsole.getState().live.filter((item) => item.kind === 'stream').length, 2)
  assert.equal(useConsole.getState().running, false)
})

const thread: ApiThread = {
  id: 'thread-a', kind: 'thread', chat_type: 'thread', chat_id: 'owner', channel_tentacle_id: 'trunkline',
  channel_thread_id: 'trunkline-a', title: null, project_id: null, status: 'active',
  created_at: '2026-10-09T10:00:00Z', updated_at: '2026-10-09T10:00:00Z', handoffs: [],
  active_agent_tentacle_id: 'claude',
}

test('a draft saved in the background keeps its tab without taking focus from another draft', async () => {
  queryClient.setQueryData(['routes'], { routes: [] })
  const actions = useConsole.getState().actions
  actions.startNewThread()
  const key = useConsole.getState().selThreadId
  mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, init?: RequestInit) => init?.method === 'POST'
    ? new Response(null, { status: 202 }) : Response.json({ items: [{ ...thread, channel_thread_id: key }], total: 1, has_more: false, next_cursor: '' }))
  actions.sendDirective('First')
  const socket = await socketOn(`thread_key=${key}`)
  actions.startNewThread()
  const next = useConsole.getState().selThreadId
  actions.setNtRoute({ ntRouteId: 'codex:', ntEffort: 'high' })
  socket.deliver({ event_kind: 'reflex_awake' }, { event_kind: 'run_started', address: {
    channel_tentacle_id: 'trunkline', chat_type: 'thread', chat_id: 'owner', user_id: 'owner', channel_thread_id: key, shared: false,
  } }, result, { event_kind: 'reflex_asleep' })
  for (let at = 0; at < 200 && !socket.closed; at++) await tick()
  assert.deepEqual(useWorkbench.getState().tabs.map(tab => tab.id), [thread.id, next])
  assert.equal(useConsole.getState().selThreadId, next)
  assert.equal(useWorkbench.getState().threadId, next)
  assert.equal(useConsole.getState().ntEffort, 'high')
  assert.deepEqual(useConsole.getState().live, [])
})

const said = (id: string): ApiThreadMessage => ({
  kind: 'message', id, thread_id: 'thread-a', platform_message_id: null, reply_id: '', happened_at: '2026-10-09T10:00:00Z',
  direction: 'inbound', actor_kind: 'human', agent_tentacle_id: null, sender: null, segments: [],
  message_text: id, created_at: '2026-10-09T10:00:00Z',
})
const opened = (unbound: ApiThreadMessage[], cursor: string | null) =>
  liveThreadDetail({
    thread, modelMessages: [], unbound, cursors: { model: null, unbound: cursor }, totals: { model: 0, unbound: 4 },
    conversations: [], projects: [], batches: [], usage: {},
  })
const older = (id: string, cursor: string | null): OlderPage => ({
  read: 'unbound', page: { items: [said(id)], total: 4, next_cursor: cursor ?? 'end', has_more: cursor !== null },
})
const settle = async () => {
  for (let tick = 0; tick < 5; tick++) await new Promise((done) => setTimeout(done, 0))
}

test('archived history opens and resumes without a socket until the thread is restored', async () => {
  const row = { ...thread, id: 'archived', status: 'archived' as const }
  const key = ['opened-thread', row.id]
  queryClient.setQueryData(key, row)
  const saved = opened([said('saved')], null)
  const reads = mock.method(api, 'getThreadDetail', async () =>
    liveThreadDetail({ ...saved.reads!, thread: queryClient.getQueryData<ApiThread>(key)! }))
  const actions = useConsole.getState().actions
  await actions.selectThread('trunkline', row.id)
  actions.sendDirective('should not be sent')
  await actions.resumeLiveUpdates()
  assert.equal(reads.mock.callCount(), 1)
  assert.equal(useConsole.getState().detail?.sendKey, undefined)
  assert.equal(useConsole.getState().detail?.ledger.length, 1)
  assert.deepEqual(useConsole.getState().live, [])
  assert.equal(LiveSocket.opened.length, 0)

  await refreshArchivedThreads({ threadId: row.id, status: 'active' })
  const watching = await socketOn('thread_id=archived')
  assert.equal(useConsole.getState().detail?.sendKey, row.channel_thread_id)
  watching.deliver({ event_kind: 'reflex_awake' }, result)
  assert.ok(useConsole.getState().live.length)
  await refreshArchivedThreads({ threadId: row.id, status: 'archived' })
  await actions.resumeLiveUpdates()
  assert.ok(watching.closed)
  assert.equal(LiveSocket.opened.length, 1)
  assert.deepEqual(useWorkbench.getState().tabs, [])
  assert.equal(useConsole.getState().selThreadId, '')
  assert.equal(useConsole.getState().running, false)
  assert.deepEqual(useConsole.getState().live, [])
  assert.equal(useConsole.getState().detail?.sendKey, undefined)
})

test('archiving closes every conversation of the thread and selects the next remaining tab', async () => {
  mock.method(api, 'getThreadDetail', async (id: string) => ({ ...detail, key: id }))
  const { selectThread } = useConsole.getState().actions
  const { pin } = useWorkbench.getState()
  await selectThread('trunkline', 'right')
  pin('right')
  await selectThread('trunkline', 'archive')
  pin('archive')
  await selectThread('trunkline', 'archive', 'down', 'nested')
  pin('archive/nested')
  await selectThread('trunkline', 'left')
  await selectThread('trunkline', 'archive', 'down', 'nested')
  await refreshArchivedThreads({ threadId: 'archive', status: 'archived' })
  assert.deepEqual(useWorkbench.getState().tabs.map(tab => tab.id), ['left', 'right'])
  assert.equal(useConsole.getState().selThreadId, 'right')
  assert.equal(useConsole.getState().selConversationId, undefined)
})

test('archiving a project detaches a parked run without disturbing the open thread', async () => {
  const row = { ...thread, id: 'parked', project_id: 'project' }
  queryClient.setQueryData(['opened-thread', row.id], row)
  mock.method(api, 'getThreadDetail', async (id: string) => ({ ...detail, key: id, live: true, sendKey: id }))
  mock.method(globalThis, 'fetch', async () => new Response(null, { status: 202 }))
  const actions = useConsole.getState().actions
  await actions.selectThread('trunkline', row.id)
  useWorkbench.getState().pin(row.id)
  actions.sendDirective('continue')
  const run = await socketOn('thread_key=parked')
  await actions.selectThread('trunkline', 'other-open')
  const other = await socketOn('thread_id=other-open')
  await refreshArchivedThreads({ projectId: 'project' })
  assert.deepEqual(useWorkbench.getState().tabs.map(tab => tab.id), ['other-open'])
  assert.ok(run.closed)
  assert.ok(!other.closed)
  await actions.selectThread('trunkline', row.id)
  assert.ok(LiveSocket.opened.every(socket => socket.closed))
  assert.deepEqual(useConsole.getState().live, [])
  assert.equal(useConsole.getState().running, false)
})

test('catch-up keeps older pages that arrived in flight and counts newly bound chat only once', async () => {
  let current = opened([said('m4')], 'c4')
  mock.method(globalThis, 'fetch', async (input: RequestInfo | URL) => {
    const url = new URL(String(input), 'http://console.test')
    if (url.pathname.endsWith('/conversations/messages')) {
      const request = { id: 'm5', run_id: 'run', kind: 'request', timestamp: null, parts: [], thread_messages: [said('m4')] }
      return Response.json({ items: [request], total: 1, has_more: false, next_cursor: '' })
    }
    if (url.pathname.endsWith('/messages')) {
      assert.equal(url.searchParams.get('id'), '{"gt":"m4"}')
      current = opened([said('m3'), said('m4')], 'c3')
      return Response.json({ items: [said('m6'), said('m7')], total: 2, has_more: false, next_cursor: 'filtered' })
    }
    return Response.json(url.pathname.endsWith('/thread-a') ? thread : [])
  })
  const detail = await api.getThreadDetail(thread.id, undefined, () => current.reads)
  assert.deepEqual(detail.reads?.unbound.map(row => row.id), ['m3', 'm6', 'm7'])
  assert.equal(detail.reads?.cursors.unbound, 'c3')
  assert.deepEqual(detail.reads?.totals, { model: 1, unbound: 5 })
  assert.equal(detail.msgCount, 6)
})

for (const count of [1, 43]) {
  test(`a watched run appends ${count} saved rows without evicting loaded history`, async () => {
    const watched = { ...thread, id: `watched-${count}` }
    const messages = Array.from({ length: 80 + count }, (_, index) => ({
      id: `m${String(index).padStart(3, '0')}`, run_id: 'run', kind: 'response' as const, timestamp: watched.created_at,
      parts: [{ part_kind: 'text' as const, content: `Answer ${index}` }], thread_messages: [],
    }))
    const opening = liveThreadDetail({
      ...opened([], null).reads!, thread: watched, modelMessages: messages.slice(0, 80),
      cursors: { model: 'older', unbound: null }, totals: { model: 100, unbound: 0 },
    })
    const read = mock.method(api, 'getThreadDetail', async () => opening)
    await useConsole.getState().actions.selectThread('trunkline', watched.id)
    read.mock.restore()
    useConsole.setState({ ledgerN: 60 })
    const queries: Record<string, string>[] = []
    mock.method(globalThis, 'fetch', async (input: RequestInfo | URL) => {
      const { pathname, searchParams } = new URL(String(input), 'http://console.test')
      if (pathname.endsWith('/conversations/messages')) {
        queries.push(Object.fromEntries(searchParams))
        const start = searchParams.has('cursor') ? 120 : 80
        const items = searchParams.has('id') || searchParams.has('cursor') ? messages.slice(start, start + 40) : messages.slice(-40).reverse()
        return Response.json({ items, total: count, has_more: start + 40 < messages.length, next_cursor: 'more' })
      }
      if (pathname.endsWith('/messages')) return Response.json({ items: [], total: 0, has_more: false, next_cursor: '' })
      return Response.json(pathname.endsWith(watched.id) ? watched : [])
    })
    const watching = await socketOn(`thread_id=${watched.id}`)
    watching.deliver({ event_kind: 'reflex_awake' }, result, { event_kind: 'reflex_asleep' })
    await settle()
    const { detail, ledgerN, running, live } = useConsole.getState()
    assert.equal(running, false)
    assert.deepEqual(live, [])
    assert.equal(detail?.ledger.length, 80 + count)
    assert.equal(detail?.ledger[20]?.uid, opening.ledger.at(-60)?.uid)
    assert.equal(ledgerN, Math.min(60 + count, 80))
    assert.equal(detail?.ledger.at(-1)?.uid, `${messages.at(-1)!.id}.0`)
    assert.equal(detail?.reads?.cursors.model, 'older')
    assert.equal(detail?.reads?.totals.model, 100 + count)
    assert.deepEqual(queries, [
      { id: '{"gt":"m079"}', order_by: '+id', limit: '40' },
      ...(count > 40 ? [{ cursor: 'more', limit: '40' }] : []),
    ])
  })
}

test('settlement refreshes from the pending command without duplicating it or dropping earlier chat', async () => {
  const command = { ...said('m3'), kind: 'command' as const, outcome: null }
  const previous = opened([said('m2'), command, said('m4')], 'older')
  const completed = { ...command, outcome: { status: 'completed', segments: [{ type: 'text', data: { text: 'Done' } }] } }
  mock.method(globalThis, 'fetch', async (input: RequestInfo | URL) => {
    const { pathname, searchParams } = new URL(String(input), 'http://console.test')
    if (pathname.endsWith('/conversations/messages')) return Response.json({ items: [], total: 0, has_more: false, next_cursor: '' })
    if (pathname.endsWith('/messages')) {
      assert.deepEqual(Object.fromEntries(searchParams), { unbound: 'true', id: '{"ge":"m3"}', order_by: '+id', limit: '40' })
      return Response.json({ items: [completed, said('m4'), said('m5')], total: 3, has_more: false, next_cursor: '' })
    }
    return Response.json(pathname.endsWith('/thread-a') ? thread : [])
  })
  const saved = await api.getThreadDetail(thread.id, undefined, () => previous.reads, 'settle')
  assert.deepEqual(saved.reads?.unbound, [said('m2'), completed, said('m4'), said('m5')])
  assert.equal(saved.reads?.cursors.unbound, 'older')
  assert.equal(saved.reads?.totals.unbound, 5)
  assert.equal(saved.ledger.filter(item => item.uid === 'm3.outcome').length, 1)
})

test('a gap larger than one page restarts at the newest scoped page without walking the gap', async () => {
  const previous = { ...opened([], null).reads!, conversationId: 'child', modelMessages: [
    { id: 'm1', run_id: 'run', kind: 'request' as const, timestamp: null, parts: [], thread_messages: [] },
  ] }
  const queries: URLSearchParams[] = []
  mock.method(globalThis, 'fetch', async (input: RequestInfo | URL) => {
    const url = new URL(String(input), 'http://console.test')
    if (!url.pathname.endsWith('/messages')) return Response.json(url.pathname.endsWith('/thread-a') ? thread : [])
    assert.equal(url.pathname, '/api/trunkline/threads/thread-a/conversations/child/messages')
    queries.push(url.searchParams)
    const filtered = url.searchParams.has('id')
    const items = [{ ...previous.modelMessages[0], id: filtered ? 'm2' : 'm9' }]
    return Response.json({ items, total: filtered ? 41 : 42, has_more: true, next_cursor: filtered ? 'filtered' : 'older' })
  })
  const detail = await api.getThreadDetail(thread.id, 'child', () => previous)
  assert.deepEqual(queries.map(params => Object.fromEntries(params)), [{ id: '{"gt":"m1"}', order_by: '+id', limit: '40' }, { limit: '40' }])
  assert.deepEqual(detail.reads?.modelMessages.map(row => row.id), ['m9'])
  assert.equal(detail.reads?.cursors.model, 'older')
  assert.equal(detail.msgCount, 42)
})

test('preloading buffers two chunks without advancing the visible history or its cursor', async () => {
  const pages: Record<string, OlderPage> = { c4: older('m3', 'c3'), c3: older('m2', 'c2'), c2: older('m1', null) }
  const asked: string[] = []
  mock.method(api, 'getThreadDetail', () => Promise.resolve(opened([said('m4')], 'c4')))
  mock.method(api, 'olderPage', (_: string, read: string, cursor: string, _conversation: string | undefined, limit: number) => {
    assert.equal(limit, 80)
    asked.push(`${read}:${cursor}`)
    return Promise.resolve(pages[cursor])
  })
  await useConsole.getState().actions.selectThread('trunkline', 'thread-a')
  await settle()
  assert.deepEqual(asked, [])
  useConsole.getState().actions.preloadOlder()
  useConsole.getState().actions.preloadOlder()
  await settle()
  assert.deepEqual(asked, ['unbound:c4'])
  assert.equal(useConsole.getState().detail?.reads?.cursors.unbound, 'c4')
  assert.deepEqual(useConsole.getState().detail?.ledger.map(item => item.kind === 'user' && item.text), ['m4'])
  useConsole.getState().actions.reportThreadError('thread-a', 'An error after m4')
  useConsole.getState().actions.loadOlder()
  useConsole.getState().actions.loadOlder()
  await settle()
  assert.deepEqual(asked, ['unbound:c4'])
  const held = useConsole.getState().detail
  assert.deepEqual(held?.ledger.map((item) => item.kind === 'user' && item.text), ['m3', 'm4'])
  assert.deepEqual(chatRows(held?.ledger ?? [], [], useConsole.getState().notices).map(item => 'text' in item ? item.text : ''), ['m3', 'm4', 'An error after m4'])
  assert.equal(held?.earlier, true)
  // A revisit opens on what was read, not on the first page alone.
  assert.equal(queryClient.getQueryData<ThreadDetail>(['thread-detail', 'thread-a'])?.ledger.length, 2)
})

test('a buffered page belongs to the selected thread even when cursor values repeat', async () => {
  mock.method(api, 'getThreadDetail', async (id: string) => ({ ...opened([said('m4')], 'c4'), key: id }))
  mock.method(api, 'olderPage', async (id: string) => older(id, null))
  const { selectThread, preloadOlder, loadOlder } = useConsole.getState().actions
  await selectThread('trunkline', 'thread-a')
  preloadOlder()
  await selectThread('trunkline', 'thread-b')
  loadOlder()
  await settle()
  assert.deepEqual(useConsole.getState().detail?.ledger.map(item => item.kind === 'user' && item.text), ['thread-b', 'm4'])
})

test('opening a short ledger at its bottom does not fetch older pages', async () => {
  mock.method(api, 'getThreadDetail', async () => opened([said('m4')], 'c4'))
  const readOlder = mock.method(api, 'olderPage', async () => older('m3', null))
  await useConsole.getState().actions.selectThread('trunkline', 'thread-a')
  const log = { scrollHeight: 960, clientHeight: 900, scrollTop: 60, style: { overflowAnchor: '' }, hasAttribute: () => false }
  mock.method(document, 'getElementById', (id: string) => id === 'trk-chatlog' ? log : null)
  useConsole.getState().actions.onChatScroll(log.scrollTop)
  await settle()
  assert.equal(readOlder.mock.callCount(), 0)
  log.scrollTop = 0
  useConsole.getState().actions.onChatScroll(log.scrollTop)
  await settle()
  assert.equal(readOlder.mock.callCount(), 1)
  assert.equal(useConsole.getState().ledgerN, 2)
})

test('a page landing after the reader moved on is dropped', async () => {
  let land!: (page: OlderPage) => void
  mock.method(api, 'getThreadDetail', (id: string) =>
    Promise.resolve(id === 'thread-a' ? opened([said('m4')], 'c4') : { ...detail, key: id }))
  mock.method(api, 'olderPage', () => new Promise((done) => { land = done }))
  await useConsole.getState().actions.selectThread('trunkline', 'thread-a')
  useConsole.getState().actions.loadOlder()
  await useConsole.getState().actions.selectThread('codex', 'thread-b')
  land(older('m3', null))
  await settle()
  assert.equal(useConsole.getState().detail?.key, 'thread-b')
  assert.equal(queryClient.getQueryData<ThreadDetail>(['thread-detail', 'thread-a'])?.ledger.length, 1)
})

test('a run left streaming writes on while the reader is away, and is there on returning', async () => {
  const live = (id: string): ThreadDetail => ({ ...detail, key: id, live: true, sendKey: `${id}-key` })
  mock.method(api, 'getThreadDetail', async (id: string) => live(id))
  mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, init?: RequestInit) =>
    init?.method === 'POST' ? new Response(null, { status: 202 }) : Response.json([]))
  for (const id of ['thread-a', 'thread-b']) queryClient.setQueryData(['thread-detail', id], live(id))
  const actions = useConsole.getState().actions
  await actions.selectThread('trunkline', 'thread-a')
  actions.sendDirective('carry on')
  const run = await socketOn('thread_key=thread-a-key')

  await actions.selectThread('trunkline', 'thread-b')
  run.deliver({ event_kind: 'reflex_awake' }, result)
  assert.equal(useConsole.getState().live.length, 0)
  await actions.selectThread('trunkline', 'thread-a')

  assert.ok(useConsole.getState().live.some((item) => item.kind === 'stream' && item.text === 'Hello back'))
  assert.equal(useConsole.getState().running, true)
  run.deliver({ event_kind: 'reflex_asleep' })
  for (let at = 0; at < 200 && useConsole.getState().running; at++) await tick()
  assert.equal(useConsole.getState().running, false)
})

test('the open thread shows a run kicked elsewhere, and reads its ledger again once it settles', async () => {
  const settled: ThreadDetail = { ...detail, key: 'watched', ledger: [{ kind: 'user', uid: 'from-slack', text: 'asked on slack', t: '', who: 'someone' } as LedgerItem] }
  const opening: ThreadDetail = { ...detail, key: 'watched' }
  const getDetail = mock.method(api, 'getThreadDetail', async () => opening)
  queryClient.setQueryData(['thread-detail', 'watched'], opening)
  await useConsole.getState().actions.selectThread('slack', 'watched')
  const watching = await socketOn('thread_id=watched')

  watching.deliver({ event_kind: 'reflex_awake' }, result)
  assert.equal(useConsole.getState().running, true)
  assert.ok(useConsole.getState().live.some((item) => item.kind === 'stream' && item.text === 'Hello back'))
  getDetail.mock.mockImplementation(async () => settled)
  watching.deliver({ event_kind: 'reflex_asleep' })
  for (let at = 0; at < 200 && useConsole.getState().running; at++) await tick()

  assert.equal(useConsole.getState().running, false)
  assert.deepEqual(useConsole.getState().live, [])
  assert.deepEqual(useConsole.getState().detail?.ledger, settled.ledger)
})

test('a card answered anywhere else stops waiting here', async () => {
  const question: WireDeferredQuestion = {
    id: 'first', kind: 'question', status: 'pending', tool_name: 'AskUserQuestion', tool_call_id: 'q', position: 0,
    args: { question: 'Ship it?', choices: ['Yes', 'No'] },
  }
  const [card] = batchFeelers('batch', [question], [])
  const asking: ThreadDetail = { ...detail, key: 'asking', ledger: [{ ...card, uid: 'card' } as LedgerItem] }
  mock.method(api, 'getThreadDetail', async () => asking)
  queryClient.setQueryData(['thread-detail', 'asking'], asking)
  await useConsole.getState().actions.selectThread('slack', 'asking')
  const watching = await socketOn('thread_id=asking')

  watching.deliver({ event_kind: 'action_batch_answered', batch_id: 'batch', approvals: {}, answers: { first: 'Yes' } })
  const [open] = useConsole.getState().detail?.ledger ?? []
  assert.equal(open.kind === 'ask' && open.state, 'waiting')
  watching.deliver({ event_kind: 'action_batch_updated', batch_id: 'batch', closed: true, questions: [{ ...question, status: 'answered', result: 'Yes' }], approvals: [] })

  const [answered] = useConsole.getState().detail?.ledger ?? []
  assert.equal(answered.kind === 'ask' && answered.state, 'answered')
  assert.deepEqual(answered.kind === 'ask' && answered.questions.map((q) => q.answer), ['Yes'])
})

test('form drafts stay editable and a batch closure removes waiting cards', async () => {
  const question: WireDeferredQuestion = {
    id: 'field', kind: 'question', status: 'pending', tool_name: 'acp_elicitation', tool_call_id: 'q', position: 0,
    args: { question: 'Count?' },
  }
  const cards = batchFeelers('form', [question], [{ id: 'permission', kind: 'approval', status: 'pending', tool_name: 'shell', tool_call_id: 'a', args: { tool_name: 'shell' } }])
  const asking: ThreadDetail = { ...detail, key: 'form', ledger: cards.map((card, i) => ({ ...card, uid: `form-${i}` }) as LedgerItem) }
  mock.method(api, 'getThreadDetail', async () => asking)
  queryClient.setQueryData(['thread-detail', 'form'], asking)
  await useConsole.getState().actions.selectThread('slack', 'form')
  const watching = await socketOn('thread_id=form')

  watching.deliver({ event_kind: 'action_batch_answered', batch_id: 'form', approvals: {}, answers: { field: '0' } })
  const pending = useConsole.getState().detail?.ledger[0]
  assert.equal(pending?.kind === 'ask' && pending.state, 'waiting')
  watching.deliver({ event_kind: 'action_batch_updated', batch_id: 'form', closed: false, questions: [{ ...question, result: '0', args: { ...question.args, error: 'Must be positive' } }], approvals: [] })
  const [draft] = useConsole.getState().detail?.ledger ?? []
  assert.equal(draft.kind === 'ask' && draft.questions[0].answer, '0')
  assert.equal(draft.kind === 'ask' && draft.questions[0].error, 'Must be positive')
  assert.equal(draft.kind === 'ask' && draft.state, 'waiting')

  watching.deliver({ event_kind: 'action_batch_updated', batch_id: 'form', closed: true, questions: [{ ...question, status: 'expired' }], approvals: [{ id: 'permission', kind: 'approval', status: 'expired', tool_name: 'shell', tool_call_id: 'a', args: { tool_name: 'shell' } }] })
  const settled = useConsole.getState().detail?.ledger ?? []
  assert.deepEqual(settled.map(item => 'state' in item && item.state), ['closed', 'closed'])
})

test('a run streaming on the open thread comes over its own socket alone, and the watch returns after', async () => {
  const live: ThreadDetail = { ...detail, key: 'solo', live: true, sendKey: 'solo-key' }
  mock.method(api, 'getThreadDetail', async () => live)
  mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, init?: RequestInit) =>
    init?.method === 'POST' ? new Response(null, { status: 202 }) : Response.json([]))
  queryClient.setQueryData(['thread-detail', 'solo'], live)
  const actions = useConsole.getState().actions
  await actions.selectThread('trunkline', 'solo')
  const watching = await socketOn('thread_id=solo')

  actions.sendDirective('carry on')
  const run = await socketOn('thread_key=solo-key')
  assert.ok(watching.closed)
  run.deliver({ event_kind: 'reflex_awake' }, result, { event_kind: 'reflex_asleep' })
  for (let at = 0; at < 200 && useConsole.getState().running; at++) await tick()

  assert.ok(run.closed)
  assert.notEqual(await socketOn('thread_id=solo'), watching)
})

test('steering uses the current socket and queued directives wait for successive sleeps', async () => {
  const id = 'followups'
  const live = { ...detail, key: id, live: true, sendKey: 'followups-key' }
  mock.method(api, 'getThreadDetail', async () => live)
  const posts: { text: string; attachment_ids?: string[]; reply?: { id: string; content: string } }[] = []
  mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method !== 'POST') return Response.json([])
    posts.push(JSON.parse(String(init.body)))
    return new Response(null, { status: 202 })
  })
  const actions = useConsole.getState().actions
  await actions.selectThread('trunkline', id)
  actions.sendDirective('first')
  const run = await socketOn('thread_key=followups-key')
  await tick()
  run.deliver({ event_kind: 'reflex_awake' }, { event_kind: 'run_ready' })
  useConsole.setState({ quote: { id: 'original', text: 'quoted' } })
  actions.sendDirective('second', ['file'], { delivery: 'queue' })
  actions.sendDirective('delete me', [], { delivery: 'queue' })
  actions.sendDirective('third', [], { delivery: 'queue' })
  actions.removeDirective(id, useConsole.getState().queuedDirectives[id][1].messageId)
  actions.sendDirective('adjust', [], { delivery: 'steer' })
  await tick()
  assert.deepEqual(posts.map(p => p.text), ['first', 'adjust'])
  assert.equal(LiveSocket.last(), run)
  assert.equal(run.closed, false)
  assert.deepEqual(useConsole.getState().live.filter(i => i.kind === 'user').map(i => i.text), ['first', 'adjust'])
  run.deliver(result, { event_kind: 'run_ended', outcome: 'completed' })
  await tick()
  assert.equal(posts.length, 2)
  run.deliver({ event_kind: 'reflex_asleep', outcome: 'completed' })
  for (let at = 0; at < 100 && posts.length < 3; at++) await tick()
  assert.equal(posts[2].text, 'second')
  assert.deepEqual(posts[2].attachment_ids, ['file'])
  assert.deepEqual(posts[2].reply, { id: 'original', content: 'quoted' })
  LiveSocket.last().deliver({ event_kind: 'reflex_awake' }, result, { event_kind: 'reflex_asleep', outcome: 'completed' })
  for (let at = 0; at < 100 && posts.length < 4; at++) await tick()
  assert.deepEqual(posts.map(p => p.text), ['first', 'adjust', 'second', 'third'])
  LiveSocket.last().deliver({ event_kind: 'reflex_awake' }, result, { event_kind: 'reflex_asleep', outcome: 'completed' })
  await tick()
  assert.equal(useConsole.getState().running, false)
  assert.deepEqual(useConsole.getState().queuedDirectives[id], [])
})

test('a queued follow-up runs on its own thread while another tab is open', async () => {
  const live = (id: string) => ({ ...detail, key: id, live: true, sendKey: id + '-key' })
  mock.method(api, 'getThreadDetail', async (id: string) => live(id))
  const posts: string[] = []
  mock.method(globalThis, 'fetch', async (url: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method !== 'POST') return Response.json([])
    posts.push(String(url))
    return new Response(null, { status: 202 })
  })
  const actions = useConsole.getState().actions
  await actions.selectThread('trunkline', 'background')
  actions.sendDirective('first')
  const run = await socketOn('thread_key=background-key')
  await tick()
  run.deliver({ event_kind: 'reflex_awake' }, { event_kind: 'run_ready' })
  actions.sendDirective('later', [], { delivery: 'queue' })
  await actions.selectThread('trunkline', 'foreground')
  run.deliver(result, { event_kind: 'reflex_asleep', outcome: 'completed' })
  for (let at = 0; at < 100 && posts.length < 2; at++) await tick()
  assert.deepEqual(posts, Array(2).fill('/api/trunkline/threads/background-key/messages'))
  const second = await socketOn('thread_key=background-key')
  assert.notEqual(second, run)
  assert.equal(useConsole.getState().selThreadId, 'foreground')
  assert.deepEqual(useConsole.getState().live, [])
  assert.equal(useConsole.getState().running, false)
  await actions.selectThread('trunkline', 'background')
  assert.deepEqual(useConsole.getState().live.filter(i => i.kind === 'user').map(i => i.text), ['first', 'later'])
  second.deliver({ event_kind: 'reflex_awake' }, result, { event_kind: 'reflex_asleep', outcome: 'completed' })
  await tick()
})

test('a cancelled watch keeps its queue until the user resumes it', async () => {
  const id = 'cancelled-queue'
  mock.method(api, 'getThreadDetail', async () => ({ ...detail, key: id, live: true, sendKey: 'cancelled-key' }))
  const post = mock.method(globalThis, 'fetch', async () => new Response(null, { status: 202 }))
  const actions = useConsole.getState().actions
  await actions.selectThread('trunkline', id)
  const watch = await socketOn('thread_id=' + id)
  watch.deliver({ event_kind: 'reflex_awake' }, { event_kind: 'run_ready' })
  actions.sendDirective('wait', [], { delivery: 'queue' })
  watch.deliver({ event_kind: 'reflex_asleep', outcome: 'cancelled' })
  await tick()
  assert.equal(post.mock.callCount(), 0)
  assert.equal(useConsole.getState().queuedDirectives[id][0].text, 'wait')
  actions.sendNext(id)
  const run = await socketOn('thread_key=cancelled-key')
  await tick()
  assert.equal(post.mock.callCount(), 1)
  run.deliver({ event_kind: 'reflex_awake' }, result, { event_kind: 'reflex_asleep', outcome: 'completed' })
  await tick()
})

test('a driven run reads its persisted usage when it settles and after reopening', async () => {
  const live: ThreadDetail = { ...detail, key: 'solo', live: true, sendKey: 'solo-key' }
  const recorded: ThreadDetail = {
    ...live,
    usage: { input: 500000, output: 4588, cacheRead: 464192, cacheWrite: 0, cacheRate: 464192 / 500000 },
    ctxK: 24,
    contextWindow: 262144,
  }
  const getDetail = mock.method(api, 'getThreadDetail', async () => live)
  const metrics = mock.method(api, 'getThreadMetrics', async () => recorded)
  mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, init?: RequestInit) =>
    init?.method === 'POST' ? new Response(null, { status: 202 }) : Response.json([]))
  queryClient.setQueryData(['thread-detail', 'solo'], live)
  const actions = useConsole.getState().actions
  await actions.selectThread('trunkline', 'solo')
  const openingReads = getDetail.mock.callCount()

  actions.sendDirective('carry on')
  const run = await socketOn('thread_key=solo-key')
  run.deliver(
    { event_kind: 'reflex_awake' },
    { ...result, output: 'done' },
  )
  assert.deepEqual(useConsole.getState().detail?.usage, live.usage)
  assert.equal(getDetail.mock.callCount(), openingReads)
  getDetail.mock.mockImplementation(async () => recorded)
  run.deliver({ event_kind: 'reflex_asleep' })
  for (let at = 0; at < 200 && useConsole.getState().running; at++) await tick()

  assert.deepEqual(useConsole.getState().detail?.usage, recorded.usage)
  assert.equal(useConsole.getState().detail?.ctxK, recorded.ctxK)
  assert.equal(useConsole.getState().detail?.contextWindow, recorded.contextWindow)
  assert.equal(getDetail.mock.callCount(), openingReads)
  assert.equal(metrics.mock.callCount(), 1)
  assert.ok(useConsole.getState().live.some((item) => item.kind === 'stream' && item.text === 'done'))

  await actions.selectThread('trunkline', 'solo')
  assert.deepEqual(useConsole.getState().detail?.usage, recorded.usage)
  assert.equal(useConsole.getState().detail?.ctxK, recorded.ctxK)
  assert.equal(useConsole.getState().detail?.contextWindow, recorded.contextWindow)
})

test('a persisted usage read cannot update the thread selected while it was pending', async () => {
  const live: ThreadDetail = { ...detail, key: 'refreshing', live: true, sendKey: 'refreshing-key' }
  const other: ThreadDetail = { ...detail, key: 'other', ctxK: 12 }
  const getDetail = mock.method(api, 'getThreadDetail', async (id: string) => id === 'refreshing' ? live : other)
  mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, init?: RequestInit) =>
    init?.method === 'POST' ? new Response(null, { status: 202 }) : Response.json([]))
  queryClient.setQueryData(['thread-detail', 'refreshing'], live)
  const actions = useConsole.getState().actions
  await actions.selectThread('trunkline', 'refreshing')
  actions.sendDirective('carry on')
  const run = await socketOn('thread_key=refreshing-key')

  let resolve!: (value: ThreadDetail) => void
  const reading = new Promise<ThreadDetail>((done) => { resolve = done })
  const metrics = mock.method(api, 'getThreadMetrics', () => reading)
  run.deliver({ event_kind: 'reflex_awake' }, result, { event_kind: 'reflex_asleep' })
  for (let at = 0; at < 200 && metrics.mock.callCount() < 1; at++) await tick()
  assert.equal(getDetail.mock.callCount(), 2)
  assert.equal(metrics.mock.callCount(), 1)

  await actions.selectThread('trunkline', 'other')
  resolve({ ...live, ctxK: 99 })
  await tick()

  assert.equal(useConsole.getState().selThreadId, 'other')
  assert.deepEqual(useConsole.getState().detail, other)
})

test('a run follows the first reflex its socket sees wake, not the end of one already awake', async () => {
  const live: ThreadDetail = { ...detail, key: 'late', live: true, sendKey: 'late-key' }
  mock.method(api, 'getThreadDetail', async () => live)
  mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, init?: RequestInit) =>
    init?.method === 'POST' ? new Response(null, { status: 202 }) : Response.json([]))
  queryClient.setQueryData(['thread-detail', 'late'], live)
  const actions = useConsole.getState().actions
  await actions.selectThread('trunkline', 'late')

  actions.sendDirective('carry on')
  const run = await socketOn('thread_key=late-key')
  // The end of a reflex that woke before the socket opened, then the run's own.
  run.deliver({ ...result, output: 'Not this one' }, { event_kind: 'reflex_asleep' })
  await tick()
  assert.equal(useConsole.getState().running, true)
  run.deliver({ event_kind: 'reflex_awake' }, result, { event_kind: 'reflex_asleep' })
  for (let at = 0; at < 200 && useConsole.getState().running; at++) await tick()

  const replies = useConsole.getState().live.filter((item) => item.kind === 'stream')
  assert.deepEqual(replies.map((item) => item.kind === 'stream' && item.text), ['Hello back'])
})

test('artifact availability outside a turn deduplicates events and saved history', async () => {
  mock.method(api, 'getThreadDetail', async () => ({ ...detail, ledger: [{ kind: 'artifact', uid: 'saved-row', artifactId: 'saved-app' }] } satisfies ThreadDetail))
  await useConsole.getState().actions.selectThread('codex', 'thread-a')
  const socket = await socketOn('thread_id=thread-a')
  socket.deliver(
    { event_kind: 'artifact_available', message_id: 'saved-row', artifact_id: 'saved-app' },
    { event_kind: 'artifact_available', message_id: 'new-row', artifact_id: 'new-app' },
    { event_kind: 'artifact_available', message_id: 'new-row', artifact_id: 'new-app' },
    { event_kind: 'artifact_available', message_id: 'second-row', artifact_id: 'new-app' },
  )
  assert.deepEqual(useConsole.getState().live.filter((item) => item.kind === 'artifact'), [
    { kind: 'artifact', uid: 'new-row', artifactId: 'new-app' },
    { kind: 'artifact', uid: 'second-row', artifactId: 'new-app' },
  ])
})

for (const nextTurn of [false, true]) {
  test(`history refresh preserves new artifacts ${nextTurn ? 'while the next turn streams' : 'after the turn settles'}`, async () => {
    const opening = { ...detail, key: `artifact-refresh-${nextTurn}` }
    const getDetail = mock.method(api, 'getThreadDetail', async () => opening)
    await useConsole.getState().actions.selectThread('codex', opening.key)
    const watching = await socketOn(`thread_id=${opening.key}`)
    let resolve!: (value: ThreadDetail) => void
    const reloading = new Promise<ThreadDetail>((done) => { resolve = done })
    getDetail.mock.mockImplementation(() => reloading)
    watching.deliver(
      { event_kind: 'reflex_awake' }, result,
      { event_kind: 'artifact_available', message_id: 'saved-row', artifact_id: 'saved-app' },
      { event_kind: 'reflex_asleep' },
      { event_kind: 'artifact_available', message_id: 'new-row', artifact_id: 'new-app' },
    )
    if (nextTurn) watching.deliver({ event_kind: 'run_started', address: {
      channel_tentacle_id: 'codex', chat_type: 'thread', chat_id: opening.key, user_id: 'owner', channel_thread_id: null, shared: false,
    } }, { ...result, output: 'Next reply' })
    const artifact: LedgerItem = { kind: 'artifact', uid: 'saved-row', artifactId: 'saved-app' }
    resolve({ ...opening, ledger: [artifact] })
    await tick()
    const state = useConsole.getState()
    assert.deepEqual(state.detail?.ledger, [artifact])
    assert.deepEqual(state.live.filter(item => item.kind === 'artifact'), [{ kind: 'artifact', uid: 'new-row', artifactId: 'new-app' }])
    assert.equal(state.running, nextTurn)
    if (nextTurn) {
      assert.ok(state.live.some(item => item.kind === 'stream' && item.text === 'Next reply'))
      watching.deliver({ event_kind: 'run_ended', thread_message_id: 'next-reply' })
    } else assert.deepEqual(state.live.map(item => item.kind), ['artifact'])
  })
}

test('opening the same thread twice during connection renders each event once', async () => {
  const id = 'overlapping-watch'
  mock.method(api, 'getThreadDetail', async () => ({ ...detail, key: id }))
  const actions = useConsole.getState().actions
  await Promise.all([
    actions.selectThread('codex', id),
    actions.selectThread('codex', id),
  ])
  const sockets = LiveSocket.opened.filter(socket => !socket.closed)
  const events: WireEvent[] = [
    { event_kind: 'run_started', address: {
      channel_tentacle_id: 'codex', chat_type: 'thread', chat_id: id, user_id: 'owner', channel_thread_id: null, shared: false,
    } },
    { event_kind: 'part_start', index: 0, part: { part_kind: 'text', content: 'Checking the watcher.' } },
    { event_kind: 'function_tool_call', part: { part_kind: 'tool-call', tool_call_id: 'call-1', tool_name: 'exec', args: '{}' } },
    { event_kind: 'function_tool_result', part: { part_kind: 'tool-return', tool_call_id: 'call-1', tool_name: 'exec', content: 'Done' } },
  ]
  for (const event of events) {
    for (const socket of sockets) socket.deliver(event)
  }
  const live = useConsole.getState().live
  assert.deepEqual(live.filter(item => item.kind === 'stream').map(item => item.text), ['Checking the watcher.'])
  assert.equal(live.filter(item => item.kind === 'tool').length, 1)
  assert.equal(sockets.length, 1)
})

test('a failed connection releases the watch so the thread can be opened again', async () => {
  const id = 'failed-watch'
  mock.method(api, 'getThreadDetail', async () => ({ ...detail, key: id }))
  mock.method(globalThis, 'fetch', async () => new Response(null, { status: 503 }))
  const actions = useConsole.getState().actions
  const opening = actions.selectThread('codex', id)
  LiveSocket.last().close()
  await opening
  await tick()
  await actions.selectThread('codex', id)
  assert.equal(LiveSocket.opened.length, 2)
  assert.deepEqual(LiveSocket.opened.map(socket => socket.closed), [true, false])
})

test('resuming live updates reconnects only the lost watch, reads the thread again and keeps the reader\'s place', async () => {
  const id = 'resuming-watch'
  const read = mock.method(api, 'getThreadDetail', async () => ({ ...detail, key: id }))
  const actions = useConsole.getState().actions
  await actions.selectThread('codex', id)
  await actions.resumeLiveUpdates()
  assert.equal(LiveSocket.opened.length, 1)
  assert.equal(read.mock.callCount(), 2)
  const old = LiveSocket.last()
  old.close()
  await tick()
  useConsole.setState({ composer: 'Unsent draft', ledgerN: 80, open: { tool: true } })
  await Promise.all([actions.resumeLiveUpdates(), actions.resumeLiveUpdates()])
  const { composer, ledgerN, open } = useConsole.getState()
  assert.deepEqual({ composer, ledgerN, open }, { composer: 'Unsent draft', ledgerN: 80, open: { tool: true } })
  assert.equal(read.mock.callCount(), 3)
  assert.equal(LiveSocket.opened.length, 2)
  assert.deepEqual(LiveSocket.opened.map(socket => socket.closed), [true, false])
  LiveSocket.last().deliver({ event_kind: 'run_started', address: {
    channel_tentacle_id: 'codex', chat_type: 'thread', chat_id: id, user_id: 'owner', channel_thread_id: null, shared: false,
  } }, result, { event_kind: 'run_ended', thread_message_id: 'reply' })
  assert.deepEqual(useConsole.getState().live.filter(item => item.kind === 'stream').map(item => item.text), ['Hello back'])
  assert.equal(useConsole.getState().running, false)
})

test('a watch reopened on a run still going shows the thread read again and the run from its start', async () => {
  const id = 'reopened-watch'
  const read = mock.method(api, 'getThreadDetail', async () => ({ ...detail, key: id }))
  const actions = useConsole.getState().actions
  await actions.selectThread('trunkline', id)
  const unsaved: WireEvent[] = [{ event_kind: 'reflex_awake' }, { event_kind: 'run_started', address: {
    channel_tentacle_id: 'trunkline', chat_type: 'thread', chat_id: id, user_id: 'owner', channel_thread_id: null, shared: false,
  } }, result]
  const lost = await socketOn(`thread_id=${id}`)
  lost.deliver(...unsaved)
  lost.close()
  await tick()
  read.mock.mockImplementation(async () => ({ ...detail, key: id, msgCount: 1 }))
  const resuming = actions.resumeLiveUpdates()
  // The relay replays the run the ledger does not hold yet.
  ;(await socketOn(`thread_id=${id}`)).deliver(unsaved)
  assert.deepEqual(useConsole.getState().live.flatMap(item => item.kind === 'stream' ? [item.text] : []), ['Hello back'])
  await resuming
  assert.equal(useConsole.getState().detail?.msgCount, 1)
  assert.deepEqual(useConsole.getState().live.flatMap(item => item.kind === 'stream' ? [item.text] : []), ['Hello back'])
  assert.equal(useConsole.getState().running, true)
})

test('a retained turn appears together and live deltas continue the restored reply', async () => {
  const id = 'retained-turn'
  mock.method(api, 'getThreadDetail', async () => ({ ...detail, key: id }))
  await useConsole.getState().actions.selectThread('codex', id)
  const watching = await socketOn(`thread_id=${id}`)
  const delta = (content_delta: string) => ({ event_kind: 'part_delta', index: 1, delta: { part_delta_kind: 'text', content_delta } })
  const updates: number[] = []
  const stop = useConsole.subscribe(({ live }) => { if (live.length) updates.push(live.length) })
  watching.deliver([
    { event_kind: 'function_tool_call', part: { part_kind: 'tool-call', tool_name: 'exec', tool_call_id: 'a', args: {} } },
    { event_kind: 'function_tool_result', part: { part_kind: 'tool-return', tool_name: 'exec', tool_call_id: 'a', content: 'done' } },
    { event_kind: 'part_start', index: 1, part: { part_kind: 'text', content: 'Start' } },
    ...Array.from({ length: 1000 }, () => delta('.')),
  ])
  stop()
  assert.deepEqual(updates, [2])
  const [tool, reply] = useConsole.getState().live
  assert.ok(tool.kind === 'tool' && tool.status === 'done' && tool.receivedAt === undefined)
  assert.ok(reply.kind === 'stream' && reply.streaming)
  assert.equal(reply.restoredLength, 1005)
  watching.deliver(delta(' live'))
  assert.deepEqual(useConsole.getState().live[1], { ...reply, text: 'Start' + '.'.repeat(1000) + ' live' })
})

test('interrupt requests are deduplicated and an idle reconnect clears their pending state', async () => {
  const id = 'interrupt-reconnect'
  mock.method(api, 'getThreadDetail', async () => ({ ...detail, key: id, live: true, kind: 'thread' }))
  const request = mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL) => new Response(null, { status: 202 }))
  const actions = useConsole.getState().actions
  await actions.selectThread('trunkline', id)
  const lost = LiveSocket.last()
  lost.deliver({ event_kind: 'reflex_awake' })
  await actions.interruptRun()
  assert.equal(request.mock.callCount(), 0, 'core admission is not harness readiness')
  lost.deliver({ event_kind: 'run_started', address: {
    channel_tentacle_id: 'trunkline', chat_type: 'thread', chat_id: 'owner', user_id: 'owner', channel_thread_id: id, shared: false,
  } })
  await actions.interruptRun()
  assert.equal(request.mock.callCount(), 0, 'run_started precedes harness startup')
  lost.deliver({ event_kind: 'run_ready' })
  await Promise.all([actions.interruptRun(), actions.interruptRun()])
  assert.equal(request.mock.callCount(), 1)
  assert.equal(String(request.mock.calls[0].arguments[0]), `/api/trunkline/threads/${id}/interrupt`)
  assert.equal(useConsole.getState().running, true)
  assert.deepEqual(useConsole.getState().interruptingThreads, [id])
  lost.close()
  await tick()
  await actions.resumeLiveUpdates()
  assert.equal(useConsole.getState().running, false)
  assert.deepEqual(useConsole.getState().interruptingThreads, [])
  assert.ok(!useConsole.getState().readyThreads.includes(id))
  LiveSocket.last().deliver({ event_kind: 'reflex_awake' }, { event_kind: 'run_ready' })
  await actions.interruptRun()
  assert.equal(request.mock.callCount(), 2)
  LiveSocket.last().deliver({ event_kind: 'reflex_asleep' })
  assert.deepEqual(useConsole.getState().interruptingThreads, [])
  assert.ok(!useConsole.getState().readyThreads.includes(id))
})

test('each watched run needs its own readiness and reconnect replays it', async () => {
  const id = 'harness-readiness'
  mock.method(api, 'getThreadDetail', async () => ({ ...detail, key: id, live: true, kind: 'thread' }))
  const actions = useConsole.getState().actions
  await actions.selectThread('trunkline', id)
  const watching = LiveSocket.last()
  const started: WireEvent = { event_kind: 'run_started', address: {
    channel_tentacle_id: 'trunkline', chat_type: 'thread', chat_id: 'owner', user_id: 'owner', channel_thread_id: id, shared: false,
  } }
  watching.deliver({ event_kind: 'reflex_awake' }, started, { event_kind: 'run_ready' })
  assert.ok(useConsole.getState().readyThreads.includes(id))
  watching.deliver({ event_kind: 'run_ended' }, started)
  assert.equal(useConsole.getState().running, true)
  assert.ok(!useConsole.getState().readyThreads.includes(id))
  watching.deliver({ event_kind: 'run_ready' })
  watching.close()
  await tick()
  const resumed = actions.resumeLiveUpdates()
  const replaying = await socketOn(`thread_id=${id}`)
  assert.ok(!useConsole.getState().readyThreads.includes(id))
  replaying.deliver({ event_kind: 'reflex_awake' }, started, { event_kind: 'run_ready' })
  await resumed
  assert.ok(useConsole.getState().readyThreads.includes(id))
  replaying.deliver({ event_kind: 'reflex_asleep' })
  assert.ok(!useConsole.getState().readyThreads.includes(id))
})

test('a run that outlives its socket is watched again from its start, in place of what that socket left', async () => {
  const live: ThreadDetail = { ...detail, key: 'outlived', live: true, sendKey: 'outlived-key' }
  const read = mock.method(api, 'getThreadDetail', async () => live)
  mock.method(globalThis, 'fetch', async (_url: RequestInfo | URL, init?: RequestInit) =>
    init?.method === 'POST' ? new Response(null, { status: 202 }) : Response.json([]))
  queryClient.setQueryData(['thread-detail', 'outlived'], live)
  const actions = useConsole.getState().actions
  await actions.selectThread('trunkline', 'outlived')
  await socketOn('thread_id=outlived')
  actions.sendDirective('carry on')
  const run = await socketOn('thread_key=outlived-key')
  run.deliver({ event_kind: 'reflex_awake' }, result)
  read.mock.mockImplementation(async () => ({ ...live, ledger: [{ kind: 'user', uid: 'prompt', text: 'carry on', who: 'Owner', t: '10:00' }] satisfies LedgerItem[] }))
  run.close(1013)
  ;(await socketOn('thread_id=outlived')).deliver({ event_kind: 'reflex_awake' }, result)
  for (let at = 0; at < 200 && useConsole.getState().detail?.ledger.length !== 1; at++) await tick()
  assert.deepEqual(useConsole.getState().detail?.ledger.map(item => item.uid), ['prompt'])
  assert.deepEqual(useConsole.getState().live.map(item => item.kind === 'stream' ? item.text : item.kind), ['Hello back', 'end'])
  assert.equal(useConsole.getState().running, true)
})

test('a watch the relay closes is opened again shortly, or at once when the reader returns', async (t) => {
  const id = 'closed-watch'
  const read = mock.method(api, 'getThreadDetail', async () => ({ ...detail, key: id }))
  const actions = useConsole.getState().actions
  await actions.selectThread('codex', id)
  const turn = () => new Promise((resolve) => setImmediate(resolve))
  t.mock.timers.enable({ apis: ['setTimeout'] })
  LiveSocket.last().close(1013)
  await turn()
  assert.equal(LiveSocket.opened.length, 1)
  t.mock.timers.tick(2_000)
  for (let at = 0; at < 200 && read.mock.callCount() < 2; at++) await turn()
  assert.deepEqual(LiveSocket.opened.map(socket => socket.closed), [true, false])
  assert.equal(read.mock.callCount(), 2)
  LiveSocket.last().close()
  await turn()
  await actions.resumeLiveUpdates()
  t.mock.timers.tick(2_000)
  await turn()
  assert.deepEqual(LiveSocket.opened.map(socket => socket.closed), [true, true, false])
})

test('resuming live updates leaves a draft with no saved thread alone', async () => {
  useConsole.setState({ selThreadId: 'new-thread', ntOn: true, composer: 'Unsent draft' })
  const before = useConsole.getState()
  await before.actions.resumeLiveUpdates()
  assert.equal(useConsole.getState(), before)
  assert.equal(LiveSocket.opened.length, 0)
})

test('a superseded connection cannot resume watching when the reader returns', async () => {
  mock.method(api, 'getThreadDetail', async (id: string) => ({ ...detail, key: id }))
  const actions = useConsole.getState().actions
  await Promise.all([
    actions.selectThread('codex', 'returning-watch'),
    actions.selectThread('codex', 'between-watches'),
    actions.selectThread('codex', 'returning-watch'),
  ])
  const sockets = LiveSocket.opened
  assert.equal(sockets.length, 3)
  assert.deepEqual(sockets.map(socket => socket.closed), [true, true, false])
  const started: WireEvent = { event_kind: 'run_started', address: {
    channel_tentacle_id: 'codex', chat_type: 'thread', chat_id: 'returning-watch', user_id: 'owner', channel_thread_id: null, shared: false,
  } }
  sockets[2].deliver(started, result)
  sockets[0].deliver(started, { ...result, output: 'Stale reply' })
  assert.deepEqual(useConsole.getState().live.filter(item => item.kind === 'stream').map(item => item.text), ['Hello back'])
})

for (const connected of [false, true]) {
  test(`hot disposal releases a ${connected ? 'connected' : 'connecting'} thread watch`, async () => {
    const runner = createServerModuleRunner(server.environments.ssr)
    const { useConsole: store } = await runner.import<typeof import('../src/state/console.ts')>('/src/state/console.ts')
    const { api: source } = await runner.import<typeof import('../src/lib/api/index.ts')>('/src/lib/api/index.ts')
    const { queryClient: cache } = await runner.import<typeof import('../src/lib/queryClient.ts')>('/src/lib/queryClient.ts')
    try {
      mock.method(source, 'getThreadDetail', async () => detail)
      const selecting = store.getState().actions.selectThread('codex', 'hot-thread')
      const socket = LiveSocket.last()
      if (connected) await selecting
      assert.ok(runner.hmrClient)
      await runner.hmrClient.prunePaths(['/src/state/console.ts'])
      await selecting
      await tick()
      assert.equal(socket.closed, true)
      socket.deliver({ event_kind: 'run_started', address: {
        channel_tentacle_id: 'codex', chat_type: 'thread', chat_id: 'hot-thread', user_id: 'owner', channel_thread_id: null, shared: false,
      } }, result)
      assert.deepEqual(store.getState().live, [])
      assert.equal(store.getState().running, false)
    } finally {
      cache.clear()
      await runner.close()
    }
  })
}

for (const reflex of [false, true]) {
  test(`an open thread settles a ${reflex ? 'reflex only on reflex_asleep' : 'tailed turn on run_ended'}`, async () => {
    const id = `native-${reflex}`
    const opening = { ...detail, key: id }
    const settled = { ...opening, msgCount: 2 }
    const getDetail = mock.method(api, 'getThreadDetail', async () => opening)
    queryClient.setQueryData(['thread-detail', id], opening)
    await useConsole.getState().actions.selectThread('claude', id)
    const watching = await socketOn(`thread_id=${id}`)
    const calls = getDetail.mock.callCount()
    const started: WireEvent = { event_kind: 'run_started', address: {
      channel_tentacle_id: 'claude', chat_type: 'thread', chat_id: id, user_id: 'owner', channel_thread_id: null, shared: false,
    } }
    if (reflex) watching.deliver({ event_kind: 'reflex_awake' })
    watching.deliver(started, result)
    assert.equal(useConsole.getState().running, true)
    assert.ok(useConsole.getState().live.some((item) => item.kind === 'stream' && item.text === 'Hello back'))
    const visible = useConsole.getState().live
    getDetail.mock.mockImplementation(async () => settled)
    watching.deliver({ event_kind: 'run_ended', thread_message_id: 'reply' })
    if (reflex) {
      await tick()
      assert.equal(getDetail.mock.callCount(), calls)
      assert.equal(useConsole.getState().running, true)
      watching.deliver(started, { ...result, output: 'Second run' }, { event_kind: 'run_ended', thread_message_id: 'second' })
      assert.equal(getDetail.mock.callCount(), calls)
      watching.deliver({ event_kind: 'reflex_asleep' })
    }
    for (let at = 0; at < 200 && useConsole.getState().running; at++) await tick()
    assert.equal(getDetail.mock.callCount(), calls + (reflex ? 1 : 0))
    assert.equal(useConsole.getState().running, false)
    if (reflex) assert.deepEqual(useConsole.getState().live, [])
    else assert.deepEqual(useConsole.getState().live[0], { ...visible[0], messageId: 'reply' })
    assert.equal(useConsole.getState().detail?.msgCount, reflex ? 2 : 0)
  })
}

for (const saved of [false, true]) {
  test(`a re-streamed tailed turn replaces its fold with the prompt ${saved ? 'already saved' : 'still live'}`, async () => {
    const sender = { id: 'profile', channel_tentacle_id: 'claude', channel_user_id: 'test', name: 'test', user_id: 'native-owner', nickname: null, gender: null, age: null, title: null }
    const ledger: LedgerItem[] = saved ? [{ kind: 'user', uid: 'native-prompt', text: 'The transcript prompt', who: sender.name, userId: sender.user_id, t: '10:00', attachmentIds: ['screenshot'] }] : []
    const opening = { ...detail, key: `replayed-native-${saved}`, ledger }
    mock.method(api, 'getThreadDetail', async () => opening)
    queryClient.setQueryData(['thread-detail', opening.key], opening)
    await useConsole.getState().actions.selectThread('claude', opening.key)
    const watching = await socketOn(`thread_id=${opening.key}`)
    const started: WireEvent = { event_kind: 'run_started', sender, address: {
      channel_tentacle_id: 'claude', chat_type: 'thread', chat_id: opening.key, user_id: 'owner', channel_thread_id: null, shared: false,
    } }
    const prompt: WireEvent = { event_kind: 'enqueued_messages', enqueue_id: 'native-prompt',
      messages: [{ kind: 'request', parts: [{ part_kind: 'user-prompt', content: 'The transcript prompt' }], metadata: { attachment_ids: ['screenshot'] }, timestamp: '2026-10-14T10:00:00Z' }],
    }
    watching.deliver(started, prompt, { ...result, output: 'Partial' }, started, prompt, result)
    const state = useConsole.getState()
    const prompts = [...(state.detail?.ledger ?? []), ...state.live].filter(item => item.kind === 'user')
    assert.equal(prompts.length, 1)
    assert.equal(prompts[0]?.uid, 'native-prompt')
    assert.equal(prompts[0]?.kind === 'user' && prompts[0].text, 'The transcript prompt')
    assert.equal(prompts[0]?.kind === 'user' && prompts[0].who, 'test')
    assert.equal(prompts[0]?.kind === 'user' && prompts[0].userId, 'native-owner')
    assert.deepEqual(prompts[0]?.kind === 'user' && prompts[0].attachmentIds, ['screenshot'])
    const replies = useConsole.getState().live.filter((item) => item.kind === 'stream')
    assert.deepEqual(replies.map((item) => item.kind === 'stream' && item.text), ['Hello back'])
    watching.deliver({ event_kind: 'run_ended', thread_message_id: null })
    for (let at = 0; at < 200 && useConsole.getState().running; at++) await tick()
    assert.equal(useConsole.getState().running, false)
  })
}

for (const start of ['live', 'batch', 'late-join']) {
  test(`a native prompt survives the handoff from transcript catch-up to live output (${start})`, async () => {
    const opening = { ...detail, key: `native-handoff-${start}` }
    mock.method(api, 'getThreadDetail', async () => opening)
    await useConsole.getState().actions.selectThread('codex', opening.key)
    const watching = await socketOn(`thread_id=${opening.key}`)
    const started: WireEvent = { event_kind: 'run_started', external: true, address: {
      channel_tentacle_id: 'codex', chat_type: 'thread', chat_id: opening.key, user_id: 'owner', channel_thread_id: null, shared: false,
    } }
    const prompt: WireEvent = { event_kind: 'enqueued_messages', enqueue_id: 'native-prompt',
      messages: [{ kind: 'request', parts: [{ part_kind: 'user-prompt', content: 'commit.' }], timestamp: null }],
    }
    if (start === 'batch') watching.deliver([started, prompt])
    else if (start === 'late-join') watching.deliver(prompt)
    else watching.deliver(started, prompt)
    const first = useConsole.getState().live[0]
    assert.ok(first?.kind === 'user' && first.text === 'commit.')
    watching.deliver({ event_kind: 'reflex_awake' }, { ...started, agent_tentacle_id: 'codex' },
      { event_kind: 'part_start', index: 0, part: { part_kind: 'text', content: 'Checking the staged changes.' } })
    const { live } = useConsole.getState()
    assert.equal(live[0], first)
    assert.deepEqual(live.map(item => item.kind), ['user', 'stream'])
  })
}

test("another agent's message opens a tailed turn under that agent's name", async () => {
  const opening = { ...detail, key: 'native-agent-message', ledger: [] }
  mock.method(api, 'getThreadDetail', async () => opening)
  queryClient.setQueryData(['thread-detail', opening.key], opening)
  await useConsole.getState().actions.selectThread('claude', opening.key)
  const watching = await socketOn(`thread_id=${opening.key}`)
  watching.deliver(
    { event_kind: 'run_started', address: { channel_tentacle_id: 'claude', chat_type: 'thread', chat_id: opening.key, user_id: 'owner', channel_thread_id: null, shared: false } },
    { event_kind: 'agent_message', message_id: 'handback', agent: { id: 'a1', name: 'general-purpose' }, text: 'two findings' },
  )
  assert.deepEqual(useConsole.getState().live, [
    { kind: 'agent', uid: 'handback', messageId: 'handback', subagentId: 'a1', label: 'general-purpose', blocks: [{ type: 'p', text: 'two findings' }] },
  ])
  watching.deliver({ event_kind: 'run_ended', thread_message_id: null })
  for (let at = 0; at < 200 && useConsole.getState().running; at++) await tick()
  assert.equal(useConsole.getState().running, false)
})

test('a re-streamed turn brings its subagent back, and the hand-back becomes its report', async () => {
  const opening = { ...detail, key: 'native-restreamed', ledger: [] }
  mock.method(api, 'getThreadDetail', async () => opening)
  queryClient.setQueryData(['thread-detail', opening.key], opening)
  await useConsole.getState().actions.selectThread('claude', opening.key)
  const watching = await socketOn(`thread_id=${opening.key}`)
  const started = { event_kind: 'run_started', address: { channel_tentacle_id: 'claude', chat_type: 'thread', chat_id: opening.key, user_id: 'owner', channel_thread_id: null, shared: false } } as const
  const spawned = { event_kind: 'subagent_started', invocation_id: 'a1', kind: 'subagent', name: 'general-purpose' } as const
  const cards = () => useConsole.getState().live.flatMap((item) => item.kind === 'sub' ? [[item.invocationId, item.status, item.report]] : [])
  watching.deliver(started, spawned)
  assert.deepEqual(cards(), [['a1', 'running', undefined]])
  // The tail reconnected: the turn starts over, and the server announces the child again.
  watching.deliver(started, spawned, spawned)
  assert.deepEqual(cards(), [['a1', 'running', undefined]])
  watching.deliver(
    { event_kind: 'subagent_settled', invocation_id: 'a1', status: 'completed', response: '' },
    { event_kind: 'agent_message', message_id: 'handback', agent: { id: 'a1', name: 'general-purpose' }, text: 'two findings' },
  )
  assert.deepEqual(cards(), [['a1', 'completed', 'two findings']])
  watching.deliver({ event_kind: 'run_ended', thread_message_id: null })
  for (let at = 0; at < 200 && useConsole.getState().running; at++) await tick()
})

test('an interrupted tailed turn shows the mark the harness left, as a reload does', async () => {
  const opening = { ...detail, key: 'native-interrupted', ledger: [] }
  mock.method(api, 'getThreadDetail', async () => opening)
  queryClient.setQueryData(['thread-detail', opening.key], opening)
  await useConsole.getState().actions.selectThread('claude', opening.key)
  const watching = await socketOn(`thread_id=${opening.key}`)
  watching.deliver(
    { event_kind: 'run_started', address: { channel_tentacle_id: 'claude', chat_type: 'thread', chat_id: opening.key, user_id: 'owner', channel_thread_id: null, shared: false } },
    { event_kind: 'system_message', message_id: 'mark', text: '[Request interrupted by user for tool use]' },
    { event_kind: 'run_ended', thread_message_id: null, outcome: 'cancelled' },
  )
  for (let at = 0; at < 200 && useConsole.getState().running; at++) await tick()
  assert.deepEqual(useConsole.getState().live.map((item) => item.kind === 'system' ? [item.uid, item.text] : item.kind), [
    ['mark.0', '[Request interrupted by user for tool use]'],
    'end',
  ])
})

for (const reflex of [false, true]) {
  test(`an enqueued prompt stays between replies inside ${reflex ? 'a reflex' : 'a tailed turn'}`, async () => {
    const opening = { ...detail, key: `native-steering-${reflex}`, ledger: [] }
    mock.method(api, 'getThreadDetail', async () => opening)
    queryClient.setQueryData(['thread-detail', opening.key], opening)
    await useConsole.getState().actions.selectThread('deepseek', opening.key)
    const watching = await socketOn(`thread_id=${opening.key}`)
    if (reflex) watching.deliver({ event_kind: 'reflex_awake' })
    watching.deliver({ event_kind: 'run_started', address: {
      channel_tentacle_id: 'deepseek', chat_type: 'thread', chat_id: opening.key, user_id: 'owner', channel_thread_id: null, shared: false,
    } }, { event_kind: 'part_start', index: 0, part: { part_kind: 'text', content: 'First reply' } }, {
      event_kind: 'enqueued_messages', enqueue_id: 'steer',
      messages: [{ kind: 'request', parts: [{ part_kind: 'user-prompt', content: 'Also check this' }], timestamp: '2026-10-14T10:00:00Z' }],
    }, { event_kind: 'part_start', index: 1, part: { part_kind: 'text', content: 'Second reply' } })
    assert.deepEqual(useConsole.getState().live.map(item => 'text' in item && item.text), [
      'First reply', 'Also check this', 'Second reply',
    ])
    assert.equal(useConsole.getState().running, true)
    watching.deliver({ event_kind: 'run_ended', thread_message_id: null })
    if (reflex) {
      assert.equal(useConsole.getState().running, true)
      watching.deliver({ event_kind: 'reflex_asleep' })
    }
    for (let at = 0; at < 200 && useConsole.getState().running; at++) await tick()
  })
}

test('joining after a native turn starts renders tools immediately and reconciles the missed history on completion', async () => {
  const opening = { ...detail, key: 'joined-native' }
  const getDetail = mock.method(api, 'getThreadDetail', async () => opening)
  await useConsole.getState().actions.selectThread('codex', opening.key)
  const watching = await socketOn(`thread_id=${opening.key}`)
  const reads = getDetail.mock.callCount()
  watching.deliver({ event_kind: 'function_tool_call', part: {
    part_kind: 'tool-call', tool_name: 'exec_command', tool_call_id: 'late-call', args: { cmd: 'sleep 12' },
  } })
  const tool = useConsole.getState().live.find(item => item.kind === 'tool')
  assert.equal(tool?.status, 'run')
  assert.equal(useConsole.getState().running, true)
  assert.equal(getDetail.mock.callCount(), reads)
  watching.deliver({ event_kind: 'function_tool_result', part: {
    part_kind: 'tool-return', tool_name: 'exec_command', tool_call_id: 'late-call', content: 'complete',
  } })
  const complete = useConsole.getState().live.find(item => item.kind === 'tool')
  assert.ok(complete)
  assert.equal(complete?.status, 'done')
  assert.equal(complete?.detail.type === 'plain' && complete.detail.res, 'complete')
  const settled: ThreadDetail = { ...opening, msgCount: 2, ledger: [
    { kind: 'think', uid: 'missed-thinking', text: 'Earlier work', thinking: false, dur: '' },
    { ...complete, uid: 'saved-tool' },
  ] }
  getDetail.mock.mockImplementation(async () => settled)
  watching.deliver({ event_kind: 'run_ended', thread_message_id: 'reply' })
  for (let at = 0; at < 200 && useConsole.getState().detail?.msgCount !== 2; at++) await tick()
  assert.equal(getDetail.mock.callCount(), reads + 1)
  assert.deepEqual(useConsole.getState().detail?.ledger, settled.ledger)
  assert.deepEqual(useConsole.getState().live, [])
  assert.equal(useConsole.getState().running, false)
})

test('a missed turn reads its history without clearing the next tailed turn already folding', async () => {
  const opening = { ...detail, key: 'consecutive-native' }
  const getDetail = mock.method(api, 'getThreadDetail', async () => opening)
  queryClient.setQueryData(['thread-detail', opening.key], opening)
  await useConsole.getState().actions.selectThread('claude', opening.key)
  const watching = await socketOn(`thread_id=${opening.key}`)
  let resolve!: (value: ThreadDetail) => void
  const reloading = new Promise<ThreadDetail>((done) => { resolve = done })
  getDetail.mock.mockImplementation(() => reloading)
  const started: WireEvent = { event_kind: 'run_started', address: {
    channel_tentacle_id: 'claude', chat_type: 'thread', chat_id: opening.key, user_id: 'owner', channel_thread_id: null, shared: false,
  } }
  const next: WireEvent = { event_kind: 'enqueued_messages', enqueue_id: 'next-prompt',
    messages: [{ kind: 'request', parts: [{ part_kind: 'user-prompt', content: 'Next prompt' }], timestamp: '2026-10-14T10:00:00Z' }],
  }
  watching.deliver({ event_kind: 'run_ended', thread_message_id: null }, started, next, result)
  const prompt = useConsole.getState().live.find(item => item.kind === 'user')
  assert.equal(prompt?.kind === 'user' && prompt.userId, useAuth.getState().user?.id)
  resolve({ ...opening, msgCount: 2, ledger: [{ kind: 'user', uid: 'next-prompt', text: 'Next prompt', who: 'Owner', t: '10:00' }] })
  await tick()
  assert.equal(useConsole.getState().detail?.msgCount, 2)
  assert.equal(useConsole.getState().running, true)
  assert.equal(useConsole.getState().live.filter(item => item.kind === 'user').length, 0)
  assert.ok(useConsole.getState().live.some((item) => item.kind === 'stream' && item.text === 'Hello back'))
  watching.deliver({ event_kind: 'run_ended', thread_message_id: 'reply' })
  for (let at = 0; at < 200 && useConsole.getState().running; at++) await tick()
  assert.equal(useConsole.getState().running, false)
})


test('a watch opened on a kick\'s later run folds that run alone and reads the ledger once the reflex is asleep', async () => {
  const opening = { ...detail, key: 'later-run', ledger: [{ kind: 'user', uid: 'first-prompt', text: 'First', who: 'Owner', t: '10:00' }] satisfies LedgerItem[] }
  const getDetail = mock.method(api, 'getThreadDetail', async () => opening)
  queryClient.setQueryData(['thread-detail', opening.key], opening)
  await useConsole.getState().actions.selectThread('trunkline', opening.key)
  const watching = await socketOn(`thread_id=${opening.key}`)
  const calls = getDetail.mock.callCount()
  // The relay's replay starts after the kick's last ended run, so no reflex_awake leads it.
  watching.deliver({ event_kind: 'run_started', address: {
    channel_tentacle_id: 'trunkline', chat_type: 'thread', chat_id: opening.key, user_id: 'owner', channel_thread_id: null, shared: false,
  } }, result)
  assert.equal(useConsole.getState().running, true)
  assert.deepEqual(useConsole.getState().live.flatMap(item => item.kind === 'stream' ? [item.text] : []), ['Hello back'])
  watching.deliver({ event_kind: 'run_ended', thread_message_id: 'reply' })
  assert.equal(getDetail.mock.callCount(), calls)
  getDetail.mock.mockImplementation(async () => ({ ...opening, msgCount: 2 }))
  watching.deliver({ event_kind: 'reflex_asleep' })
  for (let at = 0; at < 200 && useConsole.getState().detail?.msgCount !== 2; at++) await tick()
  assert.equal(useConsole.getState().detail?.msgCount, 2)
  assert.deepEqual(useConsole.getState().live, [])
  assert.equal(useConsole.getState().running, false)
})

test('consecutive watched turns stay mounted and replay replaces only the unfinished turn', async () => {
  const opening = { ...detail, key: 'stable-native' }
  const getDetail = mock.method(api, 'getThreadDetail', async () => opening)
  await useConsole.getState().actions.selectThread('codex', opening.key)
  const watching = await socketOn(`thread_id=${opening.key}`)
  const calls = getDetail.mock.callCount()
  const started: WireEvent = { event_kind: 'run_started', address: {
    channel_tentacle_id: 'codex', chat_type: 'thread', chat_id: opening.key, user_id: 'owner', channel_thread_id: null, shared: false,
  } }
  const text: WireEvent = { event_kind: 'part_start', index: 0, part: { part_kind: 'text', content: 'First turn' } }
  watching.deliver(started, text)
  const firstId = useConsole.getState().live[0].uid
  watching.deliver({ event_kind: 'run_ended', thread_message_id: 'reply' })
  const first = useConsole.getState().live[0]
  assert.equal(first.uid, firstId)
  assert.equal(first.kind === 'stream' && first.streaming, false)
  watching.deliver(started, { ...text, part: { part_kind: 'text', content: 'Incomplete' } })
  watching.deliver(started, { ...text, part: { part_kind: 'text', content: 'Second turn' } }, { event_kind: 'run_ended', thread_message_id: 'reply-2' })
  assert.equal(useConsole.getState().live[0], first)
  assert.deepEqual(useConsole.getState().live.map(item => item.kind === 'stream' && item.text), ['First turn', 'Second turn'])
  assert.equal(getDetail.mock.callCount(), calls)
  assert.equal(useConsole.getState().running, false)
})

for (const saved of [false, true]) {
  test(`a later watched turn answers a question ${saved ? 'from saved history' : 'kept from an earlier turn'}`, async () => {
    const question: LedgerItem = {
      kind: 'ask', uid: 'saved-question', title: 'Question', questions: [{ body: 'Inspect?', options: [], multiSelect: false }],
      nativeCallId: 'native-q', nativeAgent: 'Codex', tool: 'request_user_input_async', meta: 'Answer in Codex', state: 'waiting',
    }
    const opening = { ...detail, key: `question-next-turn-${saved}`, ledger: saved ? [question] : [] }
    mock.method(api, 'getThreadDetail', async () => opening)
    await useConsole.getState().actions.selectThread('codex', opening.key)
    const watching = await socketOn(`thread_id=${opening.key}`)
    const started: WireEvent = { event_kind: 'run_started', address: {
      channel_tentacle_id: 'codex', chat_type: 'thread', chat_id: opening.key, user_id: 'owner', channel_thread_id: null, shared: false,
    } }
    if (!saved) watching.deliver(started, {
      event_kind: 'function_tool_call', part: { part_kind: 'tool-call', tool_name: 'request_user_input_async', tool_call_id: 'native-q', args: { questions: [{ title: 'Inspect?' }] } },
    }, { event_kind: 'run_ended', thread_message_id: 'reply' })
    const text = `<send_user_message_question_reply>${JSON.stringify([{ questionItemId: JSON.stringify(['request_user_input_async', 'native-q', 0]), question: 'Inspect?', answer: 'Yes' }])}</send_user_message_question_reply>`
    watching.deliver(started, { event_kind: 'enqueued_messages', enqueue_id: 'answer', messages: [{ kind: 'request', timestamp: null, parts: [{ part_kind: 'user-prompt', content: text }] }] }, { event_kind: 'run_ended', thread_message_id: 'reply-2' })
    const state = useConsole.getState()
    const card = [...state.detail!.ledger, ...state.live].find(item => item.kind === 'ask')
    assert.equal(card?.kind === 'ask' && card.state, 'answered')
    assert.equal(card?.kind === 'ask' && card.questions[0].answer, 'Yes')
  })
}


test('a child opens and reconnects its own ledger without folding its parent’s live messages', async () => {
  const child = { ...detail, key: 'child', ledger: [{ kind: 'agent', uid: 'child-answer', label: 'Claude', blocks: [{ type: 'p', text: 'Child answer' }] }] } satisfies ThreadDetail
  const read = mock.method(api, 'getThreadDetail', async (_id: string, conversationId?: string) => conversationId ? child : detail)
  const actions = useConsole.getState().actions
  await actions.selectThread('claude', 'parent')
  await actions.selectThread('claude', 'parent', 'down', 'child')
  assert.deepEqual(useConsole.getState().detail, child)
  const socket = await socketOn('thread_id=parent')
  socket.deliver({ event_kind: 'part_start', index: 0, part: { part_kind: 'text', content: 'Parent answer' } })
  assert.deepEqual(useConsole.getState().live, [])
  assert.deepEqual(queryClient.getQueryData(['thread-detail', 'parent', 'child']), child)
  socket.close()
  await tick()
  await actions.resumeLiveUpdates()
  assert.deepEqual(read.mock.calls.at(-1)?.arguments, ['parent', 'child'])
  assert.deepEqual(useConsole.getState().detail, child)
  const reconnected = await socketOn('thread_id=parent')
  reconnected.deliver({ event_kind: 'part_start', index: 0, part: { part_kind: 'text', content: 'Parent replay' } })
  assert.deepEqual(useConsole.getState().live, [])
  await actions.selectThread('claude', 'parent')
  assert.deepEqual(useConsole.getState().detail, detail)
  assert.equal(useConsole.getState().selConversationId, undefined)
})
