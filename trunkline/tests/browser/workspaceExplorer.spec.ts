import { readFile } from 'node:fs/promises'
import { pdfFixture } from './pdfFixture'
import { expect, test as base, type WebSocketRoute } from '@playwright/test'
import { decodeWorkspaceFrame, encodeWorkspaceFrame, type WorkspaceRpcValue } from '../../src/lib/api/workspaceProtocol'

const first = '01a188dd-9bd4-7252-ab06-dfc69e7263a9'
const second = '01a18bed-47d7-75d0-b346-54d52be38615'
const root = { scheme: 'vscode-remote', authority: 'octomate', path: `/${first}`, name: 'kraken' }
type Connection = { socket: WebSocketRoute; closed: boolean; watches: Map<number, string> }
type Fixture = {
  files: Map<string, Uint8Array>
  directories: Map<string, [string, number][]>
  failures: Map<string, string>
  holds: Set<string>
  release: (() => void)[]
  connections: Connection[]
  requests: { kind: number; command: string; path: string; position?: number; length?: number }[]
  change(path: string, file?: string, type?: 0 | 1 | 2): void
}

const test = base.extend<{ workspace: Fixture }>({
  workspace: async ({ page }, provide) => {
    const fixture: Fixture = {
      files: new Map([[`${root.path}/src/main.ts`, new TextEncoder().encode('export const answer = 42\n')],
        [`${root.path}/README.md`, new TextEncoder().encode('# Project notes\n\n[Source](src/main.ts:2)\n\n[Folder](src/nested/)\n\n<script>unsafe()</script>')]]),
      directories: new Map([[root.path, [['src', 2], ['docs', 2], ['README.md', 1], ['link', 66]]],
        [`${root.path}/src`, [['main.ts', 1], ['nested', 2]]], [`${root.path}/src/nested`, [['deep.ts', 1]]],
        [`${root.path}/docs`, []], [`${root.path}/link`, []]]),
      failures: new Map(), holds: new Set(), release: [], connections: [], requests: [],
      change(path, file = `${path}/changed`, type = 0) {
        for (const connection of fixture.connections.filter(item => !item.closed)) {
          for (const [id, watched] of connection.watches) {
            if (watched === path) connection.socket.send(Buffer.from(encodeWorkspaceFrame([204, id], [{ type, resource: { ...root, path: file } }])))
          }
        }
      },
    }
    await page.route('https://fonts.googleapis.com/**', route => route.fulfill({ contentType: 'text/css', body: '' }))
    await page.routeWebSocket(/\/api\/trunkline\/live/, () => {})
    await page.routeWebSocket(/\/api\/threads\/[^/]+\/workspace\/rpc/, socket => {
      const connection: Connection = { socket, closed: false, watches: new Map() }
      fixture.connections.push(connection)
      socket.onClose(() => { connection.closed = true; connection.watches.clear() })
      const subscriptions = new Map<string, number>()
      const reply = (header: number[], body: WorkspaceRpcValue) => socket.send(Buffer.from(encodeWorkspaceFrame(header, body)))
      socket.onMessage(message => {
        if (typeof message === 'string') throw new Error('Expected binary workspace frame')
        const { header, body } = decodeWorkspaceFrame(Uint8Array.from(message).buffer)
        if (!Array.isArray(header)) throw new Error('Invalid test request')
        const [kind, id, , command] = header
        const args = Array.isArray(body) ? body : []
        const resource = command === 'watch' ? args[2] : args[0]
        const path = resource && typeof resource === 'object' && 'path' in resource ? String(resource.path) : ''
        fixture.requests.push({ kind, command, path })
        if (kind === 103) { connection.watches.delete(id); return }
        if (kind === 101) return
        if (command === 'fileChange') { subscriptions.set(String(args[0]), id); return }
        if (command === 'watch') { connection.watches.set(subscriptions.get(String(args[0]))!, path); reply([201, id], null); return }
        if (command === 'roots') {
          const deliver = () => reply([201, id], socket.url().includes(first) ? [root] : [])
          if (fixture.holds.has('roots')) fixture.release.push(deliver)
          else deliver()
          return
        }
        if (command === 'resolve') {
          const raw = String(args[0])
          const base = args[1] && typeof args[1] === 'object' && 'path' in args[1] ? String(args[1].path) : root.path
          const resolved = (raw.startsWith('/volumes/project/') ? `${root.path}/${raw.slice('/volumes/project/'.length)}`
            : raw.startsWith('/') ? raw : new URL(raw, `https://workspace.test${base}/`).pathname).replace(/\/$/, '')
          if (resolved !== root.path && !resolved.startsWith(`${root.path}/`)) { reply([202, id], { code: 'NoPermissions', message: 'Outside workspace' }); return }
          const deliver = () => reply([201, id], { ...root, path: resolved })
          if (fixture.holds.has('resolve')) fixture.release.push(deliver)
          else deliver()
          return
        }
        if (command === 'stat' || command === 'readFileStream') {
          if (command === 'stat' && fixture.directories.has(path)) { reply([201, id], { type: 2, size: 0, mtime: 1, ctime: 1 }); return }
          const bytes = fixture.files.get(path) ?? (path.includes('/file-') ? new TextEncoder().encode('file content') : undefined)
          if (!bytes) { reply([command === 'stat' ? 202 : 204, id], { code: 'EntryNotFound', message: 'Missing file' }); return }
          if (command === 'stat') { reply([201, id], { type: 1, size: bytes.length, mtime: 1, ctime: 1 }); return }
          const { position, length } = args[1] as { position?: number; length?: number }
          Object.assign(fixture.requests.at(-1)!, { position, length })
          const deliver = () => { reply([204, id], bytes.subarray(position, length === undefined ? undefined : (position ?? 0) + length)); reply([204, id], 'end') }
          if (fixture.holds.has(path)) fixture.release.push(deliver)
          else deliver()
          return
        }
        if (command !== 'readdir') throw new Error(`Unexpected workspace operation: ${command}`)
        const code = fixture.failures.get(path)
        const entries = fixture.directories.get(path) ?? []
        const deliver = () => code ? reply([202, id], { code, message: code }) : reply([201, id], entries)
        if (fixture.holds.has(path)) fixture.release.push(deliver)
        else deliver()
      })
      reply([200], null)
    })
    const timestamp = '2026-12-11T02:00:00Z'
    const thread = { id: first, kind: 'thread', chat_type: 'thread', chat_id: 'owner', channel_tentacle_id: 'trunkline',
      channel_thread_id: 'first-key', title: 'Workspace explorer', project_id: 'project', status: 'active', created_at: timestamp,
      updated_at: timestamp, handoffs: [], active_agent_tentacle_id: 'codex' }
    await page.route(url => url.pathname.startsWith('/api/'), route => {
      const path = new URL(route.request().url()).pathname
      if (path.endsWith('/auth/me')) return route.fulfill({ json: { id: 'owner', username: 'owner', name: 'Owner' } })
      if (path.endsWith('/artifacts/config')) return route.fulfill({ json: { path: '/artifacts', sandbox_origin: 'http://127.0.0.1:8765' } })
      if (path.endsWith('/threads')) return route.fulfill({ json: [thread, { ...thread, id: second, channel_thread_id: 'second-key' }] })
      if (path.endsWith(first) || path.endsWith(second)) return route.fulfill({ json: { ...thread, id: path.endsWith(second) ? second : first } })
      if (path.endsWith('/projects')) return route.fulfill({ json: [{ id: 'project', name: 'kraken', root: '/volumes/project', enabled: true, description: null }] })
      if (path.endsWith('/conversations/messages')) return route.fulfill({ json: { items: [], total: 0, has_more: false } })
      if (path.endsWith('/messages')) return route.fulfill({ json: { items: [{ kind: 'message', id: '01a25e57-b53f-7d30-90fe-3e188beae5c0', thread_id: first,
        platform_message_id: null, reply_id: '', happened_at: timestamp, created_at: timestamp, direction: 'outbound', actor_kind: 'agent',
        agent_tentacle_id: 'codex', sender: null, segments: [], message_text: '[Review source](/volumes/project/src/main.ts:80) · [Missing file](/volumes/project/missing.ts) · [Denied file](/private/secret.txt) · [Nested folder](/volumes/project/src/nested) · [Root folder](/volumes/project/)' }], total: 1, has_more: false } })
      if (path.endsWith('/usage') || path.endsWith('/permissions')) return route.fulfill({ json: {} })
      if (path.endsWith('/operations')) return route.fulfill({ json: { source: null, barred: {}, teleport: { destinations: [], routes: {}, here: null, reason: 'No destinations' }, summon: { routes: {}, here: null, reason: 'No agents' } } })
      if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
      return route.fulfill({ json: [] })
    })
    await provide(fixture)
  },
})

