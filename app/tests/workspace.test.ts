import assert from 'node:assert/strict'
import { beforeEach, afterEach, test } from 'node:test'
import { setImmediate } from 'node:timers/promises'
import { WorkspaceSearch, type SearchSnapshot } from '../src/features/workbench/search.ts'
import { WorkspaceClient, WorkspaceError, type WorkspaceChange, type WorkspaceResource } from '../src/lib/api/workspace.ts'
import { decodeWorkspaceFrame, encodeWorkspaceFrame, type WorkspaceRpcValue } from '../src/lib/api/workspaceProtocol.ts'

const root: WorkspaceResource = { scheme: 'vscode-remote', authority: 'octomate', path: '/01a188dd-9bd4-7252-ab06-dfc69e7263a9' }
const NativeWebSocket = globalThis.WebSocket
const originalLocation = Object.getOwnPropertyDescriptor(globalThis, 'location')

class Socket {
  static sockets: Socket[] = []
  static autoReady = true
  url: string
  binaryType = 'blob'
  onmessage: ((event: { data: unknown }) => void) | null = null
  onclose: (() => void) | null = null
  onerror: (() => void) | null = null
  closed = false
  sent: { header: unknown; body: unknown }[] = []
  constructor(url: string) {
    this.url = url
    Socket.sockets.push(this)
    if (Socket.autoReady) queueMicrotask(() => this.deliver([200], null))
  }
  send(data: Uint8Array<ArrayBuffer>) { this.sent.push(decodeWorkspaceFrame(data.buffer)) }
  deliver(header: (number | string)[], body: WorkspaceRpcValue) { this.onmessage?.({ data: encodeWorkspaceFrame(header, body).buffer }) }
  close() { this.closed = true; this.onclose?.() }
}

beforeEach(() => {
  Socket.sockets = []
  Socket.autoReady = true
  Object.defineProperty(globalThis, 'WebSocket', { configurable: true, value: Socket })
  Object.defineProperty(globalThis, 'location', { configurable: true, value: { protocol: 'https:', host: 'console.test' } })
})
afterEach(() => {
  for (const socket of Socket.sockets) socket.close()
  Object.defineProperty(globalThis, 'WebSocket', { configurable: true, value: NativeWebSocket })
  if (originalLocation) Object.defineProperty(globalThis, 'location', originalLocation)
  else Reflect.deleteProperty(globalThis, 'location')
})

test('a prepared thread stays warm for 30 idle seconds and expires after its last user', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  Socket.autoReady = false
  const connecting = WorkspaceClient.connect('thread/child')
  await Promise.resolve()
  const socket = Socket.sockets[0]
  assert.equal(socket.url, 'wss://console.test/api/workspace/rpc?thread_id=thread%2Fchild')
  assert.equal(socket.binaryType, 'arraybuffer')
  let connected = false
  void connecting.then(() => { connected = true })
  await Promise.resolve()
  assert.equal(connected, false)
  socket.deliver([200], null)
  const client = await connecting
  client.close()
  t.mock.timers.tick(29_999)
  const again = await WorkspaceClient.connect('thread/child')
  t.mock.timers.tick(30_000)
  assert.equal(Socket.sockets.length, 1)
  assert.equal(socket.closed, false)
  again.close()
  t.mock.timers.tick(30_000)
  assert.equal(socket.closed, true)
})

test('concurrent clients share setup, route out-of-order replies and cancel only their own requests', async () => {
  const [first, second] = await Promise.all([WorkspaceClient.connect('a'), WorkspaceClient.connect('a')])
  const socket = Socket.sockets[0]
  const opening = WorkspaceClient.connect('b')
  await Promise.resolve()
  assert.equal(Socket.sockets.length, 1)
  assert.deepEqual(socket.sent, [{ header: [104, 1], body: { thread_id: 'b' } }])
  socket.deliver([200, 1], null)
  const other = await opening
  const closed = assert.rejects(first.roots(), { code: 'Closed' })
  const a = second.roots()
  const b = other.roots()
  first.close()
  assert.deepEqual(socket.sent.slice(1).map(message => message.header), [
    [100, 1, 'workspace', 'roots'], [100, 2, 'workspace', 'roots'], [100, 3, 'workspace', 'roots', 1], [101, 1],
  ])
  socket.deliver([201, 3], [{ ...root, name: 'b' }])
  socket.deliver([201, 2], [{ ...root, name: 'a' }])
  await closed
  assert.equal((await a)[0].name, 'a')
  assert.equal((await b)[0].name, 'b')
  WorkspaceClient.reset('a')
  assert.deepEqual(socket.sent.at(-1)?.header, [105, 0])
  const reading = assert.rejects(other.roots(), { code: 'Closed' })
  WorkspaceClient.reset()
  await reading
  assert.equal(socket.closed, true)
})

