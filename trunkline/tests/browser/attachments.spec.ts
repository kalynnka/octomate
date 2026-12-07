import { test, expect, type Page, type WebSocketRoute } from '@playwright/test'
import type { ApiFile, ApiThread, ApiThreadMessage, DirectiveBody } from '../../src/lib/api/events'

const timestamp = '2026-12-07T08:00:00Z'
const thread: ApiThread = {
  id: 'thread-a', kind: 'thread', chat_type: 'thread', chat_id: 'owner',
  channel_tentacle_id: 'trunkline', channel_thread_id: 'thread-key', title: 'Attachments',
  project_id: null, status: 'active', created_at: timestamp, updated_at: timestamp, handoffs: [],
}
const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNwmHAAAAKkAZGL4t77AAAAAElFTkSuQmCC', 'base64')

async function scenario(page: Page, options: { fail?: boolean; hold?: Promise<void> } = {}) {
  const sent: DirectiveBody[] = []
  const uploaded: string[] = []
  const files = new Map<string, ApiFile>()
  const messages: ApiThreadMessage[] = []
  const errors: string[] = []
  let stream: WebSocketRoute | undefined
  page.on('pageerror', error => errors.push(error.message))
  page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
  await page.routeWebSocket(/\/api\/trunkline\/live/, socket => {
    if (new URL(socket.url()).searchParams.has('thread_key')) stream = socket
  })
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    if (path === '/api/files' && request.method() === 'POST') {
      expect(request.headers()['x-octomate-request']).toBe('1')
      const body = request.postDataBuffer()!.toString()
      uploaded.push(body)
      if (options.hold) await options.hold
      if (options.fail) return route.fulfill({ status: 422, json: { detail: 'Upload refused. Try another file.' } })
      const name = body.match(/filename="([^"]+)"/)![1]!
      const id = `019b0123-4567-7000-8000-${String(files.size + 1).padStart(12, '0')}`
      const stored: ApiFile = { id, name, media_type: name.endsWith('.png') ? 'image/png' : 'text/plain', size: 12, created_at: timestamp }
      files.set(id, stored)
      return route.fulfill({ status: 201, json: stored })
    }
    if (path.startsWith('/api/files/')) {
      if (path.endsWith('/content')) return route.fulfill({ body: png, contentType: 'image/png' })
      return route.fulfill({ json: files.get(path.split('/')[3]!) })
    }
    if (request.method() === 'POST' && path.endsWith('/messages')) {
      const body = request.postDataJSON() as DirectiveBody
      sent.push(body)
      messages.push({ kind: 'message', id: 'saved-attachment', thread_id: thread.id,
        platform_message_id: body.message_id ?? null, reply_id: '', happened_at: timestamp,
        direction: 'inbound', actor_kind: 'human', agent_tentacle_id: null, sender: null,
        segments: [{ type: 'text', data: { text: body.text } }, ...(body.attachment_ids ?? []).map(id => ({ type: 'file', data: { file_id: id } }))],
        created_at: timestamp, message_text: body.text })
      stream!.send(JSON.stringify({ event_kind: 'reflex_awake' }))
      stream!.send(JSON.stringify({ event_kind: 'part_start', index: 0, part: { part_kind: 'text', content: 'Received attachments' } }))
      return route.fulfill({ status: 202 })
    }
    if (path === '/api/auth/me') return route.fulfill({ json: { id: 'owner', username: 'owner', name: 'Owner', nickname: null } })
    if (path === '/api/artifacts/config') return route.fulfill({ json: { path: '/artifacts' } })
    if (path === '/api/trunkline/threads') return route.fulfill({ json: [thread] })
    if (path === '/api/trunkline/threads/thread-a') return route.fulfill({ json: thread })
    if (path.endsWith('/thread-a/messages')) return route.fulfill({ json: { items: messages, total: messages.length, has_more: false, next_cursor: null } })
    if (path.endsWith('/conversations/messages') || path === '/api/trunkline/projects') return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: null } })
    if (path.endsWith('/permissions') || path.endsWith('/usage')) return route.fulfill({ json: {} })
    if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
    if (path.endsWith('/operations')) return route.fulfill({ json: { source: null, barred: {}, teleport: { destinations: [], here: null, routes: {}, reason: 'Unavailable' }, summon: { destinations: [], here: null, routes: {}, reason: 'Unavailable' } } })
    return route.fulfill({ json: [] })
  })
  await page.goto('/threads/thread-a')
  await expect(page).toHaveTitle('Trunkline · Octomate')
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled()
  return { sent, uploaded, files, errors }
}

test('selection sends multiple references and reload preserves attachment cards', async ({ page }) => {
  const state = await scenario(page)
  const chooser = page.waitForEvent('filechooser')
  await page.getByRole('button', { name: 'Attach files', exact: true }).click()
  await (await chooser).setFiles([{ name: 'notes.txt', mimeType: 'text/plain', buffer: Buffer.from('exact notes') }, { name: 'image.png', mimeType: 'image/png', buffer: png }])
  await expect(page.getByLabel('Attachments', { exact: true }).getByText('Ready', { exact: true })).toHaveCount(2)
  await page.getByPlaceholder('directive… or / for commands').fill('Inspect these')
  await page.getByRole('button', { name: 'Send ↵', exact: true }).click()
  await expect.poll(() => state.sent.length).toBe(1)
  expect(state.sent[0]!.attachment_ids).toEqual([...state.files.keys()])
  expect(state.uploaded[0]).toContain('exact notes')
  await page.reload()
  await expect(page.locator('#trk-chatlog').getByRole('link', { name: /notes.txt/ })).toBeVisible()
  await expect(page.locator('#trk-chatlog').getByRole('img', { name: 'image.png' })).toBeVisible()
  await page.screenshot({ path: '/private/tmp/trunkline-attachments-desktop.png' })
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeVisible()
  await expect(page.locator('#trk-chatlog').getByRole('link', { name: /notes.txt/ })).toBeVisible()
  await page.screenshot({ path: '/private/tmp/trunkline-attachments-mobile.png' })
  expect(state.errors).toEqual([])
})