for (const width of [1440, 390]) {
  test(`lazy folders, filtering, keyboard selection and watch cleanup at ${width}px`, async ({ page, workspace }) => {
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    await page.setViewportSize({ width, height: 900 })
    await page.emulateMedia({ reducedMotion: 'reduce' })
    await page.goto(`/threads/${first}`)
    await expect(page).toHaveTitle('Trunkline · Octomate')
    const toggle = page.locator('#trk-chathead [aria-controls="trk-trace-panel"]')
    if (await toggle.getAttribute('aria-expanded') === 'false') await toggle.click()
    await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
    const tree = page.getByRole('tree', { name: 'Workspace files' })
    await expect(tree.getByRole('treeitem')).toHaveCount(5)
    expect(workspace.requests.filter(item => item.command === 'readdir').map(item => item.path)).toEqual([root.path])
    await expect(tree.getByRole('treeitem').nth(1)).toHaveAttribute('aria-label', 'docs')
    const src = tree.getByRole('treeitem', { name: 'src', exact: true })
    await src.click()
    await expect(tree.getByRole('treeitem', { name: 'main.ts', exact: true })).toBeVisible()
    await tree.press('ArrowRight')
    await tree.press('ArrowRight')
    await expect(tree.getByRole('treeitem', { name: 'deep.ts', exact: true })).toBeVisible()
    const filter = page.getByRole('textbox', { name: 'Filter loaded files' })
    await filter.fill('deep')
    await expect(tree.getByRole('treeitem')).toHaveCount(4)
    await filter.fill('absent')
    await expect(tree).toContainText('No matching loaded files.')
    await filter.fill('')
    await tree.getByRole('treeitem', { name: 'main.ts', exact: true }).click()
    await expect(page.getByRole('tablist', { name: 'File tabs' }).getByRole('tab', { name: 'main.ts', exact: true })).toHaveCount(1)
    await src.click()
    await expect.poll(() => workspace.connections.reduce((total, connection) => total + connection.watches.size, 0)).toBe(2)
    await tree.getByRole('treeitem', { name: 'docs', exact: true }).click()
    await expect(tree.getByRole('treeitem', { name: 'docs', exact: true })).toContainText('Empty folder')
    await tree.getByRole('treeitem', { name: 'docs', exact: true }).click()
    workspace.directories.set(root.path, [...workspace.directories.get(root.path)!, ['new.txt', 1]])
    workspace.change(root.path)
    await expect(tree.getByRole('treeitem', { name: 'new.txt', exact: true })).toBeVisible()
    for (const theme of ['light', 'dark']) {
      await page.evaluate(async theme => { const path = '/src/state/console.ts'; const { useConsole } = await import(path); useConsole.getState().actions.setTheme(theme) }, theme)
      await page.screenshot({ path: `/private/tmp/inky-explorer-${width}-${theme}.png` })
    }
    await page.getByRole('tab', { name: 'Timeline', exact: true }).click()
    await expect.poll(() => workspace.connections.filter(connection => !connection.closed).flatMap(connection => [...connection.watches.values()])).toEqual([`${root.path}/src`])
    await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
    await expect(tree.getByRole('treeitem', { name: 'new.txt', exact: true })).toBeVisible()
    await page.evaluate(async () => { const path = '/src/state/console.ts'; const { useConsole } = await import(path); useConsole.getState().actions.toggleTrace() })
    await expect.poll(() => workspace.connections.filter(connection => !connection.closed).flatMap(connection => [...connection.watches.values()])).toEqual([`${root.path}/src`])
    await page.getByRole('button', { name: 'Close main.ts', exact: true }).click()
    await expect.poll(() => workspace.connections.every(connection => connection.closed)).toBe(true)
    expect(errors).toEqual([])
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  })
}

test('workspace switches before path resolution and keeps skeletons until the root listing arrives', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.emulateMedia({ reducedMotion: 'reduce' })
  workspace.holds.add('resolve')
  workspace.holds.add(root.path)
  await page.goto(`/threads/${first}`)
  await page.getByRole('link', { name: 'Open file: /volumes/project/src/main.ts:80', exact: true }).click()
  await expect(page.getByRole('tab', { name: 'Workspace', exact: true })).toHaveAttribute('aria-selected', 'true')
  const tree = page.getByRole('tree', { name: 'Workspace files' })
  await expect.poll(() => workspace.release.length).toBe(2)
  await expect(tree).toHaveAttribute('aria-busy', 'true')
  await expect(tree.getByRole('status', { name: 'Loading workspace files' })).toBeVisible()
  await expect(tree.getByRole('treeitem', { name: 'kraken' })).toBeVisible()
  await expect(page.locator('#trk-file-pane')).toHaveCount(0)
  expect(workspace.requests.filter(request => ['watch', 'readdir', 'stat'].includes(request.command)).map(request => request.path)).toEqual([root.path, root.path])
  workspace.holds.clear()
  for (const release of workspace.release.splice(0)) release()
  await expect(tree.getByRole('treeitem', { name: 'src' })).toHaveAttribute('aria-expanded', 'false')
  await expect(tree).toHaveAttribute('aria-busy', 'false')
  await expect(tree.locator('.lt-skeleton')).toHaveCount(0)
  await expect(page.locator('#trk-file-panel')).toContainText('export const answer')
})

