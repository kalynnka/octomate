import { expect, test } from '@playwright/test'

for (const [url, signedIn] of [['/', true], ['/threads/new', true], ['/threads/new', false]] as const) {
  test(`${url} stays usable during startup, then opens ${signedIn ? 'the draft' : 'sign-in'}`, async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 })
    let release!: () => void
    const session = new Promise<void>(resolve => { release = resolve })
    let releaseThreads!: () => void
    const threads = new Promise<void>(resolve => { releaseThreads = resolve })
    const requests: string[] = []
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    await page.routeWebSocket(/\/api\//, socket => { requests.push(new URL(socket.url()).pathname) })
    await page.route(url => url.pathname.startsWith('/api/'), async route => {
      const path = new URL(route.request().url()).pathname
      requests.push(path)
      if (path === '/api/auth/me') {
        await session
        return route.fulfill(signedIn ? { json: { id: 'owner', username: 'owner', name: 'Owner' } } : { status: 401 })
      }
      if (path === '/api/auth/refresh') return route.fulfill({ status: 401 })
      if (path === '/api/artifacts/config') return route.fulfill({ status: 503 })
      if (path.endsWith('/channels')) return route.fulfill({ json: [{ id: 'trunkline' }] })
      if (path.endsWith('/threads')) {
        await threads
        return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: '' } })
      }
      if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
      if (path.endsWith('/projects')) return route.fulfill({ json: { items: [{ id: 'core', name: 'Core', enabled: true }], total: 1, has_more: false } })
      return route.fulfill({ json: [] })
    })
    await page.goto(url, { waitUntil: 'domcontentloaded' })
    const header = page.locator('#trk-chathead')
    await expect(header).toBeVisible()
    const mounted = (await header.elementHandle())!
    await expect(page.locator('.trk-sbar')).toContainText('Checking session')
    const history = page.getByRole('status', { name: 'Loading thread', exact: true })
    await expect(history).toBeVisible()
    await expect(header.locator('.lt-skeleton')).toBeVisible()
    await expect(page.locator('.trk-tab-placeholder')).toBeVisible()
    await expect(page.locator('.trk-project-placeholder')).toBeVisible()
    await expect(page.locator('.trk-composer-placeholder')).toBeVisible()
    await expect(page.locator('.trk-timeline-placeholder')).toBeVisible()
    await expect(page.locator('.trk-channel-placeholder')).toHaveCount(3)
    await expect(page.locator('.trk-thread-loading')).toHaveCount(11)
    await expect(page.getByRole('button', { name: 'New trunkline thread' })).toBeDisabled()
    await expect(page.getByRole('button', { name: 'Settings', exact: true })).toBeDisabled()
    await expect(page.getByRole('status', { name: 'Loading threads' })).toBeVisible()
    await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
    await expect(page.getByRole('tabpanel', { name: 'Workspace', exact: true })).toBeVisible()
    const theme = header.getByRole('button', { name: /^Switch to (light|dark)$/ })
    const label = await theme.getAttribute('aria-label')
    await theme.click()
    await expect(theme).not.toHaveAttribute('aria-label', label!)
    await page.keyboard.press('Shift+Tab')
    expect(requests).toEqual(['/api/auth/me'])
    release()
    if (signedIn) {
      await expect(page.getByRole('button', { name: 'New trunkline thread' })).toBeEnabled()
      await expect(page.locator('#trk-channel-list .trk-thread-loading').first()).toBeVisible()
      const input = page.getByRole('textbox', { name: 'Directive', exact: true })
      if (url === '/') await expect(history).toBeVisible()
      else await expect(input).toBeVisible()
      await expect(page.locator('.trk-project-heading')).toHaveCount(0)
      releaseThreads()
      await expect(input).toBeVisible()
      await expect(page.locator('.trk-thread-loading, .trk-timeline-placeholder, .trk-composer-placeholder')).toHaveCount(0)
      await expect(page.locator('[data-project="core"] .trk-project-heading')).toBeVisible()
      await expect(history).toHaveCount(0)
      expect(await mounted.evaluate(node => node.isConnected)).toBe(true)
      // The sidebar and root share the first read. The second closes the gap while the socket opened.
      expect(requests.filter(path => path === '/api/trunkline/threads')).toHaveLength(2)
      expect(requests).not.toContain('/api/artifacts/config')
    } else {
      await expect(page.getByRole('heading', { name: 'Sign in.' })).toBeVisible()
      await expect(header).toHaveCount(0)
      expect(requests).toEqual(['/api/auth/me', '/api/auth/refresh'])
    }
    expect(errors).toEqual([])
  })
}
