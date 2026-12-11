import { expect, test as base, type WebSocketRoute } from '@playwright/test'
import { decodeWorkspaceFrame, encodeWorkspaceFrame, type WorkspaceRpcValue } from '../../src/lib/api/workspaceProtocol'

const first = '01a188dd-9bd4-7252-ab06-dfc69e7263a9'
const second = '01a18bed-47d7-75d0-b346-54d52be38615'
const root = { scheme: 'vscode-remote', authority: 'octomate', path: `/${first}`, name: 'kraken' }
type Connection = { socket: WebSocketRoute; closed: boolean; watches: Map<number, string> }
type Fixture = {
  directories: Map<string, [string, number][]>
  failures: Map<string, string>
  holds: Set<string>
  release: (() => void)[]
  connections: Connection[]
  requests: { kind: number; command: string; path: string }[]
  change(path: string): void
}

const test = base.extend<{ workspace: Fixture }>({
  workspace: async ({ page }, provide) => {
    const fixture: Fixture = {
      directories: new Map([[root.path, [['src', 2], ['docs', 2], ['README.md', 1], ['link', 66]]],
        [`${root.path}/src`, [['main.ts', 1], ['nested', 2]]], [`${root.path}/src/nested`, [['deep.ts', 1]]],
        [`${root.path}/docs`, []], [`${root.path}/link`, []]]),
      failures: new Map(), holds: new Set(), release: [], connections: [], requests: [],
      change(path) {
        for (const connection of fixture.connections.filter(item => !item.closed)) {
          for (const [id, watched] of connection.watches) {
            if (watched === path) connection.socket.send(Buffer.from(encodeWorkspaceFrame([204, id], [{ type: 0, resource: { ...root, path: `${path}/changed` } }])))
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
        if (command === 'roots') { reply([201, id], socket.url().includes(first) ? [root] : []); return }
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
      if (path.endsWith('/artifacts/config')) return route.fulfill({ json: { path: '/artifacts' } })
      if (path.endsWith('/threads')) return route.fulfill({ json: [thread, { ...thread, id: second, channel_thread_id: 'second-key' }] })
      if (path.endsWith(first) || path.endsWith(second)) return route.fulfill({ json: { ...thread, id: path.endsWith(second) ? second : first } })
      if (path.endsWith('/projects')) return route.fulfill({ json: [{ id: 'project', name: 'kraken', root: '/volumes/project', enabled: true, description: null }] })
      if (path.endsWith('/messages')) return route.fulfill({ json: { items: [], total: 0, has_more: false } })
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
    await expect.poll(() => workspace.connections.at(-1)!.watches.size).toBe(1)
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
    await expect.poll(() => workspace.connections.every(connection => connection.closed)).toBe(true)
    await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
    await expect(tree.getByRole('treeitem', { name: 'new.txt', exact: true })).toBeVisible()
    await page.evaluate(async () => { const path = '/src/state/console.ts'; const { useConsole } = await import(path); useConsole.getState().actions.toggleTrace() })
    await expect.poll(() => workspace.connections.every(connection => connection.closed)).toBe(true)
    expect(errors).toEqual([])
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  })
}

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

test('errors, refresh races, deleted folders and thread switches release stale requests', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.emulateMedia({ reducedMotion: 'reduce' })
  workspace.holds.add(`${root.path}/src`)
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
  const tree = page.getByRole('tree', { name: 'Workspace files' })
  const src = tree.getByRole('treeitem', { name: 'src', exact: true })
  await src.click()
  await expect(src).toContainText('Loading…')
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