test('reopening validates parents before reading expanded children and skips collapsed branches', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await page.goto(`/threads/${first}`)
  const workspaceTab = page.getByRole('tab', { name: 'Workspace', exact: true })
  const tree = page.getByRole('tree', { name: 'Workspace files' })
  const src = tree.getByRole('treeitem', { name: 'src', exact: true })
  await workspaceTab.click()
  await src.click()
  await tree.getByRole('treeitem', { name: 'nested' }).click()
  await expect(tree.getByRole('treeitem', { name: 'deep.ts' })).toBeVisible()
  await page.getByRole('tab', { name: 'Timeline', exact: true }).click()
  workspace.requests.length = 0
  workspace.holds.add(root.path)
  await workspaceTab.click()
  await expect.poll(() => workspace.release.length).toBe(1)
  await expect(tree.getByRole('treeitem', { name: 'deep.ts' })).toBeVisible()
  const paths = () => workspace.requests.filter(request => ['readdir', 'watch'].includes(request.command)).map(request => request.path)
  expect(paths()).toEqual([root.path, root.path])
  await src.click()
  workspace.holds.clear()
  workspace.release.shift()!()
  await expect(tree.getByRole('treeitem', { name: 'kraken' })).not.toHaveAttribute('aria-busy', 'true')
  expect(paths()).toEqual([root.path, root.path])
  await src.click()
  await expect(tree.getByRole('treeitem', { name: 'main.ts' })).toBeVisible()
  expect(paths()).toEqual([root.path, root.path, `${root.path}/src`, `${root.path}/src`])
})

test('cached trees reopen immediately, preserve expansion, and refresh changes missed while hidden', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await page.goto(`/threads/${first}`)
  const workspaceTab = page.getByRole('tab', { name: 'Workspace', exact: true })
  const timelineTab = page.getByRole('tab', { name: 'Timeline', exact: true })
  await workspaceTab.click()
  const tree = page.getByRole('tree', { name: 'Workspace files' })
  await tree.getByRole('treeitem', { name: 'src', exact: true }).click()
  await tree.getByRole('treeitem', { name: 'nested', exact: true }).click()
  await expect(tree.getByRole('treeitem', { name: 'deep.ts', exact: true })).toBeVisible()
  await timelineTab.click()
  await expect.poll(() => workspace.connections.every(connection => connection.closed)).toBe(true)

  workspace.holds.add('roots')
  workspace.holds.add(`${root.path}/src`)
  workspace.directories.set(`${root.path}/src`, [['renamed.ts', 1], ['nested', 2]])
  await workspaceTab.click()
  await expect.poll(() => workspace.release.length).toBe(1)
  await expect(tree.getByRole('treeitem', { name: 'main.ts', exact: true })).toBeVisible()
  await expect(tree.getByRole('treeitem', { name: 'deep.ts', exact: true })).toBeVisible()
  await expect(page.getByRole('status', { name: 'Loading workspace files', exact: true })).toHaveCount(0)
  workspace.holds.delete('roots')
  workspace.release.shift()!()
  await expect.poll(() => workspace.release.length).toBe(1)
  await expect(tree.getByRole('treeitem', { name: 'main.ts', exact: true })).toBeVisible()
  await expect(tree.locator('.lt-skeleton')).toHaveCount(0)
  workspace.holds.clear()
  workspace.release.shift()!()
  await expect(tree.getByRole('treeitem', { name: 'renamed.ts', exact: true })).toBeVisible()
  await expect(tree.getByRole('treeitem', { name: 'main.ts', exact: true })).toHaveCount(0)
  await expect.poll(() => workspace.connections.at(-1)!.watches.size).toBe(3)

  await page.evaluate(async id => { const path = '/src/state/console.ts'; const { useConsole } = await import(path); await useConsole.getState().actions.selectThread('trunkline', id) }, second)
  await expect(tree).toContainText('No workspace roots are available.')
  await expect(tree).not.toContainText('kraken')
  workspace.holds.add('roots')
  await page.evaluate(async id => { const path = '/src/state/console.ts'; const { useConsole } = await import(path); await useConsole.getState().actions.selectThread('trunkline', id) }, first)
  await expect.poll(() => workspace.release.length).toBe(1)
  await expect(tree.getByRole('treeitem', { name: 'renamed.ts', exact: true })).toBeVisible()
  await expect(tree.getByRole('treeitem', { name: 'deep.ts', exact: true })).toBeVisible()
  await expect(page.getByRole('status', { name: 'Loading workspace files', exact: true })).toHaveCount(0)
  await timelineTab.click()
  workspace.release.length = 0
  await page.evaluate(async () => { const path = '/src/lib/queryClient.ts'; const { queryClient } = await import(path); queryClient.clear() })
  await workspaceTab.click()
  await expect(page.getByRole('status', { name: 'Loading workspace files', exact: true })).toBeVisible()
  await expect(tree.getByRole('treeitem', { name: 'kraken', exact: true })).toHaveCount(0)
})

test('collapsed folder listings are cached and directory notifications invalidate deleted subtrees', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
  const tree = page.getByRole('tree', { name: 'Workspace files' })
  const src = tree.getByRole('treeitem', { name: 'src', exact: true })
  await src.click()
  await expect(tree.getByRole('treeitem', { name: 'main.ts', exact: true })).toBeVisible()
  await src.click()
  workspace.holds.add(`${root.path}/src`)
  workspace.directories.set(`${root.path}/src`, [['fresh.ts', 1]])
  await src.click()
  await expect.poll(() => workspace.release.length).toBe(1)
  await expect(tree.getByRole('treeitem', { name: 'main.ts', exact: true })).toBeVisible()
  await expect(src.locator('.lt-skeleton')).toHaveCount(0)
  workspace.holds.clear()
  workspace.release.shift()!()
  await expect(tree.getByRole('treeitem', { name: 'fresh.ts', exact: true })).toBeVisible()
  workspace.directories.set(`${root.path}/src`, [['renamed.ts', 1]])
  workspace.change(`${root.path}/src`, `${root.path}/src/renamed.ts`, 1)
  await expect(tree.getByRole('treeitem', { name: 'renamed.ts', exact: true })).toBeVisible()
  await expect(tree.getByRole('treeitem', { name: 'fresh.ts', exact: true })).toHaveCount(0)
  await src.click()
  workspace.directories.set(root.path, [['README.md', 1]])
  workspace.change(root.path, `${root.path}/src`, 2)
  await expect(src).toHaveCount(0)
  workspace.directories.set(root.path, [['src', 2], ['README.md', 1]])
  workspace.directories.set(`${root.path}/src`, [['recreated.ts', 1]])
  workspace.change(root.path, `${root.path}/src`, 1)
  await expect(src).toBeVisible()
  workspace.holds.add(`${root.path}/src`)
  await src.click()
  await expect.poll(() => workspace.release.length).toBe(1)
  await expect(src.locator('.lt-skeleton')).toBeVisible()
  await expect(tree.getByRole('treeitem', { name: 'renamed.ts', exact: true })).toHaveCount(0)
  workspace.holds.clear()
  workspace.release.shift()!()
  await expect(tree.getByRole('treeitem', { name: 'recreated.ts', exact: true })).toBeVisible()
})

