import { pageOf, threadDetail } from './threadDetail'
import { readFile } from 'node:fs/promises'
import { pdfFixture } from './pdfFixture'
import { expect, test as base, type WebSocketRoute } from '@playwright/test'
import type { DirectiveBody } from '../../src/lib/api/events'
import { decodeWorkspaceFrame, encodeWorkspaceFrame, type WorkspaceRpcValue } from '../../src/lib/api/workspaceProtocol'

const first = '01a188dd-9bd4-7252-ab06-dfc69e7263a9'
const second = '01a18bed-47d7-75d0-b346-54d52be38615'
const root = { scheme: 'vscode-remote', authority: 'octomate', path: `/${first}`, name: 'kraken' }
type Connection = { socket: WebSocketRoute; closed: boolean; watches: Map<number, string> }
type Fixture = {
  history?: unknown[]
  startupFailure?: { code: number; reason: string }
  sharedRoot?: boolean
  files: Map<string, Uint8Array>
  mtimes: Map<string, number>
  directories: Map<string, [string, number][]>
  ignored: Map<string, string[]>
  failures: Map<string, string>
  holds: Set<string>
  release: (() => void)[]
  connections: Connection[]
  requests: { recursive?: boolean; kind: number; command: string; path: string; position?: number; length?: number }[]
  updates: WorkspaceRpcValue[]
  searches: unknown[]
  mainStatus?: string
  answer: number
  clean: boolean
  nestedRepo?: boolean
  includeWorkspacePath: boolean
  change(path: string, file?: string, type?: 0 | 1 | 2): void
}

