import assert from 'node:assert/strict'
import { after, afterEach, before, beforeEach, mock, test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { createServer, type ViteDevServer } from 'vite'
import { QueryObserver } from '@tanstack/react-query'
import type { ApiHandoff, ApiPage, ApiProject, ApiThread, ThreadEvent } from '../src/lib/api/events.ts'
import type { LiveSubagents } from '../src/lib/api/live.ts'
import type { ThreadDetail } from '../src/lib/api/types.ts'
import { installLiveSocket, LiveSocket } from './liveSocket.ts'

let server: ViteDevServer
let api: typeof import('../src/lib/api/index.ts').api
let queryClient: typeof import('../src/lib/queryClient.ts').queryClient
let watchThreads: typeof import('../src/state/threads.ts').watchThreads
let useConsole: typeof import('../src/state/console.ts').useConsole
let liveThreadDetail: typeof import('../src/lib/api/live.ts').liveThreadDetail
let stop: (() => void) | undefined
const globals = ['WebSocket', 'location'].map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)] as const)
const tick = () => new Promise(resolve => setImmediate(resolve))
const thread: ApiThread = {
  id: 'thread-a', kind: 'thread', chat_type: 'thread', chat_id: 'owner',
  channel_tentacle_id: 'trunkline', channel_thread_id: 'key-a', title: 'Opening',
  project_id: null, status: 'active', created_at: '2026-10-16T01:00:00Z',
  updated_at: '2026-10-16T01:00:00Z', handoffs: [],
}
const project: ApiProject = { id: 'project', name: 'octomate', root: '/work/octomate', description: null, enabled: true }
const errors: string[] = []
const snapshotPage = (items: ApiThread[]): ApiPage<ApiThread> => ({ items, total: items.length, has_more: false, next_cursor: '' })
const rows = () => queryClient.getQueryData<ApiPage<ApiThread>>(['threads'])!.items

before(async () => {
  server = await createServer({
    root: fileURLToPath(new URL('../', import.meta.url)),
    server: { middlewareMode: true, watch: null, ws: false }, appType: 'custom',
  })
  ;({ api } = await server.ssrLoadModule('/src/lib/api/index.ts'))
  ;({ queryClient } = await server.ssrLoadModule('/src/lib/queryClient.ts'))
  ;({ watchThreads } = await server.ssrLoadModule('/src/state/threads.ts'))
  ;({ useConsole } = await server.ssrLoadModule('/src/state/console.ts'))
  ;({ liveThreadDetail } = await server.ssrLoadModule('/src/lib/api/live.ts'))
})
beforeEach(() => {
  installLiveSocket()
  errors.length = 0
  useConsole.setState({ selThreadId: '', detail: null, live: [], running: false })
})
afterEach(() => {
  stop?.()
  stop = undefined
  queryClient.clear()
  mock.restoreAll()
})
after(async () => {
  await server?.close()
  for (const [key, descriptor] of globals) {
    if (descriptor) Object.defineProperty(globalThis, key, descriptor)
    else Reflect.deleteProperty(globalThis, key)
  }
})

