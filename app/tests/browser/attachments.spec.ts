import { pageOf, threadDetail } from './threadDetail'
import { readFileSync } from 'node:fs'
import { pdfFixture } from './pdfFixture'
import { test, expect, type Page, type Route, type WebSocketRoute } from '@playwright/test'
import type { ApiFile, ApiThread, ApiThreadMessage, DirectiveBody } from '../../src/lib/api/events'

const timestamp = '2026-12-07T08:00:00Z'
const thread: ApiThread = {
  id: 'thread-a', kind: 'thread', chat_type: 'thread', chat_id: 'owner',
  channel_tentacle_id: 'trunkline', channel_thread_id: 'thread-key', title: 'Attachments',
  project_id: null, status: 'active', created_at: timestamp, updated_at: timestamp, handoffs: [],
}
const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNwmHAAAAKkAZGL4t77AAAAAElFTkSuQmCC', 'base64')

async function scenario(page: Page, options: {
  fail?: boolean
  hold?: Promise<void>
  holdLimits?: Promise<void>
  deferOpen?: boolean
  sandboxOrigin?: string | null
  viewerPath?: string
  limits?: { max_files_per_message: number; max_file_size: number }
} = {}) {
  const sent: DirectiveBody[] = []
  const uploaded: string[] = []
  const files = new Map<string, ApiFile>()
  const thumbnails = new Map<string, File>()
  const downloads: string[] = []
  const contents = new Map<string, Uint8Array>()
  const messages: ApiThreadMessage[] = []
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
  await page.routeWebSocket(url => url.pathname.startsWith('/api/live') && !url.searchParams.has('thread_key'), () => {})
  await page.context().route(url => url.pathname.startsWith('/api/'), async route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    if (path === '/api/files/limits') {
      await options.holdLimits
      return route.fulfill({ json: options.limits ?? { max_files_per_message: 16, max_file_size: 100_000_000 } })
    }
    if (path === '/api/files' && request.method() === 'POST') {
      expect(request.headers()['x-octomate-request']).toBe('1')
      const body = request.postDataBuffer()!.toString()
      uploaded.push(body)
      if (options.hold) await options.hold
      if (options.fail) return route.fulfill({ status: 422, json: { detail: 'Upload refused. Try another file.' } })
      const form = await new Response(new Uint8Array(request.postDataBuffer()!), { headers: { 'Content-Type': request.headers()['content-type']! } }).formData()
      const file = form.get('file') as File
      const name = file.name
      const id = `019b0123-4567-7000-8000-${String(files.size + 1).padStart(12, '0')}`
      const thumbnail = form.get('thumbnail') as File | null
      const thumbnail_id = thumbnail ? `thumb-${id}` : null
      if (thumbnail && thumbnail_id) thumbnails.set(thumbnail_id, thumbnail)
      const stored: ApiFile = { id, name, media_type: file.type, size: file.size, created_at: timestamp, thumbnail_id }
      files.set(id, stored)
      contents.set(id, new Uint8Array(await file.arrayBuffer()))
      return route.fulfill({ status: 201, json: stored })
    }
    if (path.startsWith('/api/files/')) {
      const id = path.split('/')[3]!
      if (path.endsWith('/content')) downloads.push(id)
      const thumbnail = thumbnails.get(id)
      if (thumbnail) return route.fulfill({ body: Buffer.from(await thumbnail.arrayBuffer()), contentType: thumbnail.type })
      if (!files.has(id)) return route.fulfill({ status: 404, json: { detail: 'File not found' } })
      if (path.endsWith('/content')) return route.fulfill({ body: Buffer.from(contents.get(id)!), contentType: files.get(id)!.media_type })
      return route.fulfill({ json: files.get(path.split('/')[3]!) })
    }
    if (request.method() === 'POST' && path.endsWith('/messages')) {
      const body = request.postDataJSON() as DirectiveBody
      messages.push({ kind: 'message', id: 'saved-attachment', thread_id: thread.id,
        platform_message_id: body.message_id ?? null, reply_id: '', happened_at: timestamp,
        direction: 'inbound', actor_kind: 'human', agent_tentacle_id: null, sender: null,
        segments: [{ type: 'text', data: { text: body.text } }, ...(body.attachment_ids ?? []).map(id => ({ type: 'file', data: { file_id: id } }))],
        created_at: timestamp, message_text: body.text })
      await route.fulfill({ response: await route.fetch() })
      sent.push(body)
      return
    }
    if (path === '/api/auth/me') return route.fulfill({ json: { id: 'owner', username: 'owner', name: 'Owner', nickname: null } })
    if (path === '/api/artifacts/config') return route.fulfill({ json: { path: options.viewerPath ?? '/artifacts', sandbox_origin: options.sandboxOrigin === undefined ? 'http://127.0.0.1:8765' : options.sandboxOrigin } })
    if (path === '/api/threads') return route.fulfill({ json: { items: [thread], total: 1, has_more: false, next_cursor: '' } })
    if (path.endsWith('/detail')) return route.fulfill({ json: threadDetail(thread, { unbound: pageOf(messages) }) })
    if (path === '/api/threads/thread-a') return route.fulfill({ json: thread })
    if (path.endsWith('/thread-a/messages')) return route.fulfill({ json: { items: messages, total: messages.length, has_more: false, next_cursor: null } })
    if (path.endsWith('/conversations/messages') || path === '/api/projects') return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: null } })
    if (path.endsWith('/permissions') || path.endsWith('/usage')) return route.fulfill({ json: {} })
    if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
    if (path.endsWith('/operations')) return route.fulfill({ json: { source: null, barred: {}, teleport: { destinations: [], here: null, routes: {}, reason: 'Unavailable' }, summon: { destinations: [], here: null, routes: {}, reason: 'Unavailable' } } })
    return route.fulfill({ json: [] })
  })
  const open = async () => {
    await page.goto('/threads/thread-a')
    await expect(page).toHaveTitle('Octomate')
    await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeEnabled()
  }
  if (!options.deferOpen) await open()
  return { sent, uploaded, files, thumbnails, downloads, errors, messages, open }
}

test('a file selected while upload limits load is checked and uploaded once', async ({ page }) => {
  let release!: () => void
  const holdLimits = new Promise<void>(resolve => { release = resolve })
  const state = await scenario(page, { holdLimits })
  await page.getByLabel('Upload attachments').setInputFiles({ name: 'early.txt', mimeType: 'text/plain', buffer: Buffer.from('early') })
  expect(state.uploaded).toHaveLength(0)
  release()
  await expect(page.getByRole('button', { name: 'Send ↵', exact: true })).toBeEnabled()
  expect(state.uploaded).toHaveLength(1)
  await expect(page.getByRole('alert')).toHaveCount(0)
})

