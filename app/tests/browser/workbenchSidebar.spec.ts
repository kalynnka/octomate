import { threadDetail } from './threadDetail'
import { expect, test } from '@playwright/test'
import { decodeWorkspaceFrame, encodeWorkspaceFrame } from '../../src/lib/api/workspaceProtocol'

test('the Mac sidebar button folds only the thread list', async ({ page }) => {
  await page.addInitScript(() => {
    window.octomateDesktop = { isDesktop: true, platform: 'darwin' }
  })
  await page.routeWebSocket(/\/api\/live/, () => {})
  await page.route(url => url.pathname.startsWith('/api/'), route => {
    const path = new URL(route.request().url()).pathname
    const user = { id: 'owner', username: 'owner', name: 'Owner' }
    if (path === '/api/auth/me') return route.fulfill({ json: user })
    if (path === '/api/system/profile') return route.fulfill({ json: { user, profiles: [], mcps: [] } })
    if (path === '/api/threads') return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: '' } })
    return route.fulfill({ json: [] })
  })
  await page.goto('/')
  const toggle = page.locator('.trk-sidebar-head [aria-controls="trk-channel-list"]')
  const rail = page.locator('.trk-activity-rail')
  await expect(toggle).toHaveAccessibleName('Hide threads')
  const theme = page.locator('#trk-chathead').getByRole('button', { name: 'Toggle theme' })
  await expect(theme).toBeVisible()
  await toggle.click()
  await expect(toggle).toHaveAccessibleName('Show threads')
  await expect(theme).toBeVisible()
  await rail.hover()
  await expect(page.locator('#trk-sidebar-index')).toBeHidden()
  await expect(rail.getByRole('button', { name: 'Settings' })).toBeVisible()
  await toggle.click()
  await expect(page.locator('#trk-sidebar-index')).toBeVisible()
})