test('projects and threads can reuse a socket without sharing a session', async () => {
  const thread = await WorkspaceClient.connect('a')
  const socket = Socket.sockets[0]
  const opening = WorkspaceClient.connect('project:a')
  await Promise.resolve()
  assert.equal(Socket.sockets.length, 1)
  assert.deepEqual(socket.sent, [{ header: [104, 1], body: { project_id: 'a' } }])
  socket.deliver([200, 1], null)
  const project = await opening
  thread.close()
  project.close()
  WorkspaceClient.reset()
})

test('only a different habitat routes the thread to another socket', async () => {
  await WorkspaceClient.connect('a')
  const socket = Socket.sockets[0]
  const denied = assert.rejects(WorkspaceClient.connect('b'), { code: 'NoPermissions' })
  await Promise.resolve()
  socket.deliver([205, 1], { code: 'NoPermissions', message: 'Denied' })
  await denied
  assert.equal(Socket.sockets.length, 1)
  const other = Promise.all([WorkspaceClient.connect('c'), WorkspaceClient.connect('c')])
  await Promise.resolve()
  socket.deliver([205, 2], { code: 'DifferentHabitat', message: 'Other' })
  await other
  assert.equal(Socket.sockets.length, 2)
  assert.equal(Socket.sockets[1].url, 'wss://console.test/api/workspace/rpc?thread_id=c')
  assert.equal(socket.closed, false)
})

test('aborting the first caller leaves the queued thread and its socket alive', async () => {
  Socket.autoReady = false
  const controller = new AbortController()
  const aborted = assert.rejects(WorkspaceClient.connect('a', controller.signal), { name: 'AbortError' })
  const opening = WorkspaceClient.connect('b')
  await Promise.resolve()
  controller.abort()
  await aborted
  const socket = Socket.sockets[0]
  socket.deliver([200], null)
  assert.deepEqual(socket.sent.map(frame => frame.header), [[105, 0], [104, 1]])
  socket.deliver([200, 1], null)
  await opening
  assert.equal(Socket.sockets.length, 1)
})

test('a failed first workspace cannot reject a second thread waiting for routing', async () => {
  Socket.autoReady = false
  const failed = assert.rejects(WorkspaceClient.connect('a'), { code: 'ConnectionFailed' })
  const waiting = WorkspaceClient.connect('b')
  await Promise.resolve()
  Socket.autoReady = true
  Socket.sockets[0].onerror?.()
  await failed
  await waiting
  assert.equal(Socket.sockets.length, 2)
  assert.equal(Socket.sockets[1].url, 'wss://console.test/api/workspace/rpc?thread_id=b')
})

test('roots, directory and metadata replies resolve by ID, including symlink flags', async () => {
  const client = await WorkspaceClient.connect('thread')
  const socket = Socket.sockets[0]
  const roots = client.roots()
  const directory = client.readdir(root)
  const stat = client.stat(root)
  assert.deepEqual(socket.sent, [
    { header: [100, 1, 'workspace', 'roots'], body: null },
    { header: [100, 2, 'remoteFilesystem', 'readdir'], body: [root] },
    { header: [100, 3, 'remoteFilesystem', 'stat'], body: [root] },
  ])
  socket.deliver([201, 3], { workspacePath: '/volumes/project/link', type: 65, size: 12, ctime: 1, mtime: 2, permissions: 6 })
  socket.deliver([201, 2], [['目录', 2], ['file.txt', 65]])
  socket.deliver([201, 1], [{ ...root, name: 'kraken' }])
  assert.deepEqual(await roots, [{ ...root, name: 'kraken' }])
  assert.deepEqual(await directory, [{ name: '目录', type: 2 }, { name: 'file.txt', type: 65 }])
  assert.deepEqual(await stat, { workspacePath: '/volumes/project/link', type: 65, size: 12, ctime: 1, mtime: 2, permissions: 6 })
})