const test = base.extend<{ workspace: Fixture }>({
  workspace: async ({ context }, provide) => {
    const fixture: Fixture = {
      answer: 42, clean: false, includeWorkspacePath: true, updates: [], searches: [], mtimes: new Map(),
      files: new Map([[`${root.path}/src/main.ts`, new TextEncoder().encode('export const answer = 42\n')],
        [`${root.path}/README.md`, new TextEncoder().encode('# Project notes\n\n[Source](src/main.ts:2)\n\n[Folder](src/nested/)\n\n<script>unsafe()</script>')]]),
      directories: new Map([[root.path, [['src', 2], ['docs', 2], ['README.md', 1], ['link', 66]]],
        [`${root.path}/src`, [['main.ts', 1], ['nested', 2]]], [`${root.path}/src/nested`, [['deep.ts', 1]]],
        [`${root.path}/docs`, []], [`${root.path}/link`, []]]),
      ignored: new Map(), failures: new Map(), holds: new Set(), release: [], connections: [], requests: [],
      change(path, file = `${path}/changed`, type = 0) {
        for (const connection of fixture.connections.filter(item => !item.closed)) {
          for (const [id, watched] of connection.watches) {
            if (watched === path) connection.socket.send(Buffer.from(encodeWorkspaceFrame([204, id], [{ type, resource: { ...root, path: file } }])))
          }
        }
      },
    }
    await context.route('https://fonts.googleapis.com/**', route => route.fulfill({ contentType: 'text/css', body: '' }))
    await context.routeWebSocket(/\/api\/live/, () => {})
    await context.routeWebSocket(/\/api\/workspace\/rpc\?/, socket => {
      if (fixture.startupFailure) return socket.close(fixture.startupFailure)
      const connection: Connection = { socket, closed: false, watches: new Map() }
      fixture.connections.push(connection)
      socket.onClose(() => { connection.closed = true; connection.watches.clear() })
      const threads = new Map([[0, socket.url().includes(second) ? second : first]])
      const subscriptions = new Map<string, number>()
      const reply = (header: number[], body: WorkspaceRpcValue) => socket.send(Buffer.from(encodeWorkspaceFrame(header, body)))
      socket.onMessage(message => {
        if (typeof message === 'string') throw new Error('Expected binary workspace frame')
        const { header, body } = decodeWorkspaceFrame(Uint8Array.from(message).buffer)
        if (!Array.isArray(header)) throw new Error('Invalid test request')
        const [kind, id, , command, session = 0] = header
        if (kind === 104) {
          if (!body || typeof body !== 'object') throw new Error('Expected a workspace target')
          threads.set(id, 'thread_id' in body ? String(body.thread_id) : first)
          reply([200, id], null)
          return
        }
        if (kind === 105) { threads.delete(id); return }
        const args = Array.isArray(body) ? body : []
        const resource = command === 'watch' ? args[2] : args[0]
        const path = resource && typeof resource === 'object' && 'path' in resource ? String(resource.path) : ''
        fixture.requests.push({ kind, command, path })
        if (kind === 103) { connection.watches.delete(id); return }
        if (kind === 101) return
        if (command === 'search') {
          expect(kind).toBe(102)
          fixture.searches.push(body)
          const query = body && typeof body === 'object' && 'query' in body ? body.query : null
          if (query === 'denied') return reply([204, id], { code: 'NoPermissions', message: 'Access denied.' })
          const resource = { ...root, path: root.path + '/src/main.ts' }
          let matches = 0
          if (query === 'answer') {
            matches = 2
            reply([204, id], { type: 'match', resource, line: 1, start: 13, end: 19, preview: 'export const answer = 42', preview_start: 0 })
            reply([204, id], { type: 'match', resource, line: 90, start: 109, end: 115, preview: '😀return answer', preview_start: 100 })
          }
          if (query === 'const answer') {
            matches = 2
            const preview = 'const answer = 1; const answer2 = 2'
            for (const start of [0, 18]) reply([204, id], { type: 'match', resource, line: 1, start, end: start + 12, preview, preview_start: 0 })
          }
          if (query === 'notes') {
            matches = 1
            reply([204, id], { type: 'match', resource: { ...root, path: root.path + '/README.md' },
              line: 1, start: 10, end: 15, preview: '# Project notes', preview_start: 0 })
          }
          const finish = () => reply([204, id], { type: 'complete', matches, files: matches ? 1 : 0,
            truncated: query === 'answer', oversized: query === 'answer' ? 1 : 0, max_file_bytes: 5242880 })
          if (fixture.holds.has('search')) fixture.release.push(finish)
          else finish()
          return
        }
        if (command === 'fileChange') { subscriptions.set(String(args[0]), id); return }
        if (command === 'watch') {
          Object.assign(fixture.requests.at(-1)!, { recursive: (args[3] as { recursive: boolean }).recursive })
          connection.watches.set(subscriptions.get(String(args[0]))!, path)
          reply([201, id], null)
          return
        }
        if (command === 'roots') {
          const deliver = () => reply([201, id], threads.get(session) === first || fixture.sharedRoot ? [root] : [])
          if (fixture.holds.has('roots')) fixture.release.push(deliver)
          else deliver()
          return
        }
        if (command === 'mkdir' || command === 'writeFile') {
          const parent = path.slice(0, path.lastIndexOf('/'))
          const entries = fixture.directories.get(parent)!
          const name = path.slice(parent.length + 1)
          if (entries.some(entry => entry[0] === name)) return reply([202, id], { code: 'EntryExists', message: 'Exists' })
          if (command === 'mkdir') fixture.directories.set(path, [])
          else {
            expect(args.slice(1)).toEqual([new Uint8Array(), { create: true, overwrite: false }])
            fixture.files.set(path, new Uint8Array())
          }
          entries.push([name, command === 'mkdir' ? 2 : 1])
          reply([201, id], null)
          return
        }
        if (command === 'ignored') {
          expect(header[2]).toBe('git')
          expect(args[0]).toBe(first)
          const names = fixture.ignored.get(String(args[1])) ?? []
          const deliver = () => fixture.failures.has('ignored')
            ? reply([202, id], { code: 'Unavailable', message: 'Git unavailable' })
            : reply([201, id], names)
          if (fixture.holds.has('ignored')) fixture.release.push(deliver)
          else deliver()
          return
        }
        if (command === 'update') {
          expect(header[2]).toBe('git')
          expect(args[0]).toBe(first)
          fixture.updates.push(args[1])
          const deliver = () => fixture.failures.has('update')
            ? reply([202, id], { code: 'NoPermissions', message: 'Read only' })
            : reply([201, id], null)
          if (fixture.holds.has('update')) fixture.release.push(deliver)
          else deliver()
          return
        }
        if (command === 'changes') {
          if (fixture.failures.has('changes')) return reply([202, id], { code: 'Unavailable', message: 'Git unavailable' })
          expect(header[2]).toBe('git')
          expect(args).toEqual([first])
          reply([201, id], [{ repository: '.', branch: 'main', files: [
            { status: fixture.mainStatus ?? 'MM', path: 'src/main.ts', original: null, staged: { additions: 1, deletions: 1 }, unstaged: { additions: 2, deletions: 1 } },
            { status: 'A ', path: 'src/config.ts', original: null, staged: { additions: 10, deletions: 0 } },
            { status: ' M', path: 'src/image.png', original: null, unstaged: { binary: true } },
            ...fixture.updates.some(item => item && typeof item === 'object' && 'action' in item && item.action === 'discard')
              ? [] : [{ status: ' D', path: 'src/old.js', original: null, unstaged: { additions: 0, deletions: 1 } }],
            { status: '??', path: 'notes.md', original: null },
          ] }, ...fixture.nestedRepo ? [{ repository: 'client', branch: 'release', files: [
            { status: 'M ', path: 'src/main.ts', original: null, staged: { additions: 1, deletions: 1 } },
          ] }] : []])
          return
        }
        if (command === 'diff') {
          expect(header[2]).toBe('git')
          const { scope, context, path } = args[1] as { scope: string; context: number; path: string }
          if (fixture.clean) { reply([201, id], ''); return }
          if (path === 'src/config.ts') { reply([201, id], '@@ -0,0 +1 @@\n+export const debug = true\n'); return }
          if (path === 'src/image.png') { reply([201, id], 'Binary files a/src/image.png and b/src/image.png differ\n'); return }
          if (path === 'src/old.js') { reply([201, id], 'deleted file mode 100644\n@@ -1 +0,0 @@\n-deleted source\n'); return }
          expect(args).toEqual([first, { repository: fixture.nestedRepo ? 'client' : '.', path: 'src/main.ts', original: null, context, scope }])
          const change = scope === 'staged' ? '-  const answer = 40\n+  const answer = 41' : `-  const answer = 41\n+  const answer = ${fixture.answer}\n+  log(answer)`
          reply([201, id], '@@ -1,4 +1,4 @@\n export function run() {\n' + change + '\n   return answer\n }\n' + (context === 20 ? ' // More context\n' : ''))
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
          const code = fixture.failures.get(path)
          if (code) return reply([command === 'stat' ? 202 : 204, id], { code, message: code })
          const metadata: Record<string, string> = fixture.includeWorkspacePath ? { workspacePath: path.replace(root.path, '/volumes/project') } : {}
          if (command === 'stat' && fixture.directories.has(path)) { reply([201, id], { ...metadata, type: 2, size: 0, mtime: 1, ctime: 1 }); return }
          const bytes = fixture.files.get(path) ?? (path.includes('/file-') ? new TextEncoder().encode('file content') : undefined)
          if (!bytes) { reply([command === 'stat' ? 202 : 204, id], { code: 'EntryNotFound', message: 'Missing file' }); return }
          if (command === 'stat') { reply([201, id], { ...metadata, type: 1, size: bytes.length, mtime: fixture.mtimes.get(path) ?? 1, ctime: 1 }); return }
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
    const thread = { id: first, owner_id: 'owner', kind: 'thread', chat_type: 'thread', chat_id: 'owner', channel_tentacle_id: 'trunkline',
      channel_thread_id: 'first-key', title: 'Workspace explorer', project_id: 'project', status: 'active', created_at: timestamp,
      updated_at: timestamp, handoffs: [], active_agent_tentacle_id: 'codex' }
    await context.route(url => url.pathname.startsWith('/api/'), route => {
      const path = new URL(route.request().url()).pathname
      if (path.endsWith('/auth/me')) return route.fulfill({ json: { id: 'owner', username: 'owner', name: 'Owner' } })
      if (path === '/api/system/profile') return route.fulfill({ json: { mcps: [], profiles: [] } })
      if (path.endsWith('/artifacts/config')) return route.fulfill({ json: { path: '/artifacts', sandbox_origin: 'http://127.0.0.1:8765' } })
      if (path.endsWith('/threads')) return route.fulfill({ json: { items: [thread, { ...thread, id: second, channel_thread_id: 'second-key' }], total: 2, has_more: false, next_cursor: '' } })
      if (path.endsWith(first) || path.endsWith(second)) return route.fulfill({ json: { ...thread, id: path.endsWith(second) ? second : first } })
      if (path === '/api/projects') return route.fulfill({ json: { items: [{ id: 'project', name: 'kraken', volume_id: first, enabled: true }], has_more: false } })
      const projects = [{ id: 'project', name: 'kraken', root: '/volumes/project', enabled: true, description: null }]
      if (path.endsWith('/projects')) return route.fulfill({ json: projects })
      if (path.endsWith('/conversations/messages')) return route.fulfill({ json: { items: [], total: 0, has_more: false } })
      const unbound = pageOf(fixture.history ?? [{ kind: 'message', id: '01a25e57-b53f-7d30-90fe-3e188beae5c0', thread_id: first,
        platform_message_id: null, reply_id: '', happened_at: timestamp, created_at: timestamp, direction: 'outbound', actor_kind: 'agent',
        agent_tentacle_id: 'codex', sender: null, segments: [], message_text: '[Review source](/volumes/project/src/main.ts:80) · [Missing file](/volumes/project/missing.ts) · [Denied file](/private/secret.txt) · [Nested folder](/volumes/project/src/nested) · [Root folder](/volumes/project/)' }])
      if (path.endsWith('/detail')) return route.fulfill({ json: threadDetail({ ...thread, id: path.includes(second) ? second : first }, { projects, unbound }) })
      if (path.endsWith('/messages')) return route.fulfill({ json: unbound })
      if (path.endsWith('/usage') || path.endsWith('/permissions')) return route.fulfill({ json: {} })
      if (path.endsWith('/operations')) return route.fulfill({ json: { source: null, barred: {}, teleport: { destinations: [], routes: {}, here: null, reason: 'No destinations' }, summon: { routes: {}, here: null, reason: 'No agents' } } })
      if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
      return route.fulfill({ json: [] })
    })
    await provide(fixture)
  },
})

test('project actions browse without a thread and switch to a thread workspace', async ({ page, workspace }) => {
  await page.goto('/threads/new')
  await page.getByRole('button', { name: 'Actions for kraken' }).click()
  const requests: string[] = []
  page.on('request', request => {
    const url = new URL(request.url())
    if (url.pathname.startsWith('/api/threads')) requests.push(url.pathname)
  })
  await page.getByRole('menuitem', { name: 'Show in file tree' }).click()
  const tree = page.getByRole('tree', { name: 'Workspace files' })
  await tree.getByRole('treeitem', { name: 'README.md' }).click()
  await expect(page.getByRole('tab', { name: 'README.md' })).toBeVisible()
  await expect(page).toHaveURL('/threads/new')
  expect(requests).toEqual([])
  expect(workspace.connections[0].socket.url()).toContain('/api/workspace/rpc?project_id=project')
  await page.locator(`#trk-sb-panel [data-thread-id="${second}"]`).click()
  await expect(page).toHaveURL(`/threads/${second}`)
  await expect(tree).toContainText('This thread has no workspace.')
  await expect(page.getByRole('tab', { name: 'README.md' })).toHaveCount(0)
  expect(workspace.connections).toHaveLength(1)
})

test('project actions allow reselecting the same chat to restore its workspace', async ({ page, workspace }) => {
  await page.goto(`/threads/${second}`)
  await page.getByRole('button', { name: 'Actions for kraken' }).click()
  await page.getByRole('menuitem', { name: 'Show in file tree' }).click()
  const tree = page.getByRole('tree', { name: 'Workspace files' })
  await expect(tree).toContainText('README.md')
  await expect(page).toHaveURL(`/threads/${second}`)
  await page.locator(`#trk-sb-panel [data-thread-id="${second}"]`).click()
  await expect(tree).toContainText('This thread has no workspace.')
  expect(workspace.connections).toHaveLength(1)
})

test('project actions open HTML previews in the project workspace', async ({ page, workspace }) => {
  const path = root.path + '/index.html'
  workspace.directories.set(root.path, [['index.html', 1]])
  workspace.files.set(path, Buffer.from('<h1>Project preview</h1>'))
  await page.goto(`/threads/${first}`)
  await page.getByRole('button', { name: 'Actions for kraken' }).click()
  await page.getByRole('menuitem', { name: 'Show in file tree' }).click()
  await page.getByRole('treeitem', { name: 'index.html' }).click()
  const pending = page.waitForEvent('popup')
  await page.getByRole('link', { name: 'Open HTML preview in new tab' }).click()
  const tab = await pending
  await expect(tab).toHaveURL(`/projects/project/workspace/preview#${new URLSearchParams({ path })}`)
  await expect(tab.frameLocator('iframe').frameLocator('iframe').getByRole('heading')).toHaveText('Project preview')
  await tab.close()
})

test('project actions reveal its workspace root and open its settings', async ({ page, workspace }) => {
  await page.goto(`/threads/${first}`)
  await expect(page.locator('#trk-projstrip')).toContainText('kraken')
  const actions = page.getByRole('button', { name: 'Actions for kraken' })
  await actions.click()
  await page.getByRole('menuitem', { name: 'Show in file tree' }).click()
  const tree = page.getByRole('tree', { name: 'Workspace files' })
  await expect(tree).toContainText('README.md')
  await expect(tree).toBeFocused()
  expect(workspace.connections).toHaveLength(1)
  await actions.click()
  await page.getByRole('menuitem', { name: 'Project settings' }).click()
  await expect(page).toHaveURL(/\/settings\/projects$/)
  await expect(page.getByRole('dialog', { name: 'Edit project' }).locator('input').first()).toHaveValue('kraken')
})

for (const width of [1440, 390]) {
  test(`workspace search filters, streams and cancels at ${width}px`, async ({ page, workspace }) => {
    await page.setViewportSize({ width, height: 900 })
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
    await page.goto(`/threads/${first}`)
    await expect(page).toHaveTitle('Octomate')
    await expect(page.locator('#trk-projstrip')).toContainText('kraken')
    await page.keyboard.press(width === 1440 ? 'Meta+Shift+f' : 'Control+Shift+f')
    const panel = page.getByRole('tabpanel', { name: 'Search', exact: true })
    const input = panel.getByLabel('Search workspace')
    await expect(input).toBeFocused()
    await panel.getByRole('button', { name: 'Match case' }).click()
    await panel.getByRole('button', { name: 'Filters' }).click()
    await panel.getByLabel('Include').fill('*.ts, *.tsx')
    await panel.getByLabel('Exclude').fill('build/**')
    workspace.holds.add('search')
    await input.fill('ans')
    await input.fill('answer')
    await expect(panel.locator('mark')).toHaveText(['answer', 'answer'])
    expect(workspace.searches).toEqual([{ query: 'answer', case_sensitive: true, include: ['*.ts', '*.tsx'], exclude: ['build/**'] }])
    await expect(panel.locator('summary')).toHaveCount(1)
    await expect(panel.locator('summary')).toContainText('kraken/src')
    await expect(panel.getByRole('status', { name: 'Searching workspace' }).locator('.lt-skeleton')).toBeVisible()
    await input.press('Escape')
    await expect(panel.locator('mark')).toHaveCount(0)
    await expect.poll(() => workspace.requests.filter(request => request.kind === 103).length).toBe(1)
    workspace.release.shift()!()
    workspace.holds.clear()
    await input.press('Enter')
    await expect(panel).toContainText('Showing first 2 matches in 1 file')
    await expect(panel).toContainText('Skipped 1 oversized file.')
    await expect(panel).toContainText('5 MiB')
    await input.press('ArrowDown')
    await expect(panel.locator('summary')).toBeFocused()
    await panel.locator('summary').press('Enter')
    await expect(panel.locator('mark').first()).toBeHidden()
    await input.fill('missing')
    await expect(panel).toContainText('No matches.')
    await input.fill('denied')
    await expect(panel.getByRole('alert')).toHaveText('Access denied.')
    workspace.holds.add('search')
    await input.fill('answer')
    await expect(panel.locator('mark')).toHaveCount(2)
    await page.evaluate(async id => {
      const path = '/src/state/console.ts'
      const { useConsole } = await import(path)
      await useConsole.getState().actions.selectThread('trunkline', id)
    }, second)
    await expect(panel).toContainText('This thread has no workspace.')
    workspace.release.shift()!()
    await expect(input).toHaveValue('')
    await expect(panel.locator('mark')).toHaveCount(0)
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(await panel.evaluate(node => node.scrollWidth <= node.clientWidth)).toBe(true)
    expect(errors).toEqual([])
  })
}

for (const width of [1440, 390]) {
  test(`workspace search opens a later page and keeps inline review and results at ${width}px`, async ({ page, workspace }) => {
    await page.setViewportSize({ width, height: 900 })
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
    const text = 'export const answer = 42\r\n' + ('// ' + 'x'.repeat(800) + '\r\n').repeat(88)
      + ' '.repeat(100) + '😀return answer\r\n' + 'const other = true\r\n'.repeat(500)
    workspace.files.set(root.path + '/src/main.ts', Buffer.from(text))
    await page.goto('/threads/' + first)
    await expect(page.locator('#trk-projstrip')).toContainText('kraken')
    await page.keyboard.press('Control+Shift+f')
    const panel = page.getByRole('tabpanel', { name: 'Search', exact: true })
    await panel.getByLabel('Search workspace').fill('answer')
    const hit = panel.getByRole('button', { name: /main.ts, line 90, column 110/ })
    await hit.press('Enter')
    const source = page.getByRole('region', { name: 'main.ts source' })
    await expect(source.locator('mark')).toHaveText('answer')
    await expect(source.locator('mark')).toBeInViewport()
    await expect(source.getByRole('button', { name: 'Comment on line 90', exact: true })).toBeInViewport()
    expect(workspace.requests.filter(request => request.command === 'readFileStream')).toHaveLength(2)
    if (width === 390) {
      await expect(panel).toBeHidden()
      await page.keyboard.press('Control+Shift+f')
    }
    await expect(hit).toHaveAttribute('aria-current', 'true')
    await expect(panel.getByLabel('Search workspace')).toHaveValue('answer')
    await panel.getByRole('button', { name: /main.ts, line 1,/ }).click()
    await expect(page.locator('#trk-file-panel')).toContainText('Ln 1 ·')
    await expect(source.locator('mark')).toHaveText('answer')
    await expect(page.getByRole('tab', { name: 'main.ts', exact: true })).toHaveCount(1)
    await source.getByRole('button', { name: 'Comment on line 1', exact: true }).click()
    const editor = source.getByRole('textbox')
    await editor.fill('Check the answer')
    await editor.press('Enter')
    await expect(page.getByRole('button', { name: 'src/main.ts:1 · file', exact: true })).toHaveAccessibleDescription('Check the answer')
    if (width === 1440) {
      await expect(source.locator('.trk-review-comment')).toHaveText('Check the answer')
      await expect(source.locator('mark')).toHaveText('answer')
    } else {
      await page.keyboard.press('Control+Shift+f')
      await expect(panel.getByLabel('Search workspace')).toHaveValue('answer')
    }
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(errors).toEqual([])
  })
}

test('workspace search distinguishes same-line hits and rejects stale and deleted matches', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  const path = root.path + '/src/main.ts'
  workspace.files.set(path, Buffer.from('const answer = 1; const answer2 = 2'))
  await page.goto('/threads/' + first)
  await page.getByRole('tab', { name: 'Search', exact: true }).click()
  const panel = page.getByRole('tabpanel', { name: 'Search', exact: true })
  await panel.getByLabel('Search workspace').fill('const answer')
  const source = page.getByRole('region', { name: 'main.ts source' })
  const hits = panel.getByRole('button', { name: /main.ts, line 1,/ })
  for (const index of [1, 0]) {
    await hits.nth(index).click()
    await expect(hits.nth(index)).toHaveAttribute('aria-current', 'true')
    await expect(source.locator('mark')).toHaveText('const answer')
    await expect(source.locator('mark .hljs-keyword')).toHaveText('const')
    expect(await source.locator('mark').evaluate(mark => {
      const range = document.createRange()
      range.selectNodeContents(mark.closest('code')!)
      range.setEndBefore(mark)
      return range.toString().length
    })).toBe(index * 18)
  }
  workspace.files.set(path, Buffer.from('const other = 2'))
  await hits.first().click()
  await expect(page.getByRole('alert')).toContainText('This match has changed')
  await expect(source).toContainText('const other')
  await expect(source.locator('mark, .trk-workbench-source-selection')).toHaveCount(0)
  workspace.files.delete(path)
  await hits.last().click()
  await expect(page.getByRole('alert')).toContainText('This file no longer exists')
  await expect(source).toHaveCount(0)
  await expect(hits).toHaveCount(2)
})

test('selecting a Markdown result again returns from preview to the matched source', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto('/threads/' + first)
  await page.getByRole('tab', { name: 'Search', exact: true }).click()
  await page.getByLabel('Search workspace', { exact: true }).fill('notes')
  const hit = page.getByRole('button', { name: /README.md, line 1,/ })
  const source = page.getByRole('region', { name: 'README.md source' })
  await hit.click()
  await expect(source.locator('mark')).toHaveText('notes')
  await page.getByRole('button', { name: 'Preview', exact: true }).click()
  await expect(page.getByRole('heading', { name: 'Project notes' })).toBeVisible()
  await hit.click()
  await expect(source.locator('mark')).toHaveText('notes')
  expect(workspace.requests.filter(request => request.command === 'readFileStream')).toHaveLength(2)
})

test('workspace supports file creation and Git actions', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
  const tree = page.getByRole('tree', { name: 'Workspace files' })
  await tree.getByRole('treeitem', { name: 'src', exact: true }).click()
  const file = tree.getByRole('treeitem', { name: 'main.ts', exact: true })
  await expect(file.locator('[data-file-icon="typescript"]')).toHaveAttribute('viewBox', '0 0 32 32')
  await file.click()
  await expect(page.getByRole('region', { name: 'main.ts source' })).toContainText('answer = 42')
  await expect(tree.getByRole('button', { name: 'New folder' })).toBeEnabled()
  await tree.getByRole('button', { name: 'New file' }).click()
  const name = tree.getByRole('textbox', { name: 'New file name' })
  await name.fill('created.ts')
  await name.press('Enter')
  await expect(tree.getByRole('treeitem', { name: 'created.ts' })).toBeVisible()
  await page.getByRole('tab', { name: 'Changes', exact: true }).click()
  const button = (name: string) => page.getByRole('button', { name, exact: true })
  await button('staged · Modified · src/main.ts').hover()
  await expect(button('Unstage src/main.ts')).toBeEnabled()
  await button('unstaged · Modified · src/main.ts').hover()
  await expect(button('Discard changes to src/main.ts')).toBeEnabled()
  const repo = page.locator('.trk-review-repos button[aria-pressed=true] span')
  const heading = page.locator('.trk-review-row .trk-outline-heading').filter({ hasText: 'unstaged' })
  const left = await heading.evaluate(node => {
    const range = document.createRange()
    range.selectNodeContents(node.childNodes[1])
    return range.getBoundingClientRect().x
  })
  expect(left).toBeCloseTo((await repo.boundingBox())!.x, 0)
  await button('Stage src/main.ts').click()
  await expect.poll(() => workspace.updates).toEqual([
    { repository: '.', action: 'stage', scope: 'unstaged', paths: ['src/main.ts'] },
  ])
})

test('a workspace refusal is the only Git alert in the repository list', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  const reason = 'Files from external sessions are not available in Trunkline.'
  workspace.startupFailure = { code: 4409, reason }
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Changes', exact: true }).click()
  const sidebar = page.getByRole('complementary', { name: 'Workbench sidebar' })
  await expect(sidebar.getByRole('alert')).toHaveText('Could not inspect Git changes. ' + reason)
  await expect(sidebar.locator('.trk-review-list')).toContainText(reason)
})

test('a reconnected Git comparison catches up and continues receiving changes', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Changes', exact: true }).click()
  await page.getByRole('button', { name: 'unstaged · Modified · src/main.ts', exact: true }).click()
  const patch = page.getByRole('region', { name: 'main.ts diff' })
  await expect(patch).toContainText('const answer = 42')
  workspace.connections[0].socket.close({ code: 1011, reason: 'Disconnected' })
  const warning = page.locator('.trk-review-list').getByText(/Live Git updates stopped/)
  await expect(warning).toBeVisible()
  await expect(page.getByText(/Live Git updates stopped/)).toHaveCount(1)
  expect(await warning.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
  workspace.answer = 43
  await page.evaluate(() => window.dispatchEvent(new Event('online')))
  await expect(patch).toContainText('const answer = 43')
  await expect(warning).toHaveCount(0)
  workspace.answer = 44
  workspace.change(root.path, root.path + '/src/main.ts')
  await expect(patch).toContainText('const answer = 44')
})

test('Git metadata stays hidden and ignored names dim without blocking the tree', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  const src = root.path + '/src'
  workspace.directories.get(src)!.push(['.git', 1], ['.gitignore', 1], ['debug.log', 1])
  workspace.ignored.set('src', ['debug.log', 'nested'])
  workspace.ignored.set('src/nested', ['deep.ts'])
  workspace.holds.add('ignored')
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
  const tree = page.getByRole('tree', { name: 'Workspace files' })
  const item = (name: string) => tree.getByRole('treeitem', { name, exact: true })
  await expect(item('src')).toBeVisible()
  expect(workspace.requests.some(request => request.command === 'ignored')).toBe(false)
  await item('src').click()
  await expect(item('.gitignore')).toBeVisible()
  await expect(item('.git')).toHaveCount(0)
  await expect.poll(() => workspace.release.length).toBe(1)
  workspace.holds.clear()
  workspace.release.shift()!()
  await expect(item('debug.log')).toHaveAccessibleDescription('Ignored by Git')
  const color = (name: string) => item(name).locator('.trk-workbench-tree-name').evaluate(el => getComputedStyle(el).color)
  for (const theme of ['light', 'dark']) {
    await page.evaluate(async theme => {
      const path = '/src/state/console.ts'
      const { useConsole } = await import(path)
      useConsole.getState().actions.setTheme(theme)
    }, theme)
    expect(await color('debug.log')).not.toBe(await color('main.ts'))
    await tree.screenshot({ path: `/private/tmp/inky-git-ignored-${theme}.png` })
  }
  await expect(item('nested')).toHaveAccessibleDescription('Ignored by Git')
  await item('nested').click()
  await expect(item('deep.ts')).toHaveAccessibleDescription('Ignored by Git')
  workspace.ignored.clear()
  workspace.change(src, src + '/.gitignore')
  await expect(tree.locator('[data-ignored]')).toHaveCount(0)
  workspace.failures.set('ignored', 'Unavailable')
  await page.getByRole('button', { name: 'Refresh workspace' }).click()
  await expect(item('debug.log')).toBeVisible()
  await expect(item('deep.ts')).toBeVisible()
})

