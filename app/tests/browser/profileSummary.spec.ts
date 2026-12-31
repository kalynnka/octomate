import { test, expect } from '@playwright/test'

test('the status bar account menu opens Profiles and supports retrying sign-out', async ({ page }) => {
  const user = { id: 'owner', username: 'test', name: 'Test User', nickname: null }
  let attempts = 0
  await page.routeWebSocket(/\/api\/live/, () => {})
  await page.route(url => url.pathname.startsWith('/api/'), route => {
    switch (new URL(route.request().url()).pathname) {
      case '/api/auth/me': return route.fulfill({ json: user })
      case '/api/auth/logout':
        expect(route.request().method()).toBe('POST')
        return ++attempts === 1 ? route.fulfill({ status: 500, json: {} }) : route.fulfill({ status: 204 })
      case '/api/system/profile': return route.fulfill({ json: { user, profiles: [], mcps: [] } })
      case '/api/artifacts/config': return route.fulfill({ json: { path: '/artifacts' } })
      case '/api/threads': return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: '' } })
      default: return route.fulfill({ json: [] })
    }
  })
  await page.goto('/settings/channels')
  const account = page.getByRole('button', { name: '@test', exact: true })
  const menu = page.getByRole('menu', { name: 'Account' })
  const profile = menu.getByRole('menuitem', { name: 'Profile' })
  const logout = menu.getByRole('menuitem', { name: 'Sign out' })
  await account.press('Enter')
  await expect(profile).toBeFocused()
  const trigger = (await account.boundingBox())!
  const popup = (await menu.boundingBox())!
  expect(popup.x + popup.width).toBeGreaterThan(trigger.x)
  expect(popup.y + popup.height).toBeLessThan(trigger.y)
  await page.keyboard.press('ArrowDown')
  await expect(logout).toBeFocused()
  await page.keyboard.press('Escape')
  await expect(menu).toBeHidden()
  await expect(account).toBeFocused()
  await account.click()
  await profile.click()
  await expect(menu).toBeHidden()
  await expect(page).toHaveURL(/\/settings\/profile$/)
  await account.click()
  await logout.click()
  await expect(menu.getByRole('alert')).toContainText('Sign-out failed')
  await logout.click()
  await expect(page.getByRole('button', { name: /Sign in/ })).toBeVisible()
  await expect(account).toHaveCount(0)
})

test('profile page places the dossier stack on the left and channel profiles on the right', async ({ page }) => {
  await page.setViewportSize({ width: 1600, height: 900 })
  await page.addInitScript(() => {
    window.localStorage.setItem('trk-theme', 'dark')
  })
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  page.on('console', message => { if (['error', 'warning'].includes(message.type())) errors.push(message.text()) })
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({ contentType: 'text/css', body: '' }))
  await page.routeWebSocket(/\/api\/live/, () => {})
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const path = new URL(route.request().url()).pathname
    if (path === '/api/auth/me') {
      return route.fulfill({ json: { id: '01a0c7f3-29bd-7850-8cd9-f34654d743d2', username: 'test', name: 'test', nickname: null } })
    }
    if (path === '/api/artifacts/config') return route.fulfill({ json: { path: '/artifacts' } })
    if (path === '/api/system/profile') {
      return route.fulfill({
        json: {
          user: { id: '01a0c7f3-29bd-7850-8cd9-f34654d743d2', username: 'test', name: 'test', nickname: null },
          profiles: [
            { id: 'p-1', channel_tentacle_id: 'trunkline', channel_user_id: 'u-1', user_id: '01a0c7f3-29bd-7850-8cd9-f34654d743d2', name: 'test', nickname: null, gender: null, age: null, title: null },
            { id: 'p-2', channel_tentacle_id: 'claude', channel_user_id: 'u-2', user_id: '01a0c7f3-29bd-7850-8cd9-f34654d743d2', name: 'test', nickname: null, gender: null, age: null, title: null },
            { id: 'p-3', channel_tentacle_id: 'slack', channel_user_id: 'u-3', user_id: '01a0c7f3-29bd-7850-8cd9-f34654d743d2', name: 'kalynnka', nickname: null, gender: null, age: null, title: null },
            { id: 'p-4', channel_tentacle_id: 'codex', channel_user_id: 'u-4', user_id: '01a0c7f3-29bd-7850-8cd9-f34654d743d2', name: 'test', nickname: null, gender: null, age: null, title: null },
          ],
          mcps: [],
        },
      })
    }
    if (path === '/api/auth/profile-authorizations') {
      return route.fulfill({ json: [{ id: 'lark', type: 'lark' }, { id: 'discord', type: 'discord' }] })
    }
    if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
    if (path.endsWith('/permissions')) return route.fulfill({ json: {} })
    if (path === '/api/threads') return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: '' } })
    if (path === '/api/system/channels') return route.fulfill({ json: [
      { id: 'slack', kind: 'SlackTentacle' }, { id: 'team-chat', kind: 'SlackTentacle' },
    ] })
    if (['/api/agents/routes', '/api/agents', '/api/mcp', '/api/mcp/tentacles'].includes(path)) {
      return route.fulfill({ json: [] })
    }
    if (path === '/api/projects') return route.fulfill({ json: { items: [], total: 0, has_more: false } })
    if (path === '/api/system/profile/preferences') return route.fulfill({ json: {} })
    return route.fulfill({ status: 404, json: { detail: `Unmocked test API: ${path}` } })
  })

  await page.goto('/settings/channels')
  await expect(page.locator('.trk-settings-content tbody td')).toHaveText(['slack', 'Slack', 'kalynnka', 'team-chat', 'Slack', '—'])
  await page.getByRole('button', { name: 'Manage profiles' }).click()
  await expect(page.getByRole('group', { name: 'Account', exact: true }).getByRole('button', { name: /Profiles identities/ })).toHaveAttribute('aria-current', 'page')
  await expect(page).toHaveURL(/\/settings\/profile$/)
  const picker = page.getByRole('group', { name: 'Choose a profile' })
  await expect(picker).toBeVisible()

  const stackBox = await page.locator('.trk-profile-stack').boundingBox()
  const pickerBox = await picker.boundingBox()
  expect(stackBox).not.toBeNull()
  expect(pickerBox).not.toBeNull()
  // Dossier stack on the left, profiles index on the right.
  expect(pickerBox!.x).toBeGreaterThan(stackBox!.x + stackBox!.width - 1)
  expect(Math.abs(pickerBox!.y - stackBox!.y)).toBeLessThan(8)

  await page.screenshot({ path: '/private/tmp/trk-settings-profile.png' })

  await picker.getByRole('button', { name: 'Show Slack profile for kalynnka' }).click()
  await expect(page.locator('#trk-profile-card-p-3')).toHaveAttribute('data-front', 'true')

  await expect(page.locator('vite-error-overlay')).toHaveCount(0)
  expect(errors).toEqual([])
})