const hit = {
  resource: { ...root, path: `${root.path}/src/file.ts` },
  line: 51, start: 102, end: 105, preview: '😀map map', preview_start: 100,
}
const summary = { matches: 0, files: 0, oversized: 0, max_file_bytes: 5242880, truncated: false }

test('search streams UTF-16 ranges grouped by volume and file and reports limits', async () => {
  const states: SearchSnapshot[] = []
  const search = new WorkspaceSearch(state => states.push(state))
  const request = { query: 'map', case_sensitive: true, include: ['*.ts'], exclude: ['build/**'] }
  const done = search.start('thread', request)
  await setImmediate()
  const socket = Socket.sockets[0]
  assert.deepEqual(socket.sent, [{ header: [102, 1, 'workspace', 'search'], body: request }])
  const other = { ...hit, resource: { ...root, path: '/01a188dd-9bd4-7252-ab06-dfc69e7263aa/src/file.ts' } }
  const second = { ...hit, start: 106, end: 109 }
  socket.deliver([204, 1], { type: 'match', ...hit })
  socket.deliver([204, 1], { type: 'match', ...other })
  socket.deliver([204, 1], { type: 'match', ...second })
  assert.deepEqual(states[1], { status: 'searching', groups: new Map([[hit.resource.path, [hit]]]) })
  const groups = new Map([[hit.resource.path, [hit, second]], [other.resource.path, [other]]])
  assert.deepEqual(states.at(-1), { status: 'searching', groups })
  const limits = { ...summary, matches: 3, files: 2, oversized: 1, truncated: true }
  socket.deliver([204, 1], { type: 'complete', ...limits })
  await done
  assert.deepEqual(states.at(-1), { status: 'complete', groups, summary: limits })
  assert.deepEqual(socket.sent.at(-1)?.header, [103, 1])
})

test('new queries and threads clear old hits and ignore late matches and queued completions', async () => {
  const states: SearchSnapshot[] = []
  const search = new WorkspaceSearch(state => states.push(state))
  const first = search.start('a', { query: 'map' })
  await setImmediate()
  const socket = Socket.sockets[0]
  socket.deliver([204, 1], { type: 'match', ...hit })
  const second = search.start('a', { query: 'next' })
  assert.deepEqual(socket.sent.at(-1)?.header, [103, 1])
  assert.deepEqual(states.at(-1), { status: 'searching', groups: new Map() })
  await first
  await setImmediate()
  const current = states.at(-1)
  socket.deliver([204, 1], { type: 'match', ...hit })
  assert.equal(states.at(-1), current)
  socket.deliver([204, 2], { type: 'complete', ...summary })
  const third = search.start('b', { query: 'next' })
  await second
  assert.deepEqual(states.at(-1), { status: 'searching', groups: new Map() })
  assert.deepEqual(socket.sent.at(-1), { header: [104, 1], body: { thread_id: 'b' } })
  socket.deliver([200, 1], null)
  await setImmediate()
  assert.deepEqual(socket.sent.at(-1)?.header, [102, 3, 'workspace', 'search', 1])
  socket.deliver([204, 3], { type: 'complete', ...summary })
  await third
  assert.deepEqual(states.at(-1), { status: 'complete', groups: new Map(), summary })
})

test('cancelling setup or clearing a running query leaves search idle', async () => {
  const states: SearchSnapshot[] = []
  const search = new WorkspaceSearch(state => states.push(state))
  const opening = search.start('a', { query: 'map' })
  search.cancel()
  await opening
  assert.equal(Socket.sockets.length, 0)
  const running = search.start('a', { query: 'map' })
  await setImmediate()
  await search.start('a', { query: '' })
  await running
  assert.deepEqual(Socket.sockets[0].sent.at(-1)?.header, [103, 1])
  assert.deepEqual(states.at(-1), { status: 'idle' })
})