test('Git refresh spins only while loading and respects reduced motion', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.emulateMedia({ reducedMotion: 'no-preference' })
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Changes', exact: true }).click()
  const changes = page.getByRole('tabpanel', { name: 'Changes' })
  const heading = changes.locator('.trk-repositories-heading')
  const refresh = heading.getByRole('button', { name: 'Refresh changes' })
  const repos = heading.getByRole('button', { name: /^Repositories/i })
  const icon = refresh.locator('svg')
  await expect(changes.getByText('Binary')).toBeVisible()
  const count = (await repos.locator('small').boundingBox())!
  const button = (await refresh.boundingBox())!
  expect(button.x + button.width).toBeLessThan(count.x)
  await expect(icon).toHaveAttribute('width', '11')
  await expect(changes.locator('.trk-workbench-sidebar-footer')).toHaveCount(0)
  workspace.holds.add('roots')
  await refresh.click()
  await expect.poll(() => workspace.release.length).toBe(1)
  await expect(icon).toHaveCSS('animation-name', 'lt-spin')
  expect(await repos.locator('small').boundingBox()).toEqual(count)
  await expect(refresh).toBeDisabled()
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await expect(icon).toHaveCSS('animation-name', 'none')
  await page.emulateMedia({ reducedMotion: 'no-preference' })
  workspace.release.shift()!()
  await expect(refresh).toBeEnabled()
  await expect(icon).toHaveCSS('animation-name', 'none')
  await repos.click()
  await expect(repos).toHaveAttribute('aria-expanded', 'false')
  workspace.holds.clear()
  workspace.failures.set('changes', 'Unavailable')
  await refresh.click()
  await expect(changes.getByRole('alert')).toBeVisible()
  await expect(refresh).toBeEnabled()
  await expect(icon).toHaveCSS('animation-name', 'none')
  workspace.failures.delete('changes')
  await refresh.click()
  await expect(changes.getByText('Binary')).toBeVisible()
  await expect(repos).toHaveAttribute('aria-expanded', 'false')
  await repos.click()
  await expect(changes.getByRole('button', { name: /^kraken main/ })).toBeVisible()
  await page.mouse.move(0, 0)
  await page.screenshot({ path: '/private/tmp/inky-repo-refresh.png', animations: 'disabled' })
  await expect(refresh).toBeInViewport({ ratio: 1 })
})

test('Git moves rows before the response, waits for status and rolls back rejected moves', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.emulateMedia({ reducedMotion: 'no-preference' })
  workspace.mainStatus = ' M'
  await page.goto('/threads/' + first)
  await page.getByRole('tab', { name: 'Changes', exact: true }).click()
  const panel = page.getByRole('tabpanel', { name: 'Changes' })
  const button = (name: string) => panel.getByRole('button', { name, exact: true })
  const staged = button('staged · Modified · src/main.ts')
  const unstaged = button('unstaged · Modified · src/main.ts')
  await unstaged.hover()
  workspace.holds.add('update')
  workspace.holds.add('roots')
  await button('Stage src/main.ts').click()
  await expect.poll(() => workspace.release.length).toBe(1)
  await expect(unstaged).toHaveCount(0)
  await expect(staged).toHaveAttribute('aria-busy', 'true')
  await expect(panel.getByRole('button', { name: /^Staged 2/i })).toBeVisible()
  const scan = panel.locator('.trk-review-row > .lt-scanbar')
  await expect(scan).toBeVisible()
  await expect(staged.locator('..').locator('.lt-scanbar')).toBeVisible()
  await expect.poll(() => scan.evaluate(el => getComputedStyle(el, '::after').animationName)).toBe('lt-scan')
  workspace.release.shift()!()
  await expect.poll(() => workspace.release.length).toBe(1)
  await expect(staged).toBeDisabled()
  workspace.mainStatus = 'M '
  workspace.release.shift()!()
  await expect(staged).toBeEnabled()
  await expect(scan).toHaveCount(0)

  await page.emulateMedia({ reducedMotion: 'reduce' })
  workspace.failures.set('update', 'NoPermissions')
  await button('Unstage 2 staged files').click()
  await expect.poll(() => workspace.release.length).toBe(1)
  await expect(staged).toHaveCount(0)
  await expect(unstaged).toHaveAttribute('aria-busy', 'true')
  await expect(button('untracked · Untracked · src/config.ts')).toHaveAttribute('aria-busy', 'true')
  await expect(scan).toHaveCount(1)
  await expect(panel.locator('.trk-review-row:has(.trk-outline-heading) > .lt-scanbar')).toBeVisible()
  expect(await scan.evaluate(el => getComputedStyle(el, '::after').animationName)).toBe('none')
  workspace.release.shift()!()
  await expect(panel.getByRole('alert')).toContainText('Could not unstage')
  await expect(staged).toBeEnabled()
  await expect(unstaged).toHaveCount(0)
  await expect(scan).toHaveCount(0)
  await expect.poll(() => workspace.release.length).toBe(1)
  workspace.release.shift()!()
})

test('section diff follows changes and file actions stay scoped to the chosen rows', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto('/threads/' + first)
  await page.getByRole('tab', { name: 'Changes', exact: true }).click()
  const panel = page.getByRole('tabpanel', { name: 'Changes' })
  const button = (name: string) => panel.getByRole('button', { name, exact: true })
  await button('Open all unstaged changes').click()
  await expect(page.getByRole('tab', { name: 'Git: Unstaged changes (3 files)' })).toBeVisible()
  const section = page.getByRole('region', { name: 'Unstaged changes', exact: true })
  await expect(section.getByText('deleted source')).toBeVisible()
  await expect(section.getByText('Binary files differ')).toBeVisible()
  const heading = section.getByRole('button', { name: /main.ts/ })
  await heading.click()
  await expect(section.getByRole('region', { name: 'main.ts diff' })).toBeHidden()
  await heading.click()
  await expect(section.getByRole('region', { name: 'main.ts diff' })).toContainText('answer = 42')
  await button('unstaged · Deleted · src/old.js').hover()
  await page.screenshot({ path: '/private/tmp/inky-section.png' })
  const discard = button('Discard changes to src/old.js')
  page.once('dialog', dialog => dialog.dismiss())
  await discard.click()
  expect(workspace.updates).toEqual([])
  page.once('dialog', dialog => dialog.accept())
  await discard.click()
  await expect(page.getByRole('tab', { name: 'Git: Unstaged changes (2 files)' })).toBeVisible()
  await expect(section.getByText('deleted source')).toHaveCount(0)
  await button('Unstage 2 staged files').click()
  const modified = button('unstaged · Modified · src/main.ts')
  await expect(modified).toBeEnabled()
  const status = modified.locator('[data-status]')
  const before = (await status.boundingBox())!
  await modified.hover()
  expect(await status.boundingBox()).toEqual(before)
  const stage = (await button('Stage src/main.ts').boundingBox())!
  expect(stage.x + stage.width).toBeLessThan(before.x)
  await button('Stage src/main.ts').click()
  await expect.poll(() => workspace.updates).toEqual([
    { repository: '.', action: 'discard', scope: 'unstaged', paths: ['src/old.js'] },
    { repository: '.', action: 'unstage', scope: 'staged', paths: ['src/main.ts', 'src/config.ts'] },
    { repository: '.', action: 'stage', scope: 'unstaged', paths: ['src/main.ts'] },
  ])
  await button('Open file src/main.ts').last().click()
  await expect(page.getByRole('region', { name: 'main.ts source' })).toContainText('answer = 42')
})

test('a narrow staged section opens both patches and keeps comments on the selected file', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 390, height: 850 })
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await page.goto('/threads/' + first)
  await page.evaluate(async () => { const path = '/src/state/console.ts'; const { useConsole } = await import(path); useConsole.getState().actions.setTheme('dark') })
  await page.locator('[aria-controls="trk-trace-panel"]').click()
  await page.getByRole('tab', { name: 'Changes', exact: true }).click()
  await page.getByRole('button', { name: 'Open all staged changes' }).click()
  const tab = page.getByRole('tab', { name: 'Git: Staged changes (2 files)' })
  await expect(tab).toBeVisible()
  const config = page.getByRole('region', { name: 'config.ts diff' })
  await expect(config).toContainText('export const debug')
  await expect(page.getByRole('region', { name: 'main.ts diff' })).toContainText('answer = 41')
  expect(workspace.requests.filter(request => request.command === 'diff')).toHaveLength(2)
  await page.screenshot({ path: '/private/tmp/inky-section-mobile.png' })
  await config.getByRole('button', { name: 'Comment on new line 1' }).click()
  await page.getByRole('textbox', { name: 'Review comment' }).fill('Remove debug flag')
  await page.getByRole('button', { name: 'Add to composer' }).click()
  await expect(page.getByRole('button', { name: 'src/config.ts:1 · staged new', exact: true })).toBeVisible()
})

test('Git sections and activity move in both directions and respect reduced motion', async ({ page, workspace }) => {
  workspace.nestedRepo = true
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.emulateMedia({ reducedMotion: 'no-preference' })
  await page.goto('/threads/' + first)
  await page.getByRole('tab', { name: 'Changes', exact: true }).click()
  const changes = page.getByRole('tabpanel', { name: 'Changes' })
  const staged = changes.getByRole('button', { name: /^Staged 2/i })
  const activity = changes.getByRole('button', { name: /^Agent activity/i })
  const toggles = [staged, changes.getByRole('button', { name: /^Unstaged 3/i }), changes.getByRole('button', { name: /^Untracked 1/i })]
  const history = changes.locator('.trk-review-history')
  await expect(staged).toBeVisible()
  for (const toggle of [...toggles, activity]) {
    const body = toggle === activity ? history : toggle.locator('../..').locator(':scope > .lt-fold')
    for (let step = 0; step < 2; step++) {
      const before = await body.evaluate(el => el.clientHeight)
      await toggle.click()
      const [during, after] = await body.evaluate(async el => {
        const animation = el.getAnimations()[0]
        animation.pause()
        animation.currentTime = Number(animation.effect!.getTiming().duration) / 2
        const middle = el.clientHeight
        animation.play()
        await animation.finished
        return [middle, el.clientHeight]
      })
      expect(during).toBeGreaterThan(Math.min(before, after))
      expect(during).toBeLessThan(Math.max(before, after))
    }
  }
  await expect(history.locator('.trk-review-list')).toHaveCount(0)
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await activity.click()
  expect(await changes.locator('.lt-fold, .trk-review-history').evaluateAll(els => els.flatMap(el => el.getAnimations()).length)).toBe(0)
  await activity.click()
  await expect(staged).toHaveAttribute('aria-expanded', 'true')
})

test('repository selection scopes files and activity temporarily folds Git sections', async ({ page, workspace }) => {
  workspace.nestedRepo = true
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto('/threads/' + first)
  await page.getByRole('tab', { name: 'Changes', exact: true }).click()
  const changes = page.getByRole('tabpanel', { name: 'Changes' })
  const button = (name: RegExp) => changes.getByRole('button', { name })
  const repos = button(/^Repositories/i)
  const staged = button(/^Staged 2/i)
  const unstaged = button(/^Unstaged 3/i)
  const activity = button(/^Agent activity/i)
  await expect(button(/^kraken main/)).toHaveAttribute('aria-pressed', 'true')
  await staged.click()
  await activity.click()
  for (const heading of [repos, staged, unstaged]) await expect(heading).toHaveAttribute('aria-expanded', 'false')
  await expect(changes.getByText('No recorded file edits in this chat.')).toBeVisible()
  await activity.click()
  await expect(repos).toHaveAttribute('aria-expanded', 'true')
  await expect(staged).toHaveAttribute('aria-expanded', 'false')
  await expect(unstaged).toHaveAttribute('aria-expanded', 'true')
  await button(/^kraken\/client release/).click()
  await expect(changes.getByText('config.ts')).toHaveCount(0)
  await expect(unstaged).toHaveCount(0)
  await button(/^staged · Modified · src\/main.ts/).click()
  await expect(page.getByRole('region', { name: 'main.ts diff' })).toContainText('const answer = 41')
  await button(/^kraken main/).click()
  await expect(staged).toHaveAttribute('aria-expanded', 'false')
  await activity.click()
  await staged.click()
  await expect(activity).toHaveAttribute('aria-expanded', 'false')
  await expect(changes.getByText('config.ts')).toBeVisible()
})