test('the composer checks the whole selection before starting uploads', async ({ page }) => {
  const state = await scenario(page, { limits: { max_files_per_message: 2, max_file_size: 4 } })
  const draft = page.getByRole('textbox', { name: 'Directive' })
  await draft.fill('Keep this draft')
  const input = page.getByLabel('Upload attachments')
  const file = { name: 'notes.txt', mimeType: 'text/plain', buffer: Buffer.from('1234') }
  await input.setInputFiles([file, file, file])
  await expect(page.getByRole('alert')).toContainText('up to 2 files')
  await input.setInputFiles([file, { ...file, name: 'large.txt', buffer: Buffer.from('12345') }])
  await expect(page.getByRole('alert')).toContainText('large.txt exceeds the limit of 4 bytes')
  await expect(draft).toHaveValue('Keep this draft')
  await expect(page.getByLabel('Attachments', { exact: true })).toHaveCount(0)
  expect(state.uploaded).toHaveLength(0)
  expect(state.errors).toEqual([])
})

test('steering is the only follow-up action and sends attachments immediately', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('trk-follow-up', 'queue'))
  let stream: WebSocketRoute
  await page.routeWebSocket(url => url.searchParams.has('thread_key'), socket => { stream = socket })
  const state = await scenario(page)
  await page.route('**/thread-key/messages', async route => {
    state.sent.push(route.request().postDataJSON())
    if (state.sent.length === 1) {
      stream.send(JSON.stringify({ event_kind: 'reflex_awake' }))
      stream.send(JSON.stringify({ event_kind: 'run_ready' }))
    }
    await route.fulfill({ status: 202 })
  })
  const draft = page.getByRole('textbox', { name: 'Directive' })
  await draft.fill('Start working')
  await draft.press('Enter')
  const steer = page.getByRole('button', { name: 'Steer', exact: true })
  await expect(steer).toBeDisabled()
  await expect(page.getByRole('button', { name: 'Default action while running' })).toHaveCount(0)
  await draft.fill('Review the notes')
  await page.getByLabel('Upload attachments').setInputFiles({ name: 'notes.txt', mimeType: 'text/plain', buffer: Buffer.from('notes') })
  await expect(page.getByRole('button', { name: 'Preview notes.txt' })).toBeVisible()
  await expect(steer).toBeEnabled()
  await draft.press('Enter')
  await expect(draft).toHaveValue('')
  expect(state.sent[1]).toMatchObject({ text: 'Review the notes', attachment_ids: [...state.files.keys()] })
  expect(state.uploaded).toHaveLength(1)
  await draft.fill('Focus on the API')
  await steer.click()
  await expect(draft).toHaveValue('')
  expect(state.sent[2].text).toBe('Focus on the API')
  expect(state.sent[2].attachment_ids).toBeUndefined()
  stream!.send(JSON.stringify({ event_kind: 'reflex_asleep', outcome: 'completed' }))
  await expect(page.getByRole('button', { name: 'Send ↵' })).toBeVisible()
  expect(state.sent).toHaveLength(3)
  expect(state.errors).toEqual([])
})