test('only full UUIDs use the exact thread ID filter', async () => {
  const { fetchThreadPage } = await server.ssrLoadModule('/src/lib/api/client.ts')
  const fetch = mock.method(globalThis, 'fetch', async () => Response.json(snapshotPage([])))
  const search = async (query: string) => {
    await fetchThreadPage({ query, archived: false, agents: [], channels: [], projectIds: [] })
    return new URL(String(fetch.mock.calls.at(-1)!.arguments[0]), 'http://console.test').searchParams
  }
  const id = '01933071-525e-7ac9-8423-ec2c09a3f912'
  for (const query of [id, id.replaceAll('-', '')]) {
    const params = await search(query)
    assert.deepEqual(JSON.parse(params.get('id')!), { eq: query })
    assert.equal(params.has('or'), false)
  }
  for (const query of ['a3f912', '#a3f912']) {
    const params = await search(query)
    assert.equal(params.has('id'), false)
    assert.partialDeepStrictEqual(JSON.parse(params.get('or')!), [{ title: { contains: query } }])
    assert.doesNotMatch(params.get('or')!, /"id/)
  }
})

test('filtered threads continue with the opaque cursor alone', async () => {
  const { fetchThreadPage } = await server.ssrLoadModule('/src/lib/api/client.ts')
  const requests: URLSearchParams[] = []
  const cursor = 'filtered+threads/='
  mock.method(globalThis, 'fetch', async (url: string) => {
    requests.push(new URL(url, 'http://console.test').searchParams)
    return Response.json({ ...snapshotPage([thread]), has_more: true, next_cursor: cursor })
  })
  const filters = {
    query: 'recent', archived: true, agents: ['codex'], channels: ['slack'],
    projectIds: ['p1'], searchProjectIds: ['p1', 'p2'],
  }
  const first = await fetchThreadPage(filters)
  await fetchThreadPage(filters, first.next_cursor)
  const [start, next] = requests
  assert.equal(start.get('limit'), '25')
  assert.deepEqual(JSON.parse(start.get('status')!), { eq: 'archived' })
  assert.deepEqual(JSON.parse(start.get('active_agent_tentacle_id')!), { in: ['codex'] })
  assert.deepEqual(JSON.parse(start.get('channel_tentacle_id')!), { in: ['slack'] })
  assert.deepEqual(JSON.parse(start.get('project_id')!), { in: ['p1'] })
  const terms = JSON.parse(start.get('or')!)
  assert.partialDeepStrictEqual(terms, [
    { title: { contains: 'recent' } },
    { kind: { ne: 'native_thread' }, project_id: { is_null: true } },
    { project_id: { in: ['p1', 'p2'] } },
  ])
  assert.deepEqual([...next], [['cursor', cursor]])
})

test('the subscription opens before the snapshot; queued changes survive the read', async () => {
  let resolve!: (rows: ApiThread[]) => void
  let ready = 0
  const snapshot = mock.method(api, 'listThreads', () => new Promise<ApiThread[]>(done => { resolve = done }).then(snapshotPage))
  stop = watchThreads(error => errors.push(error), () => { ready++ })
  assert.equal(snapshot.mock.callCount(), 0)
  assert.equal(LiveSocket.last().url, 'ws://console.test/api/live/user')
  await tick()
  assert.equal(ready, 0)
  LiveSocket.last().deliver({ event_kind: 'thread_title_changed', thread_id: thread.id, title: 'Renamed', updated_at: '2026-10-16T02:00:00Z' })
  resolve([thread])
  await tick()
  assert.equal(rows()[0].title, 'Renamed')
  assert.equal(snapshot.mock.callCount(), 1)
  assert.equal(ready, 1)
  assert.deepEqual(errors, [])
})

test('a failed snapshot reports failure without announcing recovery', async () => {
  mock.method(api, 'listThreads', async () => { throw new Error('Snapshot unavailable') })
  let ready = false
  stop = watchThreads(error => errors.push(error), () => { ready = true })
  await tick()
  assert.equal(ready, false)
  assert.deepEqual(errors, ['Snapshot unavailable'])
})

test('specific events update known rows and ordering without further reads', async () => {
  const newer = { ...thread, id: 'thread-b', updated_at: '2026-10-16T02:00:00Z' }
  const snapshot = mock.method(api, 'listThreads', async () => snapshotPage([newer, thread]))
  const fetch = mock.method(globalThis, 'fetch', async () => { throw new Error('unexpected read') })
  stop = watchThreads(error => errors.push(error))
  await tick()
  const handoff: ApiHandoff = {
    id: 'handoff-a', thread_id: thread.id, source_agent_tentacle_id: null,
    to_agent_tentacle_id: 'codex', to_model: 'model', reason: 'summon', hint: '', brief: '',
    target_conversation_id: null, source_conversation_id: null, created_at: '2026-10-16T02:30:00Z',
  }
  const events: ThreadEvent[] = [
    { event_kind: 'thread_title_changed', thread_id: thread.id, title: null, updated_at: '2026-10-16T02:01:00Z' },
    { event_kind: 'thread_project_bound', thread_id: thread.id, project_id: 'project', updated_at: '2026-10-16T02:02:00Z' },
    { event_kind: 'thread_handoff_recorded', thread_id: thread.id, handoff },
    { event_kind: 'thread_handoff_recorded', thread_id: thread.id, handoff },
    { event_kind: 'thread_message_recorded', thread_id: thread.id, message_id: 'message', updated_at: '2026-10-16T03:00:00Z' },
    { event_kind: 'thread_command_outcome_recorded', thread_id: thread.id, receipt_id: 'receipt', outcome: { status: 'completed', segments: [] }, updated_at: '2026-10-16T04:00:00Z' },
  ]
  LiveSocket.last().deliver(...events)
  await tick()
  assert.deepEqual(rows()[0], {
    ...thread, title: null, project_id: 'project', handoffs: [handoff],
    active_agent_tentacle_id: 'codex', active_model: 'model', updated_at: '2026-10-16T04:00:00Z',
  })
  assert.equal(rows()[1].id, newer.id)
  assert.equal(snapshot.mock.callCount(), 1)
  assert.equal(fetch.mock.callCount(), 0)
  assert.deepEqual(errors, [])
})

test('archive and restore patch the same thread status', async () => {
  const { updateThreadStatus } = await server.ssrLoadModule('/src/lib/api/client.ts')
  const fetch = mock.method(globalThis, 'fetch', async () => new Response(null, { status: 204 }))
  for (const status of ['archived', 'active']) {
    await updateThreadStatus({ threadId: thread.id, status })
    const [path, request] = fetch.mock.calls.at(-1)!.arguments
    assert.equal(path, `/api/threads/${thread.id}/status`)
    assert.equal(request?.method, 'PATCH')
    assert.deepEqual(JSON.parse(String(request?.body)), { status })
  }
})

test('restoring a thread keeps the other archived rows and their loaded pages during refresh', async () => {
  const { refreshArchivedThreads } = await server.ssrLoadModule('/src/state/threads.ts')
  const key = ['thread-pages', { archived: true }, '']
  const archived = { ...thread, status: 'archived' as const }
  const other = { ...archived, id: 'other' }
  const older = { ...archived, id: 'older' }
  const pageParams = ['', 'next']
  queryClient.setQueryData(key, { pages: [snapshotPage([archived, other]), snapshotPage([older])], pageParams })
  await refreshArchivedThreads({ threadId: thread.id, status: 'active' })
  const cached = queryClient.getQueryData<{ pages: ApiPage<ApiThread>[]; pageParams: string[] }>(key)!
  assert.deepEqual(cached.pages.map(page => page.items), [[other], [older]])
  assert.deepEqual(cached.pageParams, pageParams)
  assert.ok(queryClient.getQueryState(key)?.isInvalidated)
})

test('status events update open tabs and archived messages never rejoin the live list', async () => {
  mock.method(api, 'listThreads', async () => snapshotPage([thread]))
  const fetch = mock.method(globalThis, 'fetch', async () => Response.json({ ...thread, status: 'archived' }))
  const key = ['opened-thread', thread.id]
  queryClient.setQueryData(key, thread)
  stop = watchThreads(error => errors.push(error))
  await tick()
  const socket = LiveSocket.last()
  const change = { event_kind: 'thread_status_changed', thread_id: thread.id }
  socket.deliver(
    { ...change, status: 'archived' },
    { event_kind: 'thread_message_recorded', thread_id: thread.id, message_id: 'saved', updated_at: thread.updated_at },
  )
  await tick()
  assert.deepEqual(rows(), [])
  assert.equal(queryClient.getQueryData<ApiThread>(key)?.status, 'archived')
  assert.equal(fetch.mock.callCount(), 0)
  socket.deliver({ ...change, status: 'active' })
  await tick()
  assert.equal(queryClient.getQueryData<ApiThread>(key)?.status, 'active')
  assert.deepEqual(errors, [])
})

test('an unseen thread is fetched once while subsequent events wait for that row', async () => {
  mock.method(api, 'listThreads', async () => snapshotPage([]))
  let resolve!: (response: Response) => void
  const fetch = mock.method(globalThis, 'fetch', () => new Promise<Response>(done => { resolve = done }))
  stop = watchThreads(error => errors.push(error))
  await tick()
  LiveSocket.last().deliver(
    { event_kind: 'thread_message_recorded', thread_id: thread.id, message_id: 'message', updated_at: thread.updated_at },
    { event_kind: 'thread_title_changed', thread_id: thread.id, title: 'New title', updated_at: '2026-10-16T02:00:00Z' },
  )
  await tick()
  assert.equal(fetch.mock.callCount(), 1)
  assert.equal(fetch.mock.calls[0].arguments[0], `/api/threads/${thread.id}`)
  resolve(Response.json(thread))
  await tick()
  assert.equal(rows().length, 1)
  assert.equal(rows()[0].title, 'New title')
  assert.equal(fetch.mock.callCount(), 1)
})

test('the user stream updates background children without refetching and reconciles once on reconnect', async () => {
  const { nestedSessions } = await server.ssrLoadModule('/src/lib/api/live.ts')
  mock.method(api, 'listThreads', async () => snapshotPage([thread]))
  const queryKey = ['thread-conversations', thread.id]
  const liveKey = ['live-subagents', thread.id]
  const sessions = () => nestedSessions([], {}, queryClient.getQueryData<LiveSubagents>(liveKey))
  const reads = mock.fn(async () => [])
  queryClient.setQueryData(queryKey, [])
  const observer = new QueryObserver(queryClient, { queryKey, staleTime: Infinity, queryFn: reads })
  const unsubscribe = observer.subscribe(() => {})
  try {
    stop = watchThreads(error => errors.push(error))
    await tick()
    const conversation = {
      id: 'child', thread_id: thread.id, agent_tentacle_id: 'claude', parent_conversation_id: 'root',
      subagent_id: 'audit', name: null,
    }
    const start = { event_kind: 'subagent_started', invocation_id: 'call-1', kind: 'commission', name: 'audit', conversation }
    LiveSocket.last().deliver(start, start)
    assert.equal(sessions().length, 1)
    assert.equal(sessions()[0].running, true)
    LiveSocket.last().deliver({
      event_kind: 'subagent_settled', invocation_id: 'call-1', status: 'completed', response: '',
      conversation: { ...conversation, name: 'Audit files' },
    })
    assert.equal(sessions()[0].running, false)
    assert.equal(sessions()[0].title, 'Audit files')
    LiveSocket.last().deliver({ ...start, kind: 'whisper', invocation_id: 'call-2' })
    assert.equal(sessions().length, 1)
    assert.equal(sessions()[0].callId, 'call-2')
    assert.equal(sessions()[0].title, 'Audit files')
    await tick()
    assert.equal(reads.mock.callCount(), 0)
    stop()
    stop = watchThreads(error => errors.push(error), undefined, true)
    await tick()
    assert.equal(reads.mock.callCount(), 1)
    assert.deepEqual(sessions(), [])
    assert.deepEqual(errors, [])
  } finally {
    unsubscribe()
  }
})

for (const selected of [false, true]) {
  test(`a recorded message does not refetch child metadata or titles (selected: ${selected})`, async () => {
    useConsole.setState({ selThreadId: selected ? thread.id : 'other' })
    mock.method(api, 'listThreads', async () => snapshotPage([thread]))
    const reads: string[] = []
    const subscriptions = ['thread-conversations', 'subagent-titles'].map(key => {
      const queryKey = [key, thread.id]
      queryClient.setQueryData(queryKey, [])
      const observer = new QueryObserver(queryClient, {
        queryKey, staleTime: Infinity, queryFn: async () => { reads.push(key); return [] },
      })
      return observer.subscribe(() => {})
    })
    try {
      stop = watchThreads(error => errors.push(error))
      await tick()
      LiveSocket.last().deliver({ event_kind: 'thread_message_recorded', thread_id: thread.id, message_id: 'message', updated_at: thread.updated_at })
      await tick()
      assert.deepEqual(reads, [])
      assert.deepEqual(errors, [])
    } finally {
      for (const unsubscribe of subscriptions) unsubscribe()
    }
  })
}

for (const viewing of ['open', 'cached', 'switched away', 'uncached']) {
  test(`a project binding refreshes workspace metadata (${viewing}) without replacing history or live output`, async () => {
    const selected = viewing !== 'cached'
    const detail = liveThreadDetail({
      thread: { ...thread, active_agent_tentacle_id: 'codex' }, modelMessages: [], unbound: [], conversations: [], projects: [], batches: [], usage: {},
      cursors: { model: 'older', unbound: null }, totals: { model: 10, unbound: 0 },
    })
    detail.ledger.push({ kind: 'user', uid: 'saved', t: '', who: 'Owner', text: 'Already loaded history' })
    const other = { ...detail, key: 'other' }
    const live = [{ kind: 'stream' as const, uid: 'reply', text: 'Still answering', streaming: true }]
    if (viewing !== 'uncached') queryClient.setQueryData(['thread-detail', thread.id], detail)
    useConsole.setState({ selThreadId: selected ? thread.id : 'other', detail: selected ? detail : other, live, running: true })
    mock.method(api, 'listThreads', async () => snapshotPage([thread]))
    let resolve!: (response: Response) => void
    const fetch = mock.method(globalThis, 'fetch', () => new Promise<Response>(done => { resolve = done }))
    stop = watchThreads(error => errors.push(error))
    await tick()
    LiveSocket.last().deliver({ event_kind: 'thread_project_bound', thread_id: thread.id, project_id: 'project', updated_at: thread.updated_at })
    await tick()
    assert.equal(fetch.mock.callCount(), 1)
    assert.equal(fetch.mock.calls[0].arguments[0], `/api/threads/${thread.id}/projects`)
    if (viewing === 'switched away') useConsole.setState({ selThreadId: 'other', detail: other })
    resolve(Response.json([project]))
    await tick()
    const cached = queryClient.getQueryData<ThreadDetail>(['thread-detail', thread.id])!
    assert.deepEqual(cached.project, { name: project.name, path: project.root })
    assert.equal(cached.vscode?.dir, project.root)
    assert.equal(cached.reads?.projects[0]?.id, project.id)
    assert.equal(cached.reads?.thread.project_id, project.id)
    assert.equal(cached.ledger, detail.ledger)
    assert.equal(cached.reads?.cursors.model, 'older')
    assert.deepEqual(useConsole.getState().detail, ['open', 'uncached'].includes(viewing) ? cached : other)
    assert.equal(useConsole.getState().live, live)
    assert.equal(useConsole.getState().running, true)
    assert.deepEqual(errors, [])
  })
}

test('a binding received during the initial detail read refreshes the workspace after that snapshot', async () => {
  let resolve!: (detail: ThreadDetail) => void
  const pending = queryClient.fetchQuery<ThreadDetail>({
    queryKey: ['thread-detail', thread.id],
    queryFn: () => new Promise(done => { resolve = done }),
  })
  mock.method(api, 'listThreads', async () => snapshotPage([thread]))
  const fetch = mock.method(globalThis, 'fetch', async () => Response.json([project]))
  stop = watchThreads(error => errors.push(error))
  await tick()
  LiveSocket.last().deliver({ event_kind: 'thread_project_bound', thread_id: thread.id, project_id: project.id, updated_at: thread.updated_at })
  await tick()
  assert.equal(fetch.mock.callCount(), 0)
  resolve(liveThreadDetail({
    thread, modelMessages: [], unbound: [], conversations: [], projects: [], batches: [], usage: {},
    cursors: { model: null, unbound: null }, totals: { model: 0, unbound: 0 },
  }))
  useConsole.setState({ selThreadId: thread.id, detail: await pending })
  await tick()
  assert.equal(fetch.mock.callCount(), 1)
  assert.equal(useConsole.getState().detail?.project?.name, project.name)
  assert.equal(queryClient.getQueryData<ThreadDetail>(['thread-detail', thread.id])?.project?.name, project.name)
  assert.deepEqual(errors, [])
})

test('events already reflected in the snapshot do not roll it back', async () => {
  const current = { ...thread, title: 'Latest', updated_at: '2026-10-16T03:00:00Z' }
  mock.method(api, 'listThreads', async () => snapshotPage([current]))
  stop = watchThreads(error => errors.push(error))
  await tick()
  LiveSocket.last().deliver({ event_kind: 'thread_title_changed', thread_id: thread.id, title: 'Earlier', updated_at: '2026-10-16T02:00:00Z' })
  await tick()
  assert.deepEqual(rows(), [current])
})

test('run events do not read or alter the thread list', async () => {
  const snapshot = mock.method(api, 'listThreads', async () => snapshotPage([thread]))
  stop = watchThreads(error => errors.push(error))
  await tick()
  LiveSocket.last().deliver(
    { event_kind: 'reflex_awake' },
    { event_kind: 'part_delta', index: 0, delta: { part_delta_kind: 'text', content_delta: 'Hi' } },
    { event_kind: 'reflex_asleep' },
  )
  await tick()
  assert.deepEqual(rows(), [thread])
  assert.equal(snapshot.mock.callCount(), 1)
})

test('a row no longer accessible is not added', async () => {
  mock.method(api, 'listThreads', async () => snapshotPage([]))
  mock.method(globalThis, 'fetch', async () => new Response(null, { status: 404 }))
  stop = watchThreads(error => errors.push(error))
  await tick()
  LiveSocket.last().deliver({ event_kind: 'thread_message_recorded', thread_id: thread.id, message_id: 'message', updated_at: thread.updated_at })
  await tick()
  assert.deepEqual(rows(), [])
  assert.deepEqual(errors, [])
})

for (const reading of ['snapshot', 'unseen row']) {
  test(`closing the watcher during a ${reading} read cannot refill the next account's cache`, async () => {
    let resolve!: (rows: ApiThread[]) => void
    const pending = new Promise<ApiThread[]>(done => { resolve = done })
    mock.method(api, 'listThreads', () => reading === 'snapshot' ? pending.then(snapshotPage) : Promise.resolve(snapshotPage([])))
    mock.method(globalThis, 'fetch', async () => Response.json((await pending)[0]))
    let ready = 0
    stop = watchThreads(error => errors.push(error), () => { ready++ })
    await tick()
    if (reading === 'unseen row') {
      LiveSocket.last().deliver({ event_kind: 'thread_message_recorded', thread_id: thread.id, message_id: 'message', updated_at: thread.updated_at })
      await tick()
    }
    stop()
    queryClient.clear()
    queryClient.setQueryData(['threads'], snapshotPage([]))
    resolve([thread])
    await tick()
    assert.equal(LiveSocket.last().closed, true)
    assert.deepEqual(rows(), [])
    assert.deepEqual(errors, [])
    assert.equal(ready, reading === 'snapshot' ? 0 : 1)
  })
}

test('disconnects are reported and cleanup does not report a second error', async () => {
  mock.method(api, 'listThreads', async () => snapshotPage([thread]))
  stop = watchThreads(error => errors.push(error))
  await tick()
  LiveSocket.last().close()
  stop()
  assert.deepEqual(errors, ['Thread-list updates disconnected.'])
})
