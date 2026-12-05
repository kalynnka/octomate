import assert from 'node:assert/strict'
import { after, afterEach, before, beforeEach, mock, test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { createServer, type ViteDevServer } from 'vite'
import type { ApiAgentRunBrief } from '../src/lib/api/events.ts'

let server: ViteDevServer
let runBrief: typeof import('../src/lib/api/client.ts').runBrief
let invalidateThreadRunBriefs: typeof import('../src/lib/api/client.ts').invalidateThreadRunBriefs
let queryClient: typeof import('../src/lib/queryClient.ts').queryClient
const requests: { thread: string, ids: string[] }[] = []
let status = 200
let reply = 'initial reply'

before(async () => {
  server = await createServer({
    root: fileURLToPath(new URL('../', import.meta.url)),
    server: { middlewareMode: true, watch: null, ws: false }, appType: 'custom',
  })
  ;({ runBrief, invalidateThreadRunBriefs } = await server.ssrLoadModule('/src/lib/api/client.ts'))
  ;({ queryClient } = await server.ssrLoadModule('/src/lib/queryClient.ts'))
})

beforeEach(() => {
  requests.length = 0
  status = 200
  reply = 'initial reply'
  mock.timers.enable({ apis: ['setTimeout'] })
  mock.method(globalThis, 'fetch', async (input: string, init: RequestInit) => {
    const url = new URL(input, 'http://console.test')
    assert.equal(init.method, 'POST')
    assert.equal(url.search, '')
    assert.equal(new Headers(init.headers).get('X-Octomate-Request'), '1')
    assert(typeof init.body === 'string')
    const { run_ids: ids }: { run_ids: string[] } = JSON.parse(init.body)
    requests.push({ thread: url.pathname.split('/')[4], ids })
    const briefs: ApiAgentRunBrief[] = ids.filter(id => id !== 'missing').reverse().map(id => ({
      run_id: id, conversation_id: 'conversation', uid: `message-${id}`,
      prompt: id, reply, timestamp: null,
    }))
    return new Response(JSON.stringify(briefs), { status })
  })
})

afterEach(() => {
  queryClient.clear()
  mock.timers.reset()
  mock.restoreAll()
})
after(async () => { await server?.close() })

test('nearby loads share a fixed 30 ms window and resolve by run ID, not response order', async () => {
  const first = queryClient.fetchQuery(runBrief('thread', 'a'))
  mock.timers.tick(15)
  const second = queryClient.fetchQuery(runBrief('thread', 'b'))
  const duplicate = queryClient.fetchQuery(runBrief('thread', 'a'))
  mock.timers.tick(14)
  assert.equal(requests.length, 0)
  mock.timers.tick(1)
  const results = await Promise.all([first, second, duplicate])
  assert.deepEqual(requests, [{ thread: 'thread', ids: ['a', 'b'] }])
  assert.deepEqual(results.map(result => result?.run_id), ['a', 'b', 'a'])
})

test('overlapping groups reuse cached runs and fetch only their missing IDs', async () => {
  const first = Promise.all(['a', 'b'].map(id => queryClient.fetchQuery(runBrief('thread', id))))
  mock.timers.tick(30)
  await first
  const second = Promise.all(['b', 'c'].map(id => queryClient.fetchQuery(runBrief('thread', id))))
  mock.timers.tick(30)
  assert.deepEqual((await second).map(result => result?.run_id), ['b', 'c'])
  assert.deepEqual(requests.map(request => request.ids), [['a', 'b'], ['c']])
})

test('thread invalidation refreshes cached briefs without a second loader cache', async () => {
  const initial = queryClient.fetchQuery(runBrief('thread', 'a'))
  mock.timers.tick(30)
  assert.equal((await initial)?.reply, 'initial reply')
  reply = 'updated reply'
  await invalidateThreadRunBriefs('thread')
  const refreshed = queryClient.fetchQuery(runBrief('thread', 'a'))
  mock.timers.tick(30)
  assert.equal((await refreshed)?.reply, 'updated reply')
  assert.equal(requests.length, 2)
})

test('identical run IDs in different threads have separate batches and caches', async () => {
  const results = Promise.all(['one', 'two'].map(thread => queryClient.fetchQuery(runBrief(thread, 'a'))))
  mock.timers.tick(30)
  await results
  assert.deepEqual(requests, [{ thread: 'one', ids: ['a'] }, { thread: 'two', ids: ['a'] }])
})

test('missing briefs resolve to null and stay cached until invalidated', async () => {
  const missing = queryClient.fetchQuery(runBrief('thread', 'missing'))
  mock.timers.tick(30)
  assert.equal(await missing, null)
  assert.equal(await queryClient.fetchQuery(runBrief('thread', 'missing')), null)
  assert.equal(requests.length, 1)
})

test('batches respect the API limit and later windows still collect together', async () => {
  const loads = Array.from({ length: 200 }, (_, i) => queryClient.fetchQuery(runBrief('thread', `run-${i}`)))
  mock.timers.tick(15)
  loads.push(queryClient.fetchQuery(runBrief('thread', 'next')))
  mock.timers.tick(15)
  loads.push(queryClient.fetchQuery(runBrief('thread', 'last')))
  mock.timers.tick(15)
  assert.equal((await Promise.all(loads)).length, 202)
  assert.deepEqual(requests.map(request => request.ids.length), [200, 2])
})

test('a failed batch rejects every caller and a later attempt can succeed', async () => {
  status = 500
  const failures = Promise.allSettled(['a', 'b'].map(id => queryClient.fetchQuery(runBrief('thread', id))))
  mock.timers.tick(30)
  assert.deepEqual((await failures).map(result => result.status), ['rejected', 'rejected'])
  status = 200
  const retry = queryClient.fetchQuery(runBrief('thread', 'a'))
  mock.timers.tick(30)
  assert.equal((await retry)?.run_id, 'a')
  assert.equal(requests.length, 2)
})