test('large directories render a bounded window and keyboard navigation reaches the last file', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.emulateMedia({ reducedMotion: 'reduce' })
  workspace.directories.set(root.path, Array.from({ length: 10000 }, (_, index) => [`file-${index}.ts`, 1]))
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
  const tree = page.getByRole('tree', { name: 'Workspace files' })
  await expect(tree.getByRole('treeitem', { name: 'file-0.ts', exact: true })).toBeVisible()
  expect(await tree.getByRole('treeitem').count()).toBeLessThan(80)
  await tree.focus()
  await tree.press('End')
  await expect(tree.getByRole('treeitem', { name: 'file-9999.ts', exact: true })).toHaveAttribute('aria-selected', 'true')
  await tree.press('Enter')
  await expect(page.getByRole('tablist', { name: 'File tabs' }).getByRole('tab', { name: 'file-9999.ts', exact: true })).toBeVisible()
  await page.getByRole('textbox', { name: 'Filter loaded files' }).fill('file-9999')
  await expect(tree.getByRole('treeitem')).toHaveCount(2)
})

test('manual refresh replays the skeleton until every expanded directory returns', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
  const tree = page.getByRole('tree', { name: 'Workspace files' })
  const refresh = page.getByRole('button', { name: 'Refresh workspace' })
  const skeleton = tree.getByRole('status', { name: 'Loading workspace files' })
  const src = tree.getByRole('treeitem', { name: 'src', exact: true })
  await src.click()
  await expect(tree.getByRole('treeitem', { name: 'main.ts' })).toBeVisible()
  workspace.requests.length = 0
  workspace.holds.add('roots')
  workspace.holds.add(`${root.path}/src`)
  workspace.directories.set(`${root.path}/src`, [['refresh.ts', 1]])
  await refresh.click()
  await expect(skeleton.locator('.lt-skeleton').first()).toBeVisible()
  await expect(tree).toHaveAttribute('aria-busy', 'true')
  await expect(refresh).toBeDisabled()
  await expect(tree.getByRole('treeitem')).toHaveCount(0)
  await expect.poll(() => workspace.release.length).toBe(1)
  workspace.release.shift()!()
  await expect.poll(() => workspace.release.length).toBe(1)
  expect(workspace.requests.map(({ command, path }) => [command, path])).toEqual([
    ['roots', ''], ['readdir', root.path], ['readdir', `${root.path}/src`],
  ])
  await expect(skeleton).toBeVisible()
  workspace.holds.clear()
  workspace.release.shift()!()
  await expect(tree.getByRole('treeitem', { name: 'refresh.ts' })).toBeVisible()
  await expect(src).toHaveAttribute('aria-expanded', 'true')
  await expect(tree).toHaveAttribute('aria-busy', 'false')
  await expect(refresh).toBeEnabled()
  await expect(skeleton).toHaveCount(0)
})

test('errors, refresh races, deleted folders and thread switches release stale requests', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.emulateMedia({ reducedMotion: 'reduce' })
  workspace.holds.add(`${root.path}/src`)
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
  const tree = page.getByRole('tree', { name: 'Workspace files' })
  const src = tree.getByRole('treeitem', { name: 'src', exact: true })
  await src.click()
  await expect(src).toHaveAttribute('aria-busy', 'true')
  await expect(src.locator('.lt-skeleton')).toBeVisible()
  await expect.poll(() => workspace.release.length).toBe(1)
  workspace.holds.clear()
  workspace.directories.set(`${root.path}/src`, [['fresh.ts', 1]])
  await page.getByRole('button', { name: 'Refresh workspace', exact: true }).click()
  await expect(tree.getByRole('treeitem', { name: 'fresh.ts', exact: true })).toBeVisible()
  workspace.release.shift()!()
  await expect(tree.getByRole('treeitem', { name: 'main.ts', exact: true })).toHaveCount(0)
  expect(workspace.requests.some(request => request.kind === 101)).toBe(true)
  workspace.failures.set(`${root.path}/docs`, 'NoPermissions')
  const docs = tree.getByRole('treeitem', { name: 'docs', exact: true })
  await docs.click()
  await expect(docs).toContainText('Access denied.')
  workspace.failures.delete(`${root.path}/docs`)
  await page.getByRole('button', { name: 'Refresh workspace', exact: true }).click()
  await expect(docs).toContainText('Empty folder')
  workspace.directories.set(root.path, [['README.md', 1]])
  workspace.change(root.path)
  await expect(src).toHaveCount(0)
  await expect.poll(() => workspace.connections.at(-1)!.watches.size).toBe(1)
  workspace.connections.at(-1)!.socket.close({ code: 1011, reason: 'Workspace connection failed' })
  await expect(page.getByRole('alert')).toContainText('Workspace is unavailable. Use Refresh to retry.')
  await page.getByRole('button', { name: 'Refresh workspace', exact: true }).click()
  await expect(tree.getByRole('treeitem', { name: 'README.md', exact: true })).toBeVisible()
  const old = workspace.connections.at(-1)!
  await page.evaluate(async id => { const path = '/src/state/console.ts'; const { useConsole } = await import(path); await useConsole.getState().actions.selectThread('trunkline', id) }, second)
  await expect(tree).toContainText('No workspace roots are available.')
  await expect.poll(() => old.closed).toBe(true)
  await expect(tree).not.toContainText('kraken')
})

