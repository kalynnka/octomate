import { threadDetail } from './threadDetail'
import { test, expect, type WebSocketRoute } from '@playwright/test'
import type { ApiThread, ThreadOperations, WireEvent } from '../../src/lib/api/events'
import type { LedgerItem } from '../../src/lib/api/types'

for (const width of [1280, 390]) {
  test(`thread activity survives selection and expires independently of controls at ${width}px`, async ({ page }) => {
    // Each phrase is held on screen before the next may replace it, so the many changes below take a while.
    test.setTimeout(90_000)
    await page.setViewportSize({ width, height: 900 })
    await page.emulateMedia({ reducedMotion: 'reduce' })
    await page.clock.install()
    // Font CDN availability is outside this event-stream fixture.
    await page.route('https://fonts.googleapis.com/**', route => route.fulfill({ contentType: 'text/css', body: '' }))
    const timestamp = '2026-11-04T02:00:00Z'
    const first: ApiThread = {
      id: '01a18bed-47d7-75d0-b346-54d52be38615', kind: 'thread', chat_type: 'thread', chat_id: 'owner',
      channel_tentacle_id: 'trunkline', channel_thread_id: 'trunkline-first', title: 'Status presentation',
      project_id: null, status: 'active', created_at: timestamp, updated_at: timestamp, handoffs: [],
    }
    const second: ApiThread = { ...first, id: '01a188dd-9bd4-7252-ab06-dfc69e7263a9', channel_tentacle_id: 'slack', channel_thread_id: 'slack-second', title: 'Background research' }
    const operations: ThreadOperations = {
      source: null, barred: {},
      teleport: { destinations: [], here: null, routes: {}, reason: 'No destinations' },
      summon: { destinations: [], here: null, routes: {}, reason: 'No agents' },
    }
    const sockets = new Map<string, Set<WebSocketRoute>>()
    const watched = new Set<string>()
    let activitySocket: WebSocketRoute
    const statuses = new Map<string, WireEvent>()
    await page.routeWebSocket(/\/api\/live/, socket => {
      if (new URL(socket.url()).pathname.endsWith('/activity')) {
        activitySocket = socket
        socket.onMessage(message => {
          const request = JSON.parse(String(message)) as { thread_ids: string[]; thread_keys: string[] }
          watched.clear()
          request.thread_ids.forEach(id => watched.add(`id:${id}`))
          request.thread_keys.forEach(key => watched.add(`key:${key}`))
        })
        return
      }
      const query = new URL(socket.url()).searchParams
      const target = query.get('thread_id') ?? query.get('thread_key') ?? 'user'
      const group = sockets.get(target) ?? new Set<WebSocketRoute>()
      sockets.set(target, group)
      group.add(socket)
      socket.onClose(() => group.delete(socket))
    })
    const send = (thread: ApiThread, ...events: WireEvent[]) => {
      for (const target of [thread.id, thread.channel_thread_id!]) {
        for (const socket of sockets.get(target) ?? []) for (const event of events) socket.send(JSON.stringify(event))
      }
      for (const key of [`id:${thread.id}`, `key:${thread.channel_thread_id}`].filter(key => watched.has(key))) {
        for (const event of events) {
          const heartbeat = event.event_kind === 'part_end'
          const status = heartbeat ? statuses.get(key) : event
          if (!status) continue
          statuses.set(key, status)
          activitySocket.send(JSON.stringify({ key, event: status, attention: status.event_kind === 'action_batch' }))
        }
      }
    }
    // Isolate every request from the developer's backend and database.
    await page.route(url => url.pathname.startsWith('/api/'), async route => {
      const path = new URL(route.request().url()).pathname
      if (path === '/api/auth/me') return route.fulfill({ json: { id: 'owner', username: 'owner', name: 'Owner', nickname: null } })
      if (path === '/api/artifacts/config') return route.fulfill({ json: { path: '/artifacts' } })
      if (path === '/api/threads') return route.fulfill({ json: { items: [first, second], total: 2, has_more: false, next_cursor: '' } })
      if (path.endsWith('/detail')) return route.fulfill({ json: threadDetail(path.includes(first.id) ? first : second) })
      if (path === `/api/threads/${first.id}`) return route.fulfill({ json: first })
      if (path === `/api/threads/${second.id}`) return route.fulfill({ json: second })
      if (path.endsWith('/conversations/messages') || path.endsWith('/messages')) return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: null } })
      if (path.endsWith('/projects')) return route.fulfill({ json: [] })
      if (path.endsWith('/usage') || path.endsWith('/permissions')) return route.fulfill({ json: {} })
      if (path.endsWith('/operations')) return route.fulfill({ json: operations })
      if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
      return route.fulfill({ json: [] })
    })
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('requestfailed', request => errors.push(`${request.url()}: ${request.failure()?.errorText}`))
    page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
    await page.goto(`/threads/${first.id}`, { waitUntil: 'domcontentloaded' })
    await expect(page).toHaveTitle('Octomate')
    await expect(page).toHaveURL(new RegExp(`/threads/${first.id}$`))
    const activity = page.locator('.trk-activity-dock .trk-activity')
    // The status line floats on the composer's top edge, outside the scrolling ledger, and takes no
    // room from it: the ledger and its scrollbar still reach the composer.
    const docked = () => activity.evaluate(el => {
      const dock = el.closest('.trk-activity-dock')!
      const composerPanel = dock.closest('.trk-chat-history')!.nextElementSibling!
      const composer = composerPanel.getBoundingClientRect()
      const strip = dock.closest('.trk-activity-strip')!.getBoundingClientRect()
      const log = document.querySelector('#trk-chatlog')!.getBoundingClientRect()
      return {
        scrolls: dock.closest('#trk-chatlog') !== null, composer: composerPanel.querySelector('.trk-composer-frame') !== null,
        gap: Math.round(Math.max(Math.abs(composer.top - log.bottom), Math.abs(composer.top - strip.bottom))),
      }
    })
    const lastRow = () => page.locator('#trk-chatlog .trk-ledger-col').evaluate(el => el.lastElementChild?.textContent)
    const status = activity.locator('[data-text-current]')
    const sidebar = page.locator('#trk-sb-panel')
    if (width === 390) await page.getByRole('button', { name: 'Show channels', exact: true }).first().click()
    await expect(sidebar.getByRole('button', { name: /Background research/ })).toBeVisible()
    await expect.poll(() => watched.has(`id:${second.id}`)).toBe(true)
    send(second, { event_kind: 'run_activity_changed', activity: 'thinking', display_text: 'Pondering octopuses…' })
    const background = sidebar.locator(`[data-thread-activity="${second.id}"]`)
    await expect(background).toHaveText('Pondering octopuses')
    await sidebar.getByRole('button', { name: /Background research/ }).click()
    await expect(status).toHaveText('Pondering octopuses')
    if (width === 390) await page.keyboard.press('Escape')
    await expect(status).toHaveText('Pondering octopuses')
    // Let the first phrase finish its minimum dwell on the simulated clock.
    await page.clock.runFor(700)
    send(second, { event_kind: 'run_activity_changed', activity: 'thinking', display_text: '<img src=x onerror=alert(1)>' })
    await expect(status).toHaveText('<img src=x onerror=alert(1)>')
    await expect(activity.locator('img')).toHaveCount(0)
    send(second, { event_kind: 'run_activity_changed', activity: 'thinking', display_text: '\u0000\u202e' })
    await expect(status).toHaveText('Thinking')
    if (width === 390) await page.getByRole('button', { name: 'Show channels', exact: true }).first().click()
    await sidebar.getByRole('button', { name: /Status presentation/ }).click()
    if (width === 390) await page.keyboard.press('Escape')
    await expect.poll(() => sockets.get(first.id)?.size).toBe(1)
    await expect.poll(() => page.evaluate(async () => {
      const path = '/src/state/console.ts'
      const { useConsole } = await import(path)
      return useConsole.getState().detail?.sendKey
    })).toBe(first.channel_thread_id)
    const history: LedgerItem[] = [
      { kind: 'agent', uid: 'previous-reply', label: 'Octomate', blocks: [{ type: 'p', text: 'The previous reply. '.repeat(240) }] },
      { kind: 'end', uid: 'previous-run', label: 'run complete · 1 request' },
      { kind: 'system', uid: 'existing-system', text: 'Session ready', tone: 'info' },
    ]
    await page.evaluate(async ledger => {
      const path = '/src/state/console.ts'
      const { useConsole } = await import(path)
      useConsole.setState({ detail: { ...useConsole.getState().detail, ledger } })
    }, history)
    const scrollMetrics = () => page.locator('#trk-chatlog').evaluate(log => [log.clientHeight, log.scrollHeight])
    await expect.poll(lastRow).toBe('Session ready')
    await page.evaluate(() => document.fonts.ready)
    const idleMetrics = await scrollMetrics()
    send(first, { event_kind: 'run_activity_changed', activity: 'working' })
    await expect(status).toHaveText('Working')
    expect(await scrollMetrics()).toEqual(idleMetrics)
    expect(await lastRow()).toBe('Session ready')
    expect(await docked()).toEqual({ scrolls: false, composer: true, gap: 0 })
    const strip = page.locator('.trk-activity-strip')
    expect(await strip.evaluate(el => (el as HTMLElement).offsetHeight)).toBe(16)
    await expect(strip).not.toHaveCSS('background-color', 'rgba(0, 0, 0, 0)')
    expect(await strip.evaluate(el => getComputedStyle(el, '::before').backgroundImage)).toContain('linear-gradient')
    await page.clock.runFor(300)
    await page.locator('#trk-chatlog').hover()
    await page.mouse.wheel(0, -480)
    const jump = page.getByRole('button', { name: 'Jump to latest message' })
    await expect(jump).toBeVisible()
    // Leave ten wrapped lines, the run summary and the system message below the strip.
    await page.locator('#trk-chatlog').evaluate(log => {
      const paragraph = log.querySelector('#pm-previous-reply p')!
      const edge = document.querySelector('.trk-activity-strip')!.getBoundingClientRect().top
      const scale = log.getBoundingClientRect().height / log.clientHeight
      log.scrollTop += (paragraph.getBoundingClientRect().bottom - edge) / scale - 10 * parseFloat(getComputedStyle(paragraph).lineHeight)
    })
    await expect(jump).toHaveText('12 lines ↓')
    const count = (await jump.locator('span').boundingBox())!
    const line = (await activity.boundingBox())!
    expect(count.x).toBeGreaterThan(line.x + line.width)
    expect(Math.abs(count.y + count.height / 2 - line.y - line.height / 2)).toBeLessThan(1)
    await page.screenshot({ animations: 'disabled', path: `/private/tmp/trunkline-status/activity-start-${width}.png` })
    const idle = await jump.evaluate(el => getComputedStyle(el).color)
    await jump.hover()
    await expect(jump).not.toHaveCSS('color', idle)
    await page.emulateMedia({ reducedMotion: 'no-preference' })
    await expect(jump.locator('span')).toHaveCSS('animation-name', 'none')
    await expect(jump.locator('span')).toHaveCSS('background-image', 'none')
    await page.emulateMedia({ reducedMotion: 'reduce' })
    await jump.click()
    await expect(jump).toBeHidden()
    await page.clock.fastForward(120_001)
    await expect(activity).toHaveCount(0)
    const composer = page.getByPlaceholder('directive… or / for commands')
    await composer.fill('Check the status flow')
    await composer.press('Enter')
    await expect(status).toHaveText('relay · dispatching')
    await expect(activity).toHaveCount(1)
    send(first, { event_kind: 'reflex_awake' }, { event_kind: 'run_activity_changed', activity: 'thinking' })
    await expect(status).toHaveText('Thinking')
    // The kick timer lives in the session bar, away from the status line.
    const timer = page.locator('.trk-kick-timer')
    await expect(timer).toHaveCount(0)
    const woke = new Date(await page.evaluate(() => Date.now()) - 65_000).toISOString()
    for (const key of watched) {
      activitySocket!.send(JSON.stringify({ key, event: { event_kind: 'run_activity_changed', activity: 'thinking' }, attention: false, started_at: woke }))
    }
    // The page clock keeps running, so read the timer instead of pinning it to one second.
    const elapsed = async () => {
      const [minutes, seconds] = (await timer.textContent())!.replace('kick ', '').split(':').map(Number)
      return minutes * 60 + seconds
    }
    await expect(timer).toHaveText(/^kick 1:\d\d$/)
    const counted = await elapsed()
    expect(counted).toBeGreaterThanOrEqual(64)
    await page.clock.fastForward(1_000)
    await expect.poll(elapsed).toBeGreaterThan(counted)
    await expect(status).toHaveText('Thinking')
    await expect(activity.locator('.trk-kick-timer')).toHaveCount(0)
    await expect(activity).toHaveText('Thinking')
    await page.screenshot({ animations: 'disabled', path: `/private/tmp/trunkline-status/activity-timer-${width}.png` })
    await page.clock.fastForward(120_001)
    await expect(activity).toHaveCount(0)
    await expect(timer).toHaveCount(0)
    send(first, { event_kind: 'part_start', index: 0, part: { part_kind: 'text', content: 'The latest reply' } })
    await expect(status).toHaveText('Writing the response')
    send(first, { event_kind: 'part_delta', index: 0, delta: { part_delta_kind: 'text', content_delta: ' keeps growing.' } })
    await expect(page.locator('#trk-chatlog')).toContainText('The latest reply keeps growing.')
    expect(await docked()).toEqual({ scrolls: false, composer: true, gap: 0 })
    send(first, {
      event_kind: 'function_tool_call',
      part: { part_kind: 'tool-call', tool_call_id: 'status-tool', tool_name: 'codex_mcp_tool_call', args: {} },
    })
    await expect(status).toHaveText('Using tools')
    await expect.poll(lastRow).toContain('codex_mcp_tool_call')
    expect(await docked()).toEqual({ scrolls: false, composer: true, gap: 0 })
    await page.screenshot({ animations: 'disabled', path: `/private/tmp/trunkline-status/activity-tool-${width}.png` })
    const question: WireEvent = {
      event_kind: 'action_batch', batch_id: 'batch', blocks_run: true, response_mode: 'live', approvals: [],
      questions: [{ id: 'question', kind: 'question', status: 'pending', tool_name: 'ask', tool_call_id: 'call', position: 0, args: { question: 'Which environment?', choices: ['Staging', 'Production'] } }],
    }
    send(first, { event_kind: 'reflex_awake' }, question)
    await expect(status).toHaveText('Waiting for input')
    const option = page.locator('.lt-entry [aria-pressed]').filter({ hasText: 'Staging' }).first()
    await expect(option).toBeEnabled()
    await page.clock.fastForward(119_000)
    send(first, { event_kind: 'part_end', index: 0, part: { part_kind: 'text', content: '' } })
    await expect(status).toHaveText('Waiting for input')
    await page.clock.fastForward(119_000)
    await expect(status).toHaveText('Waiting for input')
    await page.clock.fastForward(1_001)
    await expect(status).toHaveCount(0)
    await expect(option.first()).toBeEnabled()
    await expect(page.getByRole('button', { name: 'Teleport', exact: true })).toHaveAttribute('aria-disabled', 'true')
    await expect(page.getByRole('button', { name: 'Teleport', exact: true })).toHaveAttribute('aria-description', 'Wait for the current run to finish.')
    send(first, { ...question, batch_id: 'async-batch', blocks_run: false, questions: [
      { ...question.questions[0], id: 'async-question', args: { question: 'Include a progress report?', choices: ['Yes', 'No'] } },
    ] })
    await expect(status).toHaveText('Working · Input requested')
    send(first, { event_kind: 'run_activity_changed', activity: 'compacting' })
    await expect(status).toHaveText('Compacting context')
    await expect(activity).toBeVisible()
    await expect(page.locator('#trk-chathead [data-thread-activity]')).toHaveCount(0)
    await expect(activity).toHaveCount(1)
    await expect(page.locator('.trk-composer-activity')).toHaveCount(0)
    expect(await docked()).toEqual({ scrolls: false, composer: true, gap: 0 })
    const dots = activity.locator('.lt-dots i')
    await expect(dots).toHaveCount(3)
    expect((await activity.locator('.lt-dots').boundingBox())!.x).toBeLessThan((await status.boundingBox())!.x)
    await expect(dots.first()).toHaveCSS('animation-name', 'none')
    await expect(status).not.toHaveCSS('animation-name', /trk-(text-shimmer|line-in)/)
    await expect(status).not.toHaveCSS('color', 'rgba(0, 0, 0, 0)')
    await page.emulateMedia({ reducedMotion: 'no-preference' })
    await expect(dots.first()).toHaveCSS('animation-name', 'lt-dot-pulse')
    await expect(status).toHaveCSS('animation-name', /trk-text-shimmer/)
    const initialPosition = await status.evaluate(el => getComputedStyle(el).backgroundPositionX)
    await expect.poll(() => status.evaluate(el => getComputedStyle(el).backgroundPositionX)).not.toBe(initialPosition)
    await expect.poll(() => dots.first().evaluate(el => el.getAnimations()[0]?.playState)).toBe('running')
    const initialOpacity = await dots.first().evaluate(el => getComputedStyle(el).opacity)
    await expect.poll(() => dots.first().evaluate(el => getComputedStyle(el).opacity)).not.toBe(initialOpacity)
    // A new phrase rolls in as the next line while the old one rolls out.
    send(first, { event_kind: 'run_activity_changed', activity: 'working', display_text: 'Mulling it over…' })
    await expect(status).toHaveText('Mulling it over')
    await expect(status).toHaveCSS('animation-name', /^trk-line-in, trk-text-shimmer$/)
    send(first, { event_kind: 'run_activity_changed', activity: 'compacting' })
    await expect(status).toHaveText('Compacting context')
    // A burst holds the phrase on screen, then shows only the latest: the ones in between never roll past.
    await page.evaluate(() => {
      const seen: string[] = []
      Object.assign(window, { seen })
      new MutationObserver(() => {
        const text = document.querySelector('.trk-activity [data-text-current]')?.textContent
        if (text && seen.at(-1) !== text) seen.push(text)
      }).observe(document.querySelector('.trk-activity-dock')!, { childList: true, subtree: true, characterData: true })
    })
    for (const text of ['Reading files…', 'Poking around…', 'Wrapping up…']) send(first, { event_kind: 'run_activity_changed', activity: 'working', display_text: text })
    await expect(status).toHaveText('Wrapping up')
    expect((await page.evaluate(() => (window as unknown as { seen: string[] }).seen)).filter(text => text !== 'Compacting context')).toEqual(['Wrapping up'])
    send(first, { event_kind: 'run_activity_changed', activity: 'compacting' })
    await expect(status).toHaveText('Compacting context')
    await page.emulateMedia({ reducedMotion: 'reduce' })
    await expect(dots.first()).toHaveCSS('animation-name', 'none')
    await expect(status).not.toHaveCSS('animation-name', /trk-(text-shimmer|line-in)/)
    expect(await docked()).toEqual({ scrolls: false, composer: true, gap: 0 })
    expect(await lastRow()).toContain('Include a progress report?')
    await page.screenshot({ animations: 'disabled', path: `/private/tmp/trunkline-status/activity-tail-${width}.png` })
    await page.emulateMedia({ reducedMotion: 'no-preference' })
    // A row that joins the tail unfolds, so the rows above it are pushed up over a moment.
    await page.evaluate(() => {
      const unfolded: string[] = []
      const animate = Element.prototype.animate
      Element.prototype.animate = function (keyframes, options) {
        if (Array.isArray(keyframes) && 'marginBottom' in keyframes[0]) unfolded.push(this.className)
        return animate.call(this, keyframes, options)
      }
      Object.assign(window, { unfolded })
    })
    const unfolded = () => page.evaluate(() => (window as unknown as { unfolded: string[] }).unfolded)
    const bars = page.locator('#trk-chatlog :is(.trk-trace-row, .trk-trace-group)')
    const before = await bars.count()
    send(first, { event_kind: 'function_tool_call', part: { part_kind: 'tool-call', tool_call_id: 'unfolding-tool', tool_name: 'read', args: {} } })
    await expect.poll(() => bars.count()).toBeGreaterThan(before)
    const opened = await unfolded()
    expect(opened.some(name => /^trk-trace-(row|group)$/.test(name))).toBe(true)
    await page.emulateMedia({ reducedMotion: 'reduce' })
    const settled = await bars.count()
    send(first, { event_kind: 'function_tool_call', part: { part_kind: 'tool-call', tool_call_id: 'still-tool', tool_name: 'read', args: {} } })
    await expect.poll(() => bars.count()).toBeGreaterThan(settled)
    expect(await unfolded()).toEqual(opened)
    await page.emulateMedia({ reducedMotion: 'no-preference' })
    const motion = page.locator('.trk-activity-dock')
    await motion.evaluate(el => {
      const observer = new MutationObserver(() => el.getAnimations().forEach(animation => animation.pause()))
      observer.observe(el, { attributes: true, attributeFilter: ['data-exiting'] })
    })
    send(first, { event_kind: 'run_ended', outcome: 'deferred' })
    await expect(motion).toHaveAttribute('data-exiting', '')
    await expect(motion).toHaveAttribute('aria-hidden', 'true')
    expect(await motion.evaluate(el => {
      const animation = el.getAnimations()[0]
      animation.currentTime = 75
      return { name: getComputedStyle(el).animationName, duration: animation.effect!.getTiming().duration, opacity: Number(getComputedStyle(el).opacity) }
    })).toMatchObject({ name: 'trk-dock-leave', duration: 380 })
    const opacity = await motion.evaluate(el => Number(getComputedStyle(el).opacity))
    expect(opacity).toBeGreaterThan(0)
    expect(opacity).toBeLessThan(1)
    // A fresh event interrupts the exit instead of being removed by its completion.
    send(first, { event_kind: 'run_activity_changed', activity: 'thinking' })
    await expect(status).toHaveText('Thinking')
    await expect(motion).not.toHaveAttribute('data-exiting')
    expect(await motion.evaluate(el => ({ name: getComputedStyle(el).animationName, duration: el.getAnimations()[0].effect!.getTiming().duration }))).toEqual({ name: 'lt-fade-up', duration: 240 })
    await motion.evaluate(el => el.getAnimations().forEach(animation => animation.finish()))
    await expect(activity).toHaveCount(1)
    send(first, { event_kind: 'reflex_asleep' })
    await expect(motion).toHaveAttribute('data-exiting', '')
    await motion.evaluate(el => el.getAnimations().forEach(animation => animation.finish()))
    await expect(status).toHaveCount(0)
    await expect(option).toBeEnabled()
    const submitted = page.waitForRequest(request => request.url().endsWith('/batches/batch/resolve') && request.method() === 'POST')
    await option.click()
    expect((await submitted).postDataJSON().answers).toEqual({ question: 'Staging' })
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    expect(errors).toEqual([])
  })
}