test('search rejects invalid ranges, malformed summaries and access errors without closing the shared socket', async () => {
  const client = await WorkspaceClient.connect('thread')
  const socket = Socket.sockets[0]
  const invalid = assert.rejects(client.search({ query: 'map' }, () => assert.fail()), /Invalid workspace search match/)
  socket.deliver([204, 1], { type: 'match', ...hit, end: 110 })
  await invalid
  const malformed = assert.rejects(client.search({ query: 'map' }, () => assert.fail()), /Invalid workspace search summary/)
  socket.deliver([204, 2], { type: 'complete', ...summary, oversized: -1 })
  await malformed
  const states: SearchSnapshot[] = []
  const denied = new WorkspaceSearch(state => states.push(state)).start('thread', { query: 'map' })
  await setImmediate()
  socket.deliver([204, 3], { code: 'NoPermissions', message: 'Access denied.' })
  await denied
  assert.deepEqual(states.at(-1), { status: 'error', message: 'Access denied.' })
  assert.deepEqual(socket.sent.filter(frame => frame.body === null).map(frame => frame.header), [[103, 1], [103, 2], [103, 3]])
  assert.equal(socket.closed, false)
})

test('Git changes keep both comparisons and request only the selected patch', async () => {
  const client = await WorkspaceClient.connect('thread')
  const socket = Socket.sockets[0]
  const volume = root.path.slice(1)
  const changes = client.changes(volume)
  assert.deepEqual(socket.sent, [{ header: [100, 1, 'git', 'changes'], body: [volume] }])
  const file = { path: 'a', original: null, status: 'MM', staged: { binary: true }, unstaged: { additions: 2, deletions: 1 } }
  const repos = [{ repository: '.', branch: 'main', files: [file] }]
  socket.deliver([201, 1], repos)
  assert.deepEqual(await changes, repos)
  const target = { repository: '.', scope: 'unstaged', path: file.path, original: null } as const
  const diff = client.diff({ volume, ...target }, 20)
  assert.deepEqual(socket.sent[1], { header: [100, 2, 'git', 'diff'], body: [volume, { ...target, context: 20 }] })
  socket.deliver([201, 2], 'patch')
  assert.equal(await diff, 'patch')
})

test('file reads preserve binary bytes and streamed reads deliver ordered chunks with limits', async () => {
  const client = await WorkspaceClient.connect('thread')
  const socket = Socket.sockets[0]
  const reading = client.readFile(root)
  socket.deliver([201, 1], Uint8Array.of(0, 128, 255))
  assert.deepEqual(await reading, Uint8Array.of(0, 128, 255))
  const chunks: Uint8Array[] = []
  const stream = client.readStream(root, { position: 2, length: 3, limits: { size: 5 } }, chunk => chunks.push(chunk))
  assert.deepEqual(socket.sent.at(-1), { header: [102, 2, 'remoteFilesystem', 'readFileStream'], body: [root, { position: 2, length: 3, limits: { size: 5 } }] })
  socket.deliver([204, 2], Uint8Array.of(1, 2))
  socket.deliver([204, 2], Uint8Array.of(3))
  socket.deliver([204, 2], 'end')
  await stream
  assert.deepEqual(chunks, [Uint8Array.of(1, 2), Uint8Array.of(3)])
  assert.deepEqual(socket.sent.at(-1), { header: [103, 2], body: null })
})

test('agent paths resolve through the workspace with an optional preview directory', async () => {
  const client = await WorkspaceClient.connect('thread')
  const socket = Socket.sockets[0]
  const resolved = client.resolvePath('../report.md', root)
  assert.deepEqual(socket.sent[0], { header: [100, 1, 'workspace', 'resolve'], body: ['../report.md', root] })
  socket.deliver([201, 1], { ...root, path: `${root.path}/report.md` })
  assert.deepEqual(await resolved, { ...root, path: `${root.path}/report.md` })
})