test('binary, deleted and resolved comparisons describe the available content', async ({ page, workspace }) => {
  await page.goto(`/threads/${first}`)
  const toggle = page.locator('[aria-controls="trk-trace-panel"]')
  if (await toggle.getAttribute('aria-expanded') === 'false') await toggle.click()
  await page.getByRole('tab', { name: 'Changes', exact: true }).click()
  const changes = page.getByRole('tabpanel', { name: 'Changes' })
  await changes.getByRole('button', { name: 'unstaged · Modified · src/image.png' }).click()
  await expect(page.getByRole('region', { name: 'image.png diff' })).toContainText('Binary files differ')
  const deleted = changes.getByRole('button', { name: 'unstaged · Deleted · src/old.js' })
  await expect(deleted.getByText('old.js')).toHaveCSS('text-decoration-line', 'line-through')
  await expect(deleted.locator('b')).toHaveText(['D'])
  await deleted.click()
  await expect(page.getByRole('region', { name: 'old.js diff' })).toContainText('deleted source')
  await expect(page.locator('[data-line=delete] .trk-review-gutter > span')).toHaveCount(1)
  expect(await page.locator('[data-line=delete] .trk-review-gutter').evaluate(el => el.clientWidth)).toBeLessThan(55)
  await page.getByRole('button', { name: 'Comment on old line 1' }).click()
  const code = await page.locator('[data-line=delete] code').boundingBox()
  const editor = await page.locator('.trk-review-editor').boundingBox()
  expect(Math.abs(editor!.x - code!.x)).toBeLessThan(1)
  await page.getByRole('textbox', { name: 'Review comment' }).press('Escape')
  await expect(page.getByRole('button', { name: 'Open working file' })).toHaveCount(0)
  workspace.clean = true
  await page.getByRole('button', { name: 'Refresh diff' }).click()
  await expect(page.getByText('No differences remain for this comparison.')).toBeVisible()
})

test('agent activity reviews separate patches for the same file without requesting a Git diff', async ({ page, workspace }) => {
  const prompt = 'Create sample files here for me to inspect the workspace file browser. Python, JavaScript and HTML.'
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Changes', exact: true }).click()
  const panel = page.getByRole('tabpanel', { name: 'Changes' })
  await expect(panel.getByText('config.ts')).toBeVisible()
  await page.evaluate(async prompt => {
    const store = '/src/state/console.ts'
    const api = '/src/lib/api/fold.ts'
    const { useConsole } = await import(store)
    const { replayRun } = await import(api)
    const live = [prompt, 'Change the greeting'].flatMap((text, i) => {
      const changes = ['hello.py', 'index.html'].map(path => ({
        path: '/work/' + path, kind: { type: i ? 'update' : 'add' }, diff: i ? '@@ -1 +1 @@\n-hello\n+welcome\n' : 'hello\n',
      }))
      if (i) changes.push({ path: '/work/old.js', kind: { type: 'delete' }, diff: 'old\n' })
      const tool = { tool_name: 'codex_file_change', tool_call_id: 'edit' + i }
      const content = { changes, status: 'completed', completedAtMs: 1797092427437 + i * 60000 }
      const [card] = replayRun([{ id: 'call' + i, kind: 'response', parts: [
        { ...tool, part_kind: 'builtin-tool-call', args: { changes } },
        { ...tool, part_kind: 'builtin-tool-return', content },
      ] }], 'codex')
      return [{ kind: 'user', text, who: 'Owner', uid: 'ask' + i }, { ...card.item, uid: card.id }]
    })
    useConsole.setState({ live })
  }, prompt)
  await panel.getByRole('button', { name: /Agent activity 2/i }).click()
  const groups = panel.locator('.trk-review-activity details')
  await expect(groups.first()).toContainText('Change the greeting')
  await expect(groups.first().locator('.trk-review-counts')).toHaveText(['+1−1', '+1−1'])
  const deleted = groups.first().getByRole('button', { name: 'Deleted · old.js' })
  await expect(deleted.getByText('old.js')).toHaveCSS('text-decoration-line', 'line-through')
  await expect(deleted.locator('b')).toHaveText(['D'])
  const brief = groups.last().getByRole('button', { name: prompt })
  await expect(brief).toHaveCSS('font-size', '10px')
  await brief.hover()
  const tooltip = panel.getByRole('tooltip')
  await expect(tooltip).toHaveText(prompt)
  await expect(tooltip).toBeInViewport({ ratio: 0.99 })
  await expect(tooltip).toHaveCSS('white-space', 'pre-wrap')
  await groups.last().getByText('hello.py').hover()
  await expect(tooltip).toHaveCount(0)
  await groups.first().getByText('Change the greeting').hover()
  await expect(tooltip).toHaveCount(0)
  await brief.focus()
  await expect(tooltip).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(tooltip).toHaveCount(0)
  await groups.first().locator('summary').click()
  await expect(groups.first().getByText('hello.py')).toBeHidden()
  await groups.first().locator('summary').click()
  const search = panel.getByRole('textbox')
  await search.fill('create sample')
  await expect(groups).toHaveCount(1)
  await search.fill('hello.py')
  await expect(groups).toHaveCount(2)
  await expect(panel.getByText('index.html')).toHaveCount(0)
  await panel.getByRole('button', { name: 'Added · hello.py' }).dblclick()
  const patch = page.getByRole('region', { name: 'hello.py diff' })
  await expect(patch.locator('[data-line=add] code')).toHaveText('hello')
  await panel.getByRole('button', { name: 'Modified · hello.py' }).click()
  await expect(patch.locator('[data-line=add] code')).toHaveText('welcome')
  await expect(patch.locator('[data-line=delete] code')).toHaveText('hello')
  await expect(page.getByRole('tab', { name: /hello.py ·/ })).toHaveCount(2)
  await expect(page.getByRole('button', { name: 'Refresh diff' })).toHaveCount(0)
  expect(workspace.requests.filter(item => item.command === 'diff')).toHaveLength(0)
  await groups.first().getByText('Change the greeting').click()
  await expect(page.locator('[id^="pm-call1"] .trk-tool-toggle')).toHaveAttribute('aria-expanded', 'true')
})