test('connecting a channel refreshes the profile promptly once the server completes OAuth', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.addInitScript(() => {
    window.open = () => ({ opener: null, closed: false, close() {}, location: { replace() {} } } as unknown as Window)
  })
  const profiles = [
    { id: 'p-1', channel_tentacle_id: 'trunkline', channel_user_id: 'u-1', user_id: 'owner', name: 'test', nickname: null, gender: null, age: null, title: null },
  ]
  let threadFetches = 0
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  page.on('console', message => { if (['error', 'warning'].includes(message.type())) errors.push(message.text()) })
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({ contentType: 'text/css', body: '' }))
  await page.routeWebSocket(/\/api\/live/, () => {})
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const path = new URL(route.request().url()).pathname
    if (path === '/api/auth/me') return route.fulfill({ json: { id: 'owner', username: 'test', name: 'test', nickname: null } })
    if (path === '/api/artifacts/config') return route.fulfill({ json: { path: '/artifacts' } })
    if (path === '/api/system/profile') {
      return route.fulfill({ json: { user: { id: 'owner', username: 'test', name: 'test', nickname: null }, profiles, mcps: [] } })
    }
    if (path === '/api/auth/profile-authorizations') {
      return route.fulfill({ json: [{ id: 'discord', type: 'discord' }] })
    }
    if (path === '/api/auth/profile-authorizations/discord' && route.request().method() === 'POST') {
      return route.fulfill({ json: { authorization_uri: 'https://discord.example/oauth', expires_at: '2099-01-01T00:00:00Z' } })
    }
    if (path === '/api/threads') {
      threadFetches += 1
      return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: '' } })
    }
    if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
    if (path.endsWith('/permissions')) return route.fulfill({ json: {} })
    if (['/api/system/channels', '/api/agents/routes', '/api/agents', '/api/mcp', '/api/mcp/tentacles'].includes(path)) {
      return route.fulfill({ json: [] })
    }
    if (path === '/api/projects') return route.fulfill({ json: { items: [], total: 0, has_more: false } })
    if (path === '/api/system/profile/preferences') return route.fulfill({ json: {} })
    return route.fulfill({ status: 404, json: { detail: `Unmocked test API: ${path}` } })
  })

  await page.goto('/settings/profile')
  const picker = page.getByRole('group', { name: 'Choose a profile' })
  const connectDiscord = picker.getByRole('button', { name: /Connect Discord/ })
  await expect(connectDiscord).toBeVisible()
  const threadsBefore = threadFetches

  await connectDiscord.click()
  await expect(connectDiscord).toContainText('Waiting for authorization…')

  // Simulate out-of-band server OAuth callback completion, then returning focus to the Trunkline tab.
  profiles.push({
    id: 'p-discord',
    channel_tentacle_id: 'discord',
    channel_user_id: '99887766',
    user_id: 'owner',
    name: 'Discord Tester',
    nickname: null,
    gender: null,
    age: null,
    title: null,
  })
  await page.evaluate(() => window.dispatchEvent(new Event('focus')))

  await expect(picker.getByRole('button', { name: 'Show Discord profile for Discord Tester' })).toBeVisible({ timeout: 3000 })
  await expect(picker.getByRole('button', { name: /Connect Discord/ })).toHaveCount(0)
  await expect(page.locator('#trk-profile-card-p-discord')).toHaveAttribute('data-front', 'true')
  await expect.poll(() => threadFetches).toBeGreaterThan(threadsBefore)

  await expect(page.locator('vite-error-overlay')).toHaveCount(0)
  expect(errors).toEqual([])
})