for (const width of [1440, 390]) {
  test(`tree files and agent links share text and Markdown previews at ${width}px`, async ({ page, workspace }) => {
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
    workspace.files.set(`${root.path}/src/main.ts`, new TextEncoder().encode(Array.from({ length: 120 }, (_, index) => `export const value${index} = "line ${index + 1}"`).join('\n')))
    await page.setViewportSize({ width, height: 900 })
    await page.emulateMedia({ reducedMotion: 'reduce' })
    await page.addInitScript(() => { Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: async (text: string) => { document.documentElement.dataset.copied = text } } }) })
    await page.goto(`/threads/${first}`)
    await expect(page).toHaveTitle('Trunkline · Octomate')
    await page.getByRole('link', { name: 'Open file: /volumes/project/src/main.ts:80', exact: true }).click()
    const panel = page.locator('#trk-file-panel')
    const source = panel.getByRole('region', { name: 'main.ts source' })
    await expect(source.locator('.hljs-keyword').first()).toHaveText('export')
    await expect(panel).toContainText('Ln 80')
    await expect.poll(() => source.evaluate(element => element.scrollTop)).toBeGreaterThan(1000)
    await panel.getByRole('button', { name: 'Copy file contents', exact: true }).click()
    await expect.poll(() => page.evaluate(() => document.documentElement.dataset.copied)).toContain('value119')
    await expect(page.getByRole('tablist', { name: 'File tabs' }).getByRole('tab', { name: 'main.ts', exact: true })).toHaveCSS('font-style', 'normal')
    workspace.files.set(`${root.path}/src/main.ts`, new TextEncoder().encode('export const refreshed = true\nexport default refreshed'))
    await panel.getByRole('button', { name: 'Refresh file', exact: true }).click()
    await expect(source).toContainText('refreshed')
    const toggle = page.locator('#trk-chathead [aria-controls="trk-trace-panel"]')
    if (await toggle.getAttribute('aria-expanded') === 'false') await toggle.click()
    await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
    await page.getByRole('treeitem', { name: 'README.md', exact: true }).click()
    if (width === 390) await page.getByRole('button', { name: 'Close workspace', exact: true }).click()
    await expect(panel.getByRole('heading', { name: 'Project notes' })).toBeVisible()
    await expect(panel.locator('script')).toHaveCount(0)
    await panel.getByRole('button', { name: 'Source', exact: true }).click()
    await expect(panel.getByRole('region', { name: 'README.md source' })).toContainText('# Project notes')
    await panel.getByRole('button', { name: 'Preview', exact: true }).click()
    await panel.getByRole('button', { name: 'Open file: src/main.ts:2', exact: true }).click()
    await expect(panel.getByRole('region', { name: 'main.ts source' })).toContainText('refreshed')
    await expect(panel).toContainText('Ln 2')
    await expect(page.getByRole('tablist', { name: 'File tabs' }).getByRole('tab', { name: 'main.ts', exact: true })).toHaveCount(1)
    for (const theme of ['light', 'dark']) {
      await page.evaluate(async theme => { const path = '/src/state/console.ts'; const { useConsole } = await import(path); useConsole.getState().actions.setTheme(theme) }, theme)
      await page.screenshot({ path: `/private/tmp/inky-file-preview-${width}-${theme}.png` })
    }
    await page.locator('#trk-file-pane').getByRole('button', { name: 'Close file pane', exact: true }).click()
    await page.getByRole('link', { name: 'Open file: /volumes/project/missing.ts', exact: true }).click()
    await expect(page.getByRole('tooltip')).toContainText('Missing file')
    await expect(panel).toHaveCount(0)
    await page.getByRole('link', { name: 'Open file: /private/secret.txt', exact: true }).click()
    await expect(page.getByRole('tooltip')).toContainText('Outside workspace')
    await expect(panel).toHaveCount(0)
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    expect(errors).toEqual([])
  })
}

for (const width of [1440, 390]) {
  test(`folder links expand the tree without opening or replacing file tabs at ${width}px`, async ({ page, workspace }) => {
    await page.setViewportSize({ width, height: 900 })
    await page.emulateMedia({ reducedMotion: 'reduce' })
    await page.goto(`/threads/${first}`)
    const toggle = page.locator('#trk-chathead [aria-controls="trk-trace-panel"]')
    if (await toggle.getAttribute('aria-expanded') === 'true') await toggle.click()
    await page.getByRole('link', { name: 'Open file: /volumes/project/src/nested', exact: true }).click()
    const tree = page.getByRole('tree', { name: 'Workspace files' })
    const nested = tree.getByRole('treeitem', { name: 'nested', exact: true })
    await expect(nested).toHaveAttribute('aria-expanded', 'true')
    await expect(nested).toHaveAttribute('aria-selected', 'true')
    await expect(tree.getByRole('treeitem', { name: 'deep.ts', exact: true })).toBeVisible()
    await expect(page.locator('#trk-file-pane')).toHaveCount(0)
    expect(workspace.requests.filter(request => request.command === 'readFileStream')).toHaveLength(0)

    await tree.getByRole('treeitem', { name: 'README.md', exact: true }).click()
    const panel = page.locator('#trk-file-panel')
    const tabs = page.getByRole('tablist', { name: 'File tabs' })
    if (width === 390) await page.getByRole('button', { name: 'Close workspace', exact: true }).click()
    await expect(panel.getByRole('heading', { name: 'Project notes' })).toBeVisible()
    await panel.getByRole('button', { name: 'Open file: src/nested/', exact: true }).click()
    await expect(nested).toHaveAttribute('aria-expanded', 'true')
    await expect(nested).toHaveAttribute('aria-selected', 'true')
    await expect(tabs.getByRole('tab')).toHaveCount(1)
    await expect(tabs.getByRole('tab', { name: 'README.md', exact: true })).toBeVisible()
    await expect(panel.getByRole('alert')).toHaveCount(0)

    await tree.getByRole('treeitem', { name: 'src', exact: true }).click()
    await page.getByRole('textbox', { name: 'Filter loaded files' }).fill('absent')
    if (width === 390) await page.getByRole('button', { name: 'Close workspace', exact: true }).click()
    await page.locator('#trk-file-pane').getByRole('button', { name: 'Close file pane', exact: true }).click()
    await page.getByRole('link', { name: 'Open file: /volumes/project/src/nested', exact: true }).click()
    await expect(page.getByRole('textbox', { name: 'Filter loaded files' })).toHaveValue('')
    await expect(nested).toHaveAttribute('aria-expanded', 'true')
    await expect(nested).toHaveAttribute('aria-selected', 'true')
    await expect(page.locator('#trk-file-pane')).toHaveCount(0)
    await tree.getByRole('treeitem', { name: 'kraken', exact: true }).click()
    if (width === 390) await page.getByRole('button', { name: 'Close workspace', exact: true }).click()
    await page.getByRole('link', { name: 'Open file: /volumes/project/', exact: true }).click()
    await expect(tree.getByRole('treeitem', { name: 'kraken', exact: true })).toHaveAttribute('aria-expanded', 'true')
    await expect(tree.getByRole('treeitem', { name: 'kraken', exact: true })).toHaveAttribute('aria-selected', 'true')
    if (width === 390) await page.getByRole('button', { name: 'Close workspace', exact: true }).click()
    await page.getByRole('button', { name: 'Open file pane', exact: true }).click()
    await expect(tabs.getByRole('tab')).toHaveCount(1)
    await expect(tabs.getByRole('tab', { name: 'README.md', exact: true })).toBeVisible()
    expect(workspace.requests.filter(request => request.command === 'readFileStream' && request.path !== `${root.path}/README.md`)).toHaveLength(0)
  })
}

test('workspace downloads preserve binary bytes, including unsupported and oversized files', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.emulateMedia({ reducedMotion: 'reduce' })
  const entries = new Map([
    ['binary.bin', Buffer.from([0, 255, 127, 128])],
    ['big.txt', Buffer.alloc(1024 * 1024 + 1, 97)],
    ['empty.txt', Buffer.alloc(0)],
  ])
  workspace.directories.set(root.path, [...entries.keys()].map(name => [name, 1]))
  for (const [name, bytes] of entries) workspace.files.set(`${root.path}/${name}`, bytes)
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
  const panel = page.locator('#trk-file-panel')
  for (const [name, bytes] of entries) {
    await page.getByRole('treeitem', { name, exact: true }).click()
    await expect(panel).toContainText(name === 'empty.txt' ? 'file is empty' : 'Download the file')
    const download = page.waitForEvent('download')
    await panel.getByRole('button', { name: 'Download file' }).click()
    const saved = await download
    expect(saved.suggestedFilename()).toBe(name)
    expect((await readFile(await saved.path())).equals(bytes)).toBe(true)
  }
})

