import { test, expect, type WebSocketRoute } from '@playwright/test'
import type { ApiThread, ThreadOperations, WireEvent } from '../../src/lib/api/events'

for (const width of [1280, 390]) {
  test(`running threads stand out and sort first within their sections at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 1000 })
    await page.emulateMedia({ reducedMotion: 'reduce', colorScheme: 'light' })
    await page.route('https://fonts.googleapis.com/**', route => route.fulfill({ contentType: 'text/css', body: '' }))
    const timestamp = '2026-11-04T02:00:00Z'
    const native: ApiThread[] = Array.from({ length: 14 }, (_, index) => ({
      id: `${index % 2 === 0 ? 'native' : 'driven'}-${String(index).padStart(2, '0')}`, kind: index % 2 === 0 ? 'native_thread' : 'thread', chat_type: 'thread', chat_id: 'owner',
      channel_tentacle_id: 'codex', channel_thread_id: `native-key-${index}`,
      active_agent_tentacle_id: 'codex',
      title: index === 3 ? 'Design channel tool call UIs' : index === 10 ? 'Revisit compaction design' : `Saved conversation ${index}`,
      project_id: 'core', owner_id: 'owner', status: 'active', created_at: timestamp, updated_at: timestamp, handoffs: [],
    }))
    const slack = native.slice(0, 2).map((thread, index) => ({ ...thread, kind: 'thread' as const, id: `slack-${index}`, project_id: null, channel_tentacle_id: 'slack',
      active_agent_tentacle_id: index ? 'codex' : 'claude', title: index ? 'Research background tasks' : 'Slack conversation' }))
    const archived = { ...slack[0], id: 'archived', title: 'Old conversation', status: 'archived' as const }
    const other = Array.from({ length: 3 }, (_, i) => ({ ...native[1], id: `other-${i}`, project_id: 'other' }))
    const unassigned = Array.from({ length: 4 }, (_, i) => ({ ...native[1], id: `unassigned-${i}`, project_id: i === 0 ? 'deleted' : null }))
    other[0].title = 'Verify mobile layout and keyboard shortcuts for [QA] and [qa]'
    const tailed = [native[0], native[2]].map(t => ({ ...t, id: `tail-${t.id}`, project_id: null }))
    const older = { ...native[0], id: 'older-result', project_id: 'other', title: 'Early design review' }
    const previous = { ...tailed[0], id: 'previous-session', title: 'Previous session' }
    const recent = [...native, ...slack, ...other, ...unassigned, ...tailed]
    const threads = [...recent, older, previous, archived]
    const projects = [{ id: 'core', name: 'Octomate core', enabled: true }, { id: 'other', name: 'Other', enabled: true }]
    const writes: string[] = []
    const searches: string[] = []
    const cursors: string[] = []
    let releasePage!: () => void
    const nextPage = new Promise<void>(resolve => { releasePage = resolve })
    const operations: ThreadOperations = {
      source: null, barred: {},
      teleport: { destinations: [], here: null, routes: {}, reason: 'No destinations' },
      summon: { destinations: [], here: null, routes: {}, reason: 'No agents' },
    }
    const sockets = new Map<string, Set<WebSocketRoute>>()
    const watched = new Set<string>()
    const active = new Set<string>()
    let activitySocket: WebSocketRoute
    await page.routeWebSocket(/\/api\/trunkline\/live/, socket => {
      if (new URL(socket.url()).pathname.endsWith('/activity')) {
        activitySocket = socket
        sockets.set('activity', new Set([socket]))
        let previous = new Set<string>()
        socket.onMessage(message => {
          const request = JSON.parse(String(message)) as { thread_ids: string[]; thread_keys: string[] }
          watched.clear()
          request.thread_ids.forEach(id => watched.add(id))
          request.thread_keys.forEach(key => watched.add(key))
          for (const id of request.thread_ids) if (!previous.has(id)) socket.send(JSON.stringify({
            key: `id:${id}`, attention: false,
            event: active.has(id) ? { event_kind: 'run_activity_changed', activity: 'working' } : { event_kind: 'run_ended' },
          }))
          previous = new Set(request.thread_ids)
        })
        socket.onClose(() => sockets.delete('activity'))
        return
      }
      const query = new URL(socket.url()).searchParams
      const target = query.get('thread_id') ?? query.get('thread_key') ?? 'user'
      const group = sockets.get(target) ?? new Set<WebSocketRoute>()
      sockets.set(target, group)
      group.add(socket)
      socket.onClose(() => group.delete(socket))
    })
    const send = (id: string, event: WireEvent) => {
      if (event.event_kind === 'run_ended') active.delete(id)
      else active.add(id)
      activitySocket.send(JSON.stringify({ key: `id:${id}`, event, attention: false }))
    }
    // Every request stays in the fixture, away from the developer's backend and database.
    await page.route(url => url.pathname.startsWith('/api/'), async route => {
      const path = new URL(route.request().url()).pathname
      if (path === '/api/auth/me') return route.fulfill({ json: { id: 'owner', username: 'owner', name: 'Owner', nickname: null } })
      if (path === '/api/artifacts/config') return route.fulfill({ json: { path: '/artifacts' } })
      if (path === '/api/trunkline/threads') {
        const params = new URL(route.request().url()).searchParams
        const cursor = params.get('cursor')
        if (cursor) {
          cursors.push(cursor)
          expect([...params.keys()]).toEqual(['cursor'])
          await nextPage
          return route.fulfill({ json: { items: [older, previous], total: 27, has_more: false, next_cursor: '' } })
        }
        expect(params.get('limit')).toBe('25')
        expect(params.getAll('order_by')).toEqual(['-updated_at', '-id'])
        expect(JSON.parse(params.get('parent_thread_id')!)).toEqual({ is_null: true })
        expect(params.has('query')).toBe(false)
        expect(params.has('offset')).toBe(false)
        const terms = JSON.parse(params.get('or') ?? '[]')
        const query = terms[0]?.title.contains
        if (query) searches.push(query)
        if (query === 'octomate core') expect(terms).toContainEqual({ project_id: { in: ['core'] } })
        const uploads = query === 'uploads' || query === 'native'
        if (uploads) expect(terms).toContainEqual({ kind: { eq: 'native_thread' } })
        const status = JSON.parse(params.get('status')!).eq
        const agents: string[] = JSON.parse(params.get('active_agent_tentacle_id') ?? '{}').in ?? []
        const channels: string[] = JSON.parse(params.get('channel_tentacle_id') ?? '{}').in ?? []
        if (channels.length) expect(JSON.parse(params.get('kind')!)).toEqual({ ne: 'native_thread' })
        const listing = query === '[qa]' ? [other[0]] : query === 'Early design' ? [older]
          : uploads ? threads.filter(t => t.kind === 'native_thread')
          : query === 'octomate core' ? native : query ? [] : threads
        const matches = listing.filter(t => t.status === status
          && (!agents.length || agents.includes(t.active_agent_tentacle_id!))
          && (!channels.length || (t.kind !== 'native_thread' && channels.includes(t.channel_tentacle_id))))
        return route.fulfill({ json: {
          items: matches.slice(0, 25), total: matches.length, has_more: matches.length > 25, next_cursor: 'next+threads/=',
        } })
      }
      if (path === '/api/trunkline/agents') return route.fulfill({ json: [{ id: 'inkling' }, { id: 'codex_acp' }] })
      if (path === '/api/trunkline/channels') return route.fulfill({ json: [{ id: 'discord' }, { id: 'qq', kind: 'NapcatTentacle' }] })
      const thread = threads.find(thread => path === `/api/trunkline/threads/${thread.id}`)
      if (thread) return route.fulfill({ json: thread })
      if (path.endsWith('/native-10/messages')) return route.fulfill({ json: { items: [{
        kind: 'message', id: 'prompt', thread_id: 'native-10', happened_at: timestamp, created_at: timestamp,
        direction: 'inbound', actor_kind: 'human', segments: [], message_text: 'Please review the changes.',
      }], total: 1, has_more: false, next_cursor: null } })
      if (path.endsWith('/conversations/messages') || path.endsWith('/messages')) return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: null } })
      if (path === '/api/projects') return route.fulfill({ json: { items: projects, has_more: false } })
      if (path === '/api/trunkline/threads/older-result/archive' || path === '/api/projects/core/archive-threads') {
        expect(route.request().method()).toBe('POST')
        writes.push(path)
        for (const thread of path.endsWith('/archive') ? [older] : native) thread.status = 'archived'
        return route.fulfill({ status: 204 })
      }
      if (path === '/api/projects/other') {
        expect(route.request().method()).toBe('PATCH')
        expect(route.request().postDataJSON()).toEqual({ enabled: false })
        writes.push(path)
        projects[1].enabled = false
        for (const thread of other) thread.status = 'archived'
        return route.fulfill({ json: projects[1] })
      }
      if (path.endsWith('/projects')) return route.fulfill({ json: [] })
      if (path.endsWith('/usage') || path.endsWith('/permissions')) return route.fulfill({ json: {} })
      if (path.endsWith('/operations')) return route.fulfill({ json: operations })
      if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
      return route.fulfill({ json: [] })
    })
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
    await page.goto('/threads/native-00', { waitUntil: 'domcontentloaded' })
    await expect(page).toHaveTitle('Trunkline · Octomate')
    await expect(page.locator('#trk-chathead')).toContainText('Saved conversation 0')
    if (width === 390) await page.getByRole('button', { name: 'Show channels', exact: true }).first().click()
    const sidebar = page.locator('#trk-sb-panel')
    const bottom = (selector: string) => page.locator(selector).evaluate(el => el.getBoundingClientRect().bottom)
    expect(await bottom('.trk-sidebar-head')).toBe(await bottom('#trk-chathead'))
    expect(await bottom('.trk-sidebar-count')).toBe(await bottom('.trk-workbench-thread > .trk-workbench-tabbar'))
    const nativeRows = sidebar.locator('#trk-project-core [data-thread-id]')
    const slackRows = sidebar.locator('#trk-project-recent [data-thread-id]')
    const tailedRows = sidebar.locator('#trk-project-native [data-thread-id]')
    await expect(nativeRows).toHaveCount(native.length)
    await expect(sidebar.locator('[data-project="core"] .trk-project-heading')).toBeInViewport({ ratio: 1 })
    const actionCenter = (selector: string) => sidebar.locator(`[data-project="core"] ${selector}`).first().evaluate(button => {
      const { left, width } = button.getBoundingClientRect()
      return left + width / 2
    })
    expect(await actionCenter('.trk-thread-archive')).toBeCloseTo(await actionCenter('.trk-project-actions'), 0)
    expect(await actionCenter('.trk-sidebar-pin')).toBeCloseTo(await actionCenter('.trk-project-new'), 0)
    await expect(tailedRows).toHaveCount(tailed.length)
    await expect(tailedRows.first()).toHaveAttribute('data-thread-id', tailed[0].id)
    await expect(slackRows).toHaveCount(slack.length + unassigned.length)
    await expect(sidebar.locator('[data-project="deleted"]')).toHaveCount(0)
    const core = sidebar.locator('#trk-project-core')
    expect(await bottom('#trk-project-core')).toBeCloseTo(await bottom('#trk-project-core > :nth-child(5)'), 0)
    expect(await core.evaluate(el => el.scrollHeight > el.clientHeight)).toBe(true)
    expect(await bottom('#trk-project-recent')).toBeCloseTo(await bottom('#trk-project-recent > :last-child'), 0)
    await expect(sidebar.locator('[data-project="native"] .trk-project-actions')).toHaveCount(0)
    await expect(sidebar.locator('[data-thread-id]')).toHaveCount(recent.length)
    await expect(sidebar.getByRole('button', { name: /↓ \d+ more/i })).toHaveCount(0)
    await expect(nativeRows.first()).toHaveAttribute('data-thread-id', 'native-00')
    await expect(slackRows.first()).toHaveAttribute('data-thread-id', 'slack-0')
    await expect(nativeRows.first().locator('[data-channel]')).toHaveCount(0)
    await expect(slackRows.first().locator('[data-channel]')).toHaveText('slack')
    await expect.poll(() => watched.has('native-10')).toBe(true)
    expect([...sockets.values()].reduce((total, group) => total + group.size, 0)).toBe(3)
    const running = sidebar.locator('[data-thread-id="native-10"]')
    await expect(running.locator('.trk-thread-dot')).toBeHidden()
    const titleLeft = await running.locator('.trk-thread-title').evaluate(element => element.getBoundingClientRect().left)
    const original = await running.elementHandle()
    send('native-10', { event_kind: 'run_activity_changed', activity: 'using_tools' })
    await expect(nativeRows.first()).toHaveAttribute('data-thread-id', 'native-10')
    await expect(running).toHaveAttribute('data-running', '')
    await expect(running.locator('.trk-thread-dot')).toBeVisible()
    expect(await sidebar.evaluate(el => el.getAnimations({ subtree: true }).filter(a => a.id.startsWith('thread-')).length)).toBe(0)
    expect(await running.locator('.trk-thread-title').evaluate(element => element.getBoundingClientRect().left)).toBe(titleLeft)
    await expect(running.locator('.trk-thread-title')).toHaveCSS('font-weight', '600')
    expect(await running.evaluate((element, previous) => element === previous, original)).toBe(true)
    await expect.poll(() => watched.has('driven-03')).toBe(true)
    send('driven-03', { event_kind: 'run_activity_changed', activity: 'thinking' })
    await expect(nativeRows.nth(0)).toHaveAttribute('data-thread-id', 'driven-03')
    await expect(nativeRows.nth(1)).toHaveAttribute('data-thread-id', 'native-10')
    await expect(nativeRows.nth(2)).toHaveAttribute('data-thread-id', 'native-00')
    await expect.poll(() => watched.has('slack-1')).toBe(true)
    send('slack-1', { event_kind: 'run_activity_changed', activity: 'working' })
    await expect(slackRows.first()).toHaveAttribute('data-thread-id', 'slack-1')
    await expect(nativeRows.first()).toHaveAttribute('data-thread-id', 'driven-03')
    send('driven-03', { event_kind: 'run_ended', outcome: 'completed' })
    await expect(nativeRows.first()).toHaveAttribute('data-thread-id', 'native-10')
    await expect(sidebar.locator('[data-thread-id="driven-03"]')).not.toHaveAttribute('data-running')
    await expect(sidebar.locator('[data-thread-id="driven-03"] .trk-thread-dot')).toBeHidden()
    await expect(nativeRows.nth(1)).toHaveAttribute('data-thread-id', 'native-00')
    await page.reload({ waitUntil: 'domcontentloaded' })
    await expect(page.locator('#trk-chathead')).toContainText('Saved conversation 0')
    if (width === 390) await page.getByRole('button', { name: 'Show channels', exact: true }).first().click()
    // The snapshot restores both sections without sending another live event.
    await expect(nativeRows.first()).toHaveAttribute('data-thread-id', 'native-10')
    await expect(running).toHaveAttribute('data-running', '')
    await expect(running.locator('.trk-thread-status')).toHaveText('tail · live')
    await expect(running.locator('.trk-thread-dot')).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)')
    await expect(nativeRows.first().locator('[data-channel]')).toHaveCount(0)
    await expect(slackRows.first().locator('[data-channel]')).toHaveText('slack')
    await expect(sidebar.locator('[data-thread-id="driven-03"]')).not.toHaveAttribute('data-running')
    await expect(slackRows.first()).toHaveAttribute('data-thread-id', 'slack-1')
    await expect.poll(() => [...sockets.values()].reduce((total, group) => total + group.size, 0)).toBe(3)
    await running.click()
    await expect(running).toHaveAttribute('aria-current', 'page')
    await expect.poll(() => [...sockets.values()].reduce((total, group) => total + group.size, 0)).toBe(3)
    if (width === 390) {
      await page.keyboard.press('Escape')
      await page.getByRole('button', { name: 'Show channels', exact: true }).first().click()
    }
    send('driven-03', { event_kind: 'run_activity_changed', activity: 'thinking' })
    const dot = slackRows.first().locator('.trk-thread-dot')
    const ring = running.locator('.trk-thread-dot')
    await expect(dot).toHaveCSS('animation-name', 'none')
    await expect(ring).toHaveCSS('animation-name', 'none')
    await expect(dot).not.toHaveCSS('box-shadow', 'none')
    await page.emulateMedia({ reducedMotion: 'no-preference' })
    await expect(core).toHaveCSS('scroll-behavior', 'smooth')
    for (const indicator of [dot, ring]) {
      await expect(indicator).toHaveCSS('animation-name', 'trk-thread-breathe')
      const { width, height } = (await indicator.boundingBox())!
      const opacity = () => indicator.evaluate(element => getComputedStyle(element).opacity)
      const startOpacity = await opacity()
      await expect.poll(opacity).not.toBe(startOpacity)
      expect(await indicator.boundingBox()).toMatchObject({ width, height })
    }
    const moving = sidebar.locator('[data-move-key="thread:driven-03"]')
    const motion = () => moving.evaluate(el => el.getAnimations({ subtree: true }).map(a => a.id).filter(Boolean).sort())
    const start = (await moving.boundingBox())!.y
    send('driven-03', { event_kind: 'run_ended', outcome: 'completed' })
    await expect.poll(motion).toEqual(['thread-highlight', 'thread-move'])
    await expect(nativeRows.first()).toHaveAttribute('data-thread-id', 'native-10')
    // Reverse the move partway through and check that it resumes from the displayed position.
    const midway = await moving.evaluate(el => {
      const move = el.getAnimations().find(a => a.id === 'thread-move')!
      move.pause()
      move.currentTime = 160
      return el.getBoundingClientRect().top
    })
    expect(midway).toBeGreaterThan(start)
    send('driven-03', { event_kind: 'run_activity_changed', activity: 'working' })
    await expect(nativeRows.first()).toHaveAttribute('data-thread-id', 'driven-03')
    await expect.poll(motion).toEqual(['thread-highlight', 'thread-move'])
    await expect.poll(motion).toEqual([])
    expect((await moving.boundingBox())!.y).toBeCloseTo(start, 0)
    const pinned = sidebar.locator('[data-move-key="thread:driven-05"]')
    await pinned.hover()
    await pinned.getByRole('button', { name: 'Pin thread' }).click()
    await expect(sidebar.locator('#trk-project-pinned [data-thread-id="driven-05"]')).toBeVisible()
    await expect(pinned).toHaveAttribute('data-moving')
    await pinned.getByRole('button', { name: 'Unpin thread' }).click()
    await expect(pinned).toHaveAttribute('data-moving')
    await expect(sidebar.locator('[data-moving]')).toHaveCount(0)
    await page.emulateMedia({ reducedMotion: 'reduce' })
    await expect(dot).toHaveCSS('animation-name', 'none')
    for (const theme of ['dark', 'light']) {
      await page.evaluate(async theme => {
        const path = '/src/state/console.ts'
        const { useConsole } = await import(path)
        useConsole.getState().actions.setTheme(theme)
      }, theme)
      await expect(running).toHaveAttribute('aria-current', 'page')
      await expect(nativeRows.first()).toHaveAttribute('data-thread-id', 'driven-03')
      const idleTitle = sidebar.locator('[data-thread-id="native-00"] .trk-thread-title')
      await expect(running.locator('.trk-thread-title')).not.toHaveCSS('color', await idleTitle.evaluate(element => getComputedStyle(element).color))
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
      await sidebar.screenshot({ animations: 'disabled', path: `/private/tmp/trunkline-sidebar-running-${width}-${theme}.png` })
    }
    const button = (name: string) => sidebar.getByRole('button', { name, exact: true })
    const index = sidebar.locator('.trk-sidebar-index')
    const messages = page.locator('#trk-chatlog .trk-ledger-col')
    const rightEdges = () => page.locator('#trk-chathead, #trk-chatlog, #trk-chatlog .trk-user-bubble, .trk-composer-frame')
      .evaluateAll(elements => elements.map(el => Math.round(el.getBoundingClientRect().right)))
    const edges = await rightEdges()
    expect(edges).toHaveLength(4)
    const railWidth = () => sidebar.locator('.trk-activity-rail').evaluate(el => (el as HTMLElement).offsetWidth)
    expect(await railWidth()).toBe(36)
    const threadBox = (await index.boundingBox())!
    const messageBox = (await messages.boundingBox())!
    await button('Lock expanded rail').click()
    await expect.poll(railWidth).toBe(108)
    const expanded = (await index.boundingBox())!
    const shifted = (await messages.boundingBox())!
    expect(expanded.width).toBeCloseTo(threadBox.width, 0)
    expect(expanded.x).toBeGreaterThan(threadBox.x)
    expect(shifted.width).toBeCloseTo(messageBox.width, 0)
    expect(shifted.x - messageBox.x).toBeCloseTo(width === 390 ? 0 : expanded.x - threadBox.x, 0)
    expect(await rightEdges()).toEqual(edges)
    const arrows = await sidebar.locator('.trk-filter-toggle .lt-disclose svg').evaluateAll(icons => icons.map(icon => {
      const arrow = icon.getBoundingClientRect()
      const row = icon.closest('button')!.getBoundingClientRect()
      return { x: arrow.x, dy: arrow.y + arrow.height / 2 - row.y - row.height / 2 }
    }))
    expect(arrows[0].x).toBeCloseTo(arrows[1].x, 0)
    for (const arrow of arrows) expect(arrow.dy).toBeCloseTo(0, 0)
    await expect(button('Live')).toHaveText('Live')
    await expect(button('Live').locator('.trk-rail-icon')).toHaveAttribute('data-dot', 'live')
    const pulse = button('Live').locator('.trk-rail-icon')
    const pulseColor = await pulse.evaluate(el => getComputedStyle(el).color)
    await expect(button('Agents').locator('.trk-rail-icon path')).toHaveCount(2)
    await button('Lock expanded rail').click()
    const list = sidebar.locator('#trk-channel-list')
    const loading = list.getByRole('status').filter({ hasText: 'Loading more threads' })
    await expect(sidebar.getByText(/Load older threads/)).toHaveCount(0)
    await expect(loading).toHaveCount(0)
    await button('Live').press('Enter')
    await expect(pulse).toHaveCSS('color', pulseColor)
    await expect(sidebar.locator('[data-thread-id]')).toHaveCount(3)
    await expect(sidebar.locator('[data-project="native"]')).toHaveCount(0)
    await page.emulateMedia({ reducedMotion: 'no-preference' })
    send('driven-03', { event_kind: 'run_ended', outcome: 'completed' })
    await expect(moving).toHaveCSS('animation-name', 'trkThreadExit')
    await expect(moving).toHaveAttribute('inert')
    const nextRow = sidebar.locator('[data-move-key="thread:native-10"]')
    await expect.poll(() => nextRow.evaluate(el => el.getAnimations().map(a => a.id)), { intervals: [40] }).toContain('thread-move')
    await expect(moving).toHaveCount(0)
    send('slack-1', { event_kind: 'run_ended', outcome: 'completed' })
    await expect(sidebar.locator('[data-project="recent"] .trk-project-heading')).toHaveCSS('animation-name', 'trkThreadExit')
    send('slack-1', { event_kind: 'run_activity_changed', activity: 'working' })
    await expect(slackRows.first()).toHaveAttribute('data-running')
    await expect(sidebar.locator('[data-exiting]')).toHaveCount(0)
    await page.emulateMedia({ reducedMotion: 'reduce' })
    send('native-10', { event_kind: 'run_ended', outcome: 'completed' })
    send('slack-1', { event_kind: 'run_ended', outcome: 'completed' })
    await expect(sidebar).toContainText('No threads match the current filters.')
    await expect(loading).toHaveCount(0)
    for (const id of ['native-10', 'driven-03', 'slack-1']) send(id, { event_kind: 'run_activity_changed', activity: 'working' })
    await expect(sidebar.locator('[data-thread-id]')).toHaveCount(3)
    await button('Reset filters').click()
    await expect(nativeRows).toHaveCount(native.length)
    await button('Live').click()
    await expect(sidebar.locator('[data-thread-id]')).toHaveCount(3)
    await button('Agents').click()
    await expect(button('Inkling').locator('svg')).toBeVisible()
    await expect(button('Codex ACP').locator('svg')).toBeVisible()
    await button('Codex').click()
    await expect(nativeRows).toHaveCount(2)
    await button('Channels').click()
    await expect(button('Discord').locator('svg')).toBeVisible()
    await expect(button('Qq').locator('svg')).toBeVisible()
    const colors = () => sidebar.locator('.trk-filter-item .trk-rail-icon > *').evaluateAll(icons => icons.map(icon => {
      const { color, filter, opacity } = getComputedStyle(icon)
      return { color, filter, opacity }
    }))
    const originalColors = await colors()
    await button('Slack').click()
    expect(await colors()).toEqual(originalColors)
    await expect(nativeRows).toHaveCount(0)
    await expect(slackRows).toHaveCount(1)
    await expect(sidebar.locator('.trk-sidebar-footer')).toContainText('codex · slack')
    await button('All').click()
    await expect(slackRows).toHaveCount(1)
    await button('Clear agents').click()
    await expect(slackRows).toHaveCount(2)
    await button('Archived').click()
    await expect(sidebar.locator('[data-thread-id]')).toHaveCount(1)
    await expect(sidebar.locator('[data-thread-id="archived"]')).toBeVisible()
    await button('Reset filters').click()
    const coreSection = button('Octomate core threads')
    const nativeSection = button('Uploads threads')
    await coreSection.click()
    await nativeSection.click()
    const shortcut = sidebar.locator('.trk-sidebar-search kbd')
    await expect(shortcut).toBeVisible()
    await page.keyboard.press('/')
    const search = sidebar.getByRole('textbox', { name: 'Search threads' })
    await expect(search).toBeFocused()
    await expect(shortcut).toBeHidden()
    expect(cursors).toEqual([])
    await expect(sidebar.locator('.trk-sidebar-count')).toContainText('27 active')
    expect(watched.has(older.id)).toBe(false)
    await search.fill('Early')
    await search.fill('Early design')
    await expect(sidebar.locator('[data-thread-id="older-result"]')).toBeVisible()
    await expect(sidebar.locator('.trk-thread-title mark')).toHaveText('Early design')
    await expect(sidebar.locator('.trk-sidebar-count')).toContainText('1 matched')
    expect(searches).toEqual(['Early design'])
    await sidebar.getByRole('button', { name: /Early design review/ }).click()
    await expect(page.locator('#trk-chathead')).toContainText('Early design review')
    if (width === 390) {
      await page.keyboard.press('Escape')
      await page.getByRole('button', { name: 'Show channels', exact: true }).first().click()
    }
    await search.fill('native')
    await expect(nativeRows).toHaveCount(7)
    await expect(tailedRows).toHaveCount(3)
    await expect(coreSection).toHaveAttribute('aria-expanded', 'true')
    await expect(nativeSection).toHaveAttribute('aria-expanded', 'true')
    await coreSection.click({ modifiers: ['ControlOrMeta'] })
    await expect(coreSection).toHaveAttribute('aria-expanded', 'false')
    await expect(nativeSection).toHaveAttribute('aria-expanded', 'false')
    await nativeSection.click({ modifiers: ['ControlOrMeta'] })
    await expect(coreSection).toHaveAttribute('aria-expanded', 'true')
    await expect(nativeSection).toHaveAttribute('aria-expanded', 'true')
    await expect(nativeRows.locator('.trk-thread-tagline mark')).toHaveCount(7)
    await expect(slackRows).toHaveCount(0)
    await search.fill('uploads')
    await expect(tailedRows.locator('.trk-thread-tagline mark')).toHaveText(['uploads', 'uploads', 'uploads'])
    await search.fill('[qa]')
    const marks = sidebar.locator('.trk-thread-title mark')
    await expect(marks).toHaveText(['[QA]', '[qa]'])
    await expect(marks.first()).toBeInViewport({ ratio: 1 })
    await search.fill('no match')
    await expect(sidebar).toContainText('No threads match the current filters.')
    await search.fill('octomate core')
    await expect(nativeRows).toHaveCount(native.length)
    await expect(coreSection).toHaveAttribute('aria-expanded', 'true')
    await expect(sidebar.locator('.trk-project-heading')).toContainText('Octomate core')
    await pinned.hover()
    await pinned.getByRole('button', { name: 'Pin thread' }).click()
    await expect(pinned.locator('.trk-thread-project')).toContainText('Octomate core')
    await expect(sidebar.locator('.trk-project-heading mark, .trk-thread-project mark')).toHaveCount(0)
    await pinned.getByRole('button', { name: 'Unpin thread' }).click()
    await button('Clear search').click()
    await expect(sidebar.locator('#trk-channel-list mark')).toHaveCount(0)
    await expect(shortcut).toBeHidden()
    await search.blur()
    await expect(shortcut).toBeVisible()
    await expect(coreSection).toHaveAttribute('aria-expanded', 'false')
    await expect(nativeSection).toHaveAttribute('aria-expanded', 'false')
    await coreSection.click({ modifiers: ['ControlOrMeta'] })
    await expect(nativeSection).toHaveAttribute('aria-expanded', 'true')
    await expect(sidebar.locator('[data-thread-id="older-result"]')).toHaveAttribute('aria-current', 'page')
    await expect.poll(() => watched.has('driven-13')).toBe(true)
    await button('mark read').click()
    await expect(running.locator('.trk-thread-dot')).toBeHidden()
    await expect(running).toHaveAttribute('data-running', '')
    send('native-10', { event_kind: 'run_activity_changed', activity: 'thinking' })
    await expect(running.locator('.trk-thread-dot')).toBeVisible()
    // Activity changes preserve the loaded page and its cursor.
    native.forEach(thread => active.add(thread.id))
    await page.evaluate(async ids => {
      const path = '/src/state/activity.ts'
      const { useActivity } = await import(path)
      useActivity.setState(Object.fromEntries(ids.map(id => [`id:${id}`, { text: 'Working', attention: false }])))
    }, native.map(thread => thread.id))
    await expect(nativeRows).toHaveCount(14)
    await expect(nativeRows.last()).toHaveAttribute('data-thread-id', 'driven-13')
    await expect(sidebar.locator('#trk-project-core [data-running]')).toHaveCount(14)
    expect(await page.evaluate(async () => {
      const path = '/src/lib/queryClient.ts'
      const { queryClient } = await import(path)
      const rows: ApiThread[] | undefined = queryClient.getQueryData(['threads'])?.items
      return rows?.map(thread => thread.id)
    })).toEqual(recent.map(thread => thread.id))
    expect(cursors).toEqual([])
    if (width === 1280) {
      await page.setViewportSize({ width, height: 2000 })
      await expect.poll(() => list.evaluate(el => el.scrollHeight <= el.clientHeight)).toBe(true)
      await core.evaluate(el => { el.scrollTop = el.scrollHeight })
    } else {
      await list.evaluate(el => { el.scrollTop = el.scrollHeight - el.clientHeight - 50 })
    }
    await expect(loading).toBeInViewport()
    const coreTop = await core.evaluate(el => el.scrollTop)
    await list.evaluate(el => { el.scrollTop = el.scrollHeight })
    await list.dispatchEvent('wheel', { deltaY: 100 })
    releasePage()
    await expect(tailedRows).toHaveCount(3)
    expect(await core.evaluate(el => el.scrollTop)).toBe(coreTop)
    await expect(loading).toHaveCount(0)
    await expect.poll(() => cursors).toEqual(['next+threads/='])
    await expect(sidebar.locator('[data-thread-id="older-result"]')).toHaveCount(1)
    await nativeSection.click()
    await expect(nativeSection).toHaveAttribute('aria-expanded', 'false')
    await expect(button('Recent threads')).toHaveAttribute('aria-expanded', 'true')
    await nativeSection.click()
    const session = sidebar.locator('[data-move-key="thread:previous-session"]')
    await session.hover()
    await session.getByRole('button', { name: 'Pin thread' }).click()
    await expect(sidebar.locator('#trk-project-pinned .trk-thread-project')).toContainText('Uploads')
    await session.getByRole('button', { name: 'Unpin thread' }).click()
    await expect(tailedRows.last()).toHaveAttribute('data-thread-id', previous.id)
    expect(cursors).toEqual(['next+threads/='])
    const actions = button('Actions for Octomate core')
    const menu = page.getByRole('menu', { name: 'Project actions' })
    const dialog = page.getByRole('dialog')
    await expect(coreSection).toHaveText('Octomate core')
    const heading = sidebar.locator('[data-project="core"] .trk-project-heading')
    await expect(heading.getByRole('button')).toHaveCount(3)
    const newThread = heading.locator('.trk-project-actions + .trk-project-new')
    await expect(button('Toggle theme')).toHaveCSS('border-radius', '2px')
    await expect(actions.locator('svg')).toHaveCSS('rotate', 'none')
    await expect(actions).toHaveCSS('opacity', '0')
    await expect(newThread).toHaveCSS('opacity', '0')
    await coreSection.hover()
    await expect(actions).toHaveCSS('opacity', '1')
    await expect(newThread).toBeVisible()
    await expect(newThread).toHaveCSS('opacity', '1')
    await actions.click()
    await menu.getByRole('menuitem', { name: 'Pin project' }).hover()
    await expect(actions).toHaveCSS('opacity', '1')
    await menu.getByRole('menuitem', { name: 'Pin project' }).click()
    await expect(coreSection).toHaveAttribute('aria-expanded', 'true')
    await actions.click()
    await menu.getByRole('menuitem', { name: 'Unpin project' }).click()
    await actions.click()
    await menu.getByRole('menuitem', { name: 'Archive threads' }).click()
    await dialog.getByRole('button', { name: 'Cancel' }).click()
    expect(writes).toEqual([])
    const selected = sidebar.locator('[data-move-key="thread:older-result"]')
    await selected.hover()
    await selected.getByRole('button', { name: 'Archive thread', exact: true }).click()
    await expect(selected).toHaveCount(0)
    await actions.click()
    await menu.getByRole('menuitem', { name: 'Archive threads' }).click()
    await dialog.getByRole('button', { name: 'Archive threads' }).click()
    await expect(nativeRows).toHaveCount(0)
    await expect(coreSection).toBeVisible()
    await button('Actions for Other').click()
    await menu.getByRole('menuitem', { name: 'Remove project' }).click()
    await dialog.getByRole('button', { name: 'Remove project' }).click()
    await expect(sidebar.locator('[data-project="other"]')).toHaveCount(0)
    expect(writes).toEqual(['/api/trunkline/threads/older-result/archive', '/api/projects/core/archive-threads', '/api/projects/other'])
    await button('Archived').click()
    await expect(selected).toBeVisible()
    await expect(nativeRows).toHaveCount(native.length)
    await expect(sidebar.getByRole('button', { name: 'Archive thread', exact: true })).toHaveCount(0)
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(errors).toEqual([])
  })
}
