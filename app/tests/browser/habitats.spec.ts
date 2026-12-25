import { execFileSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { expect, test, type WebSocketRoute } from '@playwright/test'
import type { HabitatEvent, HabitatStatus } from '../../src/state/habitats'

const root = fileURLToPath(new URL('../../../', import.meta.url))
const { snapshot, events } = JSON.parse(execFileSync(`${root}.venv/bin/python`, ['-m', 'tests.support.habitat_observations'], { cwd: root, encoding: 'utf8' })) as { snapshot: HabitatStatus[]; events: HabitatEvent[] }

for (const width of [1280, 390]) {
  test(`habitat states and reconnect stay separate from agent activity (${width}px)`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    await page.emulateMedia({ colorScheme: width === 390 ? 'dark' : 'light', reducedMotion: 'reduce' })
    const errors: string[] = []
    const sockets: WebSocketRoute[] = []
    const requests: string[] = []
    const releases: string[] = []
    let inventory = snapshot.slice(0, 1)
    let snapshotRead: Promise<void> | undefined
    let releaseSnapshot!: () => void
    page.on('pageerror', error => errors.push(error.message))
    page.on('console', message => {
      if (message.text().includes('has been classified as a bounce tracker')) return
      if (message.type() === 'error' || message.type() === 'warning') errors.push(message.text())
    })
    await page.routeWebSocket(/\/api\/live/, () => {})
    await page.routeWebSocket(/\/api\/habitats\/live/, socket => {
      sockets.push(socket)
    })
    await page.route(url => url.pathname.startsWith('/api/'), async route => {
      const path = new URL(route.request().url()).pathname
      requests.push(path)
      if (route.request().method() === 'DELETE') {
        expect(route.request().headers()['x-octomate-request']).toBe('1')
        releases.push(path)
        const stopped = events.find(event => event.phase === 'stopped' && path === `/api/habitats/${event.name}/runtime`)!
        return route.fulfill({ json: { ...stopped, sequence: 8 } })
      }
      expect(route.request().method()).toBe('GET')
      const user = { id: 'owner', username: 'owner', name: 'Owner', nickname: null }
      if (path === '/api/habitats') {
        await snapshotRead
        return route.fulfill({ json: inventory })
      }
      if (path === '/api/auth/me') return route.fulfill({ json: user })
      if (path === '/api/threads') return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: '' } })
      if (path === '/api/system/profile') return route.fulfill({ json: { user, profiles: [], mcps: [] } })
      if (path === '/api/artifacts/config') return route.fulfill({ json: { path: '/artifacts' } })
      if (path.endsWith('/permissions')) return route.fulfill({ json: {} })
      if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
      return route.fulfill({ json: [] })
    })
    await page.goto('/settings/dashboard')
    await expect(page).toHaveTitle('Octomate')
    await expect(page.locator('.trk-settings-header')).toContainText('Settings / Dashboard')
    await expect(page.getByRole('region', { name: 'Your habitats' })).toHaveCount(0)
    await page.reload()
    await expect(page).toHaveURL(/\/settings\/dashboard$/)
    await expect(page.locator('.trk-settings-header')).toContainText('Settings / Dashboard')
    await page.getByRole('button', { name: 'habitats', exact: true }).click()
    await expect(page).toHaveURL(/\/settings\/habitats$/)
    const panel = page.getByRole('region', { name: 'Your habitats' })
    await expect(panel.getByRole('article')).toHaveCount(1)
    const singleWidth = (await panel.getByRole('article').boundingBox())!.width
    inventory = snapshot
    snapshotRead = new Promise(resolve => { releaseSnapshot = resolve })
    await page.reload()
    await expect(page).toHaveURL(/\/settings\/habitats$/)
    await expect(panel).toBeVisible()
    const connecting = panel.getByRole('status', { name: 'Connecting to habitat updates' })
    await expect(connecting.locator('.trk-habitat .lt-skeleton').first()).toBeVisible()
    expect((await connecting.locator('.trk-habitat').first().boundingBox())!.width).toBeCloseTo(singleWidth, 0)
    await expect(connecting).toHaveText('')
    const motion = width === 1280
    if (motion) await page.emulateMedia({ reducedMotion: 'no-preference' })
    releaseSnapshot()
    await expect(panel.getByRole('article')).toHaveCount(4)
    const placeholders = panel.locator('.trk-habitat-grid[role="status"]')
    await expect(placeholders).toHaveCSS('animation-name', motion ? 'trk-habitats-out' : 'none')
    await expect(panel.getByRole('article').first()).toHaveCSS('animation-name', motion ? 'lt-fade-in' : 'none')
    await expect(placeholders).toBeHidden()
    const workspace = panel.getByRole('article', { name: 'Habitat workspace', exact: true })
    const sandbox = panel.getByRole('article', { name: 'Habitat sandbox', exact: true })
    const research = panel.getByRole('article', { name: 'Habitat research', exact: true })
    const native = panel.getByRole('article', { name: 'Habitat native', exact: true })
    await expect(native.locator('header strong')).toHaveText('Native')
    await expect(native.locator('header span')).toHaveText('native')
    await expect(workspace.locator('header strong')).toHaveText('Workspace')
    await expect(native).toContainText('Native execution')
    await expect(native.getByRole('button')).toHaveCount(0)
    await expect(workspace).toContainText('Not observed')
    for (const message of events) {
      if (message.name !== 'workspace' || message.phase === 'failed') continue
      sockets.at(-1)!.send(JSON.stringify(message))
      await expect(workspace.locator('.trk-habitat-phase')).toHaveText(({ unknown: 'Not observed', preparing: 'Preparing workspace', starting: 'Starting workspace', ready: 'Workspace ready', stopping: 'Releasing workspace', stopped: 'Workspace released' })[message.phase])
      await expect(research).toContainText('Not observed')
    }
    const failure = events.find(message => message.name === 'sandbox' && message.phase === 'failed')!
    sockets.at(-1)!.send(JSON.stringify(failure))
    await expect(sandbox).toHaveAttribute('data-phase', 'failed')
    await expect(sandbox).toContainText('Habitat startup failed; contact the operator.')
    await expect(sandbox.getByRole('link', { name: 'View triggering thread' })).toHaveAttribute('href', /\/threads\/[\da-f-]+/)
    await expect(workspace).toContainText('Workspace operations are isolated. Harness services may run on the host.')
    await expect(native).not.toContainText(/ready|released|failed/i)
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    const box = await panel.boundingBox()
    expect(box).not.toBeNull()
    expect(box!.x).toBeGreaterThanOrEqual(0)
    expect(box!.x + box!.width).toBeLessThanOrEqual(width + 1)
    await sandbox.scrollIntoViewIfNeeded()
    await page.screenshot({ path: `/private/tmp/habitats-failure-${width}.png` })

    const connections = sockets.length
    await sockets.at(-1)!.close({ code: 1012 })
    await expect(panel.getByRole('status')).toContainText('Last observed states are shown.')
    await expect(sandbox).toContainText('Environment failed')
    snapshotRead = new Promise(resolve => { releaseSnapshot = resolve })
    await panel.getByRole('button', { name: 'Reconnect habitats' }).click()
    await expect.poll(() => sockets.length).toBe(connections + 1)
    await expect(connecting.locator('.lt-skeleton')).toBeVisible()
    await expect(sandbox).toContainText('Environment failed')
    const preparing = events.find(message => message.name === 'workspace' && message.phase === 'preparing')!
    sockets.at(-1)!.send(JSON.stringify(preparing))
    releaseSnapshot()
    await expect(workspace).toContainText('Preparing workspace')
    await expect(sandbox).toContainText('Not observed')
    await expect(panel.getByRole('status')).toHaveCount(0)
    expect(requests.filter(path => path === '/api/habitats').length).toBeLessThanOrEqual(sockets.length * 2)
    expect(errors).toEqual([])
    await workspace.scrollIntoViewIfNeeded()
    await expect(workspace).toBeVisible()
    await page.screenshot({ path: `/private/tmp/habitats-reconnected-${width}.png` })

    sockets.at(-1)!.send(JSON.stringify(failure))
    const remove = sandbox.getByRole('button', { name: 'Delete', exact: true })
    const dialog = page.getByRole('dialog', { name: 'Delete sandbox?' })
    await expect(remove).toBeEnabled()
    await remove.click()
    await expect(dialog).toContainText('files and secrets stored only in “sandbox”')
    await expect(dialog).toContainText('Mounted projects and agent profiles are kept')
    await page.screenshot({ path: `/private/tmp/habitats-delete-${width}.png` })
    await dialog.getByRole('button', { name: 'Cancel' }).click()
    await expect(dialog).toBeHidden()
    await remove.click()
    await page.keyboard.press('Escape')
    await expect(dialog).toBeHidden()
    expect(releases).toEqual([])
    await remove.click()
    await dialog.getByRole('button', { name: 'Delete', exact: true }).click()
    await expect(dialog).toBeHidden()
    await expect(sandbox).toContainText('Sandbox deleted')
    await expect(sandbox).toHaveAttribute('data-phase', 'stopped')
    await expect(research).toContainText('Not observed')
    const release = workspace.getByRole('button', { name: 'Release workspace' })
    await expect(release).toBeDisabled()
    sockets.at(-1)!.send(JSON.stringify(events.find(message => message.name === 'workspace' && message.phase === 'ready')))
    await release.click()
    await expect(workspace).toContainText('Workspace released')
    expect(releases).toEqual(['/api/habitats/sandbox/runtime', '/api/habitats/workspace/runtime'])
    expect(errors).toEqual([])
  })
}