for (const width of [1440, 390]) {
  test(`review loads only the selected comparison at ${width}px`, async ({ page, workspace }) => {
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('console', message => { if (['error', 'warning'].includes(message.type())) errors.push(message.text()) })
    await page.setViewportSize({ width, height: 900 })
    await page.emulateMedia({ reducedMotion: 'reduce' })
    await page.goto(`/threads/${first}`)
    await expect(page).toHaveTitle('Octomate')
    const toggle = page.locator('[aria-controls="trk-trace-panel"]')
    if (await toggle.getAttribute('aria-expanded') === 'false') await toggle.click()
    await page.getByRole('tab', { name: 'Changes', exact: true }).click()
    const changes = page.getByRole('tabpanel', { name: 'Changes' })
    const versions = changes.getByRole('button', { name: 'Modified · src/main.ts' })
    await expect(versions).toHaveCount(2)
    await expect(versions.locator('.trk-review-counts')).toHaveText(['+1−1', '+2−1'])
    await expect(changes.getByText('Binary')).toBeVisible()
    await expect.poll(() => workspace.requests.filter(request => request.recursive)).toHaveLength(1)
    const watcher = workspace.connections.find(connection => connection.watches.size > 0)!
    const [reviewWatch] = watcher.watches.keys()
    expect(workspace.requests.filter(request => ['diff', 'readFile', 'readFileStream'].includes(request.command))).toEqual([])
    await changes.getByRole('textbox').fill('main.ts')
    await expect(changes.getByText('config.ts')).toHaveCount(0)
    await changes.getByRole('textbox').clear()
    await page.evaluate(async () => {
      const path = '/src/state/console.ts'
      const { useConsole } = await import(path)
      useConsole.setState({ live: [{ kind: 'tool', uid: 'edit', name: 'Edit', icon: 'file-diff', agentId: 'codex',
        status: 'done', action: { kind: 'edit', target: 'main.ts' }, detail: { type: 'plain', args: 'src/main.ts', res: 'Edit recorded' } }] })
    })
    const activity = changes.getByRole('button', { name: /Agent activity 1/i })
    await expect(activity).toHaveAttribute('aria-expanded', 'false')
    const session = page.locator('#trk-thread-pane > :has([title="owning route"])')
    if (width === 1440) {
      const { y, height } = (await session.boundingBox())!
      expect(await activity.boundingBox()).toMatchObject({ y, height })
    }
    await expect(activity).toHaveCSS('background-color', await session.evaluate(el => getComputedStyle(el).backgroundColor))
    await activity.click()
    await expect(activity).toHaveAttribute('aria-expanded', 'true')
    await expect(versions).toHaveCount(0)
    await expect(changes.locator('.trk-workbench-sidebar-footer')).toHaveCSS('border-top-width', '0px')
    await expect(changes).toContainText('Loaded chat only · Excludes shell commands')
    await page.screenshot({ path: `/private/tmp/inky-activity-${width}.png` })
    await changes.getByRole('button', { name: 'main.ts codex done' }).click()
    await expect(page.locator('#pm-edit .trk-tool-toggle')).toHaveAttribute('aria-expanded', 'true')
    if (width === 390) await toggle.click()
    else await activity.click()
    await changes.getByRole('button', { name: 'staged · Modified · src/main.ts', exact: true }).click()
    const patch = page.getByRole('region', { name: 'main.ts diff' })
    await expect(patch).toContainText('const answer = 40')
    await expect(patch).toContainText('const answer = 41')
    await expect(patch).not.toContainText('const answer = 42')
    await expect(patch.locator('mark')).toHaveText(['0', '1'])
    await expect(patch.locator('[data-line=delete] span').first()).toHaveText('2')
    await expect(patch.locator('[data-line=add] span').last()).toHaveText('2')
    await expect(page.locator('.trk-review-summary b')).toHaveText(['+1', '−1'])
    await expect(page.locator('.trk-review-summary')).toContainText('HEAD → index')
    expect(workspace.requests.filter(item => item.command === 'diff')).toHaveLength(1)
    await page.getByRole('navigation', { name: 'File path' }).getByRole('button', { name: 'main.ts' }).click()
    const picker = page.getByRole('tree', { name: 'Breadcrumb files' })
    await expect(picker.getByRole('treeitem', { name: 'main.ts' })).toHaveAttribute('aria-selected', 'true')
    await picker.press('Escape')
    await page.getByRole('button', { name: 'Show 20 lines of context' }).click()
    await expect(patch).toContainText('More context')
    if (width === 390) await toggle.click()
    await changes.getByRole('button', { name: 'unstaged · Modified · src/main.ts', exact: true }).click()
    await expect(patch).toContainText('const answer = 42')
    await expect(page.locator('.trk-review-summary')).toContainText('Index → working tree')
    await expect(page.getByRole('tab', { name: 'main.ts · staged' })).toBeVisible()
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    if (width === 1440) {
      await page.getByRole('button', { name: 'Refresh changes' }).click()
      await expect.poll(() => workspace.requests.filter(item => item.command === 'changes').length).toBe(2)
      await expect.poll(() => workspace.requests.filter(item => item.command === 'diff').length).toBe(4)
      await expect(versions).toHaveCount(2)
      workspace.answer = 43
      workspace.change(root.path, root.path + '/src/main.ts')
      workspace.change(root.path, root.path + '/.git/index')
      await expect.poll(() => workspace.requests.filter(item => item.command === 'changes').length).toBe(3)
      await expect.poll(() => workspace.requests.filter(item => item.command === 'diff').length).toBe(5)
    } else {
      workspace.answer = 43
      workspace.change(root.path, root.path + '/src/main.ts')
    }
    await expect(patch).toContainText('const answer = 43')
    for (const theme of ['light', 'dark']) {
      await page.evaluate(async theme => { const path = '/src/state/console.ts'; const { useConsole } = await import(path); useConsole.getState().actions.setTheme(theme) }, theme)
      const diffFooter = await patch.evaluate(el => getComputedStyle(el.closest('.trk-workbench-file-panel')!, '::after').backgroundColor)
      await expect(session).toHaveCSS('background-color', diffFooter)
      await page.screenshot({ path: `/private/tmp/inky-review-${width}-${theme}.png` })
    }
    workspace.files.set(root.path + '/src/main.ts', new TextEncoder().encode('export const answer = 43\n'))
    await page.getByRole('button', { name: 'Open working file' }).click()
    await expect(page.getByRole('region', { name: 'main.ts source' })).toContainText('answer = 43')
    await expect(page.locator('.trk-workbench-file-footer')).toHaveCSS('background-color', await session.evaluate(el => getComputedStyle(el).backgroundColor))
    await expect.poll(() => watcher.watches.has(reviewWatch)).toBe(false)
    expect(errors).toEqual([])
  })

  test(`tree toolbar creates entries in the selected directory and collapses all folders at ${width}px`, async ({ page, workspace }) => {
    await page.setViewportSize({ width, height: 900 })
    await page.emulateMedia({ reducedMotion: 'reduce' })
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('console', message => { if (['warning', 'error'].includes(message.type())) errors.push(message.text()) })
    await page.goto(`/threads/${first}`)
    await expect(page).toHaveTitle('Octomate')
    const toggle = page.locator('[aria-controls="trk-trace-panel"]')
    if (await toggle.getAttribute('aria-expanded') === 'false') await toggle.click()
    await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
    const tree = page.getByRole('tree', { name: 'Workspace files' })
    const item = (name: string) => tree.getByRole('treeitem', { name, exact: true })
    const toolbar = tree.locator('.trk-tree-toolbar')
    await item('src').click()
    await expect(item('main.ts')).toBeVisible()
    await expect(toolbar.getByRole('button')).toHaveCount(4)
    const icons = await toolbar.locator('button svg').evaluateAll(nodes => nodes.map(node => {
      const { x, y, width, height } = node.getBoundingClientRect()
      return { x: x + width / 2, y: y + height / 2 }
    }))
    expect(icons).toHaveLength(4)
    for (const [index, icon] of icons.entries()) {
      expect(icon.y).toBeCloseTo(icons[0].y)
      expect(icon.x - icons[0].x).toBeCloseTo(index * (icons[1].x - icons[0].x), 0)
    }
    if (width === 1440) {
      const bounds = await page.locator('#trk-chathead, .trk-workbench-thread > .trk-workbench-tabbar, #trk-projstrip, .trk-workbench-sidebar-head, .trk-workbench-file-filter, .trk-tree-toolbar')
        .filter({ visible: true })
        .evaluateAll(nodes => nodes.map(node => node.getBoundingClientRect().bottom))
      expect(bounds).toHaveLength(6)
      expect(bounds.slice(3)).toEqual(bounds.slice(0, 3))
    }
    await page.screenshot({ path: `/private/tmp/inky-tree-${width}.png` })
    await toolbar.getByRole('button', { name: 'New folder' }).click()
    const folder = tree.getByRole('textbox', { name: 'New folder name' })
    await expect(folder).toBeFocused()
    await folder.fill('../other')
    await folder.press('Enter')
    await expect(tree.getByRole('alert')).toContainText('single')
    expect(workspace.requests.some(request => request.command === 'mkdir')).toBe(false)
    await folder.fill('nested')
    await folder.press('Enter')
    await expect(tree.getByRole('alert')).toContainText('already in use')
    await folder.fill('drafts')
    await folder.press('Enter')
    await expect(item('drafts')).toHaveAttribute('aria-selected', 'true')
    await toolbar.getByRole('button', { name: 'New file' }).click()
    const file = tree.getByRole('textbox', { name: 'New file name' })
    await file.press('Escape')
    await expect(file).toHaveCount(0)
    await toolbar.getByRole('button', { name: 'New file' }).click()
    await file.fill('note.txt')
    await tree.getByRole('button', { name: 'Create file' }).click()
    await expect(item('note.txt')).toBeVisible()
    expect(workspace.files.get(`${root.path}/src/drafts/note.txt`)).toHaveLength(0)
    if (width === 1440) {
      await expect(page.getByRole('tabpanel', { name: 'note.txt' })).toBeVisible()
      await page.evaluate(async () => {
        const path = '/src/state/console.ts'
        const { useConsole } = await import(path)
        useConsole.getState().actions.setTheme('dark')
      })
      const bars = await page.locator('#trk-file-pane .trk-workbench-tabbar, #trk-file-pane .trk-workbench-breadcrumb-bar, .trk-workbench-file-filter, .trk-tree-toolbar')
        .filter({ visible: true })
        .evaluateAll(nodes => nodes.map(node => node.getBoundingClientRect().bottom))
      expect(bars).toHaveLength(4)
      expect(bars.slice(2)).toEqual(bars.slice(0, 2))
      await page.screenshot({ path: '/private/tmp/inky-tree-file-dark.png' })
    }
    await toolbar.getByRole('button', { name: 'Collapse all folders' }).click()
    await expect(item('kraken')).toHaveAttribute('aria-expanded', 'false')
    await item('kraken').click()
    await expect(item('src')).toHaveAttribute('aria-expanded', 'false')
    const refresh = toolbar.getByRole('button', { name: 'Refresh workspace' })
    await expect(refresh).toBeEnabled()
    const position = (await refresh.locator('svg').boundingBox())!
    await page.getByRole('tab', { name: 'Changes', exact: true }).click()
    const changesRefresh = page.getByRole('button', { name: 'Refresh changes' })
    await expect(changesRefresh).toBeEnabled()
    expect(await changesRefresh.locator('svg').boundingBox()).toEqual({
      ...position, x: expect.closeTo(position.x, 1), y: expect.closeTo(position.y, 1),
    })
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(errors).toEqual([])
  })

  test(`lazy folders, filtering, keyboard selection and watch cleanup at ${width}px`, async ({ page, workspace }) => {
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    await page.setViewportSize({ width, height: 900 })
    await page.emulateMedia({ reducedMotion: 'reduce' })
    await page.goto(`/threads/${first}`)
    await expect(page).toHaveTitle('Octomate')
    const toggle = page.locator('[aria-controls="trk-trace-panel"]')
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
    await expect.poll(() => workspace.connections.every(connection => connection.watches.size === 0)).toBe(true)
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
  await expect.poll(() => workspace.connections.every(connection => connection.watches.size === 0)).toBe(true)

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
  await expect(tree).toContainText('This thread has no workspace.')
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

for (const cached of [true, false]) {
  test(`thread switches restore file panes and tree selection with a ${cached ? 'warm' : 'discarded'} directory cache`, async ({ page, workspace }) => {
    await page.setViewportSize({ width: 1440, height: 900 })
    await page.emulateMedia({ reducedMotion: 'reduce' })
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
    await page.goto(`/threads/${first}`)
    await expect(page).toHaveTitle('Octomate')
    await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
    const tree = page.getByRole('tree', { name: 'Workspace files' })
    const tabs = page.getByRole('tablist', { name: 'File tabs' })
    const panel = page.locator('#trk-file-panel')
    const main = tree.getByRole('treeitem', { name: 'main.ts', exact: true })
    await tree.getByRole('treeitem', { name: 'README.md' }).dblclick()
    await expect(panel.getByRole('heading', { name: 'Project notes' })).toBeVisible()
    await tree.getByRole('treeitem', { name: 'src', exact: true }).click()
    await tree.getByRole('treeitem', { name: 'nested', exact: true }).click()
    await main.click()
    await expect(panel).toContainText('export const answer = 42')
    await page.locator(`#trk-sb-panel [data-thread-id="${second}"]`).click()
    await expect(tree).toContainText('This thread has no workspace.')
    await expect(page.locator('#trk-file-pane')).toHaveCount(0)
    await expect(tree).not.toContainText('main.ts')
    await expect.poll(() => workspace.connections.every(connection => !connection.watches.size)).toBe(true)
    if (!cached) await page.evaluate(async id => {
      const path = '/src/lib/queryClient.ts'
      const { queryClient } = await import(path)
      queryClient.removeQueries({ queryKey: ['workspace-tree', id] })
    }, first)
    workspace.files.set(`${root.path}/src/main.ts`, new TextEncoder().encode('export const answer = 1234\n'))
    await page.locator(`#trk-sb-panel [data-thread-id="${first}"]`).click()
    await expect(page).toHaveURL(new RegExp(first + '$'))
    await expect(tabs.getByRole('tab', { name: 'README.md' })).toHaveCSS('font-style', 'normal')
    await expect(tabs.getByRole('tab', { name: 'main.ts' })).toHaveAttribute('aria-selected', 'true')
    await expect(panel).toContainText('export const answer = 1234')
    await expect(tree.getByRole('treeitem', { name: 'deep.ts' })).toBeVisible()
    await expect(main).toHaveAttribute('aria-selected', 'true')
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(errors).toEqual([])
  })
}

test('switching threads cancels a pending preview and discards late file events and bytes', async ({ page, workspace }) => {
  workspace.sharedRoot = true
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
  const tree = page.getByRole('tree', { name: 'Workspace files' })
  const panel = page.locator('#trk-file-panel')
  const path = `${root.path}/src/main.ts`
  await tree.getByRole('treeitem', { name: 'src', exact: true }).click()
  await tree.getByRole('treeitem', { name: 'main.ts' }).click()
  await expect(panel).toContainText('export const answer = 42')
  await expect.poll(() => workspace.connections[0].watches.size).toBe(3)
  const { socket, watches } = workspace.connections[0]
  const old = [...watches.keys()]
  workspace.holds.add(path)
  await page.getByRole('button', { name: 'Refresh file', exact: true }).click()
  await expect.poll(() => workspace.release.length).toBe(1)
  await page.locator(`#trk-sb-panel [data-thread-id="${second}"]`).click()
  await expect(tree.getByRole('treeitem', { name: 'src', exact: true })).toHaveAttribute('aria-expanded', 'false')
  await expect.poll(() => old.some(id => watches.has(id))).toBe(false)
  await expect(panel).toHaveCount(0)
  workspace.holds.clear()
  workspace.files.set(path, new TextEncoder().encode('export const answer = 43\n'))
  workspace.mtimes.set(path, 2)
  await tree.getByRole('treeitem', { name: 'src', exact: true }).click()
  await tree.getByRole('treeitem', { name: 'main.ts' }).click()
  await expect(panel).toContainText('export const answer = 43')
  const reads = () => workspace.requests.filter(request => request.command === 'readFileStream').length
  const count = reads()
  for (const id of old) socket.send(Buffer.from(encodeWorkspaceFrame([204, id], [{ type: 0, resource: { ...root, path } }])))
  workspace.release.shift()!()
  workspace.directories.get(root.path)!.push(['added.ts', 1])
  workspace.change(root.path)
  await expect(tree.getByRole('treeitem', { name: 'added.ts' })).toBeVisible()
  expect(reads()).toBe(count)
  await expect(panel).toContainText('export const answer = 43')
  await page.locator(`#trk-sb-panel [data-thread-id="${first}"]`).click()
  await expect(panel).toContainText('export const answer = 43')
  await expect.poll(() => watches.size).toBe(3)
})

test('focus checks for missed edits and reconnect restores expanded folders and live previews', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
  const tree = page.getByRole('tree', { name: 'Workspace files' })
  const panel = page.locator('#trk-file-panel')
  const path = `${root.path}/src/main.ts`
  await tree.getByRole('treeitem', { name: 'src', exact: true }).click()
  await tree.getByRole('treeitem', { name: 'main.ts' }).click()
  await expect(panel).toContainText('export const answer = 42')
  await expect.poll(() => workspace.connections[0].watches.size).toBe(3)
  workspace.files.set(path, new TextEncoder().encode('export const answer = 43\n'))
  workspace.mtimes.set(path, 2)
  await page.evaluate(() => window.dispatchEvent(new Event('focus')))
  await expect(panel).toContainText('export const answer = 43')
  workspace.connections[0].socket.close({ code: 1011, reason: 'Disconnected' })
  await expect(panel.getByRole('alert')).toContainText('Live file updates stopped')
  await expect(tree.getByRole('alert')).toContainText('Lost connection')
  workspace.files.set(path, new TextEncoder().encode('export const answer = 100\n'))
  workspace.directories.get(`${root.path}/src`)!.push(['added.ts', 1])
  await page.evaluate(() => window.dispatchEvent(new Event('online')))
  await expect(tree.getByRole('treeitem', { name: 'added.ts' })).toBeVisible()
  await expect(panel).toContainText('export const answer = 100')
  await expect(panel.getByRole('alert')).toHaveCount(0)
  await expect.poll(() => workspace.connections.at(-1)!.watches.size).toBe(3)
  workspace.files.delete(path)
  workspace.change(`${root.path}/src`, path, 2)
  await expect(panel.getByRole('alert')).toContainText('File deleted')
})

test('resuming after a lost initial read restores the preview before its first file watch', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
  workspace.holds.add(`${root.path}/README.md`)
  await page.getByRole('treeitem', { name: 'README.md' }).click()
  await expect.poll(() => workspace.release.length).toBe(1)
  workspace.connections[0].socket.close({ code: 1011, reason: 'Disconnected' })
  const panel = page.locator('#trk-file-panel')
  await expect(panel.getByRole('alert')).toContainText('Lost connection')
  workspace.holds.clear()
  await page.evaluate(() => window.dispatchEvent(new Event('online')))
  await expect(panel).toContainText('Project notes')
  await expect.poll(() => workspace.connections.at(-1)!.watches.size).toBe(2)
})

test('refreshing a file restores its failed watch with the explorer hidden', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
  await page.getByRole('treeitem', { name: 'README.md' }).click()
  const panel = page.locator('#trk-file-panel')
  await expect(panel).toContainText('Project notes')
  await page.getByRole('tab', { name: 'Timeline', exact: true }).click()
  const { socket, watches } = workspace.connections[0]
  await expect.poll(() => watches.size).toBe(1)
  socket.send(Buffer.from(encodeWorkspaceFrame([204, [...watches.keys()][0]], 'Workspace watcher failed')))
  await expect(panel.getByRole('alert')).toContainText('Live file updates stopped')
  await page.getByRole('button', { name: 'Refresh file', exact: true }).click()
  await expect.poll(() => watches.size).toBe(1)
  await expect(panel.getByRole('alert')).toHaveCount(0)
  const path = `${root.path}/README.md`
  workspace.files.set(path, new TextEncoder().encode('# Live again'))
  workspace.change(root.path, path)
  await expect(panel).toContainText('Live again')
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
  await page.getByRole('tab', { name: 'Timeline', exact: true }).click()
  await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
  await expect(tree.getByRole('treeitem', { name: 'file-9999.ts', exact: true })).toBeInViewport()
  await tree.press('Enter')
  await expect(page.getByRole('tablist', { name: 'File tabs' }).getByRole('tab', { name: 'file-9999.ts', exact: true })).toBeVisible()
  await page.getByRole('navigation', { name: 'File path' }).getByRole('button', { name: 'file-9999.ts' }).click()
  const picker = page.getByRole('tree', { name: 'Breadcrumb files' })
  await expect(picker.getByRole('treeitem', { name: 'file-9999.ts' })).toBeInViewport()
  expect(await picker.getByRole('treeitem').count()).toBeLessThan(40)
  await picker.press('Escape')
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

test('workspace startup explains missing agents separately from server failures', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  workspace.startupFailure = { code: 4409, reason: 'This thread has no workspace agent.' }
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
  const alert = page.getByRole('tree', { name: 'Workspace files' }).getByRole('alert')
  const refresh = page.getByRole('button', { name: 'Refresh workspace', exact: true })
  await expect(alert).toHaveText('This thread has no workspace agent.')
  workspace.startupFailure = { code: 4410, reason: 'The workspace agent for this thread is unavailable.' }
  await refresh.click()
  await expect(alert).toHaveText('The workspace agent for this thread is unavailable.')
  workspace.startupFailure = { code: 1011, reason: 'Workspace connection failed' }
  await refresh.click()
  await expect(alert).toHaveText('The server couldn’t open this workspace. Select Refresh to try again.')
  delete workspace.startupFailure
  await refresh.click()
  const readme = page.getByRole('treeitem', { name: 'README.md', exact: true })
  await expect(readme).toBeVisible()
  const connection = workspace.connections.at(-1)!
  const [watch] = connection.watches.keys()
  connection.socket.send(Buffer.from(encodeWorkspaceFrame([204, watch], 'Workspace watcher failed')))
  await expect(page.getByRole('tree', { name: 'Workspace files' })).toContainText('Live updates stopped.')
  await expect(readme).toBeVisible()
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
  await expect(page.getByRole('alert')).toHaveText('Lost connection to the workspace. Select Refresh to reconnect.')
  await page.getByRole('button', { name: 'Refresh workspace', exact: true }).click()
  await expect(tree.getByRole('treeitem', { name: 'README.md', exact: true })).toBeVisible()
  const old = workspace.connections.at(-1)!
  await page.evaluate(async id => { const path = '/src/state/console.ts'; const { useConsole } = await import(path); await useConsole.getState().actions.selectThread('trunkline', id) }, second)
  await expect(tree).toContainText('This thread has no workspace.')
  await expect.poll(() => old.watches.size).toBe(0)
  expect(workspace.connections.at(-1)).toBe(old)
  await expect(tree).not.toContainText('kraken')
})

for (const width of [1440, 390]) {
  test(`breadcrumb picker follows the clicked segment and opens siblings at ${width}px`, async ({ page, workspace }) => {
    await page.setViewportSize({ width, height: 900 })
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
    const directory = root.path + '/src'
    workspace.directories.set(directory, [['nested', 2], ['client.py', 1], ['main.ts', 1], ['server.mjs', 1], ['workspace.py', 1]])
    workspace.files.set(directory + '/client.py', new TextEncoder().encode('print(42)'))
    workspace.files.set(directory + '/nested/deep.ts', new TextEncoder().encode('const deep = true'))
    await page.goto(`/threads/${first}`)
    await page.getByRole('link', { name: 'Open file: /volumes/project/src/main.ts:80', exact: true }).click()
    const panel = page.locator('#trk-file-panel')
    await expect(panel).toContainText('export const answer')
    const trail = panel.getByRole('navigation', { name: 'File path' })
    const file = trail.getByRole('button', { name: 'main.ts' })
    const picker = trail.getByRole('tree', { name: 'Breadcrumb files' })
    const tabs = page.getByRole('tablist', { name: 'File tabs' })
    const reads = () => workspace.requests.filter(request => request.command === 'readdir').map(request => request.path)
    expect(reads()).not.toContain(directory)
    await expect(file.locator('[data-file-icon="typescript"]')).toBeVisible()
    const label = file.locator('span')
    const color = await label.evaluate(el => getComputedStyle(el).color)
    await file.hover()
    await expect(file).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)')
    await expect(label).not.toHaveCSS('color', color)
    await file.click()
    await expect(picker.getByRole('treeitem', { name: 'main.ts' })).toHaveAttribute('aria-selected', 'true')
    await expect(picker).toBeFocused()
    await expect(picker.getByRole('treeitem', { name: 'nested' }).locator('.lt-disclose')).toHaveCSS('transform', 'none')
    expect(reads()).not.toContain(directory + '/nested')
    await expect(tabs.getByRole('tab')).toHaveCSS('font-style', 'italic')
    for (const theme of ['light', 'dark']) {
      await page.evaluate(async theme => {
        const path = '/src/state/console.ts'
        const { useConsole } = await import(path)
        useConsole.getState().actions.setTheme(theme)
      }, theme)
      await page.screenshot({ animations: 'disabled', path: `/private/tmp/inky-breadcrumb-${width}-${theme}.png` })
    }
    await picker.press('Escape')
    await expect(picker).toHaveCount(0)
    await expect(file).toBeFocused()
    await trail.getByRole('button', { name: 'src' }).click()
    await expect(picker.getByRole('treeitem', { name: 'src' })).toHaveAttribute('aria-selected', 'true')
    await expect(picker.getByRole('treeitem', { name: 'README.md' })).toBeVisible()
    await panel.getByRole('region', { name: 'main.ts source' }).click()
    await expect(picker).toHaveCount(0)
    await file.click()
    await expect(picker.getByRole('treeitem', { name: 'main.ts' })).toBeVisible()
    await picker.press('ArrowUp')
    await picker.press('Enter')
    await expect(panel).toContainText('print(42)')
    await expect(tabs.getByRole('tab')).toHaveCount(1)
    await trail.getByRole('button', { name: 'client.py' }).click()
    await picker.getByRole('treeitem', { name: 'nested' }).click()
    await picker.getByRole('treeitem', { name: 'deep.ts' }).click()
    await expect(panel).toContainText('const deep = true')
    await expect(tabs.getByRole('tab')).toHaveCount(1)
    await expect(trail.locator('button[aria-haspopup=tree]')).toHaveCount(3)
    await expect(picker).toHaveCount(0)
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(errors).toEqual([])
  })
}

