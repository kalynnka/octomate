import { threadDetail } from './threadDetail'
import { expect, test, type WebSocketRoute } from '@playwright/test'

for (const width of [1280, 390]) {
  test(`expanded composer and pasted text at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    await page.emulateMedia({ reducedMotion: 'reduce' })
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
    const timestamp = '2026-11-30T02:00:00Z'
    const thread = { id: 'thread-a', kind: 'thread', chat_type: 'thread', chat_id: 'owner',
      channel_tentacle_id: 'trunkline', channel_thread_id: 'key', title: 'Long drafts', project_id: null,
      status: 'active', created_at: timestamp, updated_at: timestamp, handoffs: [] }
    const posts: { text: string }[] = []
    let stream: WebSocketRoute | undefined
    await page.routeWebSocket(/\/api\/live/, socket => {
      if (socket.url().includes('thread_key=key')) stream = socket
    })
    await page.route('https://fonts.googleapis.com/**', route => route.fulfill({ contentType: 'text/css', body: '' }))
    await page.route(url => url.pathname.startsWith('/api/'), async route => {
      const path = new URL(route.request().url()).pathname
      if (route.request().method() === 'POST' && path.endsWith('/key/messages')) {
        posts.push(route.request().postDataJSON())
        await route.fulfill({ status: 202, json: null })
        stream?.send(JSON.stringify({ event_kind: 'reflex_awake' }))
        stream?.send(JSON.stringify({ event_kind: 'run_result', output: 'Done', usage: {
          requests: 1, tool_calls: 0, input_tokens: 1, output_tokens: 1, cache_read_tokens: 0, cache_write_tokens: 0,
        } }))
        stream?.send(JSON.stringify({ event_kind: 'reflex_asleep' }))
        return
      }
      if (path.endsWith('/auth/me')) return route.fulfill({ json: { id: 'owner', username: 'owner', name: 'Owner' } })
      if (path.endsWith('/artifacts/config')) return route.fulfill({ json: { path: '/artifacts' } })
      if (path.endsWith('/threads')) return route.fulfill({ json: { items: [thread], total: 1, has_more: false, next_cursor: '' } })
      if (path.endsWith('/detail')) return route.fulfill({ json: threadDetail(thread) })
      if (path.endsWith('/thread-a')) return route.fulfill({ json: thread })
      if (path.endsWith('/projects')) return route.fulfill({ json: [] })
      if (path.endsWith('/messages')) return route.fulfill({ json: { items: [], total: 0, has_more: false } })
      if (path.endsWith('/permissions') || path.endsWith('/usage')) return route.fulfill({ json: {} })
      if (path.endsWith('/operations')) return route.fulfill({ json: {
        source: null, barred: {}, teleport: { destinations: [], routes: {}, here: null, reason: 'No destinations' },
        summon: { routes: {}, here: null, reason: 'No agents' },
      } })
      if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
      return route.fulfill({ json: [] })
    })
    await page.goto('/threads/thread-a')
    await expect(page).toHaveTitle('Octomate')
    const draft = page.getByRole('textbox', { name: 'Directive' })
    const frame = page.locator('.trk-composer-frame')
    const expand = page.getByRole('button', { name: 'Expand composer', exact: true })
    const collapse = page.getByRole('button', { name: 'Collapse composer', exact: true })
    const send = page.getByRole('button', { name: 'Send ↵', exact: true })
    const normalHeight = (await draft.boundingBox())!.height
    await expand.click()
    await expect(draft).toBeFocused()
    expect((await draft.boundingBox())!.height).toBeGreaterThan(300)
    const workspace = page.locator('.trk-chat-workspace')
    const full = (await workspace.boundingBox())!
    expect((await frame.boundingBox())!.height).toBeCloseTo(full.height, 0)
    expect((await frame.boundingBox())!.y).toBeCloseTo(full.y, 0)
    expect((await page.locator('.trk-chat-history').boundingBox())!.height).toBe(0)
    await expect(send).toHaveCSS('height', '20px')
    await expect(collapse).toHaveCSS('height', '20px')
    await expect(page.locator('.trk-composer-toolbar')).toHaveCSS('padding-right', '8px')
    const sendBox = (await send.boundingBox())!
    const expandBox = (await collapse.boundingBox())!
    await expect(frame.getByText('MD·Live', { exact: true })).toHaveCount(0)
    expect(sendBox.x + sendBox.width).toBeCloseTo(expandBox.x + expandBox.width, 0)
    await expect(page.locator('.trk-composer-toolbar').getByRole('button').last()).toHaveText('Send ↵')
    const routeBox = (await page.getByTitle('agent · model — routing of this session', { exact: true }).boundingBox())!
    expect(routeBox.y).toBeCloseTo(sendBox.y, 0)
    expect(routeBox.height).toBeCloseTo(sendBox.height, 0)
    const resize = page.getByRole('button', { name: 'Resize input area' })
    const idle = await resize.evaluate(el => getComputedStyle(el).backgroundColor)
    const grip = (await resize.boundingBox())!
    expect(await resize.evaluate(el => parseFloat(getComputedStyle(el).height))).toBeCloseTo(1, 1)
    expect(grip.width).toBeCloseTo(full.width, 0)
    const dragStart = Math.round(grip.y + grip.height / 2)
    await page.mouse.move(grip.x + grip.width / 2, dragStart)
    await expect(resize).not.toHaveCSS('background-color', idle)
    await page.mouse.down()
    await page.mouse.move(grip.x + grip.width / 2, dragStart + 200, { steps: 8 })
    await page.mouse.up()
    await page.mouse.move(0, 0)
    await expect(resize).toHaveCSS('background-color', idle)
    expect(Math.abs((await frame.boundingBox())!.height - (full.height - 200))).toBeLessThan(1)
    expect((await page.locator('.trk-chat-history').boundingBox())!.height).toBeGreaterThan(190)
    await expand.click()
    expect((await frame.boundingBox())!.height).toBeCloseTo(full.height, 0)
    await collapse.click()
    expect((await draft.boundingBox())!.height).toBeCloseTo(normalHeight, 0)
    await resize.press('ArrowUp')
    expect((await draft.boundingBox())!.height).toBeGreaterThan(normalHeight)
    await expand.click()
    await draft.fill('Intro')
    await draft.press('Enter')
    await expect(draft).toHaveValue('Intro\n')
    expect(posts).toHaveLength(0)
    await draft.press('Control+Enter')
    await expect.poll(() => posts.length).toBe(1)
    expect(posts[0].text).toBe('Intro')
    await expect(expand).toBeVisible()
    expect((await draft.boundingBox())!.height).toBeCloseTo(normalHeight, 0)

    const paste = (text: string) => draft.evaluate((input, text) => {
      const data = new DataTransfer()
      data.setData('text/plain', text)
      const event = new Event('paste', { bubbles: true, cancelable: true })
      Object.defineProperty(event, 'clipboardData', { value: data })
      return !input.dispatchEvent(event)
    }, text)
    expect(await paste('A short paragraph')).toBe(false)
    const long = 'A **long** paragraph with 中文 and `code`. '.repeat(30)
    const multiline = Array.from({ length: 10 }, (_, index) => `Line ${index}`).join('\n')
    const cards = page.getByRole('group', { name: 'Pasted text', exact: true })
    await draft.fill('start replace end')
    await draft.evaluate(input => {
      if (!(input instanceof HTMLTextAreaElement)) throw new Error('Expected the composer textarea')
      input.setSelectionRange(6, 13)
    })
    expect(await paste(long)).toBe(true)
    await expect(cards).toHaveCount(1)
    await expect(draft).toHaveValue('start  end')
    await cards.getByRole('button', { name: 'Show in text field' }).click()
    await expect(cards).toHaveCount(0)
    await expect(draft).toHaveValue(`start ${long} end`)
    await expect(draft).toBeFocused()
    await expect(collapse).toBeVisible()
    await page.screenshot({ animations: 'disabled', path: `/private/tmp/trunkline-composer-expanded-${width}.png` })
    await collapse.click()
    expect((await draft.boundingBox())!.height).toBeLessThan(200)
    await expect(draft).toHaveValue(`start ${long} end`)
    await draft.fill('Summarize this')
    await paste(long)
    await paste(multiline)
    await expect(cards).toHaveCount(2)
    await page.screenshot({ animations: 'disabled', path: `/private/tmp/trunkline-composer-pastes-${width}.png` })
    await cards.last().getByRole('button', { name: 'Remove pasted text' }).click()
    await expect(cards).toHaveCount(1)
    await expect(draft).toHaveValue('Summarize this')
    await paste(multiline)
    await expand.click()
    await send.click()
    await expect.poll(() => posts.length).toBe(2)
    expect(posts[1].text).toBe(`Summarize this\n\n${long}\n\n${multiline}`)
    await expect(cards).toHaveCount(0)
    await expect(draft).toHaveValue('')
    await expect(expand).toBeVisible()
    await paste(multiline)
    await expect(send).toBeEnabled()
    await send.click()
    await expect.poll(() => posts.length).toBe(3)
    expect(posts[2].text).toBe(multiline)
    await expect(cards).toHaveCount(0)
    await page.evaluate(async () => {
      const path = '/src/state/console.ts'
      const { useConsole } = await import(path)
      useConsole.setState({
        quote: { id: 'quoted-message', who: 'Author', text: 'Quoted message to remove' },
        queue: [
          { qid: 'first', kind: 'quote', label: 'Queued quote', body: 'First queued item' },
          { qid: 'last', kind: 'cmt', label: 'Queued note', body: 'Last queued item' },
        ],
      })
    })
    await paste(long)
    await paste(multiline)
    await draft.fill('x')
    await draft.press('Backspace')
    await expect(draft).toHaveValue('')
    await expect(cards).toHaveCount(2)
    await draft.press('Backspace')
    await expect(cards).toHaveCount(1)
    await expect(cards).toContainText('A **long** paragraph')
    await draft.press('Backspace')
    await expect(cards).toHaveCount(0)
    await expect(page.locator('.trk-composer-quote')).toContainText('Quoted message to remove')
    await draft.press('Backspace')
    await expect(page.locator('.trk-composer-quote')).toHaveCount(0)
    await expect(frame.getByText('Last queued item', { exact: true })).toBeVisible()
    await draft.press('Backspace')
    await expect(frame.getByText('Last queued item', { exact: true })).toHaveCount(0)
    await expect(frame.getByText('First queued item', { exact: true })).toBeVisible()
    await draft.press('Backspace')
    await expect(frame.getByText('First queued item', { exact: true })).toHaveCount(0)
    await expect(draft).toBeFocused()
    const operations = page.waitForRequest('**/threads/thread-a/operations')
    await draft.fill('/teleport')
    await operations
    await expect(page.getByRole('listbox', { name: 'Commands' }).getByRole('option')).toHaveAttribute('title', 'No destinations')
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    expect(errors).toEqual([])
  })
}
