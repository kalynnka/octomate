import assert from 'node:assert/strict'
import { after, afterEach, before, test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClientProvider } from '@tanstack/react-query'
import { createServer, type ViteDevServer } from 'vite'
import type { ApiThread } from '../src/lib/api/events.ts'
import type { ChannelMeta } from '../src/lib/api/types.ts'

let server: ViteDevServer
let queryClient: typeof import('../src/lib/queryClient.ts').queryClient
let useConsole: typeof import('../src/state/console.ts').useConsole
let ThreadsSidebar: typeof import('../src/features/threads/ThreadsSidebar.tsx').ThreadsSidebar

const channels: ChannelMeta[] = [
  { id: 'discord', label: 'Discord', sub: 'gateway', brand: '#5865f2' },
  { id: 'trunkline', label: 'Trunkline', sub: 'web', brand: '#d4621a' },
]
const threads: ApiThread[] = [
  { id: 'discord-thread', channel_tentacle_id: 'discord', title: 'Discord conversation', channel_thread_id: 'discord-key' },
  { id: 'web-thread', channel_tentacle_id: 'trunkline', title: 'Web conversation', channel_thread_id: 'web-key' },
].map(thread => ({
  ...thread, kind: 'thread', chat_type: 'thread', chat_id: 'owner', project_id: null,
  status: 'active', created_at: '2026-10-16T00:00:00Z', updated_at: '2026-10-16T00:00:00Z', handoffs: [],
}))

before(async () => {
  server = await createServer({
    root: fileURLToPath(new URL('../', import.meta.url)),
    server: { middlewareMode: true, watch: null, ws: false }, appType: 'custom',
  })
  ;({ queryClient } = await server.ssrLoadModule('/src/lib/queryClient.ts'))
  ;({ useConsole } = await server.ssrLoadModule('/src/state/console.ts'))
  ;({ ThreadsSidebar } = await server.ssrLoadModule('/src/features/threads/ThreadsSidebar.tsx'))
})
after(async () => { await server?.close() })
afterEach(() => {
  queryClient.clear()
  const sidebarPrefs = { collapsed: [], pinnedProjects: [], pinnedThreads: [] }
  Object.assign(useConsole.getInitialState(), { sidebarPrefs, sbFold: false })
  useConsole.setState({ sidebarPrefs, sbFold: false })
})

function renderSidebar() {
  queryClient.setQueryData(['channels'], channels)
  return renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(ThreadsSidebar, { signedIn: true })))
}

test('thread pins, project pins and collapsed sections are independent', () => {
  const { toggleSidebarItem } = useConsole.getState().actions
  toggleSidebarItem('pinnedProjects', 'project')
  toggleSidebarItem('pinnedThreads', 'web-thread')
  toggleSidebarItem('collapsed', 'recent')
  toggleSidebarItem('collapsed', 'project')
  toggleSidebarItem('collapsed', 'recent')
  toggleSidebarItem('pinnedProjects', 'project')
  assert.deepEqual(useConsole.getState().sidebarPrefs, {
    collapsed: ['project'], pinnedProjects: [], pinnedThreads: ['web-thread'],
  })
})

test('bulk folding follows the clicked group and preserves groups outside the filter', () => {
  const { toggleSidebarItem } = useConsole.getState().actions
  const visible = ['pinned', 'project', 'native', 'recent']
  toggleSidebarItem('collapsed', 'hidden')
  toggleSidebarItem('collapsed', 'project')
  toggleSidebarItem('collapsed', 'native', visible)
  assert.deepEqual(useConsole.getState().sidebarPrefs.collapsed, ['hidden', 'project', 'pinned', 'native', 'recent'])
  toggleSidebarItem('collapsed', 'recent')
  toggleSidebarItem('collapsed', 'project', visible)
  assert.deepEqual(useConsole.getState().sidebarPrefs.collapsed, ['hidden'])
})

test('pinned threads appear only once before pinned projects, other projects and Recent', () => {
  queryClient.setQueryData(['threads'], { items: [
    ...threads, { ...threads[0], id: 'first', project_id: 'a', title: 'First' },
    { ...threads[1], id: 'second', project_id: 'b', title: 'Second' },
    { ...threads[1], id: 'old', status: 'archived', title: 'Archived conversation' },
  ] })
  queryClient.setQueryData(['managed-projects', 'all', ''], {
    pages: [{ items: [{ id: 'a', name: 'Alpha', enabled: true }, { id: 'b', name: 'Beta', enabled: true }] }],
    pageParams: [''],
  })
  useConsole.getInitialState().sidebarPrefs = { collapsed: ['b'], pinnedThreads: ['web-thread'], pinnedProjects: ['b'] }
  const html = renderSidebar()
  assert.deepEqual([...html.matchAll(/data-project="([^"]+)"/g)].map(match => match[1]), ['pinned', 'b', 'a', 'recent'])
  assert.deepEqual([...html.matchAll(/data-thread-id="([^"]+)"/g)].map(match => match[1]), ['web-thread', 'second', 'first', 'discord-thread'])
  assert.match(html, /aria-label="Beta threads" aria-expanded="false"/)
  assert.match(html, /aria-label="Alpha threads" aria-expanded="true"/)
  assert.ok(!html.includes('Archived conversation'))
})

test('a native runtime belongs to Agents without becoming a driven channel', () => {
  queryClient.setQueryData(['agents'], [{ id: 'inkling' }, { id: 'claude' }])
  queryClient.setQueryData(['threads'], { items: [
    ...threads, { ...threads[0], id: 'native', kind: 'native_thread', channel_tentacle_id: 'codex' },
  ] })
  const html = renderSidebar()
  assert.match(html, /data-filter="claude".*data-filter="codex".*data-filter="inkling"/s)
  assert.ok(html.includes('aria-label="Uploads threads"'))
  assert.ok(html.includes('data-native="true"'))
  assert.ok(html.includes('data-channel="discord"'))
  assert.match(html, /data-filter="trunkline"[^>]*>.*?<span>Trunkline<\/span>/)
  assert.ok(html.includes('data-channel="trunkline">trunkline</span>'))
  assert.ok(!html.includes('data-channel="codex"'))
  assert.equal(html.match(/>Codex</g)?.length, 1)
})

test('the collapsed sidebar retains filters and Settings without hidden thread actions', () => {
  queryClient.setQueryData(['threads'], { items: threads })
  useConsole.getInitialState().sbFold = true
  const html = renderSidebar()
  assert.ok(html.includes('aria-label="Thread filters"'))
  assert.ok(html.includes('aria-label="Settings"'))
  assert.ok(!html.includes('Discord conversation'))
  assert.ok(!html.includes('Web conversation'))
  assert.ok(!html.includes('New thread'))
})
