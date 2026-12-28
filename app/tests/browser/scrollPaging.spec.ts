import { pageOf, threadDetail } from './threadDetail'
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
    const messages: ApiModelMessage[] = Array.from({ length: 200 }, (_, i) => ({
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
    await page.routeWebSocket(/\/api\/live/, () => {})
    await page.route(url => url.pathname.startsWith('/api/'), async route => {
      const url = new URL(route.request().url())
      const path = url.pathname
      if (path.endsWith('/messages') || path.endsWith('/detail')) limits.add(url.searchParams.get('limit'))
      if (path === '/api/projects') return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: '' } })
      if (path === '/api/auth/me') return route.fulfill({ json: { id: 'owner', username: 'owner', name: 'Owner', nickname: null } })
      if (path === '/api/artifacts/config') return route.fulfill({ json: { path: '/artifacts' } })
      if (path === '/api/threads') return route.fulfill({ json: { items: [thread], total: 1, has_more: false, next_cursor: '' } })
      if (path === '/api/threads/thread-a') return route.fulfill({ json: thread })
      if (path.endsWith('/thread-a/conversations')) return route.fulfill({ json: [conversation] })
      if (path.endsWith('/thread-a/conversations/messages') || path.endsWith('/detail')) {
        if (url.searchParams.has('id')) {
          catchUps.push(url.searchParams)
          return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: 'filtered' } })
        }
        const cursor = url.searchParams.get('cursor') ?? '200'
        cursors.push(cursor)
        if (cursor === '80') await olderReady
        const end = Number(cursor)
        const size = Number(url.searchParams.get('limit'))
        const model = pageOf(messages.slice(Math.max(0, end - size), end).reverse(), messages.length, end > size ? String(end - size) : '')
        return route.fulfill({ json: path.endsWith('/detail') ? threadDetail(thread, { conversations: [conversation], model }) : model })
      }
      if (path.endsWith('/thread-a/messages')) return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: '' } })
      if (path.endsWith('/thread-a/projects')) return route.fulfill({ json: [] })
      if (path.endsWith('/thread-a/usage') || path.endsWith('/permissions')) return route.fulfill({ json: {} })
      if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
      if (['/api/system/channels', '/api/agents/routes', '/api/agents',
        '/api/threads/thread-a/batches'].includes(path)) return route.fulfill({ json: [] })
      return route.fulfill({ status: 404, json: { detail: `Unmocked test API: ${path}` } })
    })
    await page.goto('/threads/thread-a')
    await expect(page).toHaveTitle('Octomate')
    const log = page.locator('#trk-chatlog')
    const rail = page.locator('#trk-timeline')
    const railSkeleton = rail.locator('.trk-timeline-history')
    const railRow = rail.locator('[data-uid]').first()
    const toggle = page.locator('[aria-controls="trk-trace-panel"]')
    const latestButton = page.getByRole('button', { name: 'Jump to latest message' })
    await expect(log.locator('.trk-agent-message')).toHaveCount(40)
    if (width === 1280 && await toggle.getAttribute('aria-expanded') === 'false') await toggle.click()
    await page.evaluate(async () => {
      await document.fonts.ready
      await Promise.allSettled(document.getAnimations().filter(a => a.effect?.getComputedTiming().iterations !== Infinity).map(a => a.finished))
    })
    expect(catchUps).toEqual([])
    await expect.poll(() => cursors).toEqual(['200', '160'])
    await expect(latestButton).toBeHidden()
    expect([...limits]).toEqual(['40', '80'])
    // A reveal mounts only part of the buffer and starts the next batch.
    if (width === 390) await page.emulateMedia({ reducedMotion: 'reduce' })
    const anchor = await log.evaluate(async el => {
      const thumb = el.parentElement!.querySelector<HTMLElement>('.trk-history-thumb')!
      const height = el.scrollHeight
      el.scrollTop = el.clientHeight
      const row = [...el.querySelectorAll<HTMLElement>('.trk-agent-message')].find(row => row.getBoundingClientRect().top > el.getBoundingClientRect().top)!
      const top = row.getBoundingClientRect().top
      const frames: { y: number, size: number }[] = []
      const start = performance.now()
      while (performance.now() - start < 1000 && (el.scrollHeight === height || !thumb.hidden)) {
        await new Promise(requestAnimationFrame)
        if (thumb.hidden) continue
        const rect = thumb.getBoundingClientRect()
        frames.push({ y: rect.top, size: rect.height })
      }
      const gutter = el instanceof HTMLElement && el.offsetWidth > el.clientWidth && CSS.supports('selector(::-webkit-scrollbar-thumb)')
      return { id: row.id, top, frames, gutter }
    })
    await expect(log.locator('.trk-agent-message')).toHaveCount(52)
    if (width === 1280 && anchor.gutter) {
      expect(anchor.frames.length).toBeGreaterThan(2)
      expect(anchor.frames.at(-1)!.y).toBeGreaterThan(anchor.frames[0].y)
      expect(anchor.frames.at(-1)!.size).toBeLessThan(anchor.frames[0].size)
    } else expect(anchor.frames).toHaveLength(0)
    if (width === 390) await page.emulateMedia({ reducedMotion: 'no-preference' })
    await expect(page.locator('.trk-history-thumb')).toBeHidden()
    await expect.poll(() => cursors).toEqual(['200', '160', '80'])
    expect([...limits]).toEqual(['40', '80'])
    await expect.poll(async () => Math.abs(await page.locator(`[id="${anchor.id}"]`).evaluate(el => el.getBoundingClientRect().top) - anchor.top)).toBeLessThan(2)

    // A buffered chunk waits for a scrollbar drag to end before changing the range.
    const skeletons = page.locator('.trk-history-loading')
    if (anchor.gutter) await log.evaluate(el => {
      el.dispatchEvent(new PointerEvent('pointerdown', { clientX: el.getBoundingClientRect().right - 2 }))
    })
    await log.evaluate(el => { el.scrollTop = el.clientHeight })
    if (anchor.gutter) {
      await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))))
      expect(await log.locator('.trk-agent-message').count()).toBe(52)
      await page.evaluate(() => window.dispatchEvent(new PointerEvent('pointerup')))
    }
    await expect(log.locator('.trk-agent-message')).toHaveCount(64)
    // Keep scrolling past the window limit. The newest cards leave both panes.
    for (const start of [124, 112, 100, 88, 80]) {
      await log.evaluate(el => { el.scrollTop = el.clientHeight })
      await expect(railRow).toHaveAttribute('data-uid', `history-${String(start).padStart(3, '0')}.0`)
      expect(await log.locator('.trk-agent-message').count()).toBeLessThanOrEqual(80)
    }
    await expect(log.locator('[id="pm-history-199.0"]')).toHaveCount(0)
    await expect(latestButton).toHaveText(/^\d+\+ lines ↓$/)
    await expect(skeletons).toHaveCount(0)

    // The next page arrives late while the reader continues to move. Restoring
    // a top saved before the request must not rewind that movement.
    const waiting = await log.evaluate(el => {
      el.scrollTop = el.clientHeight
      const row = [...el.querySelectorAll<HTMLElement>('.trk-agent-message')].find(row => row.getBoundingClientRect().top > el.getBoundingClientRect().top)!
      return { id: row.id, top: row.getBoundingClientRect().top }
    })
    await log.evaluate(el => { el.scrollTop -= 75 })
    const beforeLoading = await log.evaluate(el => el.scrollHeight)
    const railHeight = await rail.evaluate(el => el.scrollHeight)
    await expect(skeletons).toHaveCount(2)
    await expect(page.getByRole('status', { name: 'Loading earlier messages' })).toBeVisible()
    if (width === 1280) {
      const hint = page.locator('.trk-timeline-route .trk-history-loading')
      await expect(hint).toHaveText('Loading earlier messages')
      await expect(hint).toBeInViewport()
      await expect(railSkeleton).toBeInViewport()
      await expect(railRow).toBeVisible()
      const travel = await rail.evaluate(async el => {
        const chat = document.getElementById('trk-chatlog')!
        const top = el.scrollTop
        for (let i = 0; i < 8; i++) {
          chat.scrollTop -= 12
          await new Promise(requestAnimationFrame)
        }
        return top - el.scrollTop
      })
      expect(travel).toBeGreaterThan(2)
    }
    expect(await log.evaluate(el => {
      const loader = el.querySelector('.trk-history-loading')!
      return loader.getBoundingClientRect().bottom <= el.querySelector('.trk-agent-message')!.getBoundingClientRect().top
    })).toBe(true)
    expect(await log.evaluate(el => el.scrollHeight)).toBe(beforeLoading)
    await log.evaluate(el => { el.scrollTop = el.scrollHeight / 2 })
    await expect(skeletons).toHaveCount(0)
    await expect(railSkeleton).toBeHidden()
    // Return to the waiting page from the timeline itself on desktop.
    if (width === 1280) {
      await expect.poll(() => rail.evaluate(el => el.scrollTop / el.clientHeight)).toBeGreaterThan(0.5)
      // Only nearby cards need the full controls inside the mounted window.
      await expect(rail.locator('[data-uid]')).toHaveCount(80)
      await expect(railRow.locator('[data-agent-label]')).toHaveCount(0)
      await expect(rail.locator('[data-uid]').nth(40).locator('[data-agent-label]')).toHaveCount(1)
      await expect(log.locator('.trk-agent-message').first().locator('.trk-message-copy')).toHaveCount(0)
    }
    await (width === 1280 ? rail : log).evaluate(el => { el.scrollTop = 0 })
    await expect(skeletons).toHaveCount(2)
    if (width === 1280) {
      await expect.poll(() => log.evaluate(el => el.scrollTop)).toBeLessThan(1)
      await expect(railSkeleton).toBeInViewport()
      expect(await rail.evaluate(el => el.scrollHeight)).toBe(railHeight)
      await expect(railRow).toBeInViewport()
      await expect(railRow.locator('[data-agent-label]')).toHaveCount(1)
      await expect(log.locator('.trk-agent-message').first().locator('.trk-message-copy').first()).toBeAttached()
      expect(await railSkeleton.evaluate(el => {
        const row = el.closest('#trk-timeline')!.querySelector('[data-uid]')!
        return el.getBoundingClientRect().bottom <= row.getBoundingClientRect().top
      })).toBe(true)
    }
    const first = await railRow.evaluate(el => ({ uid: el.getAttribute('data-uid')!, top: el.getBoundingClientRect().top }))
    const expected = await page.locator(`[id="${waiting.id}"]`).evaluate(el => el.getBoundingClientRect().top)
    const arrival = page.locator(`[id="${waiting.id}"]`).evaluate(el => new Promise<number[]>((resolve, reject) => {
      const samples: number[] = []
      const start = performance.now()
      const sample = () => {
        if (!document.querySelector('.trk-timeline-route .trk-history-loading') &&
          document.querySelector('#trk-timeline [data-uid]')?.getAttribute('data-uid') === 'history-080.0') {
          reject(new Error('Timeline loader disappeared before the page was rendered'))
          return
        }
        samples.push(el.getBoundingClientRect().top)
        if (performance.now() - start < 600) requestAnimationFrame(sample)
        else resolve(samples)
      }
      sample()
    }))
    releaseOlder()
    await expect(railRow).toHaveAttribute('data-uid', 'history-068.0')
    await expect(log.locator('.trk-agent-message')).toHaveCount(80)
    await expect(skeletons).toHaveCount(0)
    expect(Math.max(...(await arrival).map(top => Math.abs(top - expected)))).toBeLessThan(2)
    await expect(railSkeleton).toBeHidden()
    if (width === 1280) {
      const retained = rail.locator(`[data-uid="${first.uid}"]`)
      expect(Math.abs(await retained.evaluate(el => el.getBoundingClientRect().top) - first.top)).toBeLessThan(2)
      await expect(railRow).not.toHaveAttribute('data-uid', first.uid)
    }
    expect(expected).toBeGreaterThan(waiting.top)
    // Sliding back towards the present reuses cached rows without moving the
    // card under the reader, even as rows at the other edge are removed.
    const pane = width === 1280 ? rail : log
    const tail = await pane.evaluate(el => {
      el.scrollTop = el.scrollHeight
      const row = el.querySelectorAll('[data-uid], .trk-agent-message')
      return row[row.length - 1].getBoundingClientRect().top
    })
    await expect(railRow).toHaveAttribute('data-uid', 'history-080.0')
    const previousTail = pane.locator(width === 1280 ? '[data-uid="history-147.0"]' : '[id="pm-history-147.0"]')
    expect(Math.abs(await previousTail.evaluate(el => el.getBoundingClientRect().top) - tail)).toBeLessThan(2)
    await expect(log.locator('.trk-agent-message')).toHaveCount(80)
    expect(cursors).toEqual(['200', '160', '80'])
    await latestButton.click()
    await expect.poll(() => log.evaluate(el => el.scrollHeight - el.clientHeight - el.scrollTop)).toBeLessThan(2)
    await expect(latestButton).toBeHidden()
    await expect(log.locator('.trk-agent-message')).toHaveCount(40)

    if (width === 1280) {
      // A swipe through loaded history never replaces the timeline with a loader.
      await expect.poll(() => rail.evaluate(el => el.scrollHeight - el.clientHeight - el.scrollTop)).toBeLessThan(2)
      const swipe = await log.evaluate(async el => {
        const rail = document.getElementById('trk-timeline')!
        const card = rail.querySelector('[data-uid]')!
        const start = card.getBoundingClientRect().top
        for (let i = 0; i < 8; i++) {
          el.scrollTop -= el.clientHeight / 3
          await new Promise(requestAnimationFrame)
          if (rail.querySelector('.trk-timeline-skeleton') || getComputedStyle(rail).opacity !== '1') return 0
        }
        return card.getBoundingClientRect().top - start
      })
      expect(swipe).toBeGreaterThan(2)
    }

    // Repeat with the timeline driving an unfinished chat animation. Prepending
    // history must rebase that animation rather than cancel it or reverse it.
    await page.reload()
    await expect(log.locator('.trk-agent-message')).toHaveCount(40)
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
      expect(before).toBe('history-160')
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
    await expect.poll(() => cursors.at(-1)).toBe('160')
    const pages = [...cursors]
    if (await toggle.getAttribute('aria-expanded') === 'false') await toggle.click()
    const search = page.getByRole('searchbox', { name: 'Search messages' })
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

    // A page too short to scroll fills automatically, even when the latest
    // tool result has no card until its call is loaded.
    const shortReads: string[] = []
    let latest = messages[119]
    await page.route('**/thread-a/detail?*', route => route.fulfill({ json: threadDetail(thread, {
      conversations: [conversation], model: pageOf([latest], 120, '119'),
    }) }))
    await page.route('**/api/threads/thread-a/conversations/messages*', route => {
      const params = new URL(route.request().url()).searchParams
      const cursor = params.get('cursor')
      if (cursor) shortReads.push(cursor)
      const items = params.has('id') ? [] : cursor === null ? [latest] : messages.slice(79, 119).reverse()
      const more = !params.has('id') && cursor === null
      return route.fulfill({ json: { items, total: 120, has_more: more, next_cursor: more ? '119' : null } })
    })
    await page.reload()
    await expect.poll(() => log.locator('.trk-agent-message').count()).toBeGreaterThan(1)
    expect(await log.locator('.trk-agent-message').count()).toBeLessThan(41)
    expect(shortReads).toEqual(['119'])
    await expect.poll(() => rail.evaluate(el => el.scrollHeight - el.scrollTop - el.clientHeight)).toBeLessThan(2)
    await expect.poll(() => log.evaluate(el => el.scrollHeight - el.scrollTop - el.clientHeight)).toBeLessThan(2)
    latest = { ...latest, kind: 'request', parts: [{ part_kind: 'tool-return', tool_name: 'Read', tool_call_id: 'read', content: 'Done' }] }
    shortReads.length = 0
    await page.reload()
    await expect.poll(() => log.locator('.trk-agent-message').count()).toBeGreaterThan(0)
    expect(shortReads).toEqual(['119'])
    if (width === 1280) {
      // The first 120 messages can be only a few rows after tools fold.
      await page.setViewportSize({ width: 1440, height: 900 })
      const folded: ApiModelMessage[] = Array.from({ length: 800 }, (_, i) => ({
        id: `step-${String(i).padStart(3, '0')}`, run_id: 'run', kind: 'response', timestamp, thread_messages: [],
        parts: i % 20 === 19 ? [{ part_kind: 'text', content: `Reply ${i}` }] : [
          { part_kind: 'builtin-tool-call', tool_name: 'exec', tool_call_id: String(i), args: {} },
          { part_kind: 'builtin-tool-return', tool_name: 'exec', tool_call_id: String(i), content: 'Done' },
        ],
      }))
      // The next page supplies the prompt for the already visible run.
      folded[750] = { ...folded[750], kind: 'request', parts: [{ part_kind: 'user-prompt', content: 'Check the results' }] }
      let releaseBackfill!: () => void
      const backfill = new Promise<void>(resolve => { releaseBackfill = resolve })
      const batches: number[] = []
      await page.route('**/thread-a/detail?*', route => route.fulfill({ json: threadDetail(thread, {
        conversations: [conversation], model: pageOf(folded.slice(-40).reverse(), folded.length, '760'),
      }) }))
      await page.route('**/thread-a/conversations/messages*', async route => {
        const params = new URL(route.request().url()).searchParams
        const end = params.has('id') ? 0 : Number(params.get('cursor') ?? folded.length)
        batches.push(Number(params.get('limit')))
        if (end === 760) await backfill
        const start = Math.max(0, end - Number(params.get('limit')))
        return route.fulfill({ json: { items: folded.slice(start, end).reverse(), total: folded.length, has_more: start > 0, next_cursor: String(start) } })
      })
      await page.reload()
      const tail = rail.locator('[data-event="msg"]').last()
      await expect(tail).toContainText('Reply 799')
      await expect(rail.locator('.trk-timeline-space')).toBeVisible()
      await expect(railSkeleton).toBeHidden()
      const bottomGap = () => tail.evaluate(el =>
        el.closest('#trk-timeline')!.getBoundingClientRect().bottom - el.getBoundingClientRect().bottom)
      const gap = await bottomGap()
      expect(gap).toBeLessThan(24)
      releaseBackfill()
      await expect(log).toContainText('Reply 699')
      await expect(rail.locator('.trk-timeline-space')).toBeHidden()
      await expect(tail).toContainText('Reply 799')
      await expect.poll(() => rail.evaluate(el => el.scrollHeight - el.clientHeight - el.scrollTop)).toBeLessThan(2)
      await expect.poll(() => log.evaluate(el => el.scrollHeight - el.clientHeight - el.scrollTop)).toBeLessThan(2)
      expect(batches).toEqual([80])
      await rail.dispatchEvent('wheel', { deltaY: -100 })
      await expect.poll(() => batches).toEqual([80, 80])
      await expect(log).toContainText('Reply 679')
      await expect(log.getByRole('button', { name: /load earlier messages/i })).toBeAttached()
    }
    expect(errors).toEqual([])
  })
}