test('workspace media opens inline, updates from watches and isolates HTML', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.emulateMedia({ reducedMotion: 'reduce' })
  const entries = new Map([
    ['pixel.png', Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNwmHAAAAKkAZGL4t77AAAAAElFTkSuQmCC', 'base64')],
    ['paper.pdf', pdfFixture()],
    ['bad.mp4', Buffer.from('invalid video')],
    ['bad.wav', Buffer.from('invalid audio')],
    ['index.html', Buffer.from('<h1>Live HTML</h1><script>window.parent.document.title = "changed"</script>')],
  ])
  workspace.directories.set(root.path, [...entries.keys()].map(name => [name, 1]))
  for (const [name, bytes] of entries) workspace.files.set(`${root.path}/${name}`, bytes)
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
  const panel = page.locator('#trk-file-panel')
  const open = (name: string) => page.getByRole('treeitem', { name, exact: true }).click()
  await open('pixel.png')
  const pixel = panel.getByRole('img', { name: 'pixel.png' })
  await expect.poll(() => pixel.evaluate(node => (node as HTMLImageElement).naturalWidth)).toBe(1)
  await pixel.click()
  await page.getByRole('button', { name: 'Close', exact: true }).click()
  expect(workspace.requests.filter(request => request.command === 'readFileStream' && request.path.endsWith('/pixel.png'))).toHaveLength(1)
  workspace.files.set(`${root.path}/pixel.png`, Buffer.from('broken'))
  workspace.change(root.path, `${root.path}/pixel.png`)
  await expect(panel.getByRole('alert')).toContainText('Could not display')
  await open('paper.pdf')
  await expect(panel.getByText('Page 1 of 2')).toBeVisible()
  await panel.getByRole('button', { name: 'Next', exact: true }).click()
  await expect(panel.getByText('Page 2 of 2')).toBeVisible()
  for (const name of ['bad.mp4', 'bad.wav']) {
    await open(name)
    await expect(panel.locator(name.endsWith('mp4') ? 'video' : 'audio')).toHaveCount(1)
    await expect(panel.getByRole('alert')).toContainText('cannot play')
    await expect(panel.getByRole('button', { name: 'Download file' })).toBeEnabled()
  }
  await open('index.html')
  const inner = panel.frameLocator('iframe').frameLocator('iframe')
  await expect(inner.getByRole('heading', { name: 'Live HTML' })).toBeVisible()
  await expect(page).toHaveTitle('Trunkline · Octomate')
  await panel.getByRole('button', { name: 'Source', exact: true }).click()
  await expect(panel.locator('code')).toContainText('<h1>Live HTML</h1>')
  await expect(panel.locator('iframe')).toHaveCount(0)
})

test('source ranges continue across UTF-8 boundaries, virtualize rows and refresh on changes', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.emulateMedia({ reducedMotion: 'reduce' })
  const name = 'package-lock.json'
  const path = `${root.path}/${name}`
  const prefix = '  "value": 123,\n'.repeat(4095)
  const boundary = ' '.repeat(65535 - prefix.length) + '你好'
  workspace.directories.set(root.path, [[name, 1], ['hello.py', 1], ['demo.tsx', 1], ['README.md', 1]])
  workspace.files.set(path, Buffer.from(prefix + boundary + '\n' + '12345\n'.repeat(7000) + 'finish'))
  const reads = () => workspace.requests.filter(request => request.command === 'readFileStream')
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
  const tree = page.getByRole('tree')
  for (const [file, icon] of [[name, 'lock'], ['README.md', 'markdown'], ['demo.tsx', 'react'], ['hello.py', 'python']]) {
    await expect(tree.getByRole('treeitem', { name: file }).locator('svg')).toHaveAttribute('data-file-icon', icon)
  }
  await tree.getByRole('treeitem', { name }).click()
  await expect(page.getByRole('tab', { name }).locator('svg')).toHaveAttribute('data-file-icon', 'lock')
  const panel = page.locator('#trk-file-panel')
  const source = panel.getByRole('region', { name: name + ' source' })
  await expect(source).toContainText('value')
  await expect(panel).toContainText('4,095+ lines')
  expect(reads()).toMatchObject([{ position: 0, length: 65536 }])
  await source.evaluate(element => { element.scrollTop = element.scrollHeight })
  await expect(source).toContainText('你好')
  expect(reads()[1].position).toBe(prefix.length)
  await expect(panel).toContainText('11,097 lines')
  await page.screenshot({ path: '/private/tmp/inky-wb-pages.png' })
  await source.press('Control+End')
  await expect(source).toContainText('finish')
  expect((await source.locator('code').innerText()).split('\n').length).toBeLessThan(150)
  expect(reads()).toHaveLength(2)
  workspace.files.set(path, Buffer.from('{"version":2}'))
  workspace.change(root.path, path)
  await expect(source).toContainText('{"version":2}')
  await expect(panel).toContainText('1 line')
})

test('file previews cancel closed reads and reject binary and oversized contents', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto(`/threads/${first}`)
  workspace.holds.add(`${root.path}/src/main.ts`)
  await page.getByRole('link', { name: 'Open file: /volumes/project/src/main.ts:80', exact: true }).click()
  await expect.poll(() => workspace.release.length).toBe(1)
  await page.getByRole('button', { name: 'Close main.ts', exact: true }).click()
  await expect.poll(() => workspace.connections.every(connection => connection.closed)).toBe(true)
  workspace.holds.clear()
  workspace.release.length = 0
  for (const [bytes, message] of [[new Uint8Array([0, 1]), 'binary file'], [new Uint8Array(1024 * 1024 + 1).fill(97), '64 KiB'], [new Uint8Array([255]), 'not UTF-8']] as const) {
    workspace.files.set(`${root.path}/src/main.ts`, bytes)
    await page.getByRole('link', { name: 'Open file: /volumes/project/src/main.ts:80', exact: true }).click()
    await expect(page.locator('#trk-file-panel').getByRole('alert')).toContainText(message)
    await page.getByRole('button', { name: 'Close main.ts', exact: true }).click()
  }
})

