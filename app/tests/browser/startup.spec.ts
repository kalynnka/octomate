import { expect, test } from '@playwright/test'

test('only nearby project pages load, with at most four initial requests in flight', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 1200 })
  const items = Array.from({ length: 100 }, (_, i) => ({ id: `p${i}`, name: `Project ${i}`, enabled: true }))
  const requested: string[] = []
  let release!: () => void
  const pending = new Promise<void>(resolve => { release = resolve })
  await page.routeWebSocket(/\/api\//, () => {})
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const { pathname, searchParams } = new URL(route.request().url())
    if (pathname === '/api/auth/me') return route.fulfill({ json: { id: 'owner', username: 'owner', name: 'Owner' } })
    if (pathname === '/api/projects') return route.fulfill({ json: { items, total: items.length, has_more: false } })
    if (pathname.endsWith('/channels')) return route.fulfill({ json: [{ id: 'trunkline' }] })
    if (pathname.endsWith('/threads')) {
      if (searchParams.has('project_id')) {
        requested.push(JSON.parse(searchParams.get('project_id')!).in[0])
        await pending
      }
      return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: '' } })
    }
    return route.fulfill({ json: [] })
  })
  await page.goto('/threads/new', { waitUntil: 'domcontentloaded' })
  await expect(page.locator('.trk-project-loading')).toHaveCount(4)
  await expect(page.locator('.trk-rail-mode')).toHaveText(['All', 'Live', 'Recent', 'Archived'])
  await expect.poll(() => [...requested].sort()).toEqual(['p0', 'p1', 'p2', 'p3'])
  release()
  await expect(page.locator('#trk-project-p4')).toHaveAttribute('aria-busy', 'false')
  expect(requested).not.toContain('p99')
  await page.locator('#trk-channel-list').evaluate(list => list.scrollTo({ top: list.scrollHeight, behavior: 'instant' }))
  await expect.poll(() => requested.includes('p99')).toBe(true)
})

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
      const { pathname: path, searchParams } = new URL(route.request().url())
      requests.push(path)
      if (path === '/api/auth/me') {
        await session
        return route.fulfill(signedIn ? { json: { id: 'owner', username: 'owner', name: 'Owner' } } : { status: 401 })
      }
      if (path === '/api/auth/refresh') return route.fulfill({ status: 401 })
      if (path === '/api/artifacts/config') return route.fulfill({ status: 503 })
      if (path.endsWith('/channels')) return route.fulfill({ json: [{ id: 'trunkline' }] })
      if (path.endsWith('/threads')) {
        if (searchParams.has('project_id')) {
          expect(searchParams.get('limit')).toBe('5')
          expect(JSON.parse(searchParams.get('status')!)).toEqual({ eq: 'active' })
          expect(JSON.parse(searchParams.get('parent_thread_id')!)).toEqual({ is_null: true })
          const [project] = JSON.parse(searchParams.get('project_id')!).in
          if (project === 'core') await threads
          return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: '' } })
        }
        await threads
        return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: '' } })
      }
      if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
      if (path.endsWith('/projects')) return route.fulfill({ json: { items: [
        { id: 'core', name: 'Core', enabled: true }, { id: 'other', name: 'Other', enabled: true },
      ], total: 2, has_more: false } })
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
    await expect(page.getByRole('button', { name: 'New thread', exact: true })).toBeDisabled()
    await expect(page.getByRole('button', { name: 'Settings', exact: true })).toBeDisabled()
    await expect(page.getByRole('status', { name: 'Loading threads' })).toBeVisible()
    await page.getByRole('tab', { name: 'Workspace', exact: true }).click()
    await expect(page.getByRole('tabpanel', { name: 'Workspace', exact: true })).toBeVisible()
    const theme = page.getByRole('button', { name: 'Toggle theme' })
    await theme.press('Enter')
    await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark')
    await expect(theme).toHaveCSS('outline-style', 'solid')
    await theme.press('Space')
    await expect(page.locator('html')).not.toHaveAttribute('data-theme')
    await page.keyboard.press('Shift+Tab')
    expect(requests).toEqual(['/api/auth/me'])
    release()
    if (signedIn) {
      await expect(page.getByRole('button', { name: 'New thread', exact: true })).toBeEnabled()
      const core = page.locator('[data-project="core"]')
      await expect(core.getByRole('status', { name: 'Loading threads' })).toHaveCSS('opacity', '1')
      await expect(core.locator('.trk-project-reserved')).toBeVisible()
      await expect(page.locator('#trk-project-other')).toHaveAttribute('aria-busy', 'false')
      const input = page.getByRole('textbox', { name: 'Directive', exact: true })
      if (url === '/') await expect(history).toBeVisible()
      else await expect(input).toBeVisible()
      const groups = url === '/' ? ['Core', 'Other'] : ['Core', 'Other', 'Recent']
      await expect(page.locator('.trk-project-toggle')).toHaveText(groups)
      releaseThreads()
      await expect(input).toBeVisible()
      await expect(page.locator('.trk-thread-loading, .trk-timeline-placeholder, .trk-composer-placeholder')).toHaveCount(0)
      await expect(core.getByRole('status')).toHaveCount(0)
      await expect(core.locator('.trk-project-reserved')).toHaveCount(0)
      await expect(history).toHaveCount(0)
      expect(await mounted.evaluate(node => node.isConnected)).toBe(true)
      // The opening read, socket catch-up and two independent project pages.
      expect(requests.filter(path => path === '/api/threads')).toHaveLength(4)
      expect(requests).not.toContain('/api/artifacts/config')
    } else {
      await expect(page.getByRole('heading', { name: 'Sign in.' })).toBeVisible()
      await expect(header).toHaveCount(0)
      expect(requests).toEqual(['/api/auth/me', '/api/auth/refresh'])
    }
    expect(errors).toEqual([])
  })
}
