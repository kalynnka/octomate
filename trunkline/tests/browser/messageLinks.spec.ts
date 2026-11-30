import { expect, test, type WebSocketRoute } from '@playwright/test'
import type { ApiThreadMessage, WireEvent } from '../../src/lib/api/events'

for (const width of [1280, 390]) {
  test(`message links, quotes and a scrolling run at ${width}px`, async ({ page }) => {
    test.setTimeout(60_000)
    await page.setViewportSize({ width, height: 900 })
    await page.emulateMedia({ reducedMotion: 'reduce' })
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
    await page.addInitScript(() => Object.defineProperty(navigator, 'clipboard', { value: {
      writeText: async (text: string) => { document.documentElement.dataset.copied = text },
    } }))
    const timestamp = '2026-10-31T02:00:00Z'
    const thread = { id: 'thread-a', kind: 'thread', chat_type: 'thread', chat_id: 'owner',
      channel_tentacle_id: 'trunkline', channel_thread_id: 'key', title: 'Quote test', project_id: null,
      status: 'active', created_at: timestamp, updated_at: timestamp, handoffs: [] }
    const quoteText = '**Question 3**\n\n> quoted `context`'
    const rows: ApiThreadMessage[] = Array.from({ length: 80 }, (_, i) => ({
      kind: 'message', id: String(i).padStart(2, '0'), thread_id: thread.id, platform_message_id: null,
      reply_id: '', happened_at: timestamp, direction: 'inbound', actor_kind: 'human', agent_tentacle_id: null,
      sender: null, segments: [], message_text: i === 3 ? quoteText : `Question ${i}`, created_at: timestamp,
    }))
    let answered = false
    let run: WebSocketRoute
    await page.routeWebSocket(/\/api\/trunkline\/live/, socket => {
      if (socket.url().includes('thread_key=key')) run = socket
    })
    await page.route('https://fonts.googleapis.com/**', route => route.fulfill({ contentType: 'text/css', body: '' }))
    await page.route(url => url.pathname.startsWith('/api/'), route => {
      const url = new URL(route.request().url())
      const path = url.pathname
      if (route.request().method() === 'POST') return route.fulfill({ status: 202, json: null })
      if (path.endsWith('/auth/me')) return route.fulfill({ json: { id: 'owner', username: 'owner', name: 'Owner' } })
      if (path.endsWith('/artifacts/config')) return route.fulfill({ json: { path: '/artifacts' } })
      if (path.endsWith('/threads')) return route.fulfill({ json: [thread] })
      if (path.endsWith('/thread-a')) return route.fulfill({ json: thread })
      if (path.endsWith('/thread-a/conversations')) return route.fulfill({ json: [{
        id: 'conversation', external_id: null, thread_id: thread.id, agent_tentacle_id: 'codex', subagent_id: '',
        parent_conversation_id: null, name: null, status: 'active', permission_mode: null, effort: null, allowed_tools: [],
        runs: [{ id: 'run', kind: 'octomate', conversation_id: 'conversation', name: null, model_name: null,
          permission_mode: null, cwd: '/work/chat', parent_run_id: null, parent_tool_call_id: null, started_at: timestamp }],
      }] })
      if (path.endsWith('/project')) return route.fulfill({ json: null })
      if (path.endsWith('/thread-a/messages')) {
        const end = Number(url.searchParams.get('cursor') ?? rows.length)
        return route.fulfill({ json: { items: rows.slice(end - 40, end).reverse(), total: rows.length, has_more: end > 40, next_cursor: String(end - 40) } })
      }
      if (path.endsWith('/conversations/messages')) {
        const items = answered ? [{ id: 'response', run_id: 'run', kind: 'response', timestamp,
          thread_messages: [{ ...rows[0], id: 'answer', direction: 'outbound', actor_kind: 'agent', message_text: 'Finished reading.' }],
          parts: [{ part_kind: 'text', content: 'Finished reading.' }],
        }] : []
        return route.fulfill({ json: { items, total: items.length, has_more: false } })
      }
      if (path.endsWith('/permissions') || path.endsWith('/usage')) return route.fulfill({ json: {} })
      if (path.endsWith('/operations')) return route.fulfill({ json: {
        source: null, barred: {}, teleport: { destinations: [], routes: {}, here: null, reason: 'No destinations' },
        summon: { routes: {}, here: null, reason: 'No agents' },
      } })
      if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
      return route.fulfill({ json: [] })
    })

    await page.goto('/threads/thread-a?message=03')
    await expect(page).toHaveTitle('Trunkline · Octomate')
    const row = page.locator('#pm-03')
    await expect(row).toBeFocused()
    await expect(row).toBeInViewport()
    await row.hover()
    await row.getByRole('button', { name: 'Copy message link' }).click()
    const link = await page.locator('html').getAttribute('data-copied')
    expect(link).toBe(page.url())
    await row.getByRole('button', { name: 'More message actions' }).click()
    const userMenu = row.getByRole('button', { name: 'Quote message' })
    const userMenuBox = (await userMenu.boundingBox())!
    const userLogBox = (await page.locator('#trk-chatlog').boundingBox())!
    expect(userMenuBox.x).toBeGreaterThanOrEqual(userLogBox.x)
    expect(userMenuBox.x + userMenuBox.width).toBeLessThanOrEqual(userLogBox.x + userLogBox.width)
    await userMenu.click()
    const draft = page.getByRole('textbox', { name: 'Directive' })
    await expect(draft).toBeFocused()
    await expect(page.locator('.trk-composer-quote')).toContainText('Question 3')
    const quotePreview = page.locator('.trk-composer-quote')
    await expect(quotePreview.locator('strong')).toHaveText('Question 3')
    await expect(quotePreview.locator('.trk-md blockquote')).toContainText('quoted context')
    await expect(quotePreview.locator('code')).toHaveText('context')
    expect((await quotePreview.getByRole('blockquote', { name: 'Reply to' }).boundingBox())!.x).toBeCloseTo((await draft.boundingBox())!.x, 0)
    const quotedDraft = '> A quoted draft line\n> > Nested'
    await draft.fill(quotedDraft)
    const markers = page.locator('.trk-composer-frame .trk-draft-quote-marker')
    await expect(markers).toHaveCount(3)
    await expect(markers.first()).not.toHaveCSS('background-image', 'none')
    await expect(draft).toHaveValue(quotedDraft)
    await draft.press('ArrowLeft')
    await draft.press('x')
    await expect(draft).toHaveValue('> A quoted draft line\n> > Nestexd')
    await page.evaluate(() => { document.documentElement.dataset.theme = 'dark' })
    await page.screenshot({ animations: 'disabled', path: `/private/tmp/trunkline-composer-markdown-${width}.png` })
    await page.evaluate(() => { document.documentElement.dataset.theme = 'light' })
    const closeQuote = page.getByRole('button', { name: 'Remove quote' })
    await expect(closeQuote).toHaveCSS('width', '40px')
    await expect(closeQuote).toHaveCSS('height', '40px')
    await expect(closeQuote.locator('svg')).toHaveAttribute('width', '18')
    await draft.fill('x')
    await draft.press('Backspace')
    await expect(draft).toHaveValue('')
    await expect(page.locator('.trk-composer-quote')).toContainText('Question 3')
    await draft.dispatchEvent('keydown', { key: 'Backspace', isComposing: true })
    await expect(page.locator('.trk-composer-quote')).toContainText('Question 3')
    await draft.press('Backspace')
    await expect(page.locator('.trk-composer-quote')).toHaveCount(0)
    await expect(draft).toBeFocused()
    await row.hover()
    await row.getByRole('button', { name: 'More message actions' }).click()
    await userMenu.click()
    await draft.fill('Keep this draft')
    await closeQuote.click()
    await expect(page.locator('.trk-composer-quote')).toHaveCount(0)
    await expect(draft).toBeFocused()
    await expect(draft).toHaveValue('Keep this draft')

    // Reopening drops the older page; pasting must resolve it again, without moving the chat.
    await page.goto('/threads/thread-a')
    await expect(page.locator('#pm-79')).toBeVisible()
    await draft.fill('Explain this')
    await draft.evaluate((input, link) => {
      const data = new DataTransfer()
      data.setData('text/plain', link)
      const event = new Event('paste', { bubbles: true, cancelable: true })
      Object.defineProperty(event, 'clipboardData', { value: data })
      input.dispatchEvent(event)
    }, link!)
    await expect(page.locator('.trk-composer-quote')).toContainText('Question 3')
    await expect(draft).toHaveValue('Explain this')
    await page.screenshot({ path: `/private/tmp/trunkline-message-quote-${width}.png` })
    const posting = page.waitForRequest(request => request.method() === 'POST' && request.url().endsWith('/key/messages'))
    await draft.press('Enter')
    expect((await posting).postDataJSON()).toMatchObject({ text: 'Explain this', reply: { id: '03', content: quoteText } })
    await expect(page.locator('.trk-composer-quote')).toHaveCount(0)
    await expect(page.locator('.trk-user-message').last().getByLabel('Reply to')).toContainText('Question 3')

    if (width === 1280) await page.emulateMedia({ reducedMotion: 'no-preference' })
    const send = (event: WireEvent) => run.send(JSON.stringify(event))
    send({ event_kind: 'reflex_awake' })
    const tool = (i: number) => send({ event_kind: 'function_tool_call', part: {
      part_kind: 'tool-call', tool_name: 'Read', tool_call_id: `call-${i}`, args: { file_path: `file-${i}` },
    } })
    tool(0)
    tool(1)
    const pane = page.locator('.trk-trace-viewport').last()
    await expect(pane.locator('.trk-tool-toggle')).toHaveCount(2)
    const group = page.locator('.trk-trace-group').last()
    await group.locator(':scope > summary').click()
    await expect(pane).not.toBeVisible()
    await group.locator(':scope > summary').click()
    const shortOverflow = await pane.evaluate(el => new Promise<number>(resolve => {
      const until = performance.now() + 600
      let overflow = 0
      const sample = () => {
        overflow = Math.max(overflow, el.scrollHeight - el.clientHeight, el.scrollWidth - el.clientWidth)
        if (performance.now() < until) requestAnimationFrame(sample)
        else resolve(overflow)
      }
      sample()
    }))
    expect(shortOverflow).toBe(0)
    for (let i = 2; i < 18; i++) tool(i)
    const gap = () => pane.evaluate(el => el.scrollHeight - el.clientHeight - el.scrollTop)
    await expect(pane.locator('.trk-tool-toggle')).toHaveCount(18)
    await expect.poll(gap).toBeLessThan(2)
    const visibleRows = () => pane.evaluate(el => {
      const bounds = el.getBoundingClientRect()
      return Array.from(el.querySelector('.trk-trace-items')!.children).filter(row => {
        const rect = row.getBoundingClientRect()
        return rect.bottom > bounds.top + 1 && rect.top < bounds.bottom - 1
      }).map(row => {
        const rect = row.getBoundingClientRect()
        return rect.top >= bounds.top - 1 && rect.bottom <= bounds.bottom + 1
      })
    })
    await expect.poll(visibleRows).toEqual(Array(8).fill(true))
    const height = await pane.evaluate(el => el.clientHeight)
    await pane.locator('.trk-trace-items > :last-child').evaluate(el => { (el as HTMLElement).style.minHeight = '60px' })
    await expect.poll(() => pane.evaluate(el => el.clientHeight)).toBeGreaterThan(height)
    await expect.poll(visibleRows).toEqual(Array(8).fill(true))
    await pane.locator('.trk-trace-items > :last-child').evaluate(el => { (el as HTMLElement).style.minHeight = '' })
    await expect.poll(() => pane.evaluate((el, expected) => Math.abs(el.clientHeight - expected), height)).toBeLessThanOrEqual(1)
    const rowStep = await pane.evaluate(el => {
      const rows = el.querySelector('.trk-trace-items')!.children
      return rows[rows.length - 1].getBoundingClientRect().top - rows[rows.length - 2].getBoundingClientRect().top
    })
    const chat = page.locator('#trk-chatlog')
    await chat.evaluate(async el => {
      el.scrollTop = el.scrollHeight
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
      el.dispatchEvent(new Event('scroll'))
    })
    const dragHandle = group.getByRole('button', { name: 'Resize activity group', exact: true })
    const startHandle = (await dragHandle.boundingBox())!
    const startHeader = (await group.locator(':scope > summary').boundingBox())!
    const chatBox = (await chat.boundingBox())!
    const startScroll = await chat.evaluate(el => el.scrollTop)
    const dragX = startHandle.x + startHandle.width / 2
    const dragY = startHandle.y + startHandle.height / 2
    await page.mouse.move(dragX, dragY)
    await page.mouse.down()
    await page.mouse.move(dragX, dragY + 5)
    expect((await dragHandle.boundingBox())!.y).toBeCloseTo(startHandle.y + 5, 0)
    await page.mouse.move(dragX, dragY + rowStep, { steps: 4 })
    await expect.poll(visibleRows).toEqual(Array(9).fill(true))
    await expect.poll(async () => (await dragHandle.boundingBox())!.y).toBeCloseTo(startHandle.y + rowStep, 0)
    expect((await group.locator(':scope > summary').boundingBox())!.y).toBeCloseTo(startHeader.y, 0)
    await page.mouse.move(dragX, chatBox.y + chatBox.height + 40, { steps: 8 })
    await expect.poll(() => chat.evaluate(el => el.scrollTop)).toBeGreaterThan(startScroll + 20)
    expect((await dragHandle.boundingBox())!.y + startHandle.height).toBeLessThanOrEqual(chatBox.y + chatBox.height + 1)
    await page.mouse.up()
    await expect(chat).not.toHaveAttribute('data-resizing-trace')
    const releasedScroll = await chat.evaluate(el => el.scrollTop)
    await page.evaluate(() => new Promise(resolve => setTimeout(resolve, 100)))
    expect(await chat.evaluate(el => el.scrollTop)).toBeCloseTo(releasedScroll, 0)
    const beforeShrinkRows = (await visibleRows()).length
    await pane.evaluate(el => { el.scrollTop = 0 })
    const shrinkHandle = (await dragHandle.boundingBox())!
    const beforeShrinkHeight = (await pane.boundingBox())!.height
    await page.mouse.move(shrinkHandle.x + shrinkHandle.width / 2, shrinkHandle.y + shrinkHandle.height / 2)
    await page.mouse.down()
    await page.mouse.move(shrinkHandle.x + shrinkHandle.width / 2, shrinkHandle.y + shrinkHandle.height / 2 - rowStep * 1.7, { steps: 6 })
    await expect.poll(async () => (await pane.boundingBox())!.height).toBeCloseTo(beforeShrinkHeight - rowStep * 1.7, 0)
    await expect.poll(gap).toBeLessThan(2)
    await page.mouse.up()
    await expect(chat).not.toHaveAttribute('data-resizing-trace')
    await expect.poll(visibleRows).toEqual(Array(beforeShrinkRows - 2).fill(true))
    const shrunkenHeight = (await pane.boundingBox())!.height
    const shrinkingScroll = await chat.evaluate(el => el.scrollTop)
    const shrinkingTop = (await group.boundingBox())!.y
    await page.evaluate(() => new Promise(resolve => setTimeout(resolve, 100)))
    expect((await pane.boundingBox())!.height).toBeCloseTo(shrunkenHeight, 0)
    expect((await group.boundingBox())!.y).toBeCloseTo(shrinkingTop, 0)
    expect(await chat.evaluate(el => el.scrollTop)).toBeCloseTo(shrinkingScroll, 0)
    await expect.poll(gap).toBeLessThan(2)
    await dragHandle.dblclick()
    await expect.poll(() => pane.evaluate((el, expected) => Math.abs(el.clientHeight - expected), height)).toBeLessThanOrEqual(1)
    await pane.evaluate(el => new Promise<void>(resolve => {
      el.addEventListener('scroll', () => resolve(), { once: true })
      el.scrollTop = 0
    }))
    await expect.poll(gap).toBeGreaterThan(height)
    tool(18)
    await expect(pane.locator('.trk-tool-toggle')).toHaveCount(19)
    expect(await pane.evaluate(el => el.scrollTop)).toBe(0)
    await pane.evaluate(el => new Promise<void>(resolve => {
      el.addEventListener('scroll', () => requestAnimationFrame(() => resolve()), { once: true })
      el.scrollTop = el.scrollHeight
    }))
    await expect.poll(gap).toBeLessThan(2)
    tool(19)
    await expect(pane.locator('.trk-tool-toggle')).toHaveCount(20)
    await expect.poll(gap).toBeLessThan(2)
    expect(Math.abs(await pane.evaluate(el => el.clientHeight) - height)).toBeLessThanOrEqual(1)
    await pane.screenshot({ path: `/private/tmp/trunkline-tool-scroll-${width}.png` })
    await pane.evaluate(el => { el.scrollTop = 0 })
    await group.locator(':scope > summary').click()
    await expect(pane).not.toBeVisible()
    await group.locator(':scope > summary').click()
    await expect.poll(gap).toBeLessThan(2)

    send({ event_kind: 'function_tool_result', part: {
      part_kind: 'tool-return', tool_name: 'Read', tool_call_id: 'call-5',
      content: Array.from({ length: 16 }, (_, i) => `Result line ${i}`).join('\n'),
    } })
    const selected = pane.locator('.trk-trace-row').nth(5)
    const selectedId = (await selected.getAttribute('id'))!.slice(3)
    await page.getByRole('button', { name: 'Timeline panel', exact: true }).click()
    const smaller = pane.locator('.trk-trace-row').nth(1)
    const smallerId = (await smaller.getAttribute('id'))!.slice(3)
    await page.locator(`#trk-timeline [data-uid="${smallerId}"]`).press('Enter')
    await expect(smaller).toBeFocused()
    await expect.poll(() => smaller.evaluate(el => {
      const box = el.getBoundingClientRect()
      const pane = el.closest('.trk-trace-viewport')!.getBoundingClientRect()
      return Math.max(pane.top - box.top, box.bottom - pane.bottom)
    })).toBeLessThanOrEqual(1)
    await group.locator(':scope > summary').click()
    await expect(pane).not.toBeVisible()
    if (width === 390) await page.getByRole('button', { name: 'Timeline panel', exact: true }).click()
    await page.locator(`#trk-timeline [data-uid="${selectedId}"]`).press('Enter')
    await expect(selected).toBeFocused()
    await expect(selected.locator(':scope > button')).toHaveAttribute('aria-expanded', 'true')
    await expect.poll(() => selected.evaluate(el => {
      const box = el.getBoundingClientRect()
      const pane = el.closest('.trk-trace-viewport')!.getBoundingClientRect()
      return Math.max(pane.top - box.top, box.bottom - pane.bottom)
    })).toBeLessThanOrEqual(1)
    expect(await pane.evaluate(el => el.clientHeight)).toBeGreaterThan(height)
    await group.screenshot({ path: `/private/tmp/trunkline-tool-reveal-${width}.png` })
    await selected.locator(':scope > button').click()
    await expect.poll(() => pane.evaluate((el, expected) => Math.abs(el.clientHeight - expected), height)).toBeLessThanOrEqual(1)
    if (width === 1280) await page.getByRole('button', { name: 'Timeline panel', exact: true }).click()

    const grip = group.getByRole('button', { name: 'Resize activity group', exact: true })
    await grip.scrollIntoViewIfNeeded()
    const handle = (await grip.boundingBox())!
    const scrollArea = (await pane.boundingBox())!
    await expect(pane).toHaveCSS('scrollbar-width', 'none')
    await expect(grip).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)')
    expect(handle.width).toBeCloseTo(scrollArea.width, 0)
    expect(await grip.evaluate(el => getComputedStyle(el, '::after').width)).toBe('32px')
    expect(handle.y + handle.height).toBeCloseTo(scrollArea.y + scrollArea.height, 0)
    const beforeDrag = scrollArea.height
    await page.mouse.move(handle.x + handle.width / 2, handle.y + handle.height / 2)
    await page.mouse.down()
    await page.mouse.move(handle.x + handle.width / 2, handle.y + handle.height / 2 + rowStep * 1.3, { steps: 4 })
    await expect.poll(async () => (await pane.boundingBox())!.height).toBeCloseTo(beforeDrag + rowStep * 1.3, 0)
    await page.mouse.up()
    expect((await pane.boundingBox())!.height).toBeCloseTo(beforeDrag + rowStep, 0)
    await expect.poll(visibleRows).toEqual(Array(9).fill(true))
    await grip.press('ArrowDown')
    await expect.poll(visibleRows).toEqual(Array(10).fill(true))
    await grip.press('ArrowUp')
    await expect.poll(visibleRows).toEqual(Array(9).fill(true))
    await pane.locator('.trk-trace-items > :last-child').evaluate(el => { (el as HTMLElement).style.minHeight = '60px' })
    await expect.poll(visibleRows).toEqual(Array(9).fill(true))
    await pane.locator('.trk-trace-items > :last-child').evaluate(el => { (el as HTMLElement).style.minHeight = '' })
    await expect.poll(async () => (await pane.boundingBox())!.height).toBeCloseTo(beforeDrag + rowStep, 0)
    const resizedHeight = await pane.evaluate(el => el.clientHeight)
    await group.locator(':scope > summary').click()
    await expect(pane).not.toBeVisible()
    await group.locator(':scope > summary').click()
    await expect.poll(gap).toBeLessThan(2)
    expect(await pane.evaluate(el => el.clientHeight)).toBe(resizedHeight)
    await page.getByRole('button', { name: 'Timeline panel', exact: true }).click()
    await page.locator(`#trk-timeline [data-uid="${selectedId}"]`).press('Enter')
    await expect(selected).toBeFocused()
    await expect.poll(() => pane.evaluate(el => el.clientHeight)).toBeGreaterThan(resizedHeight)
    await group.locator(':scope > summary').click()
    await expect(pane).not.toBeVisible()
    await group.locator(':scope > summary').click()
    await expect.poll(() => pane.evaluate(el => el.clientHeight)).toBe(resizedHeight)
    await expect.poll(gap).toBeLessThan(2)
    if (width === 1280) await page.getByRole('button', { name: 'Timeline panel', exact: true }).click()
    await grip.dblclick()
    await expect.poll(() => pane.evaluate((el, expected) => Math.abs(el.clientHeight - expected), height)).toBeLessThanOrEqual(1)
    await page.evaluate(async () => {
      const path = '/src/state/console.ts'
      const { useConsole } = await import(path)
      useConsole.setState({ open: {} })
    })
    send({ event_kind: 'part_start', index: 0, part: { part_kind: 'text', content: 'Finished reading.' } })
    await expect(pane).not.toBeVisible()
    await group.locator(':scope > summary').click()
    await expect.poll(gap).toBeLessThan(2)
    await pane.evaluate(el => { el.scrollTop = 0 })
    await group.locator(':scope > summary').click()
    await expect(pane).not.toBeVisible()
    await group.locator(':scope > summary').click()
    await expect.poll(gap).toBeLessThan(2)
    await group.locator(':scope > summary').click()
    send({ event_kind: 'run_result', output: 'Finished reading.', usage: { requests: 1, tool_calls: 20, input_tokens: 100, output_tokens: 3, cache_read_tokens: 0, cache_write_tokens: 0 } })
    answered = true
    send({ event_kind: 'run_ended', thread_message_id: 'answer', outcome: 'completed' })
    send({ event_kind: 'reflex_asleep' })
    await expect(pane).not.toBeVisible()
    const answer = page.locator('.trk-agent-message').filter({ hasText: 'Finished reading.' })
    await answer.hover()
    await answer.getByRole('button', { name: 'Copy message link' }).click()
    const answerLink = await page.locator('html').getAttribute('data-copied')
    expect(answerLink).toContain('?message=answer')
    await page.goto(answerLink!)
    await expect(page.locator('[id="pm-response.0"]')).toBeFocused()
    await expect(page.locator('[id="pm-response.0"]')).toBeInViewport()
    const savedAnswer = page.locator('[id="pm-response.0"]')
    await savedAnswer.hover()
    await savedAnswer.getByRole('button', { name: 'Copy message', exact: true }).click()
    await expect(page.locator('html')).toHaveAttribute('data-copied', 'Finished reading.')
    const more = savedAnswer.getByRole('button', { name: 'More message actions' })
    const beforeMenu = await page.locator('#trk-chatlog').evaluate(el => ({ top: el.scrollTop, height: el.scrollHeight }))
    const answerBeforeMenu = (await savedAnswer.boundingBox())!
    await more.click()
    expect(await page.locator('#trk-chatlog').evaluate(el => ({ top: el.scrollTop, height: el.scrollHeight }))).toEqual(beforeMenu)
    expect((await savedAnswer.boundingBox())!.y).toBeCloseTo(answerBeforeMenu.y, 0)
    const square = (await more.boundingBox())!
    const dots = (await more.locator('svg').boundingBox())!
    expect(Math.abs(square.x + square.width / 2 - dots.x - dots.width / 2)).toBeLessThan(1)
    expect(Math.abs(square.y + square.height / 2 - dots.y - dots.height / 2)).toBeLessThan(1)
    const menu = savedAnswer.getByRole('button', { name: 'Quote message' })
    const panel = savedAnswer.getByRole('group', { name: 'Message actions' })
    await expect(panel).toHaveCSS('transform', 'none')
    await expect(panel).toHaveCSS('border-radius', '0px')
    const panelBox = (await panel.boundingBox())!
    expect(panelBox.x).toBeCloseTo(square.x, 0)
    expect(panelBox.y - square.y - square.height).toBeCloseTo(4, 0)
    expect(await panel.evaluate(el => parseFloat(getComputedStyle(el).width))).toBeLessThan(130)
    expect(await panel.evaluate(el => parseFloat(getComputedStyle(el).height))).toBeLessThan(34)
    await expect(menu).toHaveCSS('text-align', 'left')
    const panelBackground = await panel.evaluate(el => getComputedStyle(el).backgroundColor)
    const box = (await menu.boundingBox())!
    const log = (await page.locator('#trk-chatlog').boundingBox())!
    expect(box.x).toBeGreaterThanOrEqual(log.x)
    expect(box.x + box.width).toBeLessThanOrEqual(log.x + log.width)
    expect(box.y).toBeGreaterThan(square.y + square.height)
    expect(box.y + box.height).toBeGreaterThan(log.y + log.height)
    await expect(menu).toBeInViewport({ ratio: 1 })
    const background = await menu.evaluate(el => getComputedStyle(el).backgroundColor)
    await page.emulateMedia({ reducedMotion: 'no-preference' })
    await menu.hover()
    await expect(menu).not.toHaveCSS('background-color', background)
    await expect(panel).toHaveCSS('background-color', panelBackground)
    expect(await menu.evaluate(el => {
      const box = el.getBoundingClientRect()
      return document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2) === el
    })).toBe(true)
    for (const theme of ['light', 'dark']) {
      await page.evaluate(theme => { document.documentElement.dataset.theme = theme }, theme)
      await page.screenshot({ animations: 'disabled', path: `/private/tmp/trunkline-message-menu-${theme}-${width}.png` })
    }
    await page.mouse.down()
    await expect(menu).not.toHaveCSS('transform', 'none')
    await expect(panel).toHaveCSS('transform', 'none')
    await page.mouse.up()
    await expect(page.locator('.trk-composer-quote')).toContainText('Finished reading.')
    await savedAnswer.hover()
    await more.click()
    await page.keyboard.press('Tab')
    await expect(menu).toBeFocused()
    await expect(menu).toHaveCSS('outline-style', 'solid')
    await page.keyboard.press('Escape')
    await expect(menu).toHaveCount(0)
    await expect(more).toBeFocused()
    await more.click()
    await page.emulateMedia({ reducedMotion: 'reduce' })
    await menu.hover()
    await page.mouse.down()
    await expect(menu).toHaveCSS('transform', 'none')
    await page.mouse.up()
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(errors).toEqual([])
  })
}