test('drag pins previews, reorders files and moves tabs across panes with keyboard navigation', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
  await page.getByRole('treeitem', { name: 'README.md', exact: true }).dblclick()
  await page.getByRole('treeitem', { name: 'src', exact: true }).click()
  await page.getByRole('treeitem', { name: 'main.ts', exact: true }).click()
  const left = page.getByRole('tablist', { name: 'Thread tabs' })
  const right = page.getByRole('tablist', { name: 'File tabs' })
  const main = right.getByRole('tab', { name: 'main.ts' })
  const readme = right.getByRole('tab', { name: 'README.md' })
  await expect(main).toHaveCSS('font-style', 'italic')
  await main.dragTo(readme, { targetPosition: { x: 84, y: 12 } })
  await expect(right.getByRole('tab').last()).toHaveText('main.ts')
  await expect(main).toHaveCSS('font-style', 'normal')
  await main.press('ArrowRight')
  await expect(readme).toBeFocused()
  await expect(page.getByRole('heading', { name: 'Project notes' })).toBeVisible()
  await readme.press('End')
  await expect(main).toBeFocused()
  await main.dragTo(left, { targetPosition: { x: 5, y: 12 } })
  const moved = left.getByRole('tab', { name: 'main.ts' })
  await expect(moved).toHaveAttribute('aria-selected', 'true')
  await expect(page.locator('#trk-left-file-panel')).toContainText('export const answer')
  await expect(page.locator('#trk-file-panel')).toContainText('Project notes')
  const thread = left.getByRole('tab').last()
  await thread.dragTo(right, { targetPosition: { x: 5, y: 12 } })
  await expect(page.locator('#trk-file-pane #trk-thread-pane')).toBeVisible()
  await right.getByRole('tab').first().dragTo(left, { targetPosition: { x: 5, y: 12 } })
  await expect(page.locator('.trk-workbench-thread #trk-thread-pane')).toBeVisible()
  await moved.click()
  await moved.press('Delete')
  await expect(left.getByRole('tab')).toBeFocused()
  await readme.press('Delete')
  await expect(page.getByRole('button', { name: 'Open file pane' })).toBeFocused()
  await expect.poll(() => workspace.connections.every(connection => connection.closed)).toBe(true)
  await expect(page.getByRole('tab', { name: 'Timeline', exact: true })).toHaveAttribute('aria-selected', 'true')
})

test('file previews replace until pinned and watched tabs switch without another read or skeleton', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
  const tree = page.getByRole('tree', { name: 'Workspace files' })
  const tabs = page.getByRole('tablist', { name: 'File tabs' })
  const panel = page.locator('#trk-file-panel')
  const readme = tabs.getByRole('tab', { name: 'README.md', exact: true })
  const main = tabs.getByRole('tab', { name: 'main.ts', exact: true })
  await tree.getByRole('treeitem', { name: 'README.md', exact: true }).click()
  await expect(panel.getByRole('heading', { name: 'Project notes' })).toBeVisible()
  await expect(readme).toHaveCSS('font-style', 'italic')
  await tree.getByRole('treeitem', { name: 'src', exact: true }).click()
  await tree.getByRole('treeitem', { name: 'main.ts', exact: true }).click()
  await expect(panel).toContainText('export const answer = 42')
  await expect(tabs.getByRole('tab')).toHaveCount(1)
  await expect(main).toHaveCSS('font-style', 'italic')
  await tree.getByRole('treeitem', { name: 'main.ts', exact: true }).dblclick()
  await expect(main).toHaveCSS('font-style', 'normal')

  await expect(panel.locator('.trk-workbench-viewer')).toHaveAttribute('aria-busy', 'false')
  workspace.holds.add(`${root.path}/src/main.ts`)
  await tree.getByRole('treeitem', { name: 'README.md', exact: true }).click()
  await expect(panel.getByRole('heading', { name: 'Project notes' })).toBeVisible()
  await expect(tabs.getByRole('tab')).toHaveCount(2)
  await expect(readme).toHaveCSS('font-style', 'italic')
  await readme.dblclick()
  await expect(readme).toHaveCSS('font-style', 'normal')
  await expect(panel.locator('.trk-workbench-viewer')).toHaveAttribute('aria-busy', 'false')
  const reads = workspace.requests.filter(request => request.command === 'readFileStream').length
  await main.click()
  await expect(panel).toContainText('export const answer = 42')
  await page.evaluate(async ({ threadId, path }) => {
    const module = '/src/state/workbench.ts'
    const { useWorkbench } = await import(module)
    useWorkbench.getState().open({ kind: 'file', id: `${threadId}:${path}`, threadId, path, name: 'main.ts', line: 2 })
  }, { threadId: first, path: `${root.path}/src/main.ts` })
  await expect(panel).toContainText('Ln 2')
  await expect(panel.getByRole('status', { name: 'Loading file', exact: true })).toHaveCount(0)
  expect(workspace.requests.filter(request => request.command === 'readFileStream')).toHaveLength(reads)
  expect(workspace.release).toHaveLength(0)

  workspace.files.set(`${root.path}/src/main.ts`, new TextEncoder().encode('export const updated = true'))
  await panel.getByRole('button', { name: 'Refresh file', exact: true }).click()
  await expect.poll(() => workspace.release.length).toBe(1)
  await expect(panel).toContainText('export const answer = 42')
  await expect(panel.getByRole('status', { name: 'Loading file', exact: true })).toHaveCount(0)
  workspace.release.shift()!()
  await expect(panel).toContainText('export const updated = true')
  await readme.click()
  await main.click()
  await expect(panel).toContainText('export const updated = true')
  await page.locator('#trk-file-pane').getByRole('button', { name: 'Close file pane', exact: true }).click()
  await page.getByRole('button', { name: 'Open file pane', exact: true }).click()
  await expect(panel).toContainText('export const updated = true')
  expect(workspace.requests.filter(request => request.command === 'readFileStream')).toHaveLength(reads + 1)
  expect(workspace.release).toHaveLength(0)
})

