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
    let release: () => void = () => {}
    const pending = new Promise<void>(resolve => { release = resolve })
    await page.routeWebSocket(/\/api\/trunkline\/live/, () => {})
    await page.route(url => url.pathname.startsWith('/api/'), async route => {
      const path = new URL(route.request().url()).pathname
      if (path === '/api/auth/me') return route.fulfill({ json: user })
      if (path === '/api/trunkline/profile') return route.fulfill({ json: { user, profiles: [], mcps: [] } })
      if (path === '/api/artifacts/config') return route.fulfill({ json: { path: '/artifacts' } })
      if (path === '/api/mcp') return route.fulfill({ json: [mcp] })
      if (path === `/api/mcp/${mcp.id}/catalog`) {
        statusReads++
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
    await expect(page).toHaveTitle('Trunkline · Octomate')
    await expect(page).toHaveURL(/\/settings\/mcp$/)
    await expect(page.getByRole('columnheader', { name: 'Connection', exact: true })).toBeVisible()
    await expect(page.getByRole('columnheader', { name: 'Catalog', exact: true })).toBeVisible()
    const cell = page.locator('.trk-mcp-catalog')
    const actions = page.locator('.trk-mcp-actions')
    const refresh = actions.getByRole('button', { name: 'Refresh Research catalog', exact: true })
    await expect(cell.getByRole('button')).toHaveCount(0)
    await expect(refresh).toHaveText('')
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
    expect(refreshes).toBe(1)
    await refresh.click()
    await expect(cell.getByRole('status').locator('[data-text-current]')).toHaveText('Failed')
    await expect(cell.getByRole('alert')).toHaveText('Saved tools kept')
    await expect(cell.getByRole('status')).toHaveAttribute('title', 'Upstream catalog discovery failed (TimeoutError)')
    await expect(page.getByRole('dialog')).toHaveCount(0)
    await expect(refresh).toBeEnabled()
    await refresh.click()
    await expect(cell.getByRole('alert')).toHaveText('Refresh request failed.')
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
    summary = { ...summary, available: false }
    await page.evaluate(() => window.dispatchEvent(new Event('visibilitychange')))
    await expect(cell.getByRole('status').locator('[data-text-current]')).toHaveText('Stale')
    expect(refreshes).toBe(3)
    await expect(page.getByRole('dialog')).toHaveCount(0)
    await page.screenshot({ path: `/private/tmp/octomate-mcp-catalog-column-${width}.png` })
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(errors).toEqual([])
  })
}

for (const width of [1440, 390]) {
  test(`load all eligible MCP catalogs (${width}px)`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    const now = '2026-12-09T10:00:00Z'
    const user = { id: 'owner', username: 'owner', name: 'Owner', nickname: null }
    const mcps: ApiMcp[] = ['Research', 'Notes', 'Disabled', 'Unlinked'].map((name, index) => ({
      id: `019b059d-b500-7000-8000-00000000000${index + 1}`, name, namespace: `personal/${name.toLowerCase()}`,
      url: 'https://mcp.example/mcp', instructions: '', tentacle_id: null,
      enabled: name !== 'Disabled', auth_kind: name === 'Unlinked' ? 'oauth' : 'none',
      created_at: now, updated_at: now,
    }))
    const refreshed: string[] = []
    let release: () => void = () => {}
    const pending = new Promise<void>(resolve => { release = resolve })
    await page.routeWebSocket(/\/api\/trunkline\/live/, () => {})
    await page.route(url => url.pathname.startsWith('/api/'), async route => {
      const path = new URL(route.request().url()).pathname
      if (path === '/api/auth/me') return route.fulfill({ json: user })
      if (path === '/api/trunkline/profile') return route.fulfill({ json: { user, profiles: [], mcps: [] } })
      if (path === '/api/artifacts/config') return route.fulfill({ json: { path: '/artifacts' } })
      if (path === '/api/mcp') return route.fulfill({ json: mcps })
      const mcp = mcps.find(item => path.startsWith(`/api/mcp/${item.id}/catalog`))
      if (mcp) {
        if (path.endsWith('/refresh')) {
          expect(route.request().method()).toBe('POST')
          refreshed.push(mcp.name)
          await pending
        }
        const loaded = refreshed.includes(mcp.name)
        const failed = loaded && mcp.name === 'Research'
        return route.fulfill({ json: {
          mcp_id: mcp.id, status: failed ? 'failure' : loaded ? 'success' : 'not_refreshed', available: loaded && !failed,
          profiles: [],
        } })
      }
      if (path.endsWith('/permissions')) return route.fulfill({ json: {} })
      if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
      return route.fulfill({ json: [] })
    })
    await page.goto('/settings/mcp')
    await expect(page).toHaveTitle('Trunkline · Octomate')
    const load = page.getByRole('button', { name: 'Load all', exact: true })
    await expect(load).toBeEnabled()
    expect(refreshed).toEqual([])
    await load.scrollIntoViewIfNeeded()
    const loadBounds = await load.boundingBox()
    const rowBounds = await page.locator('.trk-mcp-actions').first().boundingBox()
    expect(loadBounds).not.toBeNull()
    expect(rowBounds).not.toBeNull()
    expect(Math.abs(loadBounds!.x - rowBounds!.x)).toBeLessThan(1)
    await load.click()
    await expect.poll(() => refreshed.length).toBe(2)
    expect(refreshed.sort()).toEqual(['Notes', 'Research'])
    await expect(page.getByRole('button', { name: 'Loading…', exact: true })).toBeDisabled()
    for (const name of ['Notes', 'Research']) {
      await expect(page.getByRole('button', { name: `Refreshing ${name} catalog`, exact: true })).toBeDisabled()
    }
    release()
    await expect(load).toBeEnabled()
    await expect(page.locator('.trk-mcp-catalog-status [data-text-current]').filter({ hasText: /^Ready$/ })).toHaveCount(1)
    await expect(page.locator('.trk-mcp-catalog-status [data-text-current]').filter({ hasText: /^Failed$/ })).toHaveCount(1)
    await expect(page.getByRole('button', { name: 'Refresh Research catalog', exact: true })).toBeEnabled()
    await expect(page.getByRole('dialog')).toHaveCount(0)
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(errors).toEqual([])
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)
    await page.screenshot({ path: `/private/tmp/octomate-mcp-load-all-${width}.png` })
  })
}