for (const width of [1440, 390]) {
  test(`workspace and timeline share the sidebar at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    await page.emulateMedia({ reducedMotion: 'reduce' })
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
    const timestamp = '2026-12-11T02:00:00Z'
    const first = { id: '01a188dd-9bd4-7252-ab06-dfc69e7263a9', kind: 'thread', chat_type: 'thread', chat_id: 'owner',
      channel_tentacle_id: 'trunkline', channel_thread_id: 'first-key', title: 'Registry cutover', project_id: 'project',
      status: 'active', created_at: timestamp, updated_at: timestamp, handoffs: [], active_agent_tentacle_id: 'codex' }
    const second = { ...first, id: '01a18bed-47d7-75d0-b346-54d52be38615', channel_thread_id: 'second-key', title: 'CI triage', project_id: null }
    const temporaryRoots = [{ scheme: 'vscode-remote', authority: 'octomate', path: `/${second.id}`, name: 'Workspace' }]
    const folders: string[] = []
    await page.routeWebSocket(/\/api\/live/, () => {})
    await page.routeWebSocket(/\/api\/workspace\/rpc\?/, socket => {
      socket.onMessage(message => {
        if (typeof message === 'string') throw new Error('Expected binary workspace frame')
        const { header } = decodeWorkspaceFrame(Uint8Array.from(message).buffer)
        if (!Array.isArray(header)) return
        if (header[0] === 104) return socket.send(Buffer.from(encodeWorkspaceFrame([200, header[1]], null)))
        if (header[0] !== 100) return
        const body = header[3] === 'roots' ? !header[4] && socket.url().includes(first.id)
          ? [{ scheme: 'vscode-remote', authority: 'octomate', path: `/${first.id}`, name: 'kraken' }] : temporaryRoots
          : header[3] === 'readdir' ? folders.map(name => [name, 2]) : header[3] === 'ignored' ? [] : null
        socket.send(Buffer.from(encodeWorkspaceFrame([201, header[1]], body)))
      })
      socket.send(Buffer.from(encodeWorkspaceFrame([200], null)))
    })
    await page.route('https://fonts.googleapis.com/**', route => route.fulfill({ contentType: 'text/css', body: '' }))
    await page.route(url => url.pathname.startsWith('/api/'), route => {
      const path = new URL(route.request().url()).pathname
      const user = { id: 'owner', username: 'owner', name: 'Owner' }
      if (path.endsWith('/auth/me')) return route.fulfill({ json: user })
      if (path === '/api/system/profile') return route.fulfill({ json: { user, profiles: [], mcps: [] } })
      if (path.endsWith('/artifacts/config')) return route.fulfill({ json: { path: '/artifacts' } })
      if (path.endsWith('/threads')) return route.fulfill({ json: { items: [first, second], total: 2, has_more: false, next_cursor: '' } })
      if (path.endsWith(first.id)) return route.fulfill({ json: first })
      if (path.endsWith(second.id)) return route.fulfill({ json: second })
      const projects = path.includes(second.id) ? [] : [{ id: 'project', name: 'kraken', root: '/volumes/projects/01a23fe5-e9cb-73d3-bd3e-fcf218bc9db5', enabled: true, description: null }]
      if (path.endsWith('/detail')) return route.fulfill({ json: threadDetail(path.includes(second.id) ? second : first, { projects }) })
      if (path.endsWith('/projects')) return route.fulfill({ json: projects })
      if (path.endsWith('/messages')) return route.fulfill({ json: { items: [], total: 0, has_more: false } })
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
    await expect(page.locator('#trk-projstrip')).toContainText('kraken')
    const open = page.locator('[aria-controls="trk-trace-panel"]')
    if (await open.getAttribute('aria-expanded') === 'false') await open.click()
    const sidebar = page.getByRole('complementary', { name: 'Workbench sidebar' })
    await expect(sidebar.locator('.trk-workbench-sidebar-head [aria-controls="trk-trace-panel"]')).toBeVisible()
    await expect(page.locator('#trk-chathead [aria-controls="trk-trace-panel"]')).toHaveCount(0)
    const timeline = sidebar.getByRole('tab', { name: 'Timeline', exact: true })
    const workspace = sidebar.getByRole('tab', { name: 'Workspace', exact: true })
    await expect(timeline).toHaveAttribute('aria-selected', 'true')
    const timelineNode = await page.locator('#trk-timeline').elementHandle()
    await timeline.press('ArrowLeft')
    const changes = sidebar.getByRole('tab', { name: 'Changes', exact: true })
    await expect(changes).toBeFocused()
    await changes.press('ArrowLeft')
    const search = sidebar.getByRole('tab', { name: 'Search', exact: true })
    await expect(search).toBeFocused()
    await search.press('ArrowLeft')
    await expect(workspace).toBeFocused()
    await expect(workspace).toHaveAttribute('aria-selected', 'true')
    const panel = sidebar.getByRole('tabpanel', { name: 'Workspace', exact: true })
    await expect(panel).toContainText('kraken')
    await expect(panel).toContainText('Empty folder')
    const dividers = await page.locator('.trk-shell-row > :is(main, aside)').evaluateAll(panes => panes.map(pane => {
      const style = getComputedStyle(pane, '::after')
      return { line: style.borderTop, top: style.top }
    }))
    expect(dividers[0].line).toContain('solid')
    for (const divider of dividers) expect(divider).toEqual(dividers[0])
    await expect(panel.getByRole('textbox', { name: 'Filter loaded files' })).toBeEnabled()
    const { y, height } = (await panel.locator('.trk-workbench-file-filter > label').boundingBox())!
    expect(await panel.locator('.trk-workbench-sidebar-tabs').boundingBox()).toMatchObject({ y, height })
    await expect(page.locator('#trk-timeline')).toBeHidden()
    await workspace.press('End')
    await expect(timeline).toBeFocused()
    await expect(page.locator('#trk-timeline')).toBeVisible()
    await expect(sidebar.getByRole('tabpanel', { name: 'Timeline' }).locator('.trk-workbench-sidebar-footer')).toHaveCSS('border-top-width', '0px')
    expect(await timelineNode!.evaluate(node => node.isConnected)).toBe(true)
    await timeline.press('Home')
    for (const reducedMotion of ['no-preference', 'reduce'] as const) {
      await page.emulateMedia({ reducedMotion })
      for (const action of ['switch', 'reopen']) {
        if (action === 'switch') await timeline.click()
        else await open.evaluate(button => (button as HTMLButtonElement).click())
        const motion = await page.evaluate(async action => {
          const trigger = document.querySelector<HTMLButtonElement>(action === 'switch'
            ? '#trk-sidebar-workspace-tab' : '[aria-controls="trk-trace-panel"]')!
          trigger.click()
          await new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())))
          const panel = document.getElementById('trk-sidebar-workspace')!
          return [...panel.children].map(child => {
            const animation = child.getAnimations()[0]
            if (!animation) return null
            animation.pause()
            const { delay = 0, duration } = animation.effect!.getTiming()
            const clips = [0, .5, 1].map(progress => {
              animation.currentTime = delay + Number(duration) * progress
              return getComputedStyle(child).clipPath
            })
            animation.finish()
            return { name: (animation as CSSAnimation).animationName, delay, clips }
          })
        }, action)
        if (reducedMotion === 'reduce') expect(motion).toEqual([null, null, null])
        else {
          expect(motion.map(item => item?.name)).toEqual(['trkScan', 'trkScan', 'trkScan'])
          expect(motion.map(item => item?.delay)).toEqual([0, 12, 24])
          for (const item of motion) expect(new Set(item!.clips).size).toBe(3)
        }
      }
    }
    if (width === 1440) {
      const threads = page.locator('#trk-sb-panel')
      const edge = await threads.evaluate(el => getComputedStyle(el).borderRightColor)
      await threads.locator('.hov-resize').hover()
      await expect(threads).not.toHaveCSS('border-right-color', edge)
      const accent = await threads.evaluate(el => getComputedStyle(el).borderRightColor)
      const resize = sidebar.getByRole('separator', { name: 'Resize sidebar' })
      await resize.hover()
      await expect(threads).toHaveCSS('border-right-color', edge)
      await expect(sidebar).toHaveCSS('border-left-color', accent)
      await expect(resize).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)')
      await resize.press('Home')
      await expect(resize).toHaveAttribute('aria-valuenow', '240')
      await resize.press('ArrowLeft')
      await expect(resize).toHaveAttribute('aria-valuenow', '250')
      const bounds = (await resize.boundingBox())!
      await page.mouse.move(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2)
      await page.mouse.down()
      await page.mouse.move(bounds.x - 70, bounds.y + bounds.height / 2)
      await page.mouse.up()
      expect(Number(await resize.getAttribute('aria-valuenow'))).toBeGreaterThan(300)
    }
    await expect(sidebar.locator('.trk-workbench-sidebar-title .lt-text-old')).toHaveCount(0)
    await workspace.focus()
    await page.mouse.move(0, 0)
    for (const theme of ['light', 'dark']) {
      await page.evaluate(async theme => {
        const path = '/src/state/console.ts'
        const { useConsole } = await import(path)
        useConsole.getState().actions.setTheme(theme)
      }, theme)
      const background = await sidebar.evaluate(el => getComputedStyle(el).backgroundColor)
      await expect(panel.locator('[data-root]')).toHaveCSS('background-color', background)
      await page.screenshot({ path: `/private/tmp/inky-workbench-sidebar-${width}-${theme}.png` })
    }
    if (width === 390) {
      const resize = sidebar.getByRole('separator', { name: 'Resize sidebar' })
      await resize.press('End')
      const bounds = (await sidebar.boundingBox())!
      expect(bounds.x).toBeGreaterThanOrEqual(0)
      expect(bounds.x + bounds.width).toBeLessThanOrEqual(width)
      await resize.press('Home')
      await open.click()
      await expect(open).toBeFocused()
      await expect(page.locator('#trk-chathead [aria-controls="trk-trace-panel"]')).toBeVisible()
      await expect(sidebar).toHaveAttribute('data-folded')
      await open.press('Enter')
      await expect(workspace).toHaveAttribute('aria-selected', 'true')
      await workspace.focus()
      await page.keyboard.press('Escape')
      await expect(open).toBeFocused()
      await expect(sidebar).toHaveAttribute('data-folded')
      await open.press('Enter')
    }
    await expect(page.getByRole('button', { name: 'Open in VS Code', exact: true })).toBeEnabled()
    folders.push('.agents', '.aws', '.codex', '.git', '.github')
    const refresh = panel.getByRole('button', { name: 'Refresh workspace' })
    await refresh.click()
    const entries = panel.getByRole('treeitem').locator('.trk-workbench-tree-name')
    await expect(entries).toHaveText(['kraken', '.agents', '.aws', '.codex', '.github'])
    await page.evaluate(async id => {
      const path = '/src/state/console.ts'
      const { useConsole } = await import(path)
      await useConsole.getState().actions.selectThread('trunkline', id)
    }, second.id)
    await expect(entries).toHaveText(['Workspace', '.agents', '.aws', '.codex', '.github'])
    temporaryRoots.length = 0
    await refresh.click()
    await expect(panel).toContainText('This thread has no workspace.')
    await expect(panel).not.toContainText('kraken')
    await expect(page.getByRole('button', { name: 'Open in VS Code', exact: true })).toBeDisabled()
    await page.evaluate(async () => {
      const path = '/src/state/console.ts'
      const { useConsole } = await import(path)
      useConsole.getState().actions.startNewThread()
    })
    await expect(panel).toContainText('Open a thread to browse its workspace.')
    if (width === 1440) {
      const gear = page.locator('#trk-sb-panel button[aria-label="Settings"]')
      const footer = (await panel.locator('.trk-workbench-sidebar-footer').boundingBox())!
      const row = { y: footer.y, height: footer.height }
      await expect(panel.locator('.trk-workbench-sidebar-footer')).toHaveCSS('font-weight',
        await page.locator('[title="owning route"]').evaluate(el => getComputedStyle(el).fontWeight))
      expect(await gear.boundingBox()).toMatchObject(row)
      expect(await page.locator('#trk-thread-pane > :has([title="owning route"])').boundingBox()).toMatchObject(row)
      await gear.click()
      // Leave the expanding channel rail before targeting the narrow divider.
      await page.locator('.trk-settings-page').hover()
      await expect(page.locator('#trk-sb-panel')).not.toHaveAttribute('data-rail-expanded')
      const count = (await page.locator('.trk-sidebar-count').boundingBox())!
      expect(await page.locator('#trk-settings-cat-overview').boundingBox()).toMatchObject({ y: count.y, height: count.height })
      const settings = page.locator('#trk-mgmt-panel')
      const divider = await page.locator('#trk-sb-panel').evaluate(el => getComputedStyle(el).borderRight)
      await expect(settings).toHaveCSS('border-right', divider)
      await settings.locator('.hov-resize').hover()
      await expect(settings).not.toHaveCSS('border-right', divider)
      const docs = page.getByRole('link', { name: 'Documentation (opens in a new tab)' })
      await expect(docs).toBeVisible()
      expect(await docs.boundingBox()).toMatchObject(row)
      await expect(gear).toHaveCSS('border-top-width', '0px')
      await page.screenshot({ path: '/private/tmp/inky-settings-divider.png' })
    }
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    expect(errors).toEqual([])
  })
}