for (const width of [1440, 390]) {
  test(`foldable sidebar outline navigates JSON and follows the active file at ${width}px`, async ({ page, workspace }) => {
    await page.setViewportSize({ width, height: 900 })
    await page.emulateMedia({ reducedMotion: 'reduce', colorScheme: width === 390 ? 'light' : 'dark' })
    const path = root.path + '/tsconfig.json'
    workspace.directories.get(root.path)!.push(['tsconfig.json', 1])
    workspace.files.set(path, Buffer.from(JSON.stringify({
      compilerOptions: { target: 'es2023', lib: ['es2023'], module: 'esnext', typeRoots: ['./node_modules/@types'],
        types: ['node'], strict: true, erasableSyntaxOnly: true, noEmit: true },
      include: ['src/**/*.ts'],
    }, null, 2)))
    await page.goto(`/threads/${first}`)
    const toggle = page.locator('[aria-controls="trk-trace-panel"]')
    if (await toggle.getAttribute('aria-expanded') === 'false') await toggle.click()
    await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
    const files = page.getByRole('tree', { name: 'Workspace files' })
    await files.getByRole('treeitem', { name: 'tsconfig.json' }).click()
    const section = page.getByRole('region', { name: 'Outline', exact: true })
    const tree = section.getByRole('tree')
    const heading = section.getByRole('button', { name: 'Outline', exact: true })
    const options = tree.getByRole('treeitem', { name: 'compilerOptions' })
    const target = tree.getByRole('treeitem', { name: 'target' })
    await expect(options).toHaveAttribute('aria-expanded', 'true')
    await expect(target).toContainText('es2023')
    await expect(target).toHaveAttribute('aria-level', '2')
    await expect(tree.getByRole('treeitem', { name: '0' }).first()).toHaveAttribute('aria-level', '3')
    const upper = (await files.boundingBox())!
    const lower = (await section.boundingBox())!
    expect(Math.abs(upper.height - 2 * lower.height)).toBeLessThan(3)
    expect(Math.abs(upper.y + upper.height - lower.y)).toBeLessThan(2)
    await page.screenshot({ path: `/private/tmp/inky-outline-${width}.png` })
    const resize = section.getByRole('separator', { name: 'Resize Outline' })
    const idle = await resize.evaluate(el => getComputedStyle(el).backgroundColor)
    expect(await resize.evaluate(el => parseFloat(getComputedStyle(el).height))).toBeCloseTo(1, 1)
    expect((await resize.boundingBox())!.width).toBeCloseTo(lower.width, 0)
    await resize.hover()
    await expect(resize).not.toHaveCSS('background-color', idle)
    await page.mouse.down()
    await page.mouse.move(lower.x + lower.width / 2, lower.y - 100, { steps: 6 })
    await page.mouse.up()
    const adjusted = (await section.boundingBox())!.height
    expect(Math.abs(adjusted - lower.height - 100)).toBeLessThan(3)
    await heading.hover()
    await expect(resize).toHaveCSS('background-color', idle)
    await heading.click()
    await expect(tree).toBeHidden()
    await expect(resize).toHaveCount(0)
    expect((await files.boundingBox())!.height).toBeGreaterThan(upper.height + lower.height - 35)
    await heading.click()
    expect((await section.boundingBox())!.height).toBeCloseTo(adjusted, 0)
    await resize.press('ArrowDown')
    expect((await section.boundingBox())!.height).toBeLessThan(adjusted)
    await resize.dblclick()
    expect((await section.boundingBox())!.height).toBeCloseTo(lower.height, 0)
    await section.getByRole('button', { name: 'Collapse all symbols' }).click()
    await heading.click()
    await heading.click()
    await expect(target).toHaveCount(0)
    await tree.press('Home')
    await tree.press('ArrowRight')
    await expect(target).toBeVisible()
    await tree.press('ArrowLeft')
    await expect(options).toHaveAttribute('aria-expanded', 'false')
    await section.getByRole('button', { name: 'Expand all symbols' }).click()
    await target.click()
    const panel = page.locator('#trk-file-panel')
    await expect(panel.getByRole('region', { name: 'tsconfig.json source' })).toBeFocused()
    await expect(panel).toContainText('Ln 3')
    await expect(panel.getByRole('button', { name: 'Document outline: string target' })).toBeAttached()
    if (width === 390) await toggle.click()
    await expect(target).toHaveAttribute('aria-selected', 'true')
    await files.getByRole('treeitem', { name: 'README.md' }).click()
    await expect(section).toHaveCount(0)
    expect(workspace.requests.filter(request => request.command === 'readFileStream' && request.path === path)).toHaveLength(1)
  })

  test(`document symbols follow the source and jump within the same preview at ${width}px`, async ({ page, workspace }) => {
    await page.setViewportSize({ width, height: 900 })
    await page.emulateMedia({ reducedMotion: 'reduce', colorScheme: width === 390 ? 'dark' : 'light' })
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
    const path = root.path + '/src/main.ts'
    workspace.files.set(path, Buffer.from('export interface Config { id: string }\n' + '\n'.repeat(77)
      + 'export class Client {\n  async connect() {\n    return true\n  }\n  close() {}\n}\n'
      + '\n'.repeat(330) + 'function disconnect() {}\n' + '// more code\n'.repeat(6000) + 'function last() {}'))
    await page.goto(`/threads/${first}`)
    await expect(page).toHaveTitle('Octomate')
    await page.getByRole('link', { name: 'Open file: /volumes/project/src/main.ts:80', exact: true }).click()
    const panel = page.locator('#trk-file-panel')
    const source = panel.getByRole('region', { name: 'main.ts source' })
    const method = panel.getByRole('button', { name: 'Document outline: method connect' })
    const filter = panel.getByRole('combobox', { name: 'Filter symbols' })
    await expect(panel.getByRole('button', { name: 'Document outline: class Client' })).toBeAttached()
    if (width === 1440) {
      const symbols = page.getByRole('tree', { name: 'Document symbols' })
      await expect(symbols.getByRole('treeitem', { name: 'connect', exact: true })).toHaveAttribute('aria-selected', 'true')
      await expect(symbols.getByRole('treeitem', { name: 'last' })).toHaveCount(0)
      const config = symbols.getByRole('treeitem', { name: 'Config' })
      await config.click()
      await expect(config).toHaveAttribute('aria-selected', 'true')
      await expect(panel.getByRole('button', { name: 'Document outline: interface Config' })).toBeVisible()
      await symbols.getByRole('treeitem', { name: 'connect', exact: true }).click()
    }
    await method.click()
    await expect(filter).toBeFocused()
    await expect(panel.getByRole('option', { selected: true })).toHaveText(/connect/)
    await expect(panel).toContainText('Outline through line')
    await page.screenshot({ path: `/private/tmp/inky-symbols-${width}.png` })
    await filter.press('Escape')
    await expect(method).toBeFocused()
    await method.click()
    await filter.fill('connect')
    await filter.press('ArrowDown')
    await filter.press('Enter')
    await expect(source).toBeFocused()
    await expect(source).toContainText('function disconnect')
    await expect(panel).toContainText('Ln 415')
    await expect(panel.getByRole('button', { name: 'Document outline: function disconnect' })).toBeVisible()
    expect(workspace.requests.filter(request => request.command === 'readFileStream')).toHaveLength(1)
    await source.press('End')
    await expect(panel).not.toContainText('+ lines')
    await panel.getByRole('button', { name: /^Document outline/ }).first().click()
    await panel.getByRole('option', { name: /function last/ }).click()
    await expect(source).toContainText('function last')
    await expect(panel.getByRole('button', { name: 'Document outline: function last' })).toBeVisible()
    workspace.files.set(path, Buffer.from('export function updated() {}'))
    workspace.change(root.path + '/src', path)
    await expect(source).toContainText('function updated')
    await expect(panel.getByRole('button', { name: 'Document outline: function updated' })).toBeVisible()
    if (width === 1440) await expect(page.getByRole('tree', { name: 'Document symbols' }).getByRole('treeitem', { name: 'updated' })).toBeVisible()
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(errors).toEqual([])
  })

  test(`tree files and agent links share text and Markdown previews at ${width}px`, async ({ page, workspace }) => {
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
    workspace.files.set(`${root.path}/src/main.ts`, new TextEncoder().encode(Array.from({ length: 120 }, (_, index) => `export const value${index} = "line ${index + 1}"`).join('\n')))
    await page.setViewportSize({ width, height: 900 })
    await page.emulateMedia({ reducedMotion: 'reduce' })
    await page.addInitScript(() => { Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: async (text: string) => { document.documentElement.dataset.copied = text } } }) })
    await page.goto(`/threads/${first}`)
    await expect(page).toHaveTitle('Octomate')
    await page.getByRole('link', { name: 'Open file: /volumes/project/src/main.ts:80', exact: true }).click()
    const panel = page.locator('#trk-file-panel')
    const source = panel.getByRole('region', { name: 'main.ts source' })
    await expect(source.locator('.hljs-keyword').first()).toHaveText('export')
    await expect(panel).toContainText('Ln 80')
    await expect.poll(() => source.evaluate(element => element.scrollTop)).toBeGreaterThan(1000)
    if (width === 1440) {
      const project = page.locator('#trk-projstrip')
      const breadcrumb = panel.locator('.trk-workbench-breadcrumb-bar')
      const { y, height } = (await project.boundingBox())!
      expect(await breadcrumb.boundingBox()).toMatchObject({ y, height })
      await expect(breadcrumb).toHaveCSS('background-color', await project.evaluate(el => getComputedStyle(el).backgroundColor))
    }
    const refresh = panel.getByRole('button', { name: 'Refresh file', exact: true })
    expect(await refresh.locator('svg').evaluate(el => parseFloat(getComputedStyle(el).width))).toBeCloseTo(12, 2)
    for (const name of ['Copy file path', 'Download file', 'Refresh file']) {
      const button = panel.getByRole('button', { name, exact: true })
      await button.hover()
      await expect(button).not.toHaveAttribute('title')
      expect(await button.evaluate(el => getComputedStyle(el, '::after').content)).toBe('none')
    }
    await panel.getByRole('button', { name: 'Copy file path', exact: true }).click()
    await expect.poll(() => page.evaluate(() => document.documentElement.dataset.copied)).toBe('/volumes/project/src/main.ts')
    await expect(page.getByRole('tablist', { name: 'File tabs' }).getByRole('tab', { name: 'main.ts', exact: true })).toHaveCSS('font-style', 'normal')
    workspace.files.set(`${root.path}/src/main.ts`, new TextEncoder().encode('export const refreshed = true\nexport default refreshed'))
    await refresh.click()
    await expect(source).toContainText('refreshed')
    const toggle = page.locator('[aria-controls="trk-trace-panel"]')
    if (await toggle.getAttribute('aria-expanded') === 'false') await toggle.click()
    await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
    await page.getByRole('treeitem', { name: 'README.md', exact: true }).click()
    if (width === 390) await toggle.click()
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
      await expect(page.locator('main:has(#trk-chathead)')).toHaveCSS('background-image', 'none')
      for (const bar of await page.locator('#trk-chathead, .trk-workbench-tabbar, .trk-workbench-breadcrumb-bar').all()) {
        await expect(bar).toHaveCSS('background-image', 'none')
      }
      await expect(panel).toHaveCSS('background-image', /radial-gradient/)
      await expect(page.locator('#trk-file-pane')).toHaveCSS('background-color', await page.locator('.trk-workbench-thread').evaluate(el => getComputedStyle(el).backgroundColor))
      await expect(page.locator('#trk-thread-pane')).toHaveCSS('background-image', await panel.evaluate(el => getComputedStyle(el).backgroundImage))
      if (width === 1440) {
        const { y, height } = (await page.locator('#trk-sidebar-workspace .trk-workbench-sidebar-footer').boundingBox())!
        expect(await panel.locator('.trk-workbench-file-footer').boundingBox()).toMatchObject({ y, height })
      }
      await page.screenshot({ path: `/private/tmp/inky-file-preview-${width}-${theme}.png` })
    }
    await page.locator('#trk-file-pane').getByRole('button', { name: 'Close file pane', exact: true }).click()
    await page.getByRole('link', { name: 'Open file: /volumes/project/missing.ts', exact: true }).click()
    await expect(page.getByRole('tooltip')).toContainText('This file can’t be opened here yet. Ask the agent to show its contents or check the path.')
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
    const toggle = page.locator('[aria-controls="trk-trace-panel"]')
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
    if (width === 390) await toggle.click()
    await expect(panel.getByRole('heading', { name: 'Project notes' })).toBeVisible()
    await panel.getByRole('button', { name: 'Open file: src/nested/', exact: true }).click()
    await expect(nested).toHaveAttribute('aria-expanded', 'true')
    await expect(nested).toHaveAttribute('aria-selected', 'true')
    await expect(tabs.getByRole('tab')).toHaveCount(1)
    await expect(tabs.getByRole('tab', { name: 'README.md', exact: true })).toBeVisible()
    await expect(panel.getByRole('alert')).toHaveCount(0)

    await tree.getByRole('treeitem', { name: 'src', exact: true }).click()
    await page.getByRole('textbox', { name: 'Filter loaded files' }).fill('absent')
    if (width === 390) await toggle.click()
    await page.locator('#trk-file-pane').getByRole('button', { name: 'Close file pane', exact: true }).click()
    await page.getByRole('link', { name: 'Open file: /volumes/project/src/nested', exact: true }).click()
    await expect(page.getByRole('textbox', { name: 'Filter loaded files' })).toHaveValue('')
    await expect(nested).toHaveAttribute('aria-expanded', 'true')
    await expect(nested).toHaveAttribute('aria-selected', 'true')
    await expect(page.locator('#trk-file-pane')).toHaveCount(0)
    await tree.getByRole('treeitem', { name: 'kraken', exact: true }).click()
    if (width === 390) await toggle.click()
    await page.getByRole('link', { name: 'Open file: /volumes/project/', exact: true }).click()
    await expect(tree.getByRole('treeitem', { name: 'kraken', exact: true })).toHaveAttribute('aria-expanded', 'true')
    await expect(tree.getByRole('treeitem', { name: 'kraken', exact: true })).toHaveAttribute('aria-selected', 'true')
    await tree.getByRole('treeitem', { name: 'README.md', exact: true }).click()
    if (width === 390) await toggle.click()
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