test('selection sends multiple references and reload preserves attachment cards', async ({ page }) => {
  const state = await scenario(page)
  const chooser = page.waitForEvent('filechooser')
  await page.getByRole('button', { name: 'Attach files', exact: true }).click()
  await (await chooser).setFiles([{ name: 'notes.txt', mimeType: 'text/plain', buffer: Buffer.from('exact notes') }, { name: 'image.png', mimeType: 'image/png', buffer: png }])
  await expect(page.getByRole('button', { name: 'Send ↵', exact: true })).toBeEnabled()
  await expect(page.getByLabel('Attachments', { exact: true }).getByText('notes.txt', { exact: true })).toBeHidden()
  await page.getByPlaceholder('directive… or / for commands').fill('Inspect these')
  await page.getByRole('button', { name: 'Send ↵', exact: true }).click()
  await expect.poll(() => state.sent.length).toBe(1)
  expect(state.sent[0]!.attachment_ids).toEqual([...state.files.keys()])
  expect(state.uploaded[0]).toContain('exact notes')
  expect(state.uploaded[0]).not.toContain('name="thumbnail"')
  await page.reload()
  await expect(page.locator('#trk-chatlog').getByRole('button', { name: 'Preview notes.txt' })).toBeVisible()
  await expect(page.locator('#trk-chatlog').getByRole('img', { name: 'image.png' })).toBeVisible()
  await page.screenshot({ path: '/private/tmp/trunkline-attachments-desktop.png' })
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(page.getByRole('button', { name: 'Attach files', exact: true })).toBeVisible()
  await expect(page.locator('#trk-chatlog').getByRole('button', { name: 'Preview notes.txt' })).toBeVisible()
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
    await expect(page.getByRole('button', { name: 'Send ↵', exact: true })).toBeEnabled()
    await page.getByRole('button', { name: 'Send ↵', exact: true }).click()
    await expect.poll(() => state.sent.length).toBe(1)
    expect(state.sent[0]!.text).toBe('')
    expect(state.sent[0]!.attachment_ids).toEqual([...state.files.keys()])
    expect(state.uploaded).toHaveLength(1)
    expect(state.thumbnails.size).toBe(0)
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
  const state = await scenario(page, { hold, limits: { max_files_per_message: 1, max_file_size: 100 } })
  await page.getByLabel('Upload attachments').setInputFiles({ name: 'slow.txt', mimeType: 'text/plain', buffer: Buffer.from('slow') })
  await expect(page.getByRole('status', { name: 'Uploading slow.txt' }).locator('.lt-dots i')).toHaveCount(3)
  await page.getByLabel('Upload attachments').setInputFiles({ name: 'extra.txt', mimeType: 'text/plain', buffer: Buffer.from('extra') })
  await expect(page.getByRole('alert')).toContainText('up to 1 file')
  await expect(page.getByRole('button', { name: 'Remove extra.txt' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Send ↵', exact: true })).toBeDisabled()
  await page.getByRole('button', { name: 'Remove slow.txt' }).click()
  release()
  await expect(page.getByLabel('Attachments', { exact: true })).toHaveCount(0)
  await page.getByPlaceholder('directive… or / for commands').fill('No attachment')
  await page.getByRole('button', { name: 'Send ↵', exact: true }).click()
  await expect.poll(() => state.sent.length).toBe(1)
  expect(state.sent[0]!.attachment_ids ?? []).toEqual([])
})

test('uploads, stored attachments and image bytes share the dots placeholder', async ({ page }) => {
  let releaseUpload!: () => void
  const hold = new Promise<void>(resolve => { releaseUpload = resolve })
  const state = await scenario(page, { hold })
  await page.getByLabel('Upload attachments').setInputFiles({ name: 'image.png', mimeType: 'image/png', buffer: png })
  const uploading = page.getByRole('status', { name: 'Uploading image.png' })
  await expect(uploading.locator('.lt-dots i')).toHaveCount(3)
  await expect(page.getByText('Uploading…', { exact: true })).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Send ↵', exact: true })).toBeDisabled()
  for (const width of [1280, 390]) {
    await page.setViewportSize({ width, height: 900 })
    await expect(uploading).toBeVisible()
    await expect(page.getByRole('button', { name: 'Remove image.png' })).toBeVisible()
    await page.screenshot({ path: `/private/tmp/trunkline-upload-dots-${width}.png` })
  }
  releaseUpload()
  await expect(uploading).toHaveCount(0)
  await page.getByRole('button', { name: 'Send ↵', exact: true }).click()
  await expect(page.locator('#trk-chatlog').getByText('Received attachments', { exact: true })).toBeVisible()
  const [id, file] = [...state.files.entries()][0]!
  let releaseMetadata!: () => void
  let releaseContent!: () => void
  const metadata = new Promise<void>(resolve => { releaseMetadata = resolve })
  const content = new Promise<void>(resolve => { releaseContent = resolve })
  await page.route(`/api/files/${id}`, async route => { await metadata; await route.fulfill({ json: file }) })
  await page.route(`/api/files/${file.thumbnail_id ?? id}/content`, async route => { await content; await route.fulfill({ contentType: 'image/png', body: png }) })
  await page.reload()
  await expect(page.getByRole('status', { name: 'Loading attachment', exact: true }).locator('.lt-dots i')).toHaveCount(3)
  releaseMetadata()
  const loading = page.getByRole('status', { name: 'Loading preview', exact: true })
  await expect(loading.locator('.lt-dots i')).toHaveCount(3)
  releaseContent()
  await expect(loading).toHaveCount(0)
  await expect(page.getByRole('img', { name: 'image.png' })).toBeVisible()
  await expect(page.locator('vite-error-overlay')).toHaveCount(0)
  expect(state.errors).toEqual([])
})

test('an attachment-only first message starts a new thread', async ({ page }) => {
  const state = await scenario(page)
  await page.getByRole('button', { name: 'New thread', exact: true }).click()
  await page.getByLabel('Upload attachments').setInputFiles({ name: 'first.png', mimeType: 'image/png', buffer: png })
  await expect(page.getByRole('button', { name: 'Send ↵', exact: true })).toBeEnabled()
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
  await expect(page.getByRole('status', { name: 'Uploading old.txt' }).locator('.lt-dots i')).toHaveCount(3)
  await page.getByRole('button', { name: 'New thread', exact: true }).click()
  release()
  await expect(page.getByLabel('Attachments', { exact: true })).toHaveCount(0)
  expect(state.sent).toHaveLength(0)
})

const picture = Buffer.from('<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="800"><rect width="1200" height="800" fill="#c9d5c7"/><circle cx="830" cy="280" r="150" fill="#f4dfb2"/><path d="M0 800L450 200L1000 800Z" fill="#476052"/><path d="M400 800L950 350L1200 650V800Z" fill="#778f75"/></svg>')

test('attachment tabs are read-only, replaceable and close when the draft is removed', async ({ page }) => {
  const state = await scenario(page)
  await page.getByLabel('Upload attachments').setInputFiles([
    { name: 'one.txt', mimeType: 'text/plain', buffer: Buffer.from('First draft') },
    { name: 'two.txt', mimeType: 'text/plain', buffer: Buffer.from('Second draft') },
  ])
  await page.getByRole('button', { name: 'Preview one.txt' }).click()
  const panel = page.getByRole('tabpanel', { name: 'one.txt' })
  await expect(panel.getByText('Read only')).toBeVisible()
  await expect(panel.locator('pre code')).toHaveText('First draft')
  await expect(panel.getByRole('textbox')).toHaveCount(0)
  await expect(panel.getByRole('button', { name: 'Save' })).toHaveCount(0)
  await page.getByRole('tab', { name: 'one.txt' }).dblclick()
  await page.getByRole('button', { name: 'Preview two.txt' }).click()
  await expect(page.getByRole('tab', { name: 'one.txt' })).toHaveCount(0)
  await expect(page.getByRole('tabpanel', { name: 'two.txt' }).locator('pre code')).toHaveText('Second draft')
  await page.getByRole('button', { name: 'Remove two.txt' }).click()
  await expect(page.getByRole('region', { name: 'File pane' })).toHaveCount(0)
  await expect(page).toHaveURL(/\/threads\/thread-a$/)
  expect(state.errors).toEqual([])
})

test('an agent file opens from the message in a temporary Markdown tab', async ({ page }) => {
  const state = await scenario(page, { deferOpen: true })
  state.messages.push({
    kind: 'message', id: 'report', thread_id: thread.id, platform_message_id: null, reply_id: '',
    happened_at: timestamp, created_at: timestamp, direction: 'outbound', actor_kind: 'agent',
    agent_tentacle_id: 'codex', sender: null, message_text: '',
    segments: [{ type: 'file', data: { thread_id: thread.id, volume_id: 'volume', relative_path: 'docs/README.md' } }],
  })
  let release!: () => void
  const ready = new Promise<void>(resolve => { release = resolve })
  await page.route('**/api/files/messages/report/0/content', async route => {
    await ready
    await route.fulfill({ contentType: 'text/markdown', body: '# Report' })
  })
  await state.open()
  await page.getByRole('button', { name: 'Preview README.md' }).click()
  const panel = page.getByRole('tabpanel', { name: 'README.md' })
  await expect(panel.getByRole('status', { name: 'Loading file' })).toBeVisible()
  const footer = panel.locator('.trk-workbench-file-footer')
  const loading = (await footer.boundingBox())!
  const pane = (await panel.boundingBox())!
  release()
  expect(loading.y + loading.height).toBeCloseTo(pane.y + pane.height, 0)
  await expect(panel.getByRole('heading', { name: 'Report' })).toBeVisible()
  expect(await footer.boundingBox()).toMatchObject({ y: loading.y, height: loading.height })
  await panel.getByRole('button', { name: 'Source' }).click()
  await expect(panel.locator('pre code')).toHaveText('# Report')
  await expect(panel.getByRole('button', { name: /Comment|Save/ })).toHaveCount(0)
  await page.getByRole('tab', { name: 'README.md' }).press('Delete')
  await expect(panel).toHaveCount(0)
  expect(state.errors).toEqual([])
})

test('live cards show names on hover and focus without fetching workspace files', async ({ page }) => {
  const state = await scenario(page, { deferOpen: true })
  state.messages.push({
    kind: 'message', id: 'site', thread_id: thread.id, platform_message_id: null, reply_id: '',
    happened_at: timestamp, created_at: timestamp, direction: 'outbound', actor_kind: 'agent',
    agent_tentacle_id: 'codex', sender: null, message_text: '',
    segments: ['photo.png', 'clip.mp4', 'site/index.html'].map(relative_path => ({
      type: 'file', data: { thread_id: thread.id, volume_id: 'volume', relative_path },
    })),
  })
  const requests: string[] = []
  await page.route('**/api/files/messages/site/*/content', route => {
    requests.push(new URL(route.request().url()).pathname)
    if (route.request().url().endsWith('/0/content')) return route.fulfill({ contentType: 'image/png', body: png })
    return route.fulfill({ contentType: 'text/html', body: '<h1>Project overview</h1>' })
  })
  await state.open()
  const cards = page.locator('#trk-chatlog .trk-attachment')
  const button = cards.getByRole('button', { name: 'Preview index.html' })
  const name = button.getByText('index.html', { exact: true })
  await expect(cards).toHaveCount(3)
  await expect(cards.locator('iframe, img, video')).toHaveCount(0)
  await expect(button.locator('[data-file-icon="html"]')).toBeVisible()
  await expect(button).toHaveCSS('width', '120px')
  await expect(button).toHaveCSS('height', '80px')
  await expect(name).toBeHidden()
  const { width, height } = (await button.boundingBox())!
  await button.hover()
  await expect(name).toBeVisible()
  const hovered = (await button.boundingBox())!
  expect(hovered.width).toBeCloseTo(width, 2)
  expect(hovered.height).toBeCloseTo(height, 2)
  await page.mouse.move(0, 0)
  await expect(name).toBeHidden()
  await button.press('ArrowRight')
  await expect(button).toBeFocused()
  await expect(name).toBeVisible()
  expect(requests).toEqual([])
  await page.keyboard.press('Enter')
  const panel = page.getByRole('tabpanel', { name: 'index.html' })
  await expect(panel.frameLocator('iframe').frameLocator('iframe').getByRole('heading', { name: 'Project overview' })).toBeVisible()
  expect(requests).toEqual(['/api/files/messages/site/2/content'])
  await cards.getByRole('button', { name: 'Preview photo.png' }).click()
  await expect(page.locator('.yarl__portal').getByRole('img', { name: 'photo.png' })).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(panel).toBeVisible()
  expect(requests).toEqual(['/api/files/messages/site/2/content', '/api/files/messages/site/0/content'])
  expect(state.errors).toEqual([])
})

test('an image without a thumbnail downloads only when opened', async ({ page }) => {
  const state = await scenario(page)
  await page.evaluate(() => {
    const encode = HTMLCanvasElement.prototype.toBlob
    HTMLCanvasElement.prototype.toBlob = function (callback) { encode.call(this, callback, 'image/png') }
  })
  await page.getByLabel('Upload attachments').setInputFiles({ name: 'image.png', mimeType: 'image/png', buffer: png })
  await page.getByRole('button', { name: 'Send ↵', exact: true }).click()
  await expect.poll(() => state.sent.length).toBe(1)
  expect(state.thumbnails.size).toBe(0)
  const [id] = state.files.keys()
  const button = page.locator('#trk-chatlog').getByRole('button', { name: 'Preview image.png' })
  await button.hover()
  await expect(button.locator('img')).toHaveCount(0)
  expect(state.downloads).toEqual([])
  await button.click()
  await expect(page.locator('.yarl__portal').getByRole('img', { name: 'image.png' })).toBeVisible()
  await expect.poll(() => state.downloads).toEqual([id])
  expect(state.errors).toEqual([])
})

test('offscreen attachments wait for scrolling and never substitute an original for a broken thumbnail', async ({ page }) => {
  await page.setViewportSize({ width: 800, height: 540 })
  const state = await scenario(page, { deferOpen: true })
  const segments = Array.from({ length: 40 }, (_, index) => {
    const id = `image-${index}`
    const thumbnail_id = `thumb-${id}`
    state.files.set(id, { id, name: `${id}.png`, media_type: 'image/png', size: png.length, created_at: timestamp, thumbnail_id })
    state.thumbnails.set(thumbnail_id, new File([index === 19 ? 'invalid' : new Uint8Array(png)], 'preview.png', { type: 'image/png' }))
    return { type: 'file', data: { file_id: id } }
  })
  state.messages.push({
    kind: 'message', id: 'gallery', thread_id: thread.id, platform_message_id: null, reply_id: '',
    happened_at: timestamp, created_at: timestamp, direction: 'outbound', actor_kind: 'agent',
    agent_tentacle_id: 'codex', sender: null, message_text: '', segments,
  })
  await state.open()
  const cards = page.locator('#trk-chatlog')
  const middle = cards.getByRole('button', { name: 'Preview image-20.png' })
  await expect(middle).toBeAttached()
  await expect(middle).not.toBeInViewport()
  await expect.poll(() => state.downloads.length).toBeGreaterThan(0)
  expect(state.downloads).not.toContain('thumb-image-20')
  await middle.scrollIntoViewIfNeeded()
  await expect(middle.locator('img')).toHaveJSProperty('naturalWidth', 1)
  const broken = cards.getByRole('button', { name: 'Preview image-19.png' })
  await broken.hover()
  await expect.poll(() => state.downloads).toContain('thumb-image-19')
  await expect(broken.locator('[data-file-icon="image"]')).toBeVisible()
  expect(state.downloads.every(id => state.thumbnails.has(id))).toBe(true)
  expect(state.errors).toEqual([])
})

test('stored cards load only the uploaded WebP until the original is opened', async ({ page }) => {
  const state = await scenario(page)
  await page.getByLabel('Upload attachments').setInputFiles([
    { name: 'landscape.svg', mimeType: 'image/svg+xml', buffer: picture },
    { name: 'clip.webm', mimeType: 'video/webm', buffer: readFileSync(new URL('./clip.webm', import.meta.url)) },
    { name: 'brief.pdf', mimeType: 'application/pdf', buffer: pdfFixture() },
  ])
  await page.getByRole('button', { name: 'Send ↵', exact: true }).click()
  await expect.poll(() => state.sent.length).toBe(1)
  expect(state.thumbnails.size).toBe(3)
  await page.reload()
  const cards = page.locator('#trk-chatlog')
  const sizes = new Map([['landscape.svg', [360, 240]], ['clip.webm', [160, 90]], ['brief.pdf', [270, 360]]])
  for (const file of state.files.values()) {
    expect(state.thumbnails.get(file.thumbnail_id!)?.type).toBe('image/webp')
    const image = cards.getByRole('img', { name: file.name })
    await expect(image).toHaveAttribute('src', `/api/files/${file.thumbnail_id}/content`)
    await expect.poll(() => image.evaluate((img: HTMLImageElement) => [img.naturalWidth, img.naturalHeight])).toEqual(sizes.get(file.name))
  }
  await expect(cards.locator('video')).toHaveCount(0)
  await expect(cards.locator('.trk-attachment-play')).toBeVisible()
  expect(new Set(state.downloads)).toEqual(new Set(state.thumbnails.keys()))
  const original = [...state.files.values()].find(file => file.name === 'landscape.svg')!
  await cards.getByRole('button', { name: 'Preview landscape.svg' }).click()
  const viewer = page.locator('.yarl__portal')
  const download = viewer.getByRole('link', { name: 'Download' })
  const expand = viewer.getByRole('button', { name: 'Expand preview' })
  const restore = viewer.getByRole('button', { name: 'Collapse preview' })
  const container = viewer.locator('.yarl__container')
  const viewport = { x: 0, y: 0, ...page.viewportSize() }
  await expect(download).toHaveAttribute('href', `/api/files/${original.id}/content`)
  await expect.poll(() => state.downloads.includes(original.id)).toBe(true)
  await expand.click()
  await expect.poll(() => container.boundingBox()).toEqual(viewport)
  expect(await page.evaluate(() => document.fullscreenElement === null)).toBe(true)
  await page.keyboard.press('Escape')
  await expect(expand).toBeVisible()
  expect(state.downloads.filter(id => id === original.id)).toHaveLength(1)
  const saved = page.waitForEvent('download')
  await download.click()
  expect((await saved).suggestedFilename()).toBe('landscape.svg')
  await page.keyboard.press('Escape')
  await expect(viewer).toHaveCount(0)
  const video = [...state.files.values()].find(file => file.name === 'clip.webm')!
  expect(state.downloads).not.toContain(video.id)
  await cards.getByRole('button', { name: 'Preview clip.webm' }).click()
  await expect(viewer.locator('video')).toHaveAttribute('controls', '')
  await expect(viewer.locator('video')).toHaveJSProperty('videoWidth', 160)
  await expect(download).toHaveAttribute('href', `/api/files/${video.id}/content`)
  await viewer.locator('video').evaluate((node: HTMLVideoElement) => node.play())
  const panel = await container.boundingBox()
  expect(panel!.width).toBeGreaterThan(920)
  expect(panel!.x).toBeGreaterThan(0)
  expect(panel!.y).toBeGreaterThan(0)
  await page.screenshot({ path: '/private/tmp/trunkline-video-preview.png', animations: 'disabled' })
  const requests = state.downloads.filter(id => id === video.id)
  await expand.click()
  await expect.poll(() => container.boundingBox()).toEqual(viewport)
  expect(await page.evaluate(() => document.fullscreenElement === null)).toBe(true)
  await restore.click()
  await expect.poll(() => container.boundingBox()).toEqual(panel)
  expect(state.downloads.filter(id => id === video.id)).toEqual(requests)
  await viewer.click({ position: { x: 5, y: 5 } })
  await expect(viewer).toHaveCount(0)
  await expect(page.getByRole('tab', { name: /landscape\.svg|clip\.webm/ })).toHaveCount(0)
  expect(state.errors).toEqual([])
})

test('image thumbnails open a zoomable preview before sending and after reload', async ({ page, browserName }) => {
  const state = await scenario(page)
  await page.getByLabel('Upload attachments').setInputFiles({ name: 'landscape.svg', mimeType: 'image/svg+xml', buffer: picture })
  const draft = page.getByLabel('Attachments', { exact: true })
  await expect(draft.getByRole('img', { name: 'landscape.svg' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Send ↵', exact: true })).toBeEnabled()
  await expect(draft.locator('.trk-attachment-name')).toBeHidden()
  await expect(draft.getByRole('img', { name: 'landscape.svg' })).toHaveCSS('object-fit', 'cover')
  const remove = draft.getByRole('button', { name: 'Remove landscape.svg' })
  await remove.hover()
  await expect(remove).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)')
  await page.screenshot({ path: '/private/tmp/trunkline-thumbnail-bubble-desktop.png' })
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(draft.getByRole('button', { name: 'Remove landscape.svg' })).toBeVisible()
  await page.screenshot({ path: '/private/tmp/trunkline-thumbnail-bubble-mobile.png' })
  await draft.getByRole('button', { name: 'Preview landscape.svg' }).click()
  await expect(page.getByRole('button', { name: 'Zoom in', exact: true })).toBeEnabled()
  await page.getByRole('button', { name: 'Zoom in', exact: true }).click()
  await expect(page.getByRole('button', { name: 'Zoom out', exact: true })).toBeEnabled()
  await page.getByRole('button', { name: 'Zoom out', exact: true }).click()
  await expect(page.locator('.yarl__portal')).toHaveCSS('opacity', '1')
  const panel = await page.locator('.yarl__container').boundingBox()
  expect(panel!.width).toBeLessThan(390)
  expect(panel!.height).toBeLessThan(844)
  await page.screenshot({ path: '/private/tmp/trunkline-image-preview.png' })
  await page.keyboard.press('Escape')
  await expect(page.getByRole('button', { name: 'Close', exact: true })).toHaveCount(0)
  await expect(page.getByRole('tab', { name: 'landscape.svg' })).toHaveCount(0)
  await page.getByRole('button', { name: 'Send ↵', exact: true }).click()
  await expect.poll(() => state.sent.length).toBe(1)
  if (browserName === 'webkit') await page.route('**/api/files/*/content', route => route.fulfill({ contentType: 'image/svg+xml', body: picture }))
  await page.reload()
  const saved = page.locator('#trk-chatlog .trk-attachment')
  await expect(saved.getByRole('img', { name: 'landscape.svg' })).toBeVisible()
  await expect(saved.locator('.trk-attachment-name')).toBeHidden()
  await page.screenshot({ path: '/private/tmp/trunkline-saved-thumbnail-mobile.png' })
  await page.setViewportSize({ width: 1280, height: 800 })
  await page.screenshot({ path: '/private/tmp/trunkline-saved-thumbnail-desktop.png', animations: 'disabled' })
  await page.setViewportSize({ width: 390, height: 844 })
  await page.getByRole('button', { name: 'Preview landscape.svg' }).click()
  await expect(page.getByRole('button', { name: 'Zoom in', exact: true })).toBeEnabled()
  await page.getByRole('button', { name: 'Close', exact: true }).click()
  expect(state.errors).toEqual([])
})

test('PDF reader renders selectable pages, navigation and zoom on desktop and mobile', async ({ page, browserName }) => {
  const state = await scenario(page)
  await page.getByLabel('Upload attachments').setInputFiles({ name: 'brief.pdf', mimeType: 'application/pdf', buffer: pdfFixture() })
  await page.getByRole('button', { name: 'Preview brief.pdf' }).click()
  const panel = page.getByRole('tabpanel', { name: 'brief.pdf' })
  await expect(panel.getByText('Page 1 of 2')).toBeVisible()
  await expect(panel.getByText('Attachment preview', { exact: true })).toBeVisible()
  await expect(panel.locator('canvas')).toBeVisible()
  await panel.getByRole('button', { name: 'Next', exact: true }).click()
  await expect(panel.getByText('Second page', { exact: true })).toBeVisible()
  await panel.getByRole('button', { name: 'Zoom in', exact: true }).click()
  await expect(panel.getByRole('button', { name: 'Fit page width' })).toHaveText('125%')
  await panel.getByRole('button', { name: 'Fit page width' }).click()
  await page.screenshot({ path: '/private/tmp/trunkline-pdf-preview.png' })
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(panel.getByText('Second page', { exact: true })).toBeVisible()
  await expect.poll(async () => panel.evaluate(node => node.scrollWidth <= node.clientWidth)).toBe(true)
  await page.screenshot({ path: '/private/tmp/trunkline-pdf-preview-mobile.png' })
  await page.getByRole('button', { name: 'Close brief.pdf' }).click()
  await expect(panel).toHaveCount(0)
  await page.getByRole('button', { name: 'Send ↵', exact: true }).click()
  await expect.poll(() => state.sent.length).toBe(1)
  if (browserName === 'webkit') await page.route('**/api/files/*/content', route => route.fulfill({ contentType: 'application/pdf', body: pdfFixture() }))
  await page.reload()
  await page.getByRole('button', { name: 'Preview brief.pdf' }).click()
  await expect(panel.getByText('Attachment preview', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: 'Close brief.pdf' }).click()
  expect(state.errors).toEqual([])
})

test('HTML source displays markup as text and unknown formats retain download', async ({ page }) => {
  const state = await scenario(page)
  await page.getByLabel('Upload attachments').setInputFiles([
    { name: 'notes.html', mimeType: 'text/html', buffer: Buffer.from('<script>window.previewExecuted = true</script>') },
    { name: 'archive.zip', mimeType: 'application/zip', buffer: Buffer.from('archive') },
  ])
  await page.getByRole('button', { name: 'Preview notes.html' }).click()
  const panel = page.getByRole('tabpanel', { name: 'notes.html' })
  await panel.getByRole('button', { name: 'Source' }).click()
  await expect(panel.locator('pre code')).toHaveText('<script>window.previewExecuted = true</script>')
  expect(await page.evaluate(() => 'previewExecuted' in window)).toBe(false)
  await page.getByRole('button', { name: 'Close notes.html' }).click()
  await page.getByRole('button', { name: 'Preview archive.zip' }).click()
  const archivePanel = page.getByRole('tabpanel', { name: 'archive.zip' })
  await expect(archivePanel).toContainText('Preview is not available')
  await expect(archivePanel.getByRole('link', { name: 'Download' })).toHaveAttribute('download', 'archive.zip')
  await page.getByRole('button', { name: 'Close archive.zip' }).click()
  expect(state.errors).toEqual([])
})

test('file drop outline matches the chat panel at different viewport sizes and interface scales', async ({ page }) => {
  const state = await scenario(page)
  for (const viewport of [{ width: 1280, height: 720 }, { width: 390, height: 844 }]) {
    await page.setViewportSize(viewport)
    for (const scale of ['0.9', '1.2']) {
      await page.evaluate(value => document.documentElement.style.setProperty('--trk-interface-scale', value), scale)
      await page.locator('main').evaluate(panel => {
        const data = new DataTransfer()
        data.items.add(new File(['test'], 'notes.txt', { type: 'text/plain' }))
        panel.dispatchEvent(new DragEvent('dragover', { dataTransfer: data, bubbles: true, cancelable: true }))
      })
      const [bounds, overlay] = await page.locator('.trk-file-drop').evaluate(drop => [
        document.querySelector('main')!.getBoundingClientRect().toJSON(),
        drop.getBoundingClientRect().toJSON(),
      ])
      for (const key of ['x', 'y', 'width', 'height'] as const) expect(overlay[key]).toBeCloseTo(bounds[key], 0)
      await page.screenshot({ path: `/private/tmp/trunkline-drop-${viewport.width}-${scale}.png` })
      await page.locator('main').dispatchEvent('dragleave', { relatedTarget: null })
      await expect(page.locator('.trk-file-drop')).toHaveCount(0)
    }
  }
  expect(state.errors).toEqual([])
})


test('audio plays in the reader and unsupported video retains a download', async ({ page }) => {
  const state = await scenario(page)
  const wav = Buffer.alloc(44 + 16000)
  wav.write('RIFF', 0); wav.writeUInt32LE(wav.length - 8, 4); wav.write('WAVEfmt ', 8)
  wav.writeUInt32LE(16, 16); wav.writeUInt16LE(1, 20); wav.writeUInt16LE(1, 22)
  wav.writeUInt32LE(8000, 24); wav.writeUInt32LE(16000, 28); wav.writeUInt16LE(2, 32); wav.writeUInt16LE(16, 34)
  wav.write('data', 36); wav.writeUInt32LE(16000, 40)
  await page.getByLabel('Upload attachments').setInputFiles([
    { name: 'audio.wav', mimeType: 'audio/wav', buffer: wav },
    { name: 'clip.mov', mimeType: 'video/quicktime', buffer: Buffer.from('unsupported codec fixture') },
  ])
  await page.getByRole('button', { name: 'Preview audio.wav' }).click()
  const panel = page.getByRole('region', { name: 'File pane' })
  await expect(panel.locator('audio')).toHaveAttribute('controls', '')
  await panel.locator('audio').evaluate(async (audio: HTMLAudioElement) => { await audio.play() })
  await expect.poll(() => panel.locator('audio').evaluate((audio: HTMLAudioElement) => audio.currentTime)).toBeGreaterThan(0)
  await page.getByRole('button', { name: 'Close audio.wav' }).click()
  await page.getByRole('button', { name: 'Preview clip.mov' }).click()
  const viewer = page.locator('.yarl__portal')
  await expect(viewer.getByRole('alert')).toContainText('This browser cannot play this file')
  await expect(viewer.getByRole('link', { name: 'Download' })).toHaveAttribute('download', 'clip.mov')
  await viewer.getByRole('button', { name: 'Close' }).click()
  expect(state.errors).toEqual([])
})


test('an unreadable image shows a useful hint and keeps download available', async ({ page }) => {
  const state = await scenario(page)
  await page.getByLabel('Upload attachments').setInputFiles({ name: 'photo.heic', mimeType: 'image/heic', buffer: Buffer.from('unreadable image fixture') })
  await page.getByRole('button', { name: 'Preview photo.heic' }).click()
  const viewer = page.locator('.yarl__portal')
  await expect(viewer.getByRole('alert')).toContainText('Preview unavailable')
  await expect(viewer.getByRole('link', { name: 'Download' })).toHaveAttribute('download', 'photo.heic')
  await page.screenshot({ path: '/private/tmp/trunkline-image-unavailable.png' })
  await viewer.getByRole('button', { name: 'Close' }).click()
  expect(state.errors).toEqual([])
})


const interactiveHtml = `<style>body{padding:24px}button{padding:12px}</style><h1>Attachment report</h1>
<p id="count">0</p><button onclick="document.querySelector('#count').textContent = Number(document.querySelector('#count').textContent) + 1">Add one</button>`

test('HTML attachments reuse the sandbox in a workbench tab and a standalone tab', async ({ page, browserName }) => {
  const fontRequests: Route[] = []
  let holdFonts = false
  await page.context().route('https://fonts.googleapis.com/**', route => {
    if (holdFonts) { fontRequests.push(route); return }
    return route.fulfill({ contentType: 'text/css', body: '' })
  })
  const state = await scenario(page, { viewerPath: '/work/artifacts' })
  await page.getByLabel('Upload attachments').setInputFiles({ name: 'report.html', mimeType: 'text/html', buffer: Buffer.from(interactiveHtml) })
  await expect(page.getByRole('button', { name: 'Send ↵', exact: true })).toBeEnabled()
  const fileId = [...state.files.keys()][0]
  // WebKit omits multipart file bytes from intercepted requests.
  if (browserName === 'webkit') await page.context().route(`**/api/files/${fileId}/content`, route =>
    route.fulfill({ contentType: 'text/html', body: interactiveHtml }))
  await page.getByRole('button', { name: 'Preview report.html' }).click()
  const panel = page.getByRole('tabpanel', { name: 'report.html' })
  const inner = panel.frameLocator('iframe').frameLocator('iframe')
  await expect(inner.getByRole('heading', { name: 'Attachment report' })).toBeVisible()
  await inner.getByRole('button', { name: 'Add one' }).click()
  await expect(inner.locator('#count')).toHaveText('1')
  expect(state.errors).toEqual([])
  const sandbox = await inner.locator('body').evaluate(async () => {
    let parentBlocked = false, storageBlocked = false, networkBlocked = false
    try { void window.parent.document } catch { parentBlocked = true }
    try { localStorage.setItem('sandbox-escape', 'bad') } catch { storageBlocked = true }
    const violation = new Promise<string>(resolve => {
      document.addEventListener('securitypolicyviolation', event => resolve(event.effectiveDirective), { once: true })
    })
    try { await fetch('https://outside.invalid/private') } catch { networkBlocked = true }
    return { parentBlocked, storageBlocked, networkBlocked, directive: await violation }
  })
  expect(sandbox).toEqual({ parentBlocked: true, storageBlocked: true, networkBlocked: true, directive: 'connect-src' })
  await panel.getByRole('button', { name: 'Source' }).click()
  await expect(panel.locator('pre code')).toHaveText(interactiveHtml)
  await expect(panel.locator('pre .hljs-attr').first()).toBeVisible()
  await page.screenshot({ path: '/private/tmp/trunkline-html-source.png' })
  await expect(panel.locator('iframe')).toHaveCount(0)
  await panel.getByRole('button', { name: /Preview/ }).click()
  await expect(inner.locator('#count')).toHaveText('0')
  const open = panel.getByRole('link', { name: 'Open HTML preview in new tab' })
  await expect(panel.getByRole('link', { name: 'Download' })).toBeVisible()
  const viewer = `/attachments/${fileId}`
  await expect(open).toHaveAttribute('href', viewer)
  await expect(open).toHaveAttribute('rel', 'noopener noreferrer')
  const popupPromise = page.waitForEvent('popup')
  await open.click()
  const popup = await popupPromise
  await expect(panel).toBeVisible()
  await expect(popup).toHaveURL(viewer)
  expect(await popup.evaluate(() => window.opener)).toBeNull()
  const saved = popup.frameLocator('iframe').frameLocator('iframe')
  await expect(saved.getByRole('heading', { name: 'Attachment report' })).toBeVisible()
  await saved.getByRole('button', { name: 'Add one' }).click()
  await expect(saved.locator('#count')).toHaveText('1')
  holdFonts = true
  await popup.reload()
  await expect(saved.locator('#count')).toHaveText('0')
  await expect.poll(() => popup.evaluate(() => document.readyState)).toBe('complete')
  await expect.poll(() => fontRequests.length).toBeGreaterThan(0)
  holdFonts = false
  await Promise.all(fontRequests.map(route => route.fulfill({ contentType: 'text/css', body: '' })))
  await expect(popup.locator('main > a, main h1, main nav')).toHaveCount(0)
  await expect(popup.getByRole('link', { name: 'Download' })).toHaveCount(0)
  await expect(popup.locator('main > .trk-html-preview > .trk-artifact-stage > dialog')).toHaveCSS('height', '720px')
  await expect(popup.locator('.trk-artifact-stage')).toHaveAttribute('aria-busy', 'false')
  await popup.screenshot({ path: '/private/tmp/trunkline-html-tab.png', animations: 'disabled' })
  await popup.setViewportSize({ width: 390, height: 844 })
  await expect.poll(async () => (await popup.locator('.trk-artifact-frame').boundingBox())?.height).toBeCloseTo(844, 1)
  await popup.screenshot({ path: '/private/tmp/trunkline-html-tab-mobile.png', animations: 'disabled' })
  await popup.close()
  await expect(panel.locator('.trk-artifact-stage')).toHaveAttribute('aria-busy', 'false')
  await page.screenshot({ path: '/private/tmp/trunkline-html-preview.png', animations: 'disabled' })
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(panel.getByRole('link', { name: 'Download' })).toBeVisible()
  await page.screenshot({ path: '/private/tmp/trunkline-html-preview-mobile.png', animations: 'disabled' })
  await expect.poll(async () => panel.evaluate(node => node.scrollWidth <= node.clientWidth)).toBe(true)
  await panel.getByRole('button', { name: 'Source' }).click()
  await expect(panel.locator('pre .hljs-attr').first()).toBeVisible()
  await expect(panel.getByRole('button', { name: 'Preview' })).toBeVisible()
  await page.screenshot({ path: '/private/tmp/trunkline-html-source-mobile.png', animations: 'disabled' })
  await page.getByRole('button', { name: 'Close report.html' }).click()
  await page.getByRole('button', { name: 'Send ↵', exact: true }).click()
  await expect.poll(() => state.sent.length).toBe(1)
  await expect(page.locator('#trk-chatlog').getByText('Received attachments', { exact: true })).toBeVisible()
  await page.reload()
  await page.getByRole('button', { name: 'Preview report.html' }).click()
  await expect(inner.getByRole('heading', { name: 'Attachment report' })).toBeVisible()
  await expect(panel.getByRole('link', { name: 'Download' })).toHaveAttribute('href', /\/api\/files\/.*\/content$/)
  const blockedFetchErrors = [
    `Connecting to 'https://outside.invalid/private' violates the following Content Security Policy directive: "connect-src 'none'". The action has been blocked.`,
    `Fetch API cannot load https://outside.invalid/private. Refused to connect because it violates the document's Content Security Policy.`,
    'Refused to connect to https://outside.invalid/private because it does not appear in the connect-src directive of the Content Security Policy.',
  ]
  for (const error of state.errors) {
    if (browserName === 'firefox') expect(error).toMatch(/Content-Security-Policy: .*\(connect-src\) at https:\/\/outside\.invalid\/private .*“connect-src 'none'”/)
    else expect(blockedFetchErrors).toContain(error)
  }
})

for (const sandboxOrigin of [null, 'http://127.0.0.1:5174']) {
  test(`HTML cannot render without a separate sandbox: ${sandboxOrigin}`, async ({ page }) => {
    await scenario(page, { sandboxOrigin })
    await page.getByLabel('Upload attachments').setInputFiles({ name: 'report.html', mimeType: 'text/html', buffer: Buffer.from(interactiveHtml) })
    const button = page.getByRole('button', { name: 'Preview report.html' })
    await expect(button.locator('[data-file-icon="html"]')).toBeVisible()
    await button.hover()
    await expect(button.getByText('report.html')).toBeVisible()
    await button.click()
    const panel = page.getByRole('tabpanel', { name: 'report.html' })
    await expect(panel.getByRole('alert')).toContainText('separate')
    await expect(panel.locator('iframe')).toHaveCount(0)
    await panel.getByRole('button', { name: 'Source' }).click()
    await expect(panel.locator('pre code')).toHaveText(interactiveHtml)
    await expect(panel.locator('pre .hljs-attr').first()).toBeVisible()
    await expect(panel.getByRole('link', { name: 'Download' })).toBeVisible()
  })
}

test('standalone HTML viewer honors file denial without rendering content', async ({ page }) => {
  await scenario(page)
  await page.goto('/attachments/019b0123-4567-7000-8000-000000000009')
  await expect(page.getByRole('alert')).toHaveText('File unavailable or access denied.')
  await expect(page.locator('iframe')).toHaveCount(0)
})

test('HTML drafts preview locally and saved HTML loads only on click', async ({ page, browserName }) => {
  let releasePreview!: () => void
  const preview = new Promise<void>(resolve => { releasePreview = resolve })
  await page.route('**/HtmlFilePreview.tsx*', async route => { await preview; await route.continue() })
  const state = await scenario(page)
  const html = `<style>body{margin:0;padding:48px;background:#183b36;color:#f3ecd9;font:24px system-ui}h1{font-size:64px;margin:0 0 24px}.chart{display:flex;gap:24px;align-items:end;height:240px}.chart i{display:block;width:120px;background:#e4b766}</style><h1>Weekly report</h1><p>HTML attachment preview</p><div class="chart"><i style="height:40%"></i><i style="height:65%"></i><i style="height:100%"></i></div>`
  await page.getByLabel('Upload attachments').setInputFiles({ name: 'report.html', mimeType: 'text/html', buffer: Buffer.from(html) })
  const card = page.locator('.trk-attachment').filter({ has: page.getByRole('button', { name: 'Preview report.html' }) })
  const thumbnail = card.locator('.trk-attachment-html')
  const inner = thumbnail.frameLocator('iframe').frameLocator('iframe')
  await expect(card.getByRole('status', { name: 'Loading preview' }).locator('.lt-dots i')).toHaveCount(3)
  releasePreview()
  await expect(inner.getByRole('heading', { name: 'Weekly report' })).toBeVisible()
  await expect(thumbnail.locator('.trk-artifact-stage')).toHaveAttribute('aria-busy', 'false')
  await expect(card.getByRole('status', { name: 'Loading preview' })).toHaveCount(0)
  await expect(inner.locator('html')).not.toHaveAttribute('data-theme', /.+/)
  await expect(thumbnail).toHaveAttribute('inert', '')
  await expect(thumbnail).toHaveCSS('pointer-events', 'none')
  expect(await inner.locator('body').evaluate(() => {
    try { void window.parent.document; return false } catch { return true }
  })).toBe(true)
  await page.screenshot({ path: '/private/tmp/trunkline-html-thumbnail.png', animations: 'disabled' })
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(card.getByRole('button', { name: 'Preview report.html' })).toBeVisible()
  await page.screenshot({ path: '/private/tmp/trunkline-html-thumbnail-mobile.png', animations: 'disabled' })
  await card.getByRole('button', { name: 'Preview report.html' }).click()
  const panel = page.getByRole('tabpanel', { name: 'report.html' })
  await expect(panel.frameLocator('iframe').frameLocator('iframe').getByRole('heading', { name: 'Weekly report' })).toBeVisible()
  await page.getByRole('button', { name: 'Close report.html' }).click()
  await expect(inner.getByRole('heading', { name: 'Weekly report' })).toBeVisible()
  await page.getByRole('button', { name: 'Send ↵', exact: true }).click()
  await expect.poll(() => state.sent.length).toBe(1)
  await expect(page.locator('#trk-chatlog').getByText('Received attachments', { exact: true })).toBeVisible()
  if (browserName === 'webkit') await page.route('**/api/files/*/content', route => {
    state.downloads.push(new URL(route.request().url()).pathname.split('/')[3]!)
    return route.fulfill({ contentType: 'text/html', body: html })
  })
  await page.reload()
  const saved = page.locator('#trk-chatlog').getByRole('button', { name: 'Preview report.html' })
  await saved.hover()
  await expect(thumbnail).toHaveCount(0)
  expect(state.downloads).toEqual([])
  await saved.click()
  await expect(panel.frameLocator('iframe').frameLocator('iframe').getByRole('heading', { name: 'Weekly report' })).toBeVisible()
  expect(state.downloads).toEqual([...state.files.keys()])
  expect(state.errors).toEqual([])
})