test('open files track edits and deletion with collapsed folders and a hidden tree', async ({ page, workspace }) => {
  const mainPath = `${root.path}/src/main.ts`
  const readmePath = `${root.path}/README.md`
  const sourceText = Array.from({ length: 120 }, (_, index) => `export const value${index} = ${index}`).join('\n')
  workspace.files.set(mainPath, new TextEncoder().encode(sourceText))
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
  const tree = page.getByRole('tree', { name: 'Workspace files' })
  const tabs = page.getByRole('tablist', { name: 'File tabs' })
  const panel = page.locator('#trk-file-panel')
  const src = tree.getByRole('treeitem', { name: 'src', exact: true })
  await src.click()
  await tree.getByRole('treeitem', { name: 'main.ts', exact: true }).dblclick()
  await expect(panel).toContainText('export const value119 = 119')
  await tree.getByRole('treeitem', { name: 'README.md', exact: true }).dblclick()
  await expect(panel.getByRole('heading', { name: 'Project notes' })).toBeVisible()
  await expect(panel.locator('.trk-workbench-viewer')).toHaveAttribute('aria-busy', 'false')
  await src.click()
  await tabs.getByRole('tab', { name: 'main.ts', exact: true }).click()
  await page.getByRole('tab', { name: 'Timeline', exact: true }).click()
  await expect.poll(() => workspace.connections.filter(connection => !connection.closed).flatMap(connection => [...connection.watches.values()]).sort()).toEqual([root.path, `${root.path}/src`])

  const source = panel.getByRole('region', { name: 'main.ts source' })
  await source.evaluate(element => { element.scrollTop = 500 })
  const scrollTop = await source.evaluate(element => element.scrollTop)
  expect(scrollTop).toBeGreaterThan(0)
  workspace.holds.add(mainPath)
  workspace.files.set(mainPath, new TextEncoder().encode(sourceText.replace('value100 = 100', 'value100 = 999')))
  workspace.change(`${root.path}/src`, mainPath)
  await expect.poll(() => workspace.release.length).toBe(1)
  await expect(panel).toContainText('value100 = 100')
  await expect(panel.getByRole('status', { name: 'Loading file' })).toHaveCount(0)
  workspace.release.shift()!()
  workspace.holds.clear()
  await expect(panel).toContainText('value100 = 999')
  expect(await source.evaluate(element => element.scrollTop)).toBe(scrollTop)

  const readmeReads = workspace.requests.filter(request => request.command === 'readFileStream' && request.path === readmePath).length
  workspace.files.set(readmePath, new TextEncoder().encode('# Changed while inactive'))
  workspace.change(root.path, readmePath)
  await expect.poll(() => page.evaluate(async ({ threadId, path }) => {
    const module = '/src/lib/queryClient.ts'
    const { queryClient } = await import(module)
    return queryClient.getQueryState(['workspace-file', threadId, path, false, null])?.isInvalidated
  }, { threadId: first, path: readmePath })).toBe(true)
  expect(workspace.requests.filter(request => request.command === 'readFileStream' && request.path === readmePath)).toHaveLength(readmeReads)
  workspace.holds.add(readmePath)
  await tabs.getByRole('tab', { name: 'README.md', exact: true }).click()
  await expect.poll(() => workspace.release.length).toBe(1)
  await expect(panel.getByRole('heading', { name: 'Project notes' })).toBeVisible()
  await expect(panel.getByRole('status', { name: 'Loading file' })).toHaveCount(0)
  workspace.release.shift()!()
  workspace.holds.clear()
  await expect(panel.getByRole('heading', { name: 'Changed while inactive' })).toBeVisible()
  await page.getByRole('tab', { name: 'Timeline', exact: true }).click()

  workspace.files.delete(readmePath)
  workspace.change(root.path, readmePath, 2)
  await expect(panel.getByRole('alert')).toHaveText('File deleted. Showing the last loaded contents.')
  await expect(tabs.getByRole('tab', { name: 'README.md', exact: true })).toBeVisible()
  await expect(panel.getByRole('heading', { name: 'Changed while inactive' })).toBeVisible()
  workspace.files.set(readmePath, new TextEncoder().encode('# Restored file'))
  workspace.change(root.path, readmePath, 1)
  await expect(panel.getByRole('heading', { name: 'Restored file' })).toBeVisible()
  await expect(panel.getByRole('alert')).toHaveCount(0)

  const mainWatch = workspace.connections.find(connection => !connection.closed && [...connection.watches.values()].includes(`${root.path}/src`))!
  mainWatch.socket.close({ code: 1011, reason: 'Watcher disconnected' })
  await expect(panel.getByRole('alert')).toContainText('Live file updates stopped')
  await page.getByRole('button', { name: 'Close main.ts', exact: true }).click()
  await expect(panel.getByRole('alert')).toHaveCount(0)
  await page.getByRole('button', { name: 'Close README.md', exact: true }).click()
  await expect.poll(() => workspace.connections.every(connection => connection.closed)).toBe(true)
})

test('file opening selects the tree, loads with skeletons, and closing the last tab restores Timeline', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.emulateMedia({ reducedMotion: 'reduce' })
  workspace.holds.add('roots')
  workspace.holds.add(`${root.path}/src/main.ts`)
  await page.goto(`/threads/${first}`)
  await page.getByRole('link', { name: 'Open file: /volumes/project/src/main.ts:80', exact: true }).click()
  const workspaceTab = page.getByRole('tab', { name: 'Workspace', exact: true })
  const timelineTab = page.getByRole('tab', { name: 'Timeline', exact: true })
  await expect(workspaceTab).toHaveAttribute('aria-selected', 'true')
  const fileLoading = page.getByRole('status', { name: 'Loading file', exact: true })
  const treeLoading = page.getByRole('status', { name: 'Loading workspace files', exact: true })
  await expect(fileLoading.locator('.lt-skeleton').first()).toBeVisible()
  await expect(treeLoading.locator('.lt-skeleton').first()).toBeVisible()
  await expect(fileLoading).toHaveText('')
  await expect(treeLoading).toHaveText('')
  await expect(fileLoading.locator('.lt-skeleton').first()).toHaveCSS('border-radius', '0px')
  expect(await fileLoading.locator('.lt-skeleton').first().evaluate(element => getComputedStyle(element, '::after').animationName)).toBe('none')
  await page.screenshot({ path: '/private/tmp/inky-workbench-skeletons.png' })
  await expect.poll(() => workspace.release.length).toBe(2)
  expect(workspace.connections.length).toBe(3)
  await page.emulateMedia({ reducedMotion: 'no-preference' })
  workspace.holds.clear()
  for (const release of workspace.release.splice(0)) release()
  await expect(fileLoading).toHaveCount(0)
  await expect(treeLoading).toHaveCount(0)
  for (const element of [page.locator('.trk-workbench-source-lines'), page.getByRole('treeitem', { name: 'kraken', exact: true })]) {
    const motion = await element.evaluate(async node => {
      const animation = node.getAnimations()[0]
      animation.pause()
      animation.currentTime = 0
      await new Promise(requestAnimationFrame)
      const start = getComputedStyle(node).opacity
      animation.currentTime = 140
      await new Promise(requestAnimationFrame)
      return { duration: animation.effect!.getTiming().duration, start, end: getComputedStyle(node).opacity }
    })
    expect(motion).toEqual({ duration: 140, start: '0', end: '1' })
  }
  await page.screenshot({ path: '/private/tmp/inky-workbench-entry.png' })
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await expect(page.locator('.trk-workbench-source-lines')).toHaveCSS('animation-name', 'none')
  await expect(page.getByRole('treeitem', { name: 'kraken', exact: true })).toHaveCSS('animation-name', 'none')
  await page.getByRole('tablist', { name: 'File tabs' }).getByRole('tab', { name: 'main.ts', exact: true }).dblclick()
  await page.getByRole('treeitem', { name: 'README.md', exact: true }).click()
  await page.getByRole('button', { name: 'Close README.md', exact: true }).click()
  await expect(workspaceTab).toHaveAttribute('aria-selected', 'true')
  await timelineTab.click()
  await page.getByRole('tablist', { name: 'File tabs' }).getByRole('tab', { name: 'main.ts', exact: true }).click()
  await expect(workspaceTab).toHaveAttribute('aria-selected', 'true')
  await page.getByRole('button', { name: 'Close main.ts', exact: true }).click()
  await expect(timelineTab).toHaveAttribute('aria-selected', 'true')
  await expect(page.locator('#trk-file-pane')).toHaveCount(0)
})
