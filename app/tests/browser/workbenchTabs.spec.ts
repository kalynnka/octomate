import { pageOf, threadDetail } from './threadDetail'
import { expect, test, type WebSocketRoute } from '@playwright/test'
import type { WorkbenchTab } from '../../src/state/workbench'
import { decodeWorkspaceFrame, encodeWorkspaceFrame } from '../../src/lib/api/workspaceProtocol'

for (const width of [1440, 390]) {
  test(`workbench tabs, drafts and pane layout at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    await page.emulateMedia({ reducedMotion: 'reduce' })
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    const timestamp = '2026-12-11T02:00:00Z'
    const first = { id: '01a188dd-9bd4-7252-ab06-dfc69e7263a9', kind: 'thread', chat_type: 'thread', chat_id: 'owner',
      channel_tentacle_id: 'trunkline', channel_thread_id: '01a2403a-3a6b-75b0-94e3-0c33137de4b6',
      title: 'Registry cutover · Run one project-promotion acceptance check in this temporary workspace and verify every authorized project volume', project_id: 'fixture-project',
      status: 'active', created_at: timestamp, updated_at: timestamp, handoffs: [], active_agent_tentacle_id: 'codex' }
    const second = { ...first, id: '01a18bed-47d7-75d0-b346-54d52be38615', channel_thread_id: 'second-key', title: 'CI triage' }
    const third = { ...first, id: '01a25e57-b53f-7d30-90fe-3e188beae5c0', channel_thread_id: 'third-key', title: 'Release review', project_id: null }
    const deniedEditor = `/api/workspace/editor?thread_id=${second.id}`
    page.on('console', message => {
      if (message.location().url.endsWith(deniedEditor) && /^Failed to load resource: .*403 /.test(message.text())) return
      if (message.type() === 'error') errors.push(message.text())
    })
    let activitySocket: WebSocketRoute
    let watched: string[] = []
    await page.routeWebSocket(/\/api\/live/, socket => {
      if (!new URL(socket.url()).pathname.endsWith('/activity')) return
      activitySocket = socket
      socket.onMessage(message => {
        const request = JSON.parse(String(message)) as { thread_ids: string[]; thread_keys: string[] }
        watched = request.thread_keys
      })
    })
    await page.route('https://fonts.googleapis.com/**', route => route.fulfill({ contentType: 'text/css', body: '' }))
    const origin = 'https://api.octomate.test'
    let scopes = ['api:read', 'habitat:ssh']
    await page.route('**/.well-known/oauth-protected-resource/api', route => route.fulfill({ json: {
      resource: `${origin}/api`, authorization_servers: [`${origin}/`], scopes_supported: scopes,
    } }))
    let editor = { directory: '/volumes/projects/kraken/my branch #1', os: 'linux' }
    const editorRequests: string[] = []
    await page.routeWebSocket(/\/api\/workspace\/rpc\?/, socket => {
      socket.onMessage(message => {
        const { header, body } = decodeWorkspaceFrame(Uint8Array.from(message as Buffer).buffer)
        if (!Array.isArray(header)) return
        const [kind, id, , command] = header
        if (kind === 100 && command === 'roots') socket.send(Buffer.from(encodeWorkspaceFrame([201, id], [])))
        if (kind === 100 && command === 'watch') socket.send(Buffer.from(encodeWorkspaceFrame([201, id], null)))
        if (kind === 100 && command === 'stat') {
          const resource = Array.isArray(body) ? body[0] : null
          if (!resource || typeof resource !== 'object' || !('path' in resource)) throw new Error('Missing file path')
          socket.send(Buffer.from(encodeWorkspaceFrame([201, id], { workspacePath: '/volumes' + resource.path, type: 1, size: 0, ctime: 0, mtime: 0 })))
        }
        if (kind === 102 && command === 'readFileStream') socket.send(Buffer.from(encodeWorkspaceFrame([204, id], 'end')))
      })
      socket.send(Buffer.from(encodeWorkspaceFrame([200], null)))
    })
    await page.route(url => url.pathname.startsWith('/api/'), route => {
      const path = new URL(route.request().url()).pathname
      if (path.endsWith('/auth/me')) return route.fulfill({ json: { id: 'owner', username: 'owner', name: 'Owner' } })
      if (path.endsWith('/artifacts/config')) return route.fulfill({ json: { path: '/artifacts' } })
      if (path.endsWith('/workspace/editor')) {
        expect(route.request().method()).toBe('POST')
        expect(route.request().headers()['x-octomate-request']).toBe('1')
        const endpoint = path + new URL(route.request().url()).search
        editorRequests.push(endpoint)
        if (endpoint === deniedEditor) {
          return route.fulfill({ status: 403, json: { detail: 'Remote editor access is disabled for this workspace.' } })
        }
        return route.fulfill({ json: editor })
      }
      if (path.endsWith('/threads')) return route.fulfill({ json: { items: [first, second, third], total: 3, has_more: false, next_cursor: '' } })
      if (path.endsWith(first.id)) return route.fulfill({ json: first })
      if (path.endsWith(second.id)) return route.fulfill({ json: second })
      if (path.endsWith(third.id)) return route.fulfill({ json: third })
      if (path.endsWith(`/${third.id}/projects`)) return route.fulfill({ json: [] })
      const projects = [{ id: first.project_id, name: 'kraken', root: '/volumes/fixture', enabled: true, description: null }]
      if (path.endsWith('/projects')) return route.fulfill({ json: projects })
      if (path.endsWith('/conversations/messages')) return route.fulfill({ json: { items: [], total: 0, has_more: false } })
      const unbound = pageOf([{
        kind: 'message', id: '01a25e57-b53f-7d30-90fe-3e188beae5c0', thread_id: path.includes(first.id) ? first.id : second.id,
        platform_message_id: null, reply_id: '', happened_at: timestamp, created_at: timestamp,
        direction: 'inbound', actor_kind: 'human', agent_tentacle_id: null, sender: null, segments: [],
        message_text: 'Inspect the workspace files and keep the current conversation available while reviewing them.',
      }])
      if (path.endsWith('/detail')) {
        const thread = path.includes(first.id) ? first : path.includes(second.id) ? second : third
        return route.fulfill({ json: threadDetail(thread, { projects: thread === third ? [] : projects, unbound }) })
      }
      if (path.endsWith('/messages')) return route.fulfill({ json: unbound })
      if (path.endsWith('/usage') || path.endsWith('/permissions')) return route.fulfill({ json: {} })
      if (path.endsWith('/operations')) return route.fulfill({ json: {
        source: null, barred: {}, teleport: { destinations: [], routes: {}, here: null, reason: 'No destinations' },
        summon: { routes: {}, here: null, reason: 'No agents' },
      } })
      if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
      return route.fulfill({ json: [] })
    })
    await page.goto(`/threads/${first.id}`)
    await expect(page).toHaveTitle('Octomate')
    await page.evaluate(async theme => {
      const path = '/src/state/console.ts'
      const { useConsole } = await import(path)
      useConsole.getState().actions.setTheme(theme)
    }, width === 1440 ? 'dark' : 'light')
    const tabs = page.getByRole('tablist', { name: 'Thread tabs' })
    const firstTab = tabs.getByRole('tab', { name: /Registry cutover/ })
    await expect(tabs.getByRole('tab')).toHaveCount(1)
    await expect(firstTab).toBeVisible()
    await expect(firstTab).toHaveCSS('font-style', 'italic')
    await expect(page.locator('#trk-projstrip')).toContainText('kraken')
    const header = page.locator('#trk-chathead')
    const headerTitle = header.locator('.trk-head-title [data-text-current]').first()
    await expect(header.locator('#trk-projstrip')).toHaveCount(0)
    await expect(headerTitle).toHaveText(first.title)
    await expect(header.locator('.trk-head-chip')).toHaveCount(0)
    const headerBounds = (await header.boundingBox())!
    const titleBounds = (await header.locator('.trk-head-title').boundingBox())!
    expect(titleBounds.y).toBeGreaterThanOrEqual(headerBounds.y)
    expect(titleBounds.y + titleBounds.height).toBeLessThanOrEqual(headerBounds.y + headerBounds.height)
    const tabbar = page.locator('.trk-workbench-thread > .trk-workbench-tabbar')
    const tabbarBounds = (await tabbar.boundingBox())!
    expect(Math.abs(tabbarBounds.y - headerBounds.y - headerBounds.height)).toBeLessThan(1)
    const project = page.locator('#trk-projstrip')
    const projectBounds = (await project.boundingBox())!
    expect(Math.abs(projectBounds.y - tabbarBounds.y - tabbarBounds.height)).toBeLessThan(1)
    expect(projectBounds.height).toBeLessThan(tabbarBounds.height)
    await expect(project).toHaveCSS('background-color', await tabbar.evaluate(el => getComputedStyle(el).backgroundColor))
    const vscode = header.getByRole('button', { name: 'Open in VS Code', exact: true })
    await expect(vscode).toBeVisible()
    await expect(vscode).toBeEnabled()
    await expect(header.getByRole('button', { name: 'Toggle theme' })).toHaveCSS('border-radius', '2px')
    for (const [name, arrow] of [['Open in VS Code', 'Choose workspace app'], ['Teleport', 'Choose thread operation']]) {
      const action = header.getByRole('button', { name, exact: true })
      const toggle = header.getByRole('button', { name: arrow })
      await expect(action).toHaveCSS('border-radius', '2px 0px 0px 2px')
      await expect(toggle).toHaveCSS('border-radius', '0px 2px 2px 0px')
      await expect(toggle).toHaveCSS('opacity', '1')
      await action.hover()
      await expect(action).toHaveCSS('border-radius', '2px')
      await expect(toggle).toHaveCSS('border-radius', '2px')
      await headerTitle.hover()
      await expect(toggle).toHaveCSS('border-top-left-radius', '0px')
    }
    await firstTab.press('ArrowRight')
    expect(await firstTab.evaluate(node => node.matches(':focus-visible'))).toBe(true)
    await expect(firstTab).toHaveCSS('border-radius', '0px')
    await expect(firstTab).toHaveCSS('outline-style', 'solid')
    const outline = await firstTab.evaluate(node => {
      const style = getComputedStyle(node)
      return { width: parseFloat(style.outlineWidth), offset: parseFloat(style.outlineOffset) }
    })
    expect(outline.width).toBeGreaterThan(0)
    expect(outline.offset).toBeCloseTo(-outline.width, 1)
    const projectLabel = (await page.locator('#trk-projstrip [data-text-current]').first().boundingBox())!
    const tabLabel = (await firstTab.locator('span').last().boundingBox())!
    expect(Math.abs(projectLabel.x - tabLabel.x)).toBeLessThan(1)
    const projectIcon = (await page.locator('#trk-projstrip > span').first().boundingBox())!
    const tabDot = (await firstTab.locator('.trk-workbench-tab-dot').boundingBox())!
    expect(Math.abs(projectIcon.x + projectIcon.width / 2 - tabDot.x - tabDot.width / 2)).toBeLessThan(1)
    await page.screenshot({ path: `/private/tmp/inky-tab-focus-after-${width}.png` })
    const input = page.getByRole('textbox', { name: 'Directive', exact: true })
    if (width === 1440) {
      const create = page.getByRole('button', { name: 'New thread', exact: true })
      const drafts = tabs.getByRole('tab', { name: 'New thread' })
      await create.click()
      await expect(firstTab).toHaveCSS('font-style', 'italic')
      await expect(drafts).toHaveAttribute('draggable', 'true')
      await expect(drafts).toHaveCSS('font-style', 'normal')
      const strip = page.locator('#trk-thread-pane #trk-ntstrip')
      await expect(strip).toBeVisible()
      const { y, height } = (await strip.boundingBox())!
      expect(await page.locator('.trk-timeline-route').boundingBox()).toMatchObject({ y, height })
      await input.fill('First draft')
      await create.click()
      await expect(drafts).toHaveCount(1)
      await expect(input).toHaveValue('First draft')
      await firstTab.click()
      await expect(input).toHaveValue('')
      await create.click()
      await expect(drafts).toHaveCount(1)
      await expect(drafts).toHaveAttribute('aria-selected', 'true')
      await expect(input).toHaveValue('First draft')
      await drafts.press('Delete')
      await expect(firstTab).toHaveAttribute('aria-selected', 'true')
      await expect(firstTab).toHaveCSS('font-style', 'italic')
    }
    for (const id of [second.id, first.id]) {
      await page.evaluate(async id => {
        const path = '/src/state/console.ts'
        const { useConsole } = await import(path)
        await useConsole.getState().actions.selectThread('trunkline', id)
      }, id)
      await expect(tabs.getByRole('tab')).toHaveCount(1)
      await expect(tabs.getByRole('tab')).toHaveCSS('font-style', 'italic')
      expect(await page.evaluate(async () => {
        const path = '/src/state/workbench.ts'
        const { useWorkbench } = await import(path)
        return useWorkbench.getState().tabs.map((tab: WorkbenchTab) => tab.id)
      })).toEqual([id])
    }
    if (width === 1440) {
      await firstTab.dblclick()
      await expect(firstTab).toHaveCSS('font-style', 'normal')
      expect(await page.evaluate(async () => {
        const path = '/src/state/workbench.ts'
        const { useWorkbench } = await import(path)
        return useWorkbench.getState().previewThread
      })).toBeNull()
    }
    await input.fill('Keep this draft for the registry migration.')
    expect(editorRequests).toEqual([])
    await vscode.click()
    const dialog = page.getByRole('dialog', { name: 'Open in VS Code' })
    const sshHost = `${first.id}.30b91d027b6599c481e380b5c94f94ed.octomate.invalid`
    await expect(dialog.getByRole('link', { name: 'Open in VS Code' })).toHaveAttribute('href',
      `vscode://vscode-remote/ssh-remote+linux.${sshHost}/volumes/projects/kraken/my%20branch%20%231?windowId=_blank`)
    expect(editorRequests).toEqual([`/api/workspace/editor?thread_id=${first.id}`])
    const hint = dialog.getByText('Only needed once per Octomate server.')
    const setup = dialog.getByRole('button', { name: 'Set up Remote-SSH on this computer' })
    const socketSetting = dialog.getByRole('button', { name: 'Copy VS Code socket setting' })
    await expect(setup).toHaveAttribute('aria-expanded', 'false')
    await expect(hint).not.toBeInViewport()
    await expect(socketSetting).toBeHidden()
    await setup.click()
    await expect(setup).toHaveAttribute('aria-expanded', 'true')
    await expect(hint).toBeInViewport()
    await expect(dialog.getByRole('link', { name: 'Remote Server Listen On Socket' })).toHaveAttribute('href',
      'vscode://settings/remote.SSH.remoteServerListenOnSocket')
    await expect(socketSetting).toBeVisible()
    await expect(dialog).toContainText('"remote.SSH.remoteServerListenOnSocket": true')
    await expect(dialog.getByText(/Failed to parse remote port/)).toBeVisible()
    await expect(dialog.getByText(/If prompted, choose/)).toContainText('Linux')
    await expect(dialog.getByRole('button', { name: 'Copy VS Code platform rules' })).toBeVisible()
    await expect(dialog).toContainText('"macos.*.octomate.invalid": "macOS"')
    await expect(dialog).toContainText('"linux.*.octomate.invalid": "linux"')
    await expect(dialog.getByText(/Run this command in a local terminal to authorize SSH access/)).toBeVisible()
    await expect(dialog.getByRole('button', { name: 'Copy login command' })).toBeVisible()
    await expect(dialog).toContainText(`octomate login --ssh --url '${origin}'`)
    await expect(dialog).toContainText(`ssh -T linux.${sshHost} pwd`)
    await expect(dialog).not.toContainText('habitat ssh-config')
    await expect(dialog).not.toContainText('/volumes/fixture')
    await setup.press('Enter')
    await expect(hint).not.toBeInViewport()
    await expect(socketSetting).toBeHidden()
    await expect(dialog.getByRole('button', { name: 'Copy login command' })).toBeHidden()
    await page.keyboard.press('Escape')
    await expect(dialog).not.toBeVisible()
    for (const os of ['macOS', 'linux']) {
      editor = { directory: '/project', os }
      await vscode.click()
      await expect(dialog.getByRole('link', { name: 'Open in VS Code' })).toHaveAttribute('href',
        `vscode://vscode-remote/ssh-remote+${os.toLowerCase()}.${sshHost}/project?windowId=_blank`)
      await page.keyboard.press('Escape')
      await expect(dialog).not.toBeVisible()
    }
    scopes = ['api:read']
    await vscode.click()
    await expect(dialog.getByRole('alert')).toContainText('does not support habitat SSH')
    await expect(dialog.getByRole('link', { name: 'Open in VS Code' })).toHaveCount(0)
    await page.keyboard.press('Escape')
    await expect(dialog).not.toBeVisible()
    await expect(vscode).toBeEnabled()
    await expect(vscode.locator('span')).toHaveText('VS Code')
    await page.mouse.move(0, 0)
    await page.screenshot({ path: `/private/tmp/inky-merged-header-${width}.png` })
    await page.evaluate(async id => {
      const path = '/src/state/console.ts'
      const { useConsole } = await import(path)
      await useConsole.getState().actions.selectThread('trunkline', id)
    }, second.id)
    await expect(input).toHaveValue('')
    const secondTab = tabs.getByRole('tab', { name: /CI triage/ })
    await expect(secondTab).toHaveAttribute('aria-selected', 'true')
    await expect(tabs.getByRole('tab').first()).toHaveText(/CI triage/)
    await expect(secondTab).toHaveCSS('font-style', 'italic')
    await expect(firstTab).toHaveCSS('font-style', 'normal')
    for (const thread of [third, second]) {
      await page.evaluate(async id => {
        const path = '/src/state/console.ts'
        const { useConsole } = await import(path)
        await useConsole.getState().actions.selectThread('trunkline', id)
      }, thread.id)
      await expect(tabs.getByRole('tab')).toHaveCount(2)
      await expect(tabs.getByRole('tab').first()).toHaveText(new RegExp(thread.title))
      if (thread === third) await expect(vscode).toBeDisabled()
      else await expect(vscode).toBeEnabled()
      await expect(tabs.getByRole('tab').first()).toHaveCSS('font-style', 'italic')
      await expect(firstTab).toHaveCSS('font-style', 'normal')
    }
    await page.screenshot({ path: `/private/tmp/inky-workbench-preview-${width}.png` })
    await secondTab.dblclick()
    await expect(secondTab).toHaveCSS('font-style', 'normal')
    await vscode.click()
    await expect(dialog.getByRole('alert')).toHaveText('Remote editor access is disabled for this workspace.')
    await expect(dialog.locator('a[href^="vscode:"]')).toHaveCount(0)
    await expect(setup).toHaveCount(0)
    await expect(dialog.getByRole('button', { name: 'Retry' })).toHaveCount(0)
    await dialog.getByRole('button', { name: 'Dismiss' }).click()
    await expect(dialog).not.toBeVisible()
    const firstDot = firstTab.locator('.trk-workbench-tab-dot')
    const secondDot = secondTab.locator('.trk-workbench-tab-dot')
    await expect(firstDot).toHaveAttribute('aria-label', 'Idle')
    await expect(secondDot).toHaveAttribute('aria-label', 'Idle')
    const idleColor = await firstDot.evaluate(node => getComputedStyle(node).backgroundColor)
    const runningColor = await secondTab.evaluate(node => getComputedStyle(node.parentElement!).borderTopColor)
    expect(idleColor).not.toBe(runningColor)
    await expect(secondDot).toHaveCSS('background-color', idleColor)
    await page.evaluate(async () => {
      const path = '/src/state/console.ts'
      const { useConsole } = await import(path)
      useConsole.setState({ sbFold: true })
    })
    await expect.poll(() => watched).toEqual(expect.arrayContaining([first.channel_thread_id, second.channel_thread_id]))
    activitySocket!.send(JSON.stringify({ key: `key:${first.channel_thread_id}`, attention: false,
      event: { event_kind: 'run_activity_changed', activity: 'working' } }))
    await expect(firstDot).toHaveAttribute('aria-label', 'Running')
    await expect(firstDot).toHaveCSS('background-color', runningColor)
    await expect(secondTab).toHaveAttribute('aria-selected', 'true')
    await expect(secondDot).toHaveCSS('background-color', idleColor)
    await expect(secondDot).toHaveCSS('animation-name', 'none')
    await expect(secondDot).toHaveCSS('box-shadow', 'none')
    await firstTab.click()
    await expect(firstTab).toHaveAttribute('aria-selected', 'true')
    await expect(firstDot).toHaveCSS('background-color', runningColor)
    await secondTab.click()
    await expect(firstDot).toHaveCSS('background-color', runningColor)
    await expect(firstDot).toHaveCSS('animation-name', 'none')
    await expect(firstDot).not.toHaveCSS('box-shadow', 'none')
    await page.emulateMedia({ reducedMotion: 'no-preference' })
    await expect(firstDot).toHaveCSS('animation-name', 'trk-thread-shine')
    const glow = await firstDot.evaluate(node => getComputedStyle(node).boxShadow)
    await expect.poll(() => firstDot.evaluate(node => getComputedStyle(node).boxShadow)).not.toBe(glow)
    await expect(secondDot).toHaveCSS('animation-name', 'none')
    await page.emulateMedia({ reducedMotion: 'reduce' })
    await expect(firstDot).toHaveCSS('animation-name', 'none')
    await page.screenshot({ path: `/private/tmp/inky-running-tab-${width}.png` })
    activitySocket!.send(JSON.stringify({ key: `key:${first.channel_thread_id}`, attention: false,
      event: { event_kind: 'run_ended' } }))
    await expect(firstDot).toHaveAttribute('aria-label', 'Idle')
    await expect(firstDot).toHaveCSS('background-color', idleColor)
    await expect(firstDot).toHaveCSS('animation-name', 'none')
    await expect(firstDot).toHaveCSS('box-shadow', 'none')
    await page.evaluate(async () => {
      const path = '/src/state/console.ts'
      const { useConsole } = await import(path)
      useConsole.setState({ running: true })
    })
    await expect(secondDot).toHaveCSS('background-color', runningColor)
    await expect(firstDot).toHaveCSS('background-color', idleColor)
    await page.evaluate(async () => {
      const path = '/src/state/console.ts'
      const { useConsole } = await import(path)
      useConsole.setState({ running: false })
    })
    await expect(secondDot).toHaveCSS('background-color', idleColor)
    const title = firstTab.locator('span').last()
    await expect(title).toHaveCSS('white-space', 'nowrap')
    await expect(title).toHaveCSS('text-overflow', 'ellipsis')
    expect(await title.evaluate(element => element.scrollWidth > element.clientWidth)).toBe(true)
    expect(await firstTab.innerText()).not.toContain(first.channel_thread_id)
    const labelBounds = (await title.boundingBox())!
    const tabBounds = (await firstTab.boundingBox())!
    expect(labelBounds.y).toBeGreaterThanOrEqual(tabBounds.y)
    expect(labelBounds.y + labelBounds.height).toBeLessThanOrEqual(tabBounds.y + tabBounds.height)
    expect(labelBounds.x + labelBounds.width).toBeLessThanOrEqual(tabBounds.x + tabBounds.width)
    await page.screenshot({ path: `/private/tmp/inky-workbench-long-title-${width}.png` })
    await input.fill('A separate CI draft.')
    await firstTab.click()
    await expect(page).toHaveURL(new RegExp(first.id))
    await expect(input).toHaveValue('Keep this draft for the registry migration.')
    await firstTab.press('ArrowRight')
    await expect(secondTab).toBeFocused()
    await expect(input).toHaveValue('A separate CI draft.')
    await secondTab.press('End')
    await expect(firstTab).toBeFocused()
    await expect(input).toHaveValue('Keep this draft for the registry migration.')

    await expect(page.getByRole('button', { name: 'Open file pane', exact: true })).toHaveCount(0)
    if (width === 1440) {
      const panes = page.locator('.trk-workbench-panes')
      const bounds = (await panes.boundingBox())!
      await firstTab.dragTo(panes, { targetPosition: { x: bounds.width - 40, y: 120 } })
      await expect(page.locator('#trk-file-pane #trk-thread-pane')).toBeVisible()
      await expect(input).toHaveValue('Keep this draft for the registry migration.')
      await page.getByRole('button', { name: 'Close file pane' }).click()
      await expect(firstTab).toBeVisible()
    }
    const log = await page.locator('#trk-chatlog').elementHandle()
    await page.evaluate(async threadId => {
      const path = '/src/state/workbench.ts'
      const { useWorkbench } = await import(path)
      for (const name of ['README.md', 'config.toml']) {
        useWorkbench.getState().open({ kind: 'file', id: `file:${name}`, threadId, path: `/fixture/${name}`, name })
        useWorkbench.getState().pin(`file:${name}`)
      }
    }, first.id)
    await expect(page.getByRole('region', { name: 'File pane' })).toBeVisible()
    await expect(page.locator('.trk-workbench-thread .trk-workbench-pane-action')).toHaveCount(0)
    const divider = page.getByRole('separator', { name: 'Resize workbench panes' })
    if (width === 1440) {
      await expect(divider).toHaveAttribute('aria-valuenow', '50')
      await divider.press('ArrowRight')
      await expect(divider).toHaveAttribute('aria-valuenow', '55')
      const before = (await page.locator('.trk-workbench-thread').boundingBox())!.width
      const bounds = (await divider.boundingBox())!
      await page.mouse.move(bounds.x, bounds.y + 100)
      await page.mouse.down()
      await page.mouse.move(bounds.x - 60, bounds.y + 100, { steps: 5 })
      await page.mouse.up()
      expect((await page.locator('.trk-workbench-thread').boundingBox())!.width).toBeLessThan(before)
      await divider.press('Home')
      await expect(divider).toHaveAttribute('aria-valuenow', '25')
      await divider.press('End')
      await expect(divider).toHaveAttribute('aria-valuenow', '75')
      await divider.dblclick()
      await expect(divider).toHaveAttribute('aria-valuenow', '50')
    } else {
      await expect(divider).toBeHidden()
      await expect(input).toBeHidden()
    }
    await page.screenshot({ path: `/private/tmp/inky-workbench-panes-${width}.png` })
    const fileTabs = page.getByRole('tablist', { name: 'File tabs' })
    await expect(fileTabs.getByRole('tab', { name: 'config.toml' })).toHaveAttribute('aria-selected', 'true')
    await fileTabs.getByRole('tab', { name: 'README.md' }).click()
    await expect(fileTabs.getByRole('tab', { name: 'README.md' })).toHaveAttribute('aria-selected', 'true')
    await fileTabs.getByRole('button', { name: 'Close README.md' }).click()
    await expect(fileTabs.getByRole('tab', { name: 'config.toml' })).toHaveAttribute('aria-selected', 'true')
    await fileTabs.getByRole('button', { name: 'Close config.toml' }).click()
    await expect(page.locator('#trk-file-pane')).toHaveCount(0)
    await expect(input).toHaveValue('Keep this draft for the registry migration.')
    expect(await log!.evaluate(node => node.isConnected)).toBe(true)

    await secondTab.click()
    await expect(input).toHaveValue('A separate CI draft.')
    await tabs.getByRole('button', { name: 'Close CI triage', exact: true }).click()
    await expect(page).toHaveURL(new RegExp(first.id))
    await expect(input).toHaveValue('Keep this draft for the registry migration.')
    await expect(tabs.getByRole('tab')).toHaveCount(1)
    await expect(firstTab).toBeVisible()
    await expect(firstTab).toHaveCSS('font-style', 'normal')
    await page.screenshot({ path: `/private/tmp/inky-workbench-single-thread-${width}.png` })
    await page.evaluate(async () => {
      const path = '/src/state/console.ts'
      const { useConsole } = await import(path)
      useConsole.getState().actions.startNewThread()
    })
    await expect(page).toHaveURL(/\/threads\/new$/)
    await expect(tabs.getByRole('tab', { name: 'New thread' })).toHaveAttribute('aria-selected', 'true')
    await tabs.getByRole('button', { name: `Close ${first.title}`, exact: true }).click()
    await expect(tabs.getByRole('tab')).toHaveCount(1)
    await expect(tabs.getByRole('tab', { name: 'New thread' })).toBeVisible()
    await tabs.getByRole('button', { name: 'Close New thread' }).click()
    await expect(page).toHaveURL(/\/threads$/)
    await expect(tabs.getByRole('tab')).toHaveCount(0)
    expect((await header.boundingBox())!.height).toBeCloseTo(headerBounds.height)
    expect((await tabbar.boundingBox())!.height).toBeCloseTo(tabbarBounds.height)
    await expect(headerTitle).toHaveText('Threads')
    const empty = page.getByRole('heading', { name: 'No thread open' })
    await expect(empty).toBeVisible()
    await expect(input).toHaveCount(0)
    await expect(page.locator('#trk-timeline')).toContainText('Thread activity')
    await expect(page.locator('#trk-timeline')).not.toContainText('pending')
    await page.getByRole('button', { name: 'Browse threads' }).press('Enter')
    await page.locator(`#trk-sb-panel [data-thread-id="${first.id}"]`).click()
    if (width === 390) await page.keyboard.press('Escape')
    await expect(firstTab).toHaveAttribute('aria-selected', 'true')
    await expect(headerTitle).toHaveText(first.title)
    await expect(empty).toHaveCount(0)
    await expect(project).toBeVisible()
    await firstTab.press('Delete')
    await expect(tabs.getByRole('tab')).toHaveCount(0)
    await expect(empty).toBeVisible()
    await expect(page).toHaveURL(/\/threads$/)
    await page.getByRole('button', { name: 'start a new thread' }).click()
    await expect(page).toHaveURL(/\/threads\/new$/)
    await expect(headerTitle).toHaveText('untitled — new thread')
    await expect(empty).toHaveCount(0)
    await expect(input).toBeVisible()
    await expect(page.locator('#trk-timeline')).toContainText('pending')
    await page.evaluate(async ([one, two]) => {
      const path = '/src/state/console.ts'
      const workbench = '/src/state/workbench.ts'
      const { useConsole } = await import(path)
      const { useWorkbench } = await import(workbench)
      const { selectThread } = useConsole.getState().actions
      await selectThread('trunkline', one)
      useWorkbench.getState().pin(one)
      await selectThread('trunkline', two)
    }, [first.id, second.id])
    const detail = page.waitForResponse(response => new URL(response.url()).pathname === `/api/threads/${first.id}/detail`)
    await firstTab.click()
    await detail
    await expect(page).toHaveURL(new RegExp(first.id))
    await page.reload()
    await expect(firstTab).toHaveAttribute('aria-selected', 'true')
    await expect(tabs.getByRole('tab')).toHaveCount(2)
    await expect(tabs.getByRole('tab').first()).toHaveText(/CI triage/)
    await expect(secondTab).toHaveCSS('font-style', 'italic')
    await expect(firstTab).toHaveCSS('font-style', 'normal')
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    expect(errors).toEqual([])
  })
}