test('workspace media opens inline and updates from watches', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.emulateMedia({ reducedMotion: 'reduce' })
  const entries = new Map([
    ['pixel.png', Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNwmHAAAAKkAZGL4t77AAAAAElFTkSuQmCC', 'base64')],
    ['paper.pdf', pdfFixture()],
    ['bad.mp4', Buffer.from('invalid video')],
    ['bad.wav', Buffer.from('invalid audio')],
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
})

test('workspace HTML fills the tab and keeps its own styles in the sandbox', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  workspace.directories.set(root.path, [['index.html', 1]])
  workspace.files.set(root.path + '/index.html', Buffer.from(`<!doctype html><html lang="en">
    <head><style>body { margin: 3rem; background: #eef6ff; color: #17365d }</style></head>
    <body><h1>Live HTML</h1><button onclick="this.textContent='Clicked'">Try</button>
    <script>window.parent.document.title = "changed"</script></body></html>`))
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
  await page.getByRole('treeitem', { name: 'index.html' }).click()
  const panel = page.locator('#trk-file-panel')
  const inner = panel.frameLocator('iframe').frameLocator('iframe')
  await expect(inner.getByRole('heading', { name: 'Live HTML' })).toBeVisible()
  await expect(panel.locator('.trk-artifact-stage')).toHaveAttribute('aria-busy', 'false')
  for (const theme of ['light', 'dark'] as const) {
    await page.evaluate(async theme => {
      const path = '/src/state/console.ts'
      const { useConsole } = await import(path)
      useConsole.getState().actions.setTheme(theme)
    }, theme)
    expect(await page.locator('html').getAttribute('data-theme')).toBe(theme === 'dark' ? 'dark' : null)
    await expect(inner.locator('html')).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)')
    await expect(inner.locator('body')).toHaveCSS('background-color', 'rgb(238, 246, 255)')
    await expect(inner.getByRole('heading')).toHaveCSS('font-size', '32px')
  }
  const viewport = (await panel.locator('.trk-file-preview-body').boundingBox())!
  expect((await panel.locator('iframe').boundingBox())!.height).toBeCloseTo(viewport.height, 0)
  await inner.getByRole('button', { name: 'Try' }).click()
  await expect(inner.getByRole('button', { name: 'Clicked' })).toBeVisible()
  await expect(page).toHaveTitle('Octomate')
  await panel.getByRole('button', { name: 'Source', exact: true }).click()
  await expect(panel.locator('code')).toContainText('<h1>Live HTML</h1>')
  await expect(panel.locator('iframe')).toHaveCount(0)
})

test('workspace HTML opens in an isolated, reloadable browser tab', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  const name = 'Report #1 & 2.html'
  const path = `${root.path}/${name}`
  workspace.directories.set(root.path, [[name, 1]])
  workspace.files.set(path, Buffer.from('<h1>First version</h1>'))
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
  await page.getByRole('treeitem', { name, exact: true }).click()
  const open = page.getByRole('link', { name: 'Open HTML preview in new tab' })
  const pending = page.waitForEvent('popup')
  await open.click()
  const tab = await pending
  await expect(tab).toHaveURL(`/threads/${first}/workspace/preview#${new URLSearchParams({ path })}`)
  const preview = tab.frameLocator('iframe').frameLocator('iframe')
  await expect(preview.getByRole('heading')).toHaveText('First version')
  await expect(tab).toHaveTitle(name)
  expect(await tab.evaluate(() => window.opener)).toBeNull()
  await expect(tab.locator('.trk-artifact-frame')).toHaveCSS('height', `${tab.viewportSize()!.height}px`)
  workspace.files.set(path, Buffer.from('<h1>Second version</h1>'))
  await tab.reload()
  await expect(preview.getByRole('heading')).toHaveText('Second version')
  workspace.files.delete(path)
  await tab.reload()
  await expect(tab.getByRole('alert')).toContainText('Missing file')
  await expect(tab.locator('iframe')).toHaveCount(0)
  await tab.close()
  await expect(open).toBeVisible()
})

test('Outline remembers folding across reloads independently for each account', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  workspace.files.set(root.path + '/src/main.ts', Buffer.from('export function greet() {}'))
  const heading = page.getByRole('button', { name: 'Outline', exact: true })
  await page.goto(`/threads/${first}`)
  const source = page.getByRole('link', { name: 'Open file: /volumes/project/src/main.ts:80', exact: true })
  await source.click()
  await expect(heading).toHaveAttribute('aria-expanded', 'true')
  await heading.click()
  await page.reload()
  await source.click()
  await expect(heading).toHaveAttribute('aria-expanded', 'false')
  await page.route('**/api/auth/me', route => route.fulfill({ json: { id: 'other', username: 'other', name: 'Other' } }))
  await page.reload()
  await source.click()
  await expect(heading).toHaveAttribute('aria-expanded', 'true')
  await page.unroute('**/api/auth/me')
  await page.reload()
  await source.click()
  await expect(heading).toHaveAttribute('aria-expanded', 'false')
  await heading.click()
  await page.reload()
  await source.click()
  await expect(heading).toHaveAttribute('aria-expanded', 'true')
})

test('Python outline follows clicks and keeps long lists keyboard accessible', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.emulateMedia({ reducedMotion: 'reduce' })
  workspace.directories.set(root.path, [['client.py', 1]])
  workspace.files.set(root.path + '/client.py', Buffer.from(['# client', 'class Client:', '    def refresh(self): pass',
    ...Array.from({ length: 400 }, (_, i) => `def task_${i}(): pass`)].join('\n')))
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
  await page.getByRole('treeitem', { name: 'client.py' }).click()
  const panel = page.locator('#trk-file-panel')
  await panel.locator('code').getByText('refresh', { exact: true }).click()
  await panel.getByRole('button', { name: 'Document outline: method refresh' }).click()
  const filter = panel.getByRole('combobox', { name: 'Filter symbols' })
  expect(await panel.getByRole('option').count()).toBeLessThan(20)
  await filter.press('ArrowUp')
  await filter.press('ArrowUp')
  await expect(panel.getByRole('option', { selected: true })).toHaveText(/task_399/)
  await filter.press('Enter')
  await expect(panel).toContainText('Ln 403')
  await expect(panel.getByRole('button', { name: 'Document outline: function task_399' })).toBeVisible()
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
  await expect(panel.getByRole('button', { name: /^Document outline/ })).toHaveCount(0)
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

test('Dockerfile previews accept metadata before and after path copying was added', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  workspace.includeWorkspacePath = false
  workspace.directories.set(root.path, [['octomate', 2]])
  workspace.directories.set(root.path + '/octomate', [['Dockerfile', 1]])
  const path = root.path + '/octomate/Dockerfile'
  const dockerfile = await readFile(new URL('../../../Dockerfile', import.meta.url))
  workspace.files.set(path, dockerfile)
  await page.goto(`/threads/${first}`)
  await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
  await page.getByRole('treeitem', { name: 'octomate' }).click()
  await page.getByRole('treeitem', { name: 'Dockerfile' }).click()
  const panel = page.locator('#trk-file-panel')
  const source = panel.getByRole('region', { name: 'Dockerfile source' })
  await expect(source.locator('code')).toHaveText(dockerfile.toString())
  await expect(panel.getByRole('button', { name: 'Copy file path' })).toHaveCount(0)
  workspace.includeWorkspacePath = true
  await panel.getByRole('button', { name: 'Refresh file' }).click()
  await expect(panel.getByRole('button', { name: 'Copy file path' })).toBeVisible()
  await expect(source.locator('code')).toHaveText(dockerfile.toString())
})

