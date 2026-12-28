import { pageOf, threadDetail } from './threadDetail'
import { test, expect, type WebSocketRoute } from '@playwright/test'
import type { ApiThread, ApiThreadMessage, ThreadOperations, WireEvent } from '../../src/lib/api/events'

const timestamp = '2026-10-17T08:00:00Z'
const thread: ApiThread = {
  id: 'thread-a', kind: 'thread', chat_type: 'thread', chat_id: 'owner',
  channel_tentacle_id: 'trunkline', channel_thread_id: 'thread-key', title: 'Reconnect in place',
  project_id: null, status: 'active', created_at: timestamp, updated_at: timestamp, handoffs: [],
}
const messages: ApiThreadMessage[] = Array.from({ length: 40 }, (_, index) => ({
  kind: 'message', id: `saved-${String(index).padStart(2, '0')}`, thread_id: thread.id, platform_message_id: null,
  reply_id: '', happened_at: timestamp, direction: 'inbound', actor_kind: 'human',
  agent_tentacle_id: null, sender: null, segments: [], created_at: timestamp,
  message_text: `Earlier message ${index}. ${'This message stays in the conversation. '.repeat(10)}`,
}))

for (const width of [1280, 390]) {
  test(`returning to the tab restores live updates without remounting the conversation (${width}px)`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    await page.emulateMedia({ colorScheme: width === 390 ? 'dark' : 'light', reducedMotion: width === 390 ? 'reduce' : 'no-preference' })
    await page.clock.install()
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
    const sockets = new Map<string, WebSocketRoute[]>()
    const requests: string[] = []
    const chatReads: URLSearchParams[] = []
    const missed: ApiThreadMessage[] = []
    let health = 200
    const writes: string[] = []
    let snapshot: Promise<void> | undefined
    let releaseSnapshot!: () => void
    let navigations = 0
    page.on('framenavigated', frame => { if (frame === page.mainFrame()) navigations++ })
    await page.routeWebSocket(/\/api\/live/, socket => {
      const url = new URL(socket.url())
      const key = url.searchParams.has('thread_id') ? 'thread' : url.pathname.split('/').at(-1)!
      sockets.set(key, [...(sockets.get(key) ?? []), socket])
    })
    await page.route(url => url.pathname.startsWith('/api/'), async route => {
      const path = new URL(route.request().url()).pathname
      requests.push(path)
      if (route.request().method() !== 'GET') writes.push(path)
      if (path === '/api/projects') return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: '' } })
      if (path === '/api/auth/me') return route.fulfill({ json: { id: 'owner', username: 'owner', name: 'Owner', nickname: null } })
      if (path === '/api/system/profile/preferences') return route.fulfill({ json: {} })
      if (path === '/api/files/limits') return route.fulfill({ json: { max_files_per_message: 16, max_file_size: 100_000_000 } })
      if (path === '/api/artifacts/config') return route.fulfill({ json: { path: '/artifacts' } })
      if (path === '/api/threads') {
        await snapshot
        return route.fulfill({ json: { items: [thread], total: 1, has_more: false, next_cursor: '' } })
      }
      if (path.endsWith('/detail')) return route.fulfill({ json: threadDetail(thread, { unbound: pageOf([...messages].reverse(), 41, 'previous') }) })
      if (path === '/api/threads/thread-a') return route.fulfill({ json: thread })
      if (path.endsWith('/thread-a/messages')) {
        const params = new URL(route.request().url()).searchParams
        chatReads.push(params)
        if (params.has('id')) return route.fulfill({ json: { items: missed, total: missed.length, has_more: false, next_cursor: '' } })
        const older = params.has('cursor')
        const items = older ? [{ ...messages[0], id: 'older' }] : [...messages].reverse()
        return route.fulfill({ json: { items, total: 41, has_more: !older, next_cursor: older ? '' : 'previous' } })
      }
      if (path.endsWith('/thread-a/conversations/messages')) return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: null } })
      if (path.endsWith('/thread-a/projects')) return route.fulfill({ json: [] })
      if (path.endsWith('/thread-a/usage')) return route.fulfill({ json: {} })
      if (path === '/api/system/health') return route.fulfill({ status: health, json: { ok: health === 200 } })
      if (path === '/api/agents/permissions') return route.fulfill({ json: {} })
      if (path.endsWith('/thread-a/operations')) return route.fulfill({ json: {
        source: null, barred: {},
        teleport: { destinations: [], here: null, routes: {}, reason: 'No destinations' },
        summon: { destinations: [], here: null, routes: {}, reason: 'No agents' },
      } satisfies ThreadOperations })
      if (['/api/system/channels', '/api/agents/routes', '/api/agents',
        '/api/threads/thread-a/conversations', '/api/threads/thread-a/batches'].includes(path)) {
        return route.fulfill({ json: [] })
      }
      return route.fulfill({ status: 404, json: { detail: 'Unmocked test API' } })
    })
    await page.goto('/threads/thread-a')
    await expect(page).toHaveTitle(/Octomate/i)
    const notice = page.locator('.trk-thread-list-alert')
    const banner = page.locator('.trk-connection-motion')
    // A first connection is not news: the banner is for live updates that were lost and came back.
    await expect.poll(() => [...sockets.keys()].sort()).toEqual(['activity', 'thread', 'user'])
    await expect(page.locator('#pm-saved-39')).toBeVisible()
    await expect(banner).toHaveCount(0)
    const bar = page.locator('.trk-sbar')
    const api = bar.getByRole('status')
    const time = bar.locator('time')
    await expect(api).toHaveText('API connected')
    await expect(time).toHaveText(/^\d\d:\d\d:\d\d$/)
    const before = await time.innerText()
    const bounds = await time.boundingBox()
    await page.clock.fastForward(1201)
    await expect(time).not.toHaveText(before)
    expect(await time.boundingBox()).toEqual(bounds)
    expect(await time.evaluate(el => el.getAnimations({ subtree: true }).length)).toBe(0)
    await expect(bar.getByText(/^UTC[+-]/)).toBeVisible()
    await expect(page.locator('#trk-mgmt-panel a')).toHaveCSS('border-bottom-width', '0px')
    await expect(bar).not.toContainText('#trunkline')
    await expect(page.locator('[title="current session of this thread"]')).toHaveCount(0)
    expect(await bar.evaluate(el => el.clientWidth >= el.scrollWidth && el.getBoundingClientRect().width === innerWidth)).toBe(true)
    await bar.screenshot({ path: `/private/tmp/inky-status-${width}.png` })
    await expect(banner).toHaveCount(0)
    const log = page.locator('#trk-chatlog')
    const saved = page.locator('#pm-saved-39')
    await expect(saved).toBeVisible()
    const original = await saved.elementHandle()
    const composer = page.getByPlaceholder('directive… or / for commands')
    await composer.fill('Keep this unsent draft')
    await page.evaluate(() => document.fonts.ready)
    await expect.poll(() => chatReads.some(params => params.has('cursor'))).toBe(true)
    await expect(log.locator('#pm-older')).toHaveCount(0)
    await log.evaluate(async el => {
      el.scrollTop = 400
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
    })
    await expect(log.locator('#pm-older')).toHaveCount(1)
    const scrollTop = await log.evaluate(el => el.scrollTop)
    await expect.poll(() => [...sockets.keys()].sort()).toEqual(['activity', 'thread', 'user'])
    const connected = Object.fromEntries([...sockets].map(([key, values]) => [key, values.length]))
    const historyReads = requests.filter(path => path.startsWith('/api/threads/thread-a')).length

    // An ordinary activation leaves healthy sockets alone.
    await page.evaluate(() => {
      document.dispatchEvent(new Event('visibilitychange'))
      window.dispatchEvent(new Event('focus'))
    })
    expect(Object.fromEntries([...sockets].map(([key, values]) => [key, values.length]))).toEqual(connected)
    await expect(notice).toHaveCount(0)
    await page.evaluate(() => {
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' })
      document.dispatchEvent(new Event('visibilitychange'))
    })
    for (const values of sockets.values()) await values.at(-1)!.close({ code: 1012, reason: 'Connection lost while backgrounded' })
    await expect(page.getByRole('button', { name: 'Reconnect', exact: true })).toBeVisible()
    missed.push({ ...messages[0], id: 'saved-40', message_text: 'Sent while disconnected.' })
    snapshot = new Promise(resolve => { releaseSnapshot = resolve })
    await page.evaluate(() => {
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' })
      document.dispatchEvent(new Event('visibilitychange'))
      window.dispatchEvent(new Event('focus'))
    })
    for (const key of ['thread', 'activity', 'user']) await expect.poll(() => sockets.get(key)?.length).toBe(connected[key] + 1)
    await expect(notice).toHaveAttribute('role', 'status')
    await expect(notice.locator('strong [data-text-current]')).toHaveText('Reconnecting…')
    await expect(banner).toHaveCSS('animation-name', width === 390 ? 'lt-fade-in' : 'lt-fade-up, trk-dock-open')
    await expect(page.getByRole('button', { name: 'Connecting…', exact: true })).toBeDisabled()
    await expect(notice.locator('svg')).toHaveCSS('animation-name', width === 390 ? 'none' : 'lt-spin')
    await expect(banner).toHaveCSS('opacity', '1')
    await expect(notice.locator('strong [data-text-current]')).toHaveCSS('opacity', '1')
    await page.screenshot({ path: `/private/tmp/trunkline-reconnecting-${width}.png` })
    releaseSnapshot()
    await expect(notice).toHaveAttribute('data-connected', 'true')
    await expect(notice).toHaveAttribute('role', 'status')
    await expect(notice.locator('strong [data-text-current]')).toHaveText('Live updates connected.')
    await expect(banner).toHaveCSS('animation-name', width === 390 ? 'lt-fade-in, lt-fade-out' : 'lt-fade-up, trk-dock-open, trk-connection-out, trk-dock-shut')
    await expect(banner).toHaveCSS('animation-duration', width === 390 ? '0.08s, 0.08s' : '0.24s, 0.24s, 0.38s, 0.38s')
    await expect(banner).toHaveCSS('animation-delay', width === 390 ? '0s, 1.12s' : '0s, 0s, 0.8s, 0.8s')
    await expect(notice.getByRole('button')).toHaveCount(0)
    await expect(page.getByRole('alert')).toHaveCount(0)
    await expect(composer).toHaveValue('Keep this unsent draft')
    expect(await saved.evaluate((current, previous) => current === previous, original)).toBe(true)
    expect(await log.evaluate(el => el.scrollTop)).toBe(scrollTop)
    await expect(log.locator('#pm-saved-40')).toHaveCount(1)
    await expect(log.locator('#pm-saved-00')).toHaveCount(1)
    const after = { unbound: 'true', id: '{"gt":"saved-39"}', order_by: '+id', limit: '40' }
    await expect(log.locator('#pm-older')).toHaveCount(1)
    expect(chatReads.filter(params => params.has('cursor')).map(params => Object.fromEntries(params)))
      .toEqual([{ unbound: 'true', cursor: 'previous', limit: '80' }])
    expect(chatReads.filter(params => !params.has('cursor')).map(params => Object.fromEntries(params)))
      .toEqual([after])
    const refreshed = requests.filter(path => path.startsWith('/api/threads/thread-a')).slice(historyReads)
    expect(refreshed.sort()).toEqual(['', '/batches', '/conversations', '/conversations/messages', '/messages', '/projects', '/usage']
      .map(path => '/api/threads/thread-a' + path))
    expect(navigations).toBe(1)
    await expect(notice.locator('strong [data-text-current]')).toHaveCSS('opacity', '1')
    await page.screenshot({ path: `/private/tmp/trunkline-connected-${width}.png` })
    await page.clock.fastForward(1201)
    await expect(banner).toHaveCount(0)
    expect(await log.evaluate(el => el.scrollTop)).toBe(scrollTop)

    const events: WireEvent[] = [
      { event_kind: 'run_started', address: {
        channel_tentacle_id: 'codex', chat_type: 'thread', chat_id: thread.id,
        user_id: 'owner', channel_thread_id: null, shared: false,
      } },
      { event_kind: 'part_start', index: 0, part: { part_kind: 'text', content: 'Live updates are back.' } },
    ]
    for (const event of events) sockets.get('thread')!.at(-1)!.send(JSON.stringify(event))
    await expect(log.getByText('Live updates are back.', { exact: true })).toHaveCount(1)
    expect(await log.evaluate(el => el.scrollTop)).toBe(scrollTop)
    sockets.get('thread')!.at(-1)!.send(JSON.stringify({ event_kind: 'run_ended' }))
    await expect(log.locator('.trk-print-caret')).toHaveCount(0)
    await expect.poll(() => log.evaluate(el => el.scrollHeight - el.scrollTop - el.clientHeight)).toBeLessThan(2)
    await expect(log.getByText('Live updates are back.', { exact: true })).toBeInViewport()
    await expect(log.locator('#pm-saved-00')).toHaveCount(1)
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(errors).toEqual([])
    await page.screenshot({ path: `/private/tmp/trunkline-reconnect-${width}.png` })

    await sockets.get('user')!.at(-1)!.close({ code: 1012 })
    snapshot = new Promise(resolve => { releaseSnapshot = resolve })
    await page.getByRole('button', { name: 'Reconnect', exact: true }).click()
    await expect.poll(() => sockets.get('user')?.length).toBe(connected.user + 2)
    await expect(page.getByRole('button', { name: 'Connecting…', exact: true })).toBeDisabled()
    await sockets.get('user')!.at(-1)!.close({ code: 1012 })
    releaseSnapshot()
    await expect(notice).toHaveAttribute('role', 'alert')
    await expect(page.getByRole('button', { name: 'Reconnect', exact: true })).toBeEnabled()
    await page.getByRole('button', { name: 'Reconnect', exact: true }).click()
    await expect.poll(() => sockets.get('user')?.length).toBe(connected.user + 3)
    await expect(notice).toHaveAttribute('data-connected', 'true')
    await expect(page.getByRole('alert')).toHaveCount(0)
    expect(sockets.get('thread')?.length).toBe(connected.thread + 1)
    expect(navigations).toBe(1)
    await expect(composer).toHaveValue('Keep this unsent draft')

    // A fresh disconnect replaces the success notice; its old timer cannot hide the warning.
    await sockets.get('user')!.at(-1)!.close({ code: 1012 })
    await expect(notice).toHaveAttribute('role', 'alert')
    await page.clock.fastForward(1001)
    await expect(notice).toHaveAttribute('role', 'alert')
    await expect(notice).not.toHaveAttribute('data-connected', 'true')
    await expect(api).toHaveText('API connected')
    health = 503
    await page.clock.fastForward(15_001)
    await expect(api).toHaveText('API offline')
    health = 403
    await page.clock.fastForward(2_001)
    await expect(api).toHaveText('API degraded')
    health = 200
    await page.clock.fastForward(2_001)
    await expect(api).toHaveText('API connected')
    expect(writes).toEqual([])
    await expect(log.getByText('Live updates connected.', { exact: true })).toHaveCount(0)
  })
}
