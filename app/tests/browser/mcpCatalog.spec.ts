import { expect, test } from '@playwright/test'
import type { ApiMcp, ApiMcpCatalogSummary } from '../../src/lib/api/events'

for (const width of [1440, 390]) {
  test(`manually refresh an installed MCP catalog (${width}px)`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    await page.emulateMedia({ reducedMotion: width === 390 ? 'reduce' : 'no-preference' })
    await page.clock.install()
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('console', message => {
      if (message.text().includes('has been classified as a bounce tracker')) return
      if (message.type() === 'error' && /^Failed to load resource: the server responded with a status of 503 /.test(message.text())) return
      if (message.type() === 'error' || message.type() === 'warning') errors.push(message.text())
    })
    const user = { id: 'owner', username: 'owner', name: 'Owner', nickname: null }
    const now = '2026-12-09T10:00:00Z'
    const mcp: ApiMcp = {
      id: '019b059d-b500-7000-8000-000000000001', name: 'Research', namespace: 'personal/research',
      url: 'https://mcp.example/mcp', instructions: '', tentacle_id: null,
      enabled: true, auth_kind: 'none', created_at: now, updated_at: now,
    }
    let summary: ApiMcpCatalogSummary = {
      mcp_id: mcp.id, status: 'not_refreshed', available: false,
      profiles: (['auto', 'legacy'] as const).map(mode => ({
        mode, mcp_app: false, available: false,
        revision: null, refreshed_at: null, last_refresh: null,
      })),
    }
    let refreshes = 0
    let statusReads = 0
    let statusUnavailable = false
    let release: () => void = () => {}
    const pending = new Promise<void>(resolve => { release = resolve })
    await page.routeWebSocket(/\/api\/live/, () => {})
    await page.route(url => url.pathname.startsWith('/api/'), async route => {
      const path = new URL(route.request().url()).pathname
      if (path === '/api/auth/me') return route.fulfill({ json: user })
      if (path === '/api/system/profile') return route.fulfill({ json: { user, profiles: [], mcps: [] } })
      if (path === '/api/artifacts/config') return route.fulfill({ json: { path: '/artifacts' } })
      if (path === '/api/threads') return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: '' } })
      if (path === '/api/mcp') return route.fulfill({ json: [mcp] })
      if (path === `/api/mcp/${mcp.id}/namespace`) {
        expect(route.request().method()).toBe('PATCH')
        mcp.namespace = route.request().postDataJSON().namespace
        return route.fulfill({ json: mcp })
      }
      if (path === `/api/mcp/${mcp.id}/catalog`) {
        statusReads++
        if (statusUnavailable) return route.fulfill({ status: 503, json: { detail: 'Catalog storage unavailable.' } })
        return route.fulfill({ json: summary })
      }
      if (path === `/api/mcp/${mcp.id}/catalog/refresh`) {
        expect(route.request().method()).toBe('POST')
        expect(route.request().headers()['x-octomate-request']).toBe('1')
        refreshes++
        if (refreshes === 1) await pending
        if (refreshes === 3) return route.fulfill({ status: 503, json: { detail: 'Catalog storage unavailable.' } })
        summary = {
          ...summary, available: true, status: refreshes === 1 ? 'success' : 'failure',
          profiles: summary.profiles.map(profile => ({
            ...profile, available: true, revision: mcp.id, refreshed_at: now,
            last_refresh: refreshes === 1
              ? { status: 'success', attempted_at: now, completed_at: now }
              : { status: 'failure', attempted_at: now, completed_at: now, error: 'Upstream catalog discovery failed (TimeoutError)' },
          })),
        }
        return route.fulfill({ json: summary })
      }
      if (path.endsWith('/permissions')) return route.fulfill({ json: {} })
      if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
      return route.fulfill({ json: [] })
    })
    await page.goto('/settings/mcp')
    await expect(page).toHaveTitle('Octomate')
    await expect(page).toHaveURL(/\/settings\/mcp$/)
    await expect(page.getByRole('button', { name: 'Reload all', exact: true })).toHaveCount(0)
    await page.getByRole('button', { name: '+ Install MCP', exact: true }).click()
    const dialog = page.getByRole('dialog')
    const namespaceInput = dialog.getByRole('textbox', { name: 'Namespace', exact: true })
    for (const namespace of ['slack', 'work/slack']) {
      await namespaceInput.fill(namespace)
      await expect(dialog.locator('.trk-dialog-summary dd').last()).toHaveText(namespace)
      expect(await namespaceInput.evaluate((input: HTMLInputElement) => input.checkValidity())).toBe(true)
    }
    await namespaceInput.fill('work/team/slack')
    expect(await namespaceInput.evaluate((input: HTMLInputElement) => input.checkValidity())).toBe(false)
    await dialog.getByRole('button', { name: 'Close MCP installation' }).click()
    await expect(dialog).toHaveCount(0)
    await expect(page.getByRole('columnheader', { name: 'Connection', exact: true })).toBeVisible()
    await expect(page.getByRole('columnheader', { name: 'Catalog', exact: true })).toBeVisible()
    const cell = page.locator('.trk-mcp-catalog')
    const actions = page.locator('.trk-table-actions')
    const refresh = actions.getByRole('button', { name: 'Refresh Research catalog', exact: true })
    await expect(cell.getByRole('button')).toHaveCount(0)
    await expect(refresh).toHaveText('Refresh')
    const remove = actions.getByRole('button', { name: /^Remove / })
    await expect(remove).toHaveText('Remove')
    const widthBefore = await remove.evaluate(button => button.clientWidth)
    await remove.click()
    const confirm = actions.getByRole('button', { name: 'Confirm remove' })
    await expect(confirm.locator('[data-text-current]')).toHaveText('Confirm')
    await expect(confirm).toHaveJSProperty('clientWidth', widthBefore)
    await page.clock.fastForward(3001)
    await expect(remove).toBeVisible()
    await expect(actions.getByRole('button')).toHaveCount(2)
    await expect(cell.getByRole('status')).toHaveText('Unprepared')
    expect(refreshes).toBe(0)
    const readsBeforeRefresh = statusReads
    await refresh.press('Enter')
    await expect(actions.getByRole('button', { name: 'Refreshing Research catalog', exact: true })).toBeDisabled()
    await expect(cell.getByRole('status').locator('[data-text-current]')).toHaveText('Refreshing')
    await expect(actions.getByRole('button', { name: 'Refreshing Research catalog', exact: true }).locator('svg')).toHaveCSS('animation-name', width === 390 ? 'none' : 'lt-spin')
    await page.clock.fastForward(15_001)
    expect(statusReads).toBe(readsBeforeRefresh)
    release()
    await expect(cell.getByRole('status').locator('[data-text-current]')).toHaveText('Ready')
    const connection = page.locator('.trk-mcp-connection > span')
    await expect(cell.getByRole('status')).toHaveCSS('color', await connection.evaluate(element => getComputedStyle(element).color))
    await expect(cell.getByRole('status')).toHaveCSS('font-weight', await connection.evaluate(element => getComputedStyle(element).fontWeight))
    await expect(cell.locator('i')).toHaveCSS('background-color', await connection.locator('i').evaluate(element => getComputedStyle(element).backgroundColor))
    expect(refreshes).toBe(1)
    await refresh.click()
    await expect(cell.getByRole('status').locator('[data-text-current]')).toHaveText('Failed')
    await expect(cell.getByRole('alert')).toHaveCount(0)
    await expect(cell.getByRole('status')).not.toHaveAttribute('title')
    await expect(page.getByRole('dialog')).toHaveCount(0)
    await expect(refresh).toBeEnabled()
    await refresh.click()
    await expect(cell.getByRole('status').locator('[data-text-current]')).toHaveText('Failed')
    await expect(cell.getByRole('alert')).toHaveCount(0)
    expect(refreshes).toBe(3)

    summary = {
      ...summary, status: 'success', available: true,
      profiles: summary.profiles.map(profile => ({ ...profile,
        last_refresh: { status: 'success', attempted_at: now, completed_at: now },
      })),
    }
    const readsBeforePoll = statusReads
    await page.clock.fastForward(15_001)
    await expect.poll(() => statusReads).toBeGreaterThan(readsBeforePoll)
    await expect(cell.getByRole('status').locator('[data-text-current]')).toHaveText('Ready')
    await expect(cell.getByRole('alert')).toHaveCount(0)
    expect(refreshes).toBe(3)
    for (const namespace of ['research', 'work/research']) {
      await page.getByRole('button', { name: mcp.namespace, exact: true }).click()
      await page.getByRole('textbox', { name: 'Research namespace', exact: true }).fill(namespace)
      await page.getByRole('button', { name: 'Save', exact: true }).click()
      await expect(page.getByRole('button', { name: namespace, exact: true })).toBeVisible()
      await expect(cell.getByRole('status').locator('[data-text-current]')).toHaveText('Ready')
      expect(refreshes).toBe(3)
    }
    summary = { ...summary, available: false }
    await page.evaluate(() => window.dispatchEvent(new Event('visibilitychange')))
    await expect(cell.getByRole('status').locator('[data-text-current]')).toHaveText('Stale')
    expect(refreshes).toBe(3)
    statusUnavailable = true
    await page.clock.fastForward(15_001)
    await expect(cell.getByRole('status').locator('[data-text-current]')).toHaveText('Unknown')
    await expect(cell.getByRole('alert')).toHaveCount(0)
    await expect(cell).not.toContainText('Could not read saved status.')
    await expect(page.getByRole('dialog')).toHaveCount(0)
    await page.screenshot({ path: `/private/tmp/octomate-mcp-catalog-column-${width}.png` })
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(errors).toEqual([])
  })
}
