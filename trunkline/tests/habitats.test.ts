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
  const { watchHabitats, useHabitats } = await server.ssrLoadModule('/src/state/habitats.ts')
  habitats = { watchHabitats, useHabitats }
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
    return response
  })
  stop = habitats.watchHabitats()
})
afterEach(() => { stop?.(); mock.restoreAll() })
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
  assert.equal(reads, 0)
  LiveSocket.last().onopen?.()
  assert.equal(reads, 1)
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
  assert.equal(reads, 2)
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
  response = Promise.resolve(new Response(null, { status: 503 }))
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