for (const code of ['NoPermissions', 'EntryNotFound', 'EntryTooLarge', 'Unavailable']) {
  test(`call and stream preserve ${code} errors`, async () => {
    const client = await WorkspaceClient.connect('thread')
    const socket = Socket.sockets[0]
    const body = { name: `${code} (FileSystemError)`, code, message: code }
    const reading = assert.rejects(client.readFile(root), { code, message: code })
    socket.deliver([202, 1], body)
    await reading
    const stream = assert.rejects(client.readStream(root, {}, () => {}), { code })
    socket.deliver([204, 2], body)
    await stream
    assert.deepEqual(socket.sent.at(-1), { header: [103, 2], body: null })
    assert.equal(socket.closed, false)
  })
}

test('abort cancels only its call or stream and ignores late replies', async () => {
  const client = await WorkspaceClient.connect('thread')
  const socket = Socket.sockets[0]
  const controller = new AbortController()
  const aborted = assert.rejects(client.roots(controller.signal), { name: 'AbortError' })
  const other = client.roots()
  controller.abort()
  await aborted
  assert.deepEqual(socket.sent.at(-1), { header: [101, 1], body: null })
  socket.deliver([201, 1], [{ ...root, name: 'old' }])
  socket.deliver([201, 2], [{ ...root, name: 'current' }])
  assert.equal((await other)[0].name, 'current')
  const streaming = new AbortController()
  const stream = assert.rejects(client.readStream(root, {}, () => assert.fail('late chunk'), streaming.signal), { name: 'AbortError' })
  streaming.abort()
  await stream
  socket.deliver([204, 3], Uint8Array.of(1))
  assert.deepEqual(socket.sent.at(-1), { header: [103, 3], body: null })
})

test('watch subscribes before registration and disposal delegates unwatch to the server-owned listener', async () => {
  const client = await WorkspaceClient.connect('thread')
  const socket = Socket.sockets[0]
  const changes: WorkspaceChange[][] = []
  const watched = client.watch(root, batch => changes.push(batch), error => assert.fail(error))
  assert.deepEqual(socket.sent, [
    { header: [102, 1, 'remoteFilesystem', 'fileChange'], body: ['1'] },
    { header: [100, 2, 'remoteFilesystem', 'watch'], body: ['1', '1', root, { recursive: false, excludes: [] }] },
  ])
  socket.deliver([201, 2], null)
  const dispose = await watched
  socket.deliver([204, 1], [{ type: 1, resource: root, cId: 0 }])
  assert.deepEqual(changes, [[{ type: 1, resource: root }]])
  dispose()
  dispose()
  socket.deliver([204, 1], [{ type: 2, resource: root }])
  assert.equal(changes.length, 1)
  assert.deepEqual(socket.sent.slice(2), [{ header: [103, 1], body: null }])
})

test('a rejected watch registration releases its subscription', async () => {
  const client = await WorkspaceClient.connect('thread')
  const socket = Socket.sockets[0]
  const watched = assert.rejects(client.watch(root, () => {}, () => {}), { code: 'NoPermissions' })
  socket.deliver([202, 2], { code: 'NoPermissions', message: 'NoPermissions' })
  await watched
  assert.deepEqual(socket.sent.at(-1), { header: [103, 1], body: null })
})

test('watch failure notifies its owner and cancels the event listener', async () => {
  const client = await WorkspaceClient.connect('thread')
  const socket = Socket.sockets[0]
  const errors: Error[] = []
  const watched = client.watch(root, () => {}, error => errors.push(error))
  socket.deliver([201, 2], null)
  await watched
  socket.deliver([204, 1], 'Workspace watcher failed')
  assert.equal(errors.length, 1)
  assert.ok(errors[0] instanceof WorkspaceError)
  assert.equal(errors[0].code, 'Unavailable')
  assert.deepEqual(socket.sent.at(-1), { header: [103, 1], body: null })
})

test('connection lifetime abort rejects pending operations and releases watches', async () => {
  const lifetime = new AbortController()
  const client = await WorkspaceClient.connect('thread', lifetime.signal)
  const socket = Socket.sockets[0]
  const errors: Error[] = []
  const watched = client.watch(root, () => {}, error => errors.push(error))
  socket.deliver([201, 2], null)
  const dispose = await watched
  const pending = assert.rejects(client.roots(), { name: 'AbortError' })
  const stream = assert.rejects(client.readStream(root, {}, () => {}), { name: 'AbortError' })
  lifetime.abort()
  await Promise.all([pending, stream])
  assert.equal(errors[0]?.name, 'AbortError')
  assert.equal(socket.closed, false)
  assert.deepEqual(socket.sent.slice(-3).map(frame => frame.header), [[103, 1], [101, 3], [103, 4]])
  const sent = socket.sent.length
  dispose()
  client.close()
  assert.equal(socket.sent.length, sent)
  await assert.rejects(client.roots(), { name: 'AbortError' })
})

