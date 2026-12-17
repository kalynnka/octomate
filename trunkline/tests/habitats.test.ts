import assert from 'node:assert/strict'
import { after, afterEach, before, beforeEach, mock, test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createServer, type ViteDevServer } from 'vite'
import type { HabitatEvent, HabitatStatus } from '../src/state/habitats.ts'
import { installLiveSocket, LiveSocket } from './liveSocket.ts'

const root = fileURLToPath(new URL('../../', import.meta.url))
const { snapshot, events } = JSON.parse(execFileSync(`${root}.venv/bin/python`, ['-m', 'tests.support.habitat_observations'], { cwd: root, encoding: 'utf8' })) as { snapshot: HabitatStatus[]; events: HabitatEvent[] }
const workspace = events.filter(event => event.name === 'workspace')
let server: ViteDevServer
let habitats: typeof import('../src/state/habitats.ts')
let stop: (() => void) | undefined
let documentEvents: EventTarget
let windowEvents: EventTarget
let response: Promise<Response>
let reads: number
let signal: AbortSignal | null | undefined
const globals = ['WebSocket', 'location', 'document', 'window'].map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)] as const)
const tick = () => new Promise(resolve => setImmediate(resolve))

before(async () => {
  server = await createServer({ root: fileURLToPath(new URL('../', import.meta.url)),
    server: { middlewareMode: true, watch: null, ws: false }, appType: 'custom' })
  const { watchHabitats, useHabitats, releaseHabitat } = await server.ssrLoadModule('/src/state/habitats.ts')
  habitats = { watchHabitats, useHabitats, releaseHabitat }
})
beforeEach(() => {
  installLiveSocket()
  LiveSocket.autoOpen = false
  documentEvents = new EventTarget()
  windowEvents = new EventTarget()
  Object.defineProperty(documentEvents, 'visibilityState', { configurable: true, value: 'visible' })
  Object.defineProperty(globalThis, 'document', { configurable: true, value: documentEvents })
  Object.defineProperty(globalThis, 'window', { configurable: true, value: windowEvents })
  reads = 0
  response = Promise.resolve(Response.json(snapshot))
  mock.method(globalThis, 'fetch', async (path: string, init: RequestInit) => {
    assert.equal(path, '/api/habitats')
    reads++
    signal = init.signal
    return (await response).clone()
  })
  stop = habitats.watchHabitats()
})
afterEach(() => { stop?.(); mock.timers.reset(); mock.restoreAll() })
after(async () => {
  await server?.close()
  for (const [key, descriptor] of globals) {
    if (descriptor) Object.defineProperty(globalThis, key, descriptor)
    else Reflect.deleteProperty(globalThis, key)
  }
})

test('subscribe before reading; events during the snapshot read are folded afterwards', async () => {
  let finish!: (response: Response) => void
  response = new Promise(resolve => { finish = resolve })
  assert.equal(reads, 1)
  LiveSocket.last().onopen?.()
  assert.equal(reads, 2)
  LiveSocket.last().deliver(workspace[2])
  assert.equal(habitats.useHabitats.getState().connection, 'connecting')
  finish(Response.json(snapshot))
  await tick()
  const state = habitats.useHabitats.getState()
  assert.equal(state.connection, 'live')
  assert.deepEqual(state.habitats.map(row => row.name), ['native', 'workspace', 'sandbox', 'research'])
  assert.equal(state.habitats.find(row => row.name === 'workspace')?.event?.phase, 'ready')
  assert.equal(state.habitats.find(row => row.name === 'sandbox')?.event, null)
  assert.equal(state.habitats.find(row => row.name === 'research')?.event, null)
})

test('a new project runtime gets its own release target after the initial snapshot', async () => {
  LiveSocket.last().onopen?.()
  await tick()
  const event = { ...workspace[2], name: 'lab@project' }
  response = Promise.resolve(Response.json([...snapshot, {
    name: event.name, provider: 'bubblewrap', type: 'workspace', project_name: 'My project', event: null,
  }]))
  LiveSocket.last().deliver(event)
  await tick()
  const runtime = habitats.useHabitats.getState().habitats.find(row => row.name === event.name)
  assert.equal(runtime?.project_name, 'My project')
  assert.equal(runtime?.event?.phase, 'ready')
})

test('reload shows the inventory even when the live socket never opens', async () => {
  await tick()
  assert.deepEqual(habitats.useHabitats.getState().habitats, snapshot)
  assert.equal(habitats.useHabitats.getState().connection, 'connecting')
})

test('a stalled handshake times out and a manual retry can become live', async () => {
  stop?.()
  mock.timers.enable({ apis: ['setTimeout'] })
  stop = habitats.watchHabitats()
  const stalled = LiveSocket.last()
  await tick()
  mock.timers.tick(10_000)
  assert.equal(habitats.useHabitats.getState().connection, 'disconnected')
  assert.equal(stalled.closed, true)
  assert.deepEqual(habitats.useHabitats.getState().habitats, snapshot)
  habitats.useHabitats.getState().reconnect()
  LiveSocket.last().onopen?.()
  await tick()
  assert.equal(habitats.useHabitats.getState().connection, 'live')
  mock.timers.tick(10_000)
  assert.equal(habitats.useHabitats.getState().connection, 'live')
})