for (const source of ['paste', 'drop'] as const) {
  test(`${source} permits an image-only directive`, async ({ page }) => {
    const state = await scenario(page)
    await page.getByPlaceholder('directive… or / for commands').evaluate((input, action) => {
      const data = new DataTransfer()
      data.items.add(new File(['image bytes'], 'pasted.png', { type: 'image/png' }))
      if (action === 'paste') {
        const event = new Event('paste', { bubbles: true, cancelable: true })
        Object.defineProperty(event, 'clipboardData', { value: data })
        input.dispatchEvent(event)
      }
      else {
        const panel = document.querySelector('main')!
        panel.dispatchEvent(new DragEvent('dragover', { dataTransfer: data, bubbles: true, cancelable: true }))
        panel.dispatchEvent(new DragEvent('drop', { dataTransfer: data, bubbles: true, cancelable: true }))
      }
    }, source)
    await expect(page.getByLabel('Attachments', { exact: true }).getByText('Ready', { exact: true })).toBeVisible()
    await page.getByRole('button', { name: 'Send ↵', exact: true }).click()
    await expect.poll(() => state.sent.length).toBe(1)
    expect(state.sent[0]!.text).toBe('')
    expect(state.sent[0]!.attachment_ids).toEqual([...state.files.keys()])
    expect(state.uploaded).toHaveLength(1)
    expect(state.errors).toEqual([])
  })
}

test('failed upload stays visible and blocks sending until removed', async ({ page }) => {
  const state = await scenario(page, { fail: true })
  await page.getByLabel('Upload attachments').setInputFiles({ name: 'bad.txt', mimeType: 'text/plain', buffer: Buffer.from('bad') })
  await expect(page.getByLabel('Attachments', { exact: true }).getByRole('alert')).toContainText('Upload refused')
  await page.getByPlaceholder('directive… or / for commands').fill('Keep my draft')
  await expect(page.getByRole('button', { name: 'Send ↵', exact: true })).toBeDisabled()
  expect(state.sent).toHaveLength(0)
  await page.getByRole('button', { name: 'Remove bad.txt' }).click()
  await expect(page.getByRole('button', { name: 'Send ↵', exact: true })).toBeEnabled()
  await expect(page.getByPlaceholder('directive… or / for commands')).toHaveValue('Keep my draft')
})

test('removing an in-flight upload cannot reattach its late result', async ({ page }) => {
  let release!: () => void
  const hold = new Promise<void>(resolve => { release = resolve })
  const state = await scenario(page, { hold })
  await page.getByLabel('Upload attachments').setInputFiles({ name: 'slow.txt', mimeType: 'text/plain', buffer: Buffer.from('slow') })
  await expect(page.getByLabel('Attachments', { exact: true })).toContainText('Uploading…')
  await expect(page.getByRole('button', { name: 'Send ↵', exact: true })).toBeDisabled()
  await page.getByRole('button', { name: 'Remove slow.txt' }).click()
  release()
  await expect(page.getByLabel('Attachments', { exact: true })).toHaveCount(0)
  await page.getByPlaceholder('directive… or / for commands').fill('No attachment')
  await page.getByRole('button', { name: 'Send ↵', exact: true }).click()
  await expect.poll(() => state.sent.length).toBe(1)
  expect(state.sent[0]!.attachment_ids ?? []).toEqual([])
})

test('an attachment-only first message starts a new thread', async ({ page }) => {
  const state = await scenario(page)
  await page.getByRole('button', { name: 'New trunkline thread' }).click()
  await page.getByLabel('Upload attachments').setInputFiles({ name: 'first.png', mimeType: 'image/png', buffer: png })
  await expect(page.getByLabel('Attachments', { exact: true })).toContainText('Ready')
  await page.getByRole('button', { name: 'Send ↵', exact: true }).click()
  await expect.poll(() => state.sent.length).toBe(1)
  expect(state.sent[0]!.text).toBe('')
  expect(state.sent[0]!.attachment_ids).toEqual([...state.files.keys()])
  expect(state.errors).toEqual([])
})

test('switching threads discards a pending attachment without uploading it into the next draft', async ({ page }) => {
  let release!: () => void
  const hold = new Promise<void>(resolve => { release = resolve })
  const state = await scenario(page, { hold })
  await page.getByLabel('Upload attachments').setInputFiles({ name: 'old.txt', mimeType: 'text/plain', buffer: Buffer.from('old draft') })
  await expect(page.getByLabel('Attachments', { exact: true })).toContainText('Uploading…')
  await page.getByRole('button', { name: 'New trunkline thread' }).click()
  release()
  await expect(page.getByLabel('Attachments', { exact: true })).toHaveCount(0)
  expect(state.sent).toHaveLength(0)
})