test('abort before and during connection setup never leaves an open socket', async () => {
  const aborted = AbortSignal.abort()
  await assert.rejects(WorkspaceClient.connect('thread', aborted), { name: 'AbortError' })
  assert.equal(Socket.sockets.length, 0)
  Socket.autoReady = false
  const controller = new AbortController()
  const connecting = assert.rejects(WorkspaceClient.connect('thread', controller.signal), { name: 'AbortError' })
  await Promise.resolve()
  controller.abort()
  await connecting
  assert.equal(Socket.sockets[0].closed, true)
})

test('an initial connection failure does not imply that the thread has no workspace', async () => {
  Socket.autoReady = false
  const connecting = WorkspaceClient.connect('thread')
  await Promise.resolve()
  Socket.sockets[0].onerror?.()
  await assert.rejects(connecting, { code: 'ConnectionFailed', message: 'Couldn’t connect to the workspace.' })
})

test('synchronous effect cleanup cancels without opening a workspace socket', async () => {
  const lifetime = new AbortController()
  const connecting = WorkspaceClient.connect('thread', lifetime.signal)
  lifetime.abort()
  await assert.rejects(connecting, { name: 'AbortError' })
  assert.equal(Socket.sockets.length, 0)
})

for (const mode of ['error', 'close', 'malformed', 'bad error', 'wrong kind'] as const) {
  test(`${mode} settles every pending call and stream`, async () => {
    const client = await WorkspaceClient.connect('thread')
    const socket = Socket.sockets[0]
    const code = ['error', 'close'].includes(mode) ? 'Closed' : 'ProtocolError'
    const call = assert.rejects(client.roots(), { code })
    const stream = assert.rejects(client.readStream(root, {}, () => {}), { code })
    if (mode === 'error') socket.onerror?.()
    if (mode === 'close') socket.close()
    if (mode === 'malformed') socket.onmessage?.({ data: 'not binary' })
    if (mode === 'bad error') socket.deliver([202, 1], { surprise: true })
    if (mode === 'wrong kind') socket.deliver([204, 1], [])
    await Promise.all([call, stream])
    assert.equal(socket.closed, true)
  })
}

test('invalid typed replies are rejected without stranding requests', async () => {
  const client = await WorkspaceClient.connect('thread')
  const socket = Socket.sockets[0]
  const roots = assert.rejects(client.roots(), /Invalid workspace resource/)
  socket.deliver([201, 1], [{ scheme: 'file', authority: '', path: '/host', name: 'wrong' }])
  await roots
  const directory = assert.rejects(client.readdir(root), /Invalid workspace entry/)
  socket.deliver([201, 2], [['file', 'not a type']])
  await directory
  const stat = assert.rejects(client.stat(root), /Invalid workspace metadata/)
  socket.deliver([201, 3], { type: 1, size: -1, ctime: 0, mtime: 0 })
  await stat
  const path = assert.rejects(client.stat(root), /Invalid workspace metadata/)
  socket.deliver([201, 4], { workspacePath: 'relative', type: 1, size: 10, ctime: 0, mtime: 0 })
  await path
  const read = assert.rejects(client.readFile(root), /Invalid workspace file contents/)
  socket.deliver([201, 5], 'not binary')
  await read
  const stream = assert.rejects(client.readStream(root, {}, () => {}), { code: 'ProtocolError' })
  socket.deliver([204, 6], 'not an end marker')
  await stream
})

test('request capacity is bounded and closing releases all callers', async () => {
  const client = await WorkspaceClient.connect('thread')
  const pending = Array.from({ length: 64 }, () => assert.rejects(client.roots(), { code: 'Closed' }))
  await assert.rejects(client.roots(), { code: 'Busy' })
  assert.equal(Socket.sockets[0].sent.length, 64)
  client.close()
  await Promise.all(pending)
})