test('a stalled snapshot also times out and aborts its request', async () => {
  stop?.()
  response = new Promise<Response>(() => {})
  mock.timers.enable({ apis: ['setTimeout'] })
  stop = habitats.watchHabitats()
  LiveSocket.last().onopen?.()
  mock.timers.tick(10_000)
  assert.equal(habitats.useHabitats.getState().connection, 'disconnected')
  assert.equal(signal?.aborted, true)
  assert.equal(LiveSocket.last().closed, true)
})

test('a late initial snapshot cannot replace the subscribed snapshot or live events', async () => {
  stop?.()
  let finish!: (response: Response) => void
  response = new Promise(resolve => { finish = resolve })
  stop = habitats.watchHabitats()
  const initialSignal = signal
  response = Promise.resolve(Response.json(snapshot))
  LiveSocket.last().onopen?.()
  assert.equal(initialSignal?.aborted, true)
  LiveSocket.last().deliver(workspace[2])
  await tick()
  finish(Response.json(snapshot))
  await tick()
  assert.equal(habitats.useHabitats.getState().habitats.find(row => row.name === 'workspace')?.event?.phase, 'ready')
  assert.equal(habitats.useHabitats.getState().connection, 'live')
})

test('older and duplicate observations cannot overwrite a newer snapshot or live state', async () => {
  response = Promise.resolve(Response.json(snapshot.map(row => row.name === 'workspace' ? { ...row, event: workspace[2] } : row)))
  LiveSocket.last().onopen?.()
  LiveSocket.last().deliver(workspace[0])
  await tick()
  const previous = habitats.useHabitats.getState().habitats
  assert.equal(previous.find(row => row.name === 'workspace')?.event?.phase, 'ready')
  LiveSocket.last().deliver(workspace[1], workspace[2])
  await tick()
  assert.equal(habitats.useHabitats.getState().habitats, previous)
})

test('a delayed release response cannot replace a newer workspace event', async () => {
  LiveSocket.last().onopen?.()
  await tick()
  mock.method(globalThis, 'fetch', async () => Response.json(workspace[4]))
  LiveSocket.last().deliver(workspace[5])
  await tick()
  await habitats.releaseHabitat('workspace')
  assert.equal(habitats.useHabitats.getState().habitats.find(row => row.name === 'workspace')?.event?.phase, 'failed')
})

test('reconnect replaces sequences from the previous manager lifetime', async () => {
  const old = LiveSocket.last()
  old.onopen?.()
  old.deliver(workspace[5])
  await tick()
  old.close()
  assert.equal(habitats.useHabitats.getState().connection, 'disconnected')
  response = Promise.resolve(Response.json(snapshot))
  windowEvents.dispatchEvent(new Event('focus'))
  const current = LiveSocket.last()
  assert.notEqual(current, old)
  current.onopen?.()
  current.deliver(workspace[0])
  old.deliver(workspace[5])
  await tick()
  assert.equal(habitats.useHabitats.getState().habitats.find(row => row.name === 'workspace')?.event?.phase, 'preparing')
  assert.equal(habitats.useHabitats.getState().connection, 'live')
  assert.equal(reads, 4)
})

test('healthy focus does not reconnect and disconnected hidden tabs wait until visible', () => {
  windowEvents.dispatchEvent(new Event('focus'))
  assert.equal(LiveSocket.opened.length, 1)
  Object.defineProperty(documentEvents, 'visibilityState', { configurable: true, value: 'hidden' })
  LiveSocket.last().close()
  windowEvents.dispatchEvent(new Event('focus'))
  assert.equal(LiveSocket.opened.length, 1)
  Object.defineProperty(documentEvents, 'visibilityState', { configurable: true, value: 'visible' })
  documentEvents.dispatchEvent(new Event('visibilitychange'))
  assert.equal(LiveSocket.opened.length, 2)
})

test('unmount aborts the snapshot read and prevents late responses from restoring private state', async () => {
  let finish!: (response: Response) => void
  response = new Promise(resolve => { finish = resolve })
  const old = LiveSocket.last()
  old.onopen?.()
  old.deliver(workspace[2])
  stop?.()
  assert.equal(signal?.aborted, true)
  finish(Response.json(snapshot))
  windowEvents.dispatchEvent(new Event('focus'))
  await tick()
  assert.deepEqual(habitats.useHabitats.getState().habitats, [])
  assert.equal(LiveSocket.opened.length, 1)
})

test('a failed snapshot closes its subscription without announcing live state', async () => {
  stop?.()
  response = Promise.resolve(new Response(null, { status: 503 }))
  stop = habitats.watchHabitats()
  LiveSocket.last().onopen?.()
  LiveSocket.last().deliver(workspace[0])
  await tick()
  assert.equal(habitats.useHabitats.getState().connection, 'disconnected')
  assert.equal(LiveSocket.last().closed, true)
  assert.deepEqual(habitats.useHabitats.getState().habitats, [])
})

test('a disconnected read cannot overwrite the replacement connection', async () => {
  let finish!: (response: Response) => void
  response = new Promise(resolve => { finish = resolve })
  LiveSocket.last().onopen?.()
  LiveSocket.last().close()
  response = Promise.resolve(Response.json(snapshot))
  habitats.useHabitats.getState().reconnect()
  LiveSocket.last().onopen?.()
  LiveSocket.last().deliver(workspace[0])
  await tick()
  finish(Response.json(snapshot.map(row => row.name === 'workspace' ? { ...row, event: workspace[5] } : row)))
  await tick()
  assert.equal(habitats.useHabitats.getState().habitats.find(row => row.name === 'workspace')?.event?.phase, 'preparing')
  assert.equal(habitats.useHabitats.getState().connection, 'live')
})
