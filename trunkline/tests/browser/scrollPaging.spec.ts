import { test, expect } from '@playwright/test'
import type { ApiConversation, ApiModelMessage, ApiThread } from '../../src/lib/api/events'

for (const width of [1280, 390]) {
  test(`older pages preserve scrolling before the top edge at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    const timestamp = '2026-10-31T02:00:00Z'
    const thread: ApiThread = {
      id: 'thread-a', kind: 'native_thread', chat_type: 'thread', chat_id: 'owner',
      channel_tentacle_id: 'codex', channel_thread_id: '', title: 'Scrolling through history',
      project_id: null, status: 'active', created_at: timestamp, updated_at: timestamp, handoffs: [],
    }
    const conversation: ApiConversation = {
      id: 'conversation', external_id: 'native-session', thread_id: thread.id, agent_tentacle_id: 'codex', subagent_id: '',
      parent_conversation_id: null, name: null, status: 'active', permission_mode: null, effort: null, allowed_tools: [],
      runs: [{ id: 'run', kind: 'external', conversation_id: 'conversation', name: null, model_name: null,
        permission_mode: null, cwd: '/work', parent_run_id: null, parent_tool_call_id: null, started_at: timestamp }],
    }
    const messages: ApiModelMessage[] = Array.from({ length: 120 }, (_, i) => ({
      id: `history-${String(i).padStart(3, '0')}`, run_id: 'run', kind: 'response', timestamp, thread_messages: [],
      parts: [{ part_kind: 'text', content: `Message ${i}. ${'Reading earlier history. '.repeat(8)}` }],
    }))
    let releaseOlder!: () => void
    const olderReady = new Promise<void>(resolve => { releaseOlder = resolve })
    const cursors: string[] = []
    const catchUps: URLSearchParams[] = []
    const limits = new Set<string | null>()
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    await page.route('https://fonts.googleapis.com/**', route => route.fulfill({ contentType: 'text/css', body: '' }))
    await page.routeWebSocket(/\/api\/trunkline\/live/, () => {})
    await page.route(url => url.pathname.startsWith('/api/'), async route => {
      const url = new URL(route.request().url())
      const path = url.pathname
      if (path.endsWith('/messages')) limits.add(url.searchParams.get('limit'))
      if (path === '/api/trunkline/projects') return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: '' } })
      if (path === '/api/auth/me') return route.fulfill({ json: { id: 'owner', username: 'owner', name: 'Owner', nickname: null } })
      if (path === '/api/artifacts/config') return route.fulfill({ json: { path: '/artifacts' } })
      if (path === '/api/trunkline/threads') return route.fulfill({ json: { items: [thread], total: 1, has_more: false, next_cursor: '' } })
      if (path === '/api/trunkline/threads/thread-a') return route.fulfill({ json: thread })
      if (path.endsWith('/thread-a/conversations')) return route.fulfill({ json: [conversation] })
      if (path.endsWith('/thread-a/conversations/messages')) {
        if (url.searchParams.has('id')) {
          catchUps.push(url.searchParams)
          return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: 'filtered' } })
        }
        const cursor = url.searchParams.get('cursor') ?? '120'
        cursors.push(cursor)
        if (cursor === '40') await olderReady
        const end = Number(cursor)
        return route.fulfill({ json: { items: messages.slice(end - 40, end).reverse(), total: 120, has_more: end > 40, next_cursor: String(end - 40) } })
      }
      if (path.endsWith('/thread-a/messages')) return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: '' } })
      if (path.endsWith('/thread-a/projects')) return route.fulfill({ json: [] })
      if (path.endsWith('/thread-a/usage') || path.endsWith('/permissions')) return route.fulfill({ json: {} })
      if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
      if (['/api/trunkline/channels', '/api/trunkline/routes', '/api/trunkline/agents',
        '/api/trunkline/threads/thread-a/batches'].includes(path)) return route.fulfill({ json: [] })
      return route.fulfill({ status: 404, json: { detail: `Unmocked test API: ${path}` } })
    })
    await page.goto('/threads/thread-a')
    await expect(page).toHaveTitle('Trunkline · Octomate')
    const log = page.locator('#trk-chatlog')
    await expect(log.locator('.trk-agent-message')).toHaveCount(40)
    await page.evaluate(async () => {
      await document.fonts.ready
      await Promise.allSettled(document.getAnimations().filter(a => a.effect?.getComputedTiming().iterations !== Infinity).map(a => a.finished))
    })
    await expect.poll(() => catchUps.length).toBe(1)
    expect(Object.fromEntries(catchUps[0])).toEqual({ id: '{"gt":"history-119"}', order_by: '+id', limit: '40' })
    expect(cursors).toEqual(['120'])
    expect([...limits]).toEqual(['40'])
    // Still a viewport from the boundary: older history should be fetched
    // now, with the same message staying under the reader's eye.
    const anchor = await log.evaluate(el => {
      el.scrollTop = el.clientHeight
      const row = [...el.querySelectorAll<HTMLElement>('.trk-agent-message')].find(row => row.getBoundingClientRect().top > el.getBoundingClientRect().top)!
      return { id: row.id, top: row.getBoundingClientRect().top }
    })
    await expect(log.locator('.trk-agent-message')).toHaveCount(80)
    expect(cursors).toEqual(['120', '80'])
    await expect.poll(async () => Math.abs(await page.locator(`[id="${anchor.id}"]`).evaluate(el => el.getBoundingClientRect().top) - anchor.top)).toBeLessThan(2)

    // The next page arrives late while the reader continues to move. Restoring
    // a top saved before the request must not rewind that movement.
    const waiting = await log.evaluate(el => {
      el.scrollTop = el.clientHeight
      const row = [...el.querySelectorAll<HTMLElement>('.trk-agent-message')].find(row => row.getBoundingClientRect().top > el.getBoundingClientRect().top)!
      return { id: row.id, top: row.getBoundingClientRect().top }
    })
    await log.evaluate(el => { el.scrollTop -= 75 })
    await expect.poll(() => cursors).toEqual(['120', '80', '40'])
    const expected = await page.locator(`[id="${waiting.id}"]`).evaluate(el => el.getBoundingClientRect().top)
    const arrival = page.locator(`[id="${waiting.id}"]`).evaluate(el => new Promise<number[]>(resolve => {
      const samples: number[] = []
      const start = performance.now()
      const sample = () => {
        samples.push(el.getBoundingClientRect().top)
        if (performance.now() - start < 600) requestAnimationFrame(sample)
        else resolve(samples)
      }
      sample()
    }))
    releaseOlder()
    await expect(log.locator('.trk-agent-message')).toHaveCount(120)
    expect(Math.max(...(await arrival).map(top => Math.abs(top - expected)))).toBeLessThan(2)
    expect(expected).toBeGreaterThan(waiting.top)
    expect(cursors.filter(cursor => cursor !== '120')).toEqual(['80', '40'])

    // Repeat with the timeline driving an unfinished chat animation. Prepending
    // history must rebase that animation rather than cancel it or reverse it.
    await page.reload()
    await expect(log.locator('.trk-agent-message')).toHaveCount(40)
    const toggle = page.locator('[aria-controls="trk-trace-panel"]')
    if (await toggle.getAttribute('aria-expanded') === 'false') await toggle.click()
    await page.evaluate(async () => {
      await document.fonts.ready
      await Promise.allSettled(document.getAnimations().filter(a => a.effect?.getComputedTiming().iterations !== Infinity).map(a => a.finished))
    })
    const { moving, retained } = await page.evaluate(async () => {
      const log = document.getElementById('trk-chatlog')!
      const rail = document.getElementById('trk-timeline')!
      const anchor = log.querySelector('.trk-agent-message')!
      const event = rail.querySelector('[data-uid]')!
      const samples = [{ top: anchor.getBoundingClientRect().top, count: log.querySelectorAll('.trk-agent-message').length }]
      rail.scrollTop = 120
      const start = performance.now()
      await new Promise<void>(resolve => {
        const sample = () => {
          samples.push({ top: anchor.getBoundingClientRect().top, count: log.querySelectorAll('.trk-agent-message').length })
          if (performance.now() - start < 1200) requestAnimationFrame(sample)
          else resolve()
        }
        requestAnimationFrame(sample)
      })
      return { moving: samples, retained: event.isConnected }
    })
    expect(retained).toBe(true)
    expect(moving.at(-1)!.count).toBeGreaterThan(40)
    const distance = moving.at(-1)!.top - moving[0]!.top
    expect(distance).toBeGreaterThan(100)
    expect(new Set(moving.map(sample => Math.round(sample.top))).size).toBeGreaterThan(10)
    for (let i = 1; i < moving.length; i++) {
      const step = moving[i]!.top - moving[i - 1]!.top
      expect(step).toBeGreaterThan(-2)
      expect(step).toBeLessThan(distance / 3)
    }
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(errors).toEqual([])
    await page.screenshot({ path: `/private/tmp/inky-scroll-paging-${width}.png` })

    // Searching past the loaded page leaves chat in place until a result is selected.
    const searches: string[] = []
    await page.route('**/thread-a/messages/search', route => {
      const { query, before, cursor } = route.request().postDataJSON()
      expect(before).toBe('history-080')
      searches.push(query)
      if (query === 'earlier history') {
        const id = cursor === '0' ? 'history-079' : 'history-078'
        const items = [{ id, model_id: id, role: 'assistant', excerpt: 'Reading earlier history.' }]
        return route.fulfill({ json: { items, total: 2, has_more: cursor === '0', next_cursor: '1' } })
      }
      const items = query === 'Message 12.' ? [
        { id: 'history-012', model_id: 'history-012', role: 'assistant', excerpt: 'Message 12. Reading earlier history.' },
      ] : []
      return route.fulfill({ json: { items, total: items.length, has_more: false, next_cursor: '' } })
    })
    const context: string[] = []
    await page.route('**/thread-a/conversations/messages?*', route => {
      const params = new URL(route.request().url()).searchParams
      const id = params.get('id')
      if (!id?.includes('history-012')) return route.fallback()
      context.push(id)
      const items = params.get('order_by') === '+id' ? messages.slice(13, 18) : messages.slice(7, 13).reverse()
      expect(Number(params.get('limit'))).toBe(items.length)
      return route.fulfill({ json: { items, total: items.length, has_more: false, next_cursor: '' } })
    })
    await page.reload()
    await expect(log.locator('.trk-agent-message')).toHaveCount(40)
    const pages = [...cursors]
    if (await toggle.getAttribute('aria-expanded') === 'false') await toggle.click()
    const search = page.getByRole('searchbox', { name: 'Search messages' })
    const rail = page.locator('#trk-timeline')
    await search.fill('earlier history')
    await expect(rail.locator('mark').first()).toBeInViewport()
    await page.getByRole('button', { name: 'More results' }).click()
    await expect(rail.locator('.trk-timeline-earlier mark')).toHaveCount(2)
    await rail.evaluate(el => { el.scrollTop = el.scrollHeight / 2 })
    await search.fill('Message 12.')
    const result = rail.locator('mark')
    await expect(result).toHaveText('Message 12.')
    expect(searches.at(-1)).toBe('Message 12.')
    expect(context).toEqual([])
    await expect(log.locator('.trk-agent-message')).toHaveCount(40)
    expect(await log.evaluate(el => el.scrollHeight - el.scrollTop - el.clientHeight)).toBeLessThan(2)
    await result.click()
    await expect(log.locator('.trk-agent-message').filter({ hasText: 'Message 12.' })).toBeFocused()
    expect(context.sort()).toEqual(['{"gt":"history-012"}', '{"le":"history-012"}'])
    expect(cursors).toEqual(pages)
    await expect(log.getByRole('region', { name: 'Search context' })).toContainText('Message 13.')
    await log.getByRole('button', { name: 'Return to latest messages' }).click()
    await expect(log.locator('.trk-agent-message')).toHaveCount(40)

    // A page too short to scroll still waits for an explicit history request.
    const shortReads: (string | null)[] = []
    let latest = messages[119]
    await page.route('**/api/trunkline/threads/thread-a/conversations/messages*', route => {
      const cursor = new URL(route.request().url()).searchParams.get('cursor')
      shortReads.push(cursor)
      const items = cursor === null ? [latest] : messages.slice(79, 119).reverse()
      return route.fulfill({ json: { items, total: 120, has_more: cursor === null, next_cursor: cursor === null ? '119' : null } })
    })
    await page.reload()
    await expect(log.locator('.trk-agent-message')).toHaveCount(1)
    await page.evaluate(async () => {
      await Promise.allSettled(document.getAnimations().filter(a => a.effect?.getComputedTiming().iterations !== Infinity).map(a => a.finished))
    })
    expect(shortReads).toEqual([null, null])
    const earlier = log.getByRole('button', { name: '↑ load earlier messages', exact: true })
    expect(await log.evaluate(el => el.scrollHeight <= el.clientHeight)).toBe(true)
    await log.dispatchEvent('wheel', { deltaY: 100 })
    expect(shortReads).toEqual([null, null])
    await log.dispatchEvent('wheel', { deltaY: -100 })
    await expect(log.locator('.trk-agent-message')).toHaveCount(41)
    expect(shortReads).toEqual([null, null, '119'])

    // A tool result alone has no card until the page with its call is loaded.
    latest = { ...latest, kind: 'request', parts: [{ part_kind: 'tool-return', tool_name: 'Read', tool_call_id: 'read', content: 'Done' }] }
    shortReads.length = 0
    await page.reload()
    await expect.poll(() => shortReads).toEqual([null, null])
    await expect(log.locator('.trk-agent-message')).toHaveCount(0)
    await expect(earlier).toBeVisible()
    await earlier.click()
    await expect(log.locator('.trk-agent-message')).toHaveCount(40)
    expect(shortReads).toEqual([null, null, '119'])
    expect(errors).toEqual([])
  })
}