for (const width of [1440, 390]) {
  test(`file errors stay anchored when details open at ${width}px`, async ({ page, workspace }) => {
    await page.setViewportSize({ width, height: 900 })
    workspace.directories.set(root.path, [['.env', 1]])
    workspace.failures.set(`${root.path}/.env`, 'NoPermissions')
    await page.goto(`/threads/${first}`)
    const toggle = page.locator('[aria-controls="trk-trace-panel"]')
    if (await toggle.getAttribute('aria-expanded') === 'false') await toggle.click()
    await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
    await page.getByRole('treeitem', { name: '.env' }).click()
    if (width === 390) await toggle.click()
    const panel = page.locator('#trk-file-panel')
    const message = panel.getByRole('alert')
    const toggleDetails = panel.locator('summary')
    await expect(message).toContainText('access was denied')
    const before = [(await message.boundingBox())!, (await toggleDetails.boundingBox())!]
    expect(before[1].x).toBeCloseTo(before[0].x, 0)
    expect(before[1].y).toBeGreaterThan(before[0].y + before[0].height)
    await toggleDetails.click()
    const details = panel.locator('.trk-workbench-file-error')
    await expect(details.locator('dd')).toHaveText(['NoPermissions', `${root.path}/.env`, first])
    expect((await details.boundingBox())!.x).toBeCloseTo(before[0].x, 0)
    expect(await details.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
    await page.screenshot({ animations: 'disabled', path: `/private/tmp/inky-file-error-${width}.png` })
    expect([await message.boundingBox(), await toggleDetails.boundingBox()]).toEqual(before)
    expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
    await toggleDetails.press('Enter')
    await expect(details).toBeHidden()
    expect([await message.boundingBox(), await toggleDetails.boundingBox()]).toEqual(before)
  })
}

test('file previews cancel closed reads and reject binary and oversized contents', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto(`/threads/${first}`)
  workspace.holds.add(`${root.path}/src/main.ts`)
  await page.getByRole('link', { name: 'Open file: /volumes/project/src/main.ts:80', exact: true }).click()
  await expect.poll(() => workspace.release.length).toBe(1)
  await page.getByRole('button', { name: 'Close main.ts', exact: true }).click()
  await expect.poll(() => workspace.connections.every(connection => connection.watches.size === 0)).toBe(true)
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
  await readme.dragTo(left, { targetPosition: { x: 5, y: 12 } })
  await expect(right).toHaveCount(0)
  const panes = page.locator('.trk-workbench-panes')
  const bounds = (await panes.boundingBox())!
  await left.getByRole('tab', { name: 'README.md' }).dragTo(panes, { targetPosition: { x: bounds.width - 40, y: 120 } })
  await expect(page.locator('#trk-file-panel')).toContainText('Project notes')
  await expect(page.locator('#trk-thread-pane')).toBeVisible()
  await readme.press('Delete')
  await expect(left.getByRole('tab')).toBeFocused()
  await expect.poll(() => workspace.connections.every(connection => connection.watches.size === 0)).toBe(true)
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
  await tree.getByRole('treeitem', { name: 'main.ts', exact: true }).click()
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
  await expect(panel.getByRole('alert')).toContainText('Live file updates stopped')
  await page.getByRole('button', { name: 'Close README.md', exact: true }).click()
  await expect.poll(() => workspace.connections.every(connection => connection.watches.size === 0)).toBe(true)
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
  expect(workspace.connections.length).toBe(1)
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

test('review comments survive a refused send, replay from history and flag changed code', async ({ page, workspace }) => {
  const path = root.path + '/src/main.ts'
  workspace.files.set(path, new TextEncoder().encode('one\ntwo\nthree'))
  const posts: DirectiveBody[] = []
  await page.route('**/threads/first-key/messages', route => {
    posts.push(route.request().postDataJSON())
    return posts.length === 1 ? route.fulfill({ status: 409, json: { detail: 'Already running' } }) : route.fulfill({ status: 202 })
  })
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto('/threads/' + first)
  const draft = page.getByRole('textbox', { name: 'Directive' })
  await draft.fill('Please fix both')
  await page.getByRole('link', { name: /Open file: .*main.ts:80/ }).click()
  const button = (name: string) => page.getByRole('button', { name, exact: true })
  await button('Comment on line 1').click()
  const inline = page.locator('.trk-workbench-source [data-source-end="1"] + .trk-review-editor')
  await expect(inline.getByRole('textbox')).toBeFocused()
  await inline.getByRole('textbox').fill('First line')
  await button('Comment on line 2').click({ modifiers: ['Shift'] })
  await expect(page.locator('[data-source-end="2"] + .trk-review-editor textarea')).toHaveValue('First line')
  await page.getByRole('textbox', { name: 'Review comment' }).press('Escape')
  await expect(page.locator('.trk-review-editor')).toHaveCount(0)
  await button('Comment on line 1').click()
  await button('Comment on line 2').click({ modifiers: ['Shift'] })
  await button('Add to composer').click()
  await expect(page.locator('[data-source-end="2"] + .trk-review-attached')).toContainText('L01–L02')
  await expect(button('Review line 1')).toHaveAttribute('data-marked', 'true')
  await button('Comment on file').click()
  await page.getByRole('textbox', { name: 'Review comment' }).fill('Temporary')
  await button('Add to composer').click()
  await button('Remove src/main.ts · file').click()
  await page.getByRole('tab', { name: 'Changes', exact: true }).click()
  await button('staged · Modified · src/main.ts').click()
  await button('Comment on old line 2').click()
  const editor = page.locator('[data-line="delete"] + .trk-review-editor')
  await expect(editor).toContainText('L02 · old')
  await editor.getByRole('textbox').fill('Why?')
  await editor.getByRole('textbox').press('Shift+Enter')
  await expect(editor.getByRole('textbox')).toHaveValue('Why?\n')
  await editor.getByRole('textbox').press('Enter')
  const attached = page.locator('[data-line="delete"] + .trk-review-attached')
  await expect(attached).toContainText('Why?')
  const queue = page.locator('.trk-composer .trk-review-notes')
  await expect(queue.getByText('Edit')).toHaveCount(0)
  await expect(queue.locator('details')).toHaveCount(0)
  await attached.getByRole('button', { name: 'Edit', exact: true }).click()
  await expect(editor.getByRole('textbox')).toHaveValue('Why?')
  await expect(editor.getByRole('textbox')).toBeFocused()
  await editor.getByRole('textbox').fill('Keep the original')
  await button('Update note').click()
  await expect(attached).toContainText('Keep the original')
  const chips = queue.locator(':scope > div')
  await expect(chips).toHaveText(['main.ts:1–2', 'main.ts:2'])
  const reference = queue.getByRole('button', { name: 'src/main.ts:2 · staged old', exact: true })
  await expect(reference).toHaveAttribute('title', /src\/main.ts\nKeep the original/)
  const [source, diff] = await chips.evaluateAll(items => items.map(item => item.getBoundingClientRect().toJSON()))
  expect(diff.y).toBe(source.y)
  expect(diff.height).toBeLessThanOrEqual(24)
  expect(posts).toHaveLength(0)
  await page.getByRole('link', { name: /Open file: .*main.ts:80/ }).hover()
  await button('More message actions').click()
  await button('Quote message').click()
  await button('Send ↵').click()
  await expect(page.getByText(/Already running/).first()).toBeVisible()
  await expect(page.locator('.trk-composer-quote')).toContainText('Review source')
  await expect(draft).toHaveValue('Please fix both')
  await expect(reference).toHaveAttribute('title', /Keep the original/)
  await expect(page.locator('.trk-user-message .trk-review-notes')).toHaveCount(0)
  await draft.press('Enter')
  await expect(queue).toHaveCount(0)
  await expect(draft).toHaveValue('')
  expect(posts).toHaveLength(2)
  expect(posts[0].text).toBe(posts[1].text)
  expect(posts[1].text).toBe('Please fix both')
  expect(posts[1].reply).toEqual(posts[0].reply)
  expect(posts[1].reply).toMatchObject({ id: '01a25e57-b53f-7d30-90fe-3e188beae5c0', content: expect.stringContaining('Review source') })
  expect(posts[0].reviews).toEqual(posts[1].reviews)
  expect(posts[1].reviews).toMatchObject([
    { source: 'file', workspacePath: '/volumes/project/src/main.ts', range: { start: 1, end: 2, excerpt: 'one\ntwo' } },
    { source: 'git', git: { scope: 'staged' }, range: { side: 'old', start: 2, excerpt: '  const answer = 40' }, comment: 'Keep the original' },
  ])
  const timestamp = '2026-12-11T02:00:00Z'
  workspace.history = [
    { kind: 'message', id: 'review', thread_id: first, happened_at: timestamp, created_at: timestamp, direction: 'inbound',
      actor_kind: 'human', sender: null, reply_id: posts[1].reply!.id, message_text: posts[1].text,
      segments: [{ type: 'reply', data: posts[1].reply }, ...posts[1].reviews!.map(data => ({ type: 'review', data })),
        { type: 'text', data: { text: posts[1].text } }] },
  ]
  workspace.files.set(path, new TextEncoder().encode('new\ntwo\nthree'))
  await page.reload()
  const sent = page.locator('.trk-user-message .trk-review-notes')
  await expect(page.locator('.trk-user-message .trk-reply-text')).toContainText('Review source')
  await expect(sent.locator(':scope > div')).toHaveText(['main.ts:1–2', 'main.ts:2'])
  await expect(sent.locator('button')).toHaveCount(2)
  await expect(sent.getByText('main.ts:2', { exact: true })).toHaveAttribute('title', /Keep the original/)
  await button('src/main.ts:1–2 · file').click()
  await expect(page.locator('.trk-review-editor')).toContainText('Changed since review')
  await expect(page.locator('.trk-review-editor pre')).toHaveText('one\ntwo')
  await expect(page.locator('.trk-review-line[data-selected]')).toHaveCount(0)
  await button('src/main.ts:2 · staged old').click()
  await expect(button('Review old line 2')).toHaveAttribute('data-selected', 'true')
  await expect(page.locator('.trk-review-editor')).toContainText('Keep the original')
  await expect(page.locator('.trk-review-patch .trk-review-attached')).toHaveCount(0)
  await button('Cancel').click()
  await expect(attached).toContainText('Keep the original')
  await expect(attached.getByRole('button', { name: 'Edit', exact: true })).toHaveCount(0)
  await button('Review old line 2').click()
  workspace.clean = true
  await button('Refresh diff').click()
  await expect(page.locator('.trk-review-editor')).toContainText('Reviewed version unavailable')
  await expect(page.locator('.trk-review-editor pre')).toHaveText('  const answer = 40')
  await page.evaluate(async () => {
    const store = '/src/state/console.ts'
    const { useConsole } = await import(store)
    useConsole.setState({ detail: { ...useConsole.getState().detail, sendKey: undefined } })
  })
  await button('src/main.ts:1–2 · file').click()
  await expect(page.locator('.trk-workbench-source code')).toContainText('new')
  await expect(button('Comment on file')).toHaveCount(0)
  await expect(button('Comment on line 1')).toHaveCount(0)
})

test('an earlier Agent patch can be quoted, reopened and sent without extra instructions', async ({ page, workspace }) => {
  const posts: DirectiveBody[] = []
  await page.route('**/threads/first-key/messages', route => {
    posts.push(route.request().postDataJSON())
    return route.fulfill({ status: 202 })
  })
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto('/threads/' + first)
  await page.getByRole('tab', { name: 'Changes', exact: true }).click()
  await expect(page.getByText('config.ts')).toBeVisible()
  await page.evaluate(async () => {
    const path = '/src/state/console.ts'
    const { useConsole } = await import(path)
    useConsole.setState({ live: ['original', 'revised'].map((version, index) => ({
      kind: 'tool', uid: version, name: 'Edit', icon: 'file-diff', agentId: 'codex', status: 'done',
      action: { kind: 'edit', target: 'main.ts' }, detail: { type: 'plain', args: 'main.ts', res: 'Done' },
      edit: { id: version, time: 1797092427437 + index * 60000, files: [
        { kind: 'add', path: '/volumes/project/src/main.ts', diff: version + '\nsecond\n' },
      ] },
    })) })
  })
  await page.getByRole('button', { name: /Agent activity 2/i }).click()
  const revisions = page.getByRole('button', { name: 'Added · main.ts' })
  await revisions.last().click()
  await page.getByRole('button', { name: 'Comment on new line 1' }).click()
  await page.getByRole('button', { name: 'Comment on new line 2' }).click({ modifiers: ['Shift'] })
  await expect(page.locator('.trk-review-editor')).toContainText('L01–L02 · new')
  await page.getByRole('button', { name: 'Cancel', exact: true }).click()
  await page.getByRole('button', { name: 'Comment on new line 2' }).dragTo(
    page.getByRole('button', { name: 'Comment on new line 1' }))
  await expect(page.locator('.trk-review-editor')).toContainText('L01–L02 · new')
  await page.getByRole('button', { name: 'Add to composer' }).click()
  await page.getByRole('button', { name: /Close main.ts ·/ }).click()
  await revisions.first().click()
  await expect(page.locator('.trk-review-patch')).toContainText('revised')
  await page.locator('.trk-composer .trk-review-note-head button').first().click()
  await expect(page.locator('.trk-review-patch')).toContainText('original')
  await expect(page.locator('[data-line="add"] + .trk-review-editor')).toContainText('L01–L02 · new')
  await expect(page.locator('.trk-review-patch [data-selected]')).toHaveCount(2)
  await page.getByRole('button', { name: 'Send ↵' }).click()
  await expect.poll(() => posts.length).toBe(1)
  expect(posts[0].text).toBe('')
  expect(posts[0].reviews).toMatchObject([
    { source: 'agent', revision: 'original', comment: '', range: { start: 1, end: 2, excerpt: 'original\nsecond' } },
  ])
  expect(workspace.requests.some(item => item.command === 'diff')).toBe(false)
})

test('narrow review returns to the composer and keeps notes from multiple files', async ({ page, workspace }) => {
  workspace.files.set(root.path + '/src/main.ts', new TextEncoder().encode('first\nsecond'))
  await page.setViewportSize({ width: 390, height: 850 })
  await page.goto('/threads/' + first)
  const button = (name: string) => page.getByRole('button', { name, exact: true })
  await page.getByRole('link', { name: /Open file: .*main.ts:80/ }).click()
  await button('Comment on line 1').click()
  await button('Extend range').click()
  await button('Comment on line 2').click()
  await button('Add to composer').click()
  await expect(button('src/main.ts:1–2 · file')).toBeVisible()
  await page.locator('[aria-controls="trk-trace-panel"]').click()
  await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
  await page.getByRole('treeitem', { name: 'README.md' }).click()
  await page.locator('[aria-controls="trk-trace-panel"]').click()
  await button('Comment on file').click()
  await page.getByRole('textbox', { name: 'Review comment' }).fill('Update the examples')
  await button('Add to composer').click()
  await expect(button('README.md · file')).toBeVisible()
  await button('src/main.ts:1–2 · file').click()
  await expect(page.locator('[data-source-end="2"] + .trk-review-editor')).toContainText('L01–L02')
  await expect(page.locator('.trk-workbench-source [data-selected]')).toHaveCount(2)
})

test('inline comments keep their positions across virtualized source rows', async ({ page, workspace }) => {
  const lines = Array.from({ length: 900 }, (_, i) => 'const value' + (i + 1) + ' = true')
  workspace.files.set(root.path + '/src/main.ts', new TextEncoder().encode(lines.join('\n')))
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto('/threads/' + first)
  await page.getByRole('link', { name: /Open file: .*main.ts:80/ }).click()
  const source = page.getByRole('region', { name: 'main.ts source' })
  for (const n of [81, 85]) {
    await source.getByRole('button', { name: 'Comment on line ' + n, exact: true }).click()
    const input = source.locator('[data-source-end="' + n + '"] + .trk-review-editor textarea')
    await input.fill('Note ' + n)
    await input.press('Enter')
  }
  await expect(source.locator('.trk-review-attached .trk-review-comment')).toHaveText(['Note 81', 'Note 85'])
  await source.press('Control+End')
  await expect(source).toContainText('value900')
  await expect(source.locator('.trk-review-line').first()).not.toHaveText('1')
  await page.getByRole('button', { name: 'src/main.ts:85 · file', exact: true }).click()
  await expect(source.locator('.trk-review-editor textarea')).toHaveValue('Note 85')
  await expect(source.getByRole('button', { name: 'Review line 85' })).toBeInViewport()
  await expect(source.locator('.trk-review-editor')).toBeInViewport()
})

test('diff gutter drags preview a range and quote only the starting side in either direction', async ({ page, workspace }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await page.goto('/threads/' + first)
  const button = (name: string) => page.getByRole('button', { name, exact: true })
  await page.getByRole('tab', { name: 'Changes', exact: true }).click()
  await button('staged · Modified · src/main.ts').click()
  const patch = page.getByRole('region', { name: 'main.ts diff' })
  const editor = patch.locator('.trk-review-editor')
  const context = patch.locator('[data-new="1"]')
  const handles = () => context.locator('button').evaluateAll(buttons =>
    buttons.map(button => getComputedStyle(button, '::before').visibility))
  await expect(context).toBeVisible()
  expect(await handles()).toEqual(['hidden', 'hidden'])
  await context.locator('code').hover()
  expect(await handles()).toEqual(['hidden', 'visible'])
  await button('Comment on old line 1').hover()
  expect(await handles()).toEqual(['visible', 'hidden'])
  const added = patch.locator('[data-line=add]')
  const sign = added.locator('b')
  await expect(sign).toBeVisible()
  await expect(sign).toHaveText('+')
  const slot = await sign.boundingBox()
  await added.locator('code').hover()
  await expect(sign).toBeHidden()
  await page.mouse.click(slot!.x + slot!.width / 2, slot!.y + slot!.height / 2)
  await expect(editor).toContainText('L02 · new')
  await editor.getByRole('button', { name: 'Close review' }).click()
  await expect(sign).toBeVisible()
  for (const [side, from, to, expected] of [
    ['old', 2, 4, '  const answer = 40\n  return answer\n}'],
    ['new', 4, 2, '  const answer = 41\n  return answer\n}'],
  ] as const) {
    await button('Comment on ' + side + ' line ' + from).hover()
    await page.mouse.down()
    const end = await patch.locator('[data-' + side + '="' + to + '"] code').boundingBox()
    await page.mouse.move(end!.x + 4, end!.y + end!.height / 2, { steps: 8 })
    await expect(patch.locator('[data-selected]')).toHaveCount(3)
    await expect(editor).toHaveCount(0)
    await page.mouse.up()
    await expect(editor).toContainText('L02–L04 · ' + side)
    await expect(editor.getByRole('textbox')).toBeFocused()
    await button('Add to composer').click()
    const note = page.locator('.trk-composer .trk-review-notes > div').last()
    await expect(note).toHaveText('main.ts:2–4')
    const excerpt = await page.evaluate(async threadId => {
      const path = '/src/state/workbench.ts'
      const { useWorkbench } = await import(path)
      return useWorkbench.getState().reviews[threadId].at(-1).range.excerpt
    }, first)
    expect(excerpt).toBe(expected)
  }
  await button('Dismiss src/main.ts:2–4 · staged old').click()
  await expect(button('src/main.ts:2–4 · staged old')).toHaveCount(0)
  await expect(button('src/main.ts:2–4 · staged new')).toBeVisible()
  await button('Comment on old line 1').click()
  await expect(editor).toContainText('L01 · old')
  expect(workspace.requests.filter(request => request.command === 'diff')).toHaveLength(1)
})
