import { test, expect, type Page, type Route } from '@playwright/test'
import type { ApiFile, ApiThread, ApiThreadMessage, DirectiveBody } from '../../src/lib/api/events'

const timestamp = '2026-12-07T08:00:00Z'
const thread: ApiThread = {
  id: 'thread-a', kind: 'thread', chat_type: 'thread', chat_id: 'owner',
  channel_tentacle_id: 'trunkline', channel_thread_id: 'thread-key', title: 'Attachments',
  project_id: null, status: 'active', created_at: timestamp, updated_at: timestamp, handoffs: [],
}
const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNwmHAAAAKkAZGL4t77AAAAAElFTkSuQmCC', 'base64')

async function scenario(page: Page, options: { fail?: boolean; hold?: Promise<void>; sandboxOrigin?: string | null; viewerPath?: string } = {}) {
  const sent: DirectiveBody[] = []
  const uploaded: string[] = []
  const files = new Map<string, ApiFile>()
  const contents = new Map<string, Uint8Array>()
  const messages: ApiThreadMessage[] = []
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
  await page.routeWebSocket(url => url.pathname.startsWith('/api/trunkline/live') && !url.searchParams.has('thread_key'), () => {})
  await page.context().route(url => url.pathname.startsWith('/api/'), async route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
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
      const stored: ApiFile = { id, name, media_type: file.type, size: file.size, created_at: timestamp }
      files.set(id, stored)
      contents.set(id, new Uint8Array(await file.arrayBuffer()))
      return route.fulfill({ status: 201, json: stored })
    }
    if (path.startsWith('/api/files/')) {
      const id = path.split('/')[3]!
      if (!files.has(id)) return route.fulfill({ status: 404, json: { detail: 'File not found' } })
      if (path.endsWith('/content')) return route.fulfill({ body: Buffer.from(contents.get(id)!), contentType: files.get(id)!.media_type })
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
      return route.fulfill({ response: await route.fetch() })
    }
    if (path === '/api/auth/me') return route.fulfill({ json: { id: 'owner', username: 'owner', name: 'Owner', nickname: null } })
    if (path === '/api/artifacts/config') return route.fulfill({ json: { path: options.viewerPath ?? '/artifacts', sandbox_origin: options.sandboxOrigin === undefined ? 'http://127.0.0.1:8765' : options.sandboxOrigin } })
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
  await expect(page.getByRole('button', { name: 'Send ↵', exact: true })).toBeEnabled()
  await expect(page.getByLabel('Attachments', { exact: true }).getByText('Ready', { exact: true })).toHaveCount(1)
  await page.getByPlaceholder('directive… or / for commands').fill('Inspect these')
  await page.getByRole('button', { name: 'Send ↵', exact: true }).click()
  await expect.poll(() => state.sent.length).toBe(1)
  expect(state.sent[0]!.attachment_ids).toEqual([...state.files.keys()])
  expect(state.uploaded[0]).toContain('exact notes')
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
  await expect(page.getByRole('status', { name: 'Uploading slow.txt' }).locator('.lt-dots i')).toHaveCount(3)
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
  await page.route(`/api/files/${id}/content`, async route => { await content; await route.fulfill({ contentType: 'image/png', body: png }) })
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
  await page.getByRole('button', { name: 'New trunkline thread' }).click()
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
  await page.getByRole('button', { name: 'New trunkline thread' }).click()
  release()
  await expect(page.getByLabel('Attachments', { exact: true })).toHaveCount(0)
  expect(state.sent).toHaveLength(0)
})

const picture = Buffer.from('<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="800"><rect width="1200" height="800" fill="#c9d5c7"/><circle cx="830" cy="280" r="150" fill="#f4dfb2"/><path d="M0 800L450 200L1000 800Z" fill="#476052"/><path d="M400 800L950 350L1200 650V800Z" fill="#778f75"/></svg>')

test('image thumbnails open a zoomable preview before sending and after reload', async ({ page }) => {
  const state = await scenario(page)
  await page.getByLabel('Upload attachments').setInputFiles({ name: 'landscape.svg', mimeType: 'image/svg+xml', buffer: picture })
  const draft = page.getByLabel('Attachments', { exact: true })
  await expect(draft.getByRole('img', { name: 'landscape.svg' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Send ↵', exact: true })).toBeEnabled()
  await expect(draft.locator('.trk-attachment-caption')).toHaveCount(0)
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
  await page.screenshot({ path: '/private/tmp/trunkline-image-preview.png' })
  await page.keyboard.press('Escape')
  await expect(page.getByRole('button', { name: 'Close', exact: true })).toHaveCount(0)
  await expect(draft.getByRole('button', { name: 'Preview landscape.svg' })).toBeFocused()
  await page.getByRole('button', { name: 'Send ↵', exact: true }).click()
  await expect.poll(() => state.sent.length).toBe(1)
  await page.reload()
  const saved = page.locator('#trk-chatlog .trk-attachment')
  await expect(saved.getByRole('img', { name: 'landscape.svg' })).toBeVisible()
  await expect(saved.locator('.trk-attachment-caption')).toHaveCount(0)
  await page.screenshot({ path: '/private/tmp/trunkline-saved-thumbnail-mobile.png' })
  await page.setViewportSize({ width: 1280, height: 800 })
  await page.screenshot({ path: '/private/tmp/trunkline-saved-thumbnail-desktop.png' })
  let releasePreview!: () => void
  const previewDownload = new Promise<void>(resolve => { releasePreview = resolve })
  await page.route(/\/ImagePreview\.tsx(?:\?.*)?$/, async route => {
    await previewDownload
    await route.continue()
  })
  const bounds = await saved.boundingBox()
  await page.getByRole('button', { name: 'Preview landscape.svg' }).click()
  try {
    await expect(saved.getByRole('status', { name: 'Loading preview' })).toBeVisible()
    await expect(saved.getByText('Opening preview…')).toHaveCount(0)
    const loadingBounds = (await saved.boundingBox())!
    for (const key of ['x', 'y', 'width', 'height'] as const) expect(loadingBounds[key]).toBeCloseTo(bounds![key], 2)
    await expect(saved.locator('.lt-dots i').first()).toHaveCSS('animation-name', 'lt-dot-pulse')
    await page.screenshot({ path: '/private/tmp/trunkline-preview-loading-desktop.png' })
    await page.setViewportSize({ width: 390, height: 844 })
    await page.emulateMedia({ reducedMotion: 'reduce' })
    await expect(saved.locator('.lt-dots i').first()).toHaveCSS('animation-name', 'none')
    await page.screenshot({ path: '/private/tmp/trunkline-preview-loading-mobile.png' })
  } finally {
    releasePreview()
  }
  await expect(page.getByRole('button', { name: 'Zoom in', exact: true })).toBeEnabled()
  await expect(saved.getByRole('status', { name: 'Loading preview' })).toHaveCount(0)
  await page.getByRole('button', { name: 'Close', exact: true }).click()
  expect(state.errors).toEqual([])
})

function pdfFixture() {
  const objects = [
    '<< /Type /Catalog /Pages 2 0 R >>',
    '<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>',
    '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /Resources << /Font << /F1 5 0 R >> >> /Contents 6 0 R >>',
    '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /Resources << /Font << /F1 5 0 R >> >> /Contents 7 0 R >>',
    '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
    ...['Attachment preview', 'Second page'].map(text => {
      const content = `BT /F1 24 Tf 50 700 Td (${text}) Tj ET`
      return `<< /Length ${content.length} >>\nstream\n${content}\nendstream`
    }),
  ]
  let result = '%PDF-1.4\n'
  const offsets = [0]
  for (const [index, content] of objects.entries()) {
    offsets.push(result.length)
    result += `${index + 1} 0 obj\n${content}\nendobj\n`
  }
  const xref = result.length
  result += `xref\n0 ${offsets.length}\n0000000000 65535 f \n${offsets.slice(1).map(offset => `${String(offset).padStart(10, '0')} 00000 n \n`).join('')}trailer\n<< /Size ${offsets.length} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF`
  return Buffer.from(result)
}

test('PDF reader renders selectable pages, navigation and zoom on desktop and mobile', async ({ page }) => {
  const state = await scenario(page)
  await page.getByLabel('Upload attachments').setInputFiles({ name: 'brief.pdf', mimeType: 'application/pdf', buffer: pdfFixture() })
  await page.getByRole('button', { name: 'Preview brief.pdf' }).click()
  const dialog = page.getByRole('dialog', { name: 'Preview brief.pdf' })
  await expect(dialog.getByText('Page 1 of 2')).toBeVisible()
  await expect(dialog.getByText('Attachment preview', { exact: true })).toBeVisible()
  await expect(dialog.locator('canvas')).toBeVisible()
  await dialog.getByRole('button', { name: 'Next', exact: true }).click()
  await expect(dialog.getByText('Second page', { exact: true })).toBeVisible()
  await dialog.getByRole('button', { name: 'Zoom in', exact: true }).click()
  await expect(dialog.getByRole('button', { name: 'Fit page width' })).toHaveText('125%')
  await dialog.getByRole('button', { name: 'Fit page width' }).click()
  await page.screenshot({ path: '/private/tmp/trunkline-pdf-preview.png' })
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(dialog.getByText('Second page', { exact: true })).toBeVisible()
  await expect.poll(async () => dialog.evaluate(node => node.scrollWidth <= node.clientWidth)).toBe(true)
  await page.screenshot({ path: '/private/tmp/trunkline-pdf-preview-mobile.png' })
  await page.keyboard.press('Escape')
  await expect(dialog).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Preview brief.pdf' })).toBeFocused()
  await page.getByRole('button', { name: 'Send ↵', exact: true }).click()
  await expect.poll(() => state.sent.length).toBe(1)
  await page.reload()
  await page.getByRole('button', { name: 'Preview brief.pdf' }).click()
  await expect(dialog.getByText('Attachment preview', { exact: true })).toBeVisible()
  await dialog.getByRole('button', { name: 'Close preview' }).click()
  expect(state.errors).toEqual([])
})

test('HTML source displays markup as text and unknown formats retain download', async ({ page }) => {
  const state = await scenario(page)
  await page.getByLabel('Upload attachments').setInputFiles([
    { name: 'notes.html', mimeType: 'text/html', buffer: Buffer.from('<script>window.previewExecuted = true</script>') },
    { name: 'archive.zip', mimeType: 'application/zip', buffer: Buffer.from('archive') },
  ])
  await page.getByRole('button', { name: 'Preview notes.html' }).click()
  const dialog = page.getByRole('dialog', { name: 'Preview notes.html' })
  await dialog.getByRole('button', { name: 'Source' }).click()
  await expect(dialog.locator('pre')).toHaveText('<script>window.previewExecuted = true</script>')
  expect(await page.evaluate(() => 'previewExecuted' in window)).toBe(false)
  await dialog.getByRole('button', { name: 'Close preview' }).click()
  await page.getByRole('button', { name: 'Preview archive.zip' }).click()
  const archiveDialog = page.getByRole('dialog', { name: 'Preview archive.zip' })
  await expect(archiveDialog).toContainText('Preview is not available')
  await expect(archiveDialog.getByRole('link', { name: 'Download' })).toHaveAttribute('download', 'archive.zip')
  await archiveDialog.getByRole('button', { name: 'Close preview' }).click()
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
      const bounds = await page.locator('main').boundingBox()
      const overlay = await page.locator('.trk-file-drop').boundingBox()
      expect(overlay).not.toBeNull()
      for (const key of ['x', 'y', 'width', 'height'] as const) expect(overlay![key]).toBeCloseTo(bounds![key], 0)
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
  const dialog = page.getByRole('dialog')
  await expect(dialog.locator('audio')).toHaveAttribute('controls', '')
  await dialog.locator('audio').evaluate(async (audio: HTMLAudioElement) => { await audio.play() })
  await expect.poll(() => dialog.locator('audio').evaluate((audio: HTMLAudioElement) => audio.currentTime)).toBeGreaterThan(0)
  await dialog.getByRole('button', { name: 'Close preview' }).click()
  await page.getByRole('button', { name: 'Preview clip.mov' }).click()
  await expect(dialog.locator('video')).toHaveAttribute('controls', '')
  await expect(dialog.getByRole('alert')).toContainText('This browser cannot play this file')
  await expect(dialog.getByRole('link', { name: 'Download' })).toHaveAttribute('download', 'clip.mov')
  await dialog.getByRole('button', { name: 'Close preview' }).click()
  expect(state.errors).toEqual([])
})


test('an unreadable image shows a useful hint and keeps download available', async ({ page }) => {
  const state = await scenario(page)
  await page.getByLabel('Upload attachments').setInputFiles({ name: 'photo.heic', mimeType: 'image/heic', buffer: Buffer.from('unreadable image fixture') })
  await page.getByRole('button', { name: 'Preview photo.heic' }).click()
  await expect(page.getByRole('alert')).toContainText('Preview unavailable.')
  await expect(page.getByRole('alert')).toContainText('Download this image')
  await expect(page.getByRole('link', { name: 'Download', exact: true })).toHaveAttribute('download', 'photo.heic')
  await expect(page.locator('.yarl__portal')).toHaveCSS('opacity', '1')
  await page.screenshot({ path: '/private/tmp/trunkline-image-unavailable.png' })
  await page.keyboard.press('Escape')
  await expect(page.getByRole('button', { name: 'Preview photo.heic' })).toBeFocused()
  expect(state.errors).toEqual([])
})


const interactiveHtml = `<style>body{padding:24px}button{padding:12px}</style><h1>Attachment report</h1>
<p id="count">0</p><button onclick="document.querySelector('#count').textContent = Number(document.querySelector('#count').textContent) + 1">Add one</button>`

test('HTML attachments reuse the sandbox in a popup and a standalone tab', async ({ page }) => {
  const fontRequests: Route[] = []
  let holdFonts = false
  await page.context().route('https://fonts.googleapis.com/**', route => {
    if (holdFonts) { fontRequests.push(route); return }
    return route.fulfill({ contentType: 'text/css', body: '' })
  })
  const state = await scenario(page, { viewerPath: '/work/artifacts' })
  await page.getByLabel('Upload attachments').setInputFiles({ name: 'report.html', mimeType: 'text/html', buffer: Buffer.from(interactiveHtml) })
  await expect(page.getByLabel('Attachments', { exact: true })).toContainText('Ready')
  await page.getByRole('button', { name: 'Preview report.html' }).click()
  const dialog = page.getByRole('dialog', { name: 'Preview report.html' })
  const inner = dialog.frameLocator('iframe').frameLocator('iframe')
  await expect(inner.getByRole('heading', { name: 'Attachment report' })).toBeVisible()
  await inner.getByRole('button', { name: 'Add one' }).click()
  await expect(inner.locator('#count')).toHaveText('1')
  const blockedRequest = page.waitForEvent('console', { predicate: message => message.type() === 'error' && message.text().includes("connect-src 'none'") })
  const sandbox = await inner.locator('body').evaluate(async () => {
    let parentBlocked = false, storageBlocked = false, networkBlocked = false
    try { void window.parent.document } catch { parentBlocked = true }
    try { localStorage.setItem('sandbox-escape', 'bad') } catch { storageBlocked = true }
    try { await fetch('https://outside.invalid/private') } catch { networkBlocked = true }
    return { parentBlocked, storageBlocked, networkBlocked }
  })
  expect(sandbox).toEqual({ parentBlocked: true, storageBlocked: true, networkBlocked: true })
  const blockedRequestError = (await blockedRequest).text()
  await dialog.getByRole('button', { name: 'Source' }).click()
  await expect(dialog.locator('pre')).toHaveText(interactiveHtml)
  await expect(dialog.locator('pre .hljs-attr').first()).toBeVisible()
  await page.screenshot({ path: '/private/tmp/trunkline-html-source.png' })
  await expect(dialog.locator('iframe')).toHaveCount(0)
  await dialog.getByRole('button', { name: /Preview/ }).click()
  await expect(inner.locator('#count')).toHaveText('0')
  const open = dialog.locator('.trk-file-preview-header').getByRole('link', { name: 'Open in new tab' })
  await expect(dialog.locator('.trk-file-preview-header').getByRole('link', { name: 'Download' })).toBeVisible()
  await expect(open).toHaveAttribute('href', `/work/artifacts/files/${[...state.files.keys()][0]}`)
  await expect(open).toHaveAttribute('rel', 'noopener noreferrer')
  const popupPromise = page.waitForEvent('popup')
  await open.click()
  const popup = await popupPromise
  await expect(dialog).not.toBeVisible()
  await expect(popup).toHaveURL(/\/work\/artifacts\/files\//)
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
  await expect(popup.locator('.trk-artifact-frame')).toHaveCSS('height', '844px')
  await popup.screenshot({ path: '/private/tmp/trunkline-html-tab-mobile.png', animations: 'disabled' })
  await popup.close()
  await page.getByRole('button', { name: 'Preview report.html' }).click()
  await expect(dialog.locator('.trk-artifact-stage')).toHaveAttribute('aria-busy', 'false')
  await page.screenshot({ path: '/private/tmp/trunkline-html-preview.png', animations: 'disabled' })
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(dialog.getByRole('link', { name: 'Download' })).toBeVisible()
  await expect.poll(async () => dialog.evaluate(node => node.scrollWidth <= node.clientWidth)).toBe(true)
  await dialog.getByRole('button', { name: 'Source' }).click()
  await expect(dialog.locator('pre .hljs-attr').first()).toBeVisible()
  await expect(dialog.getByRole('button', { name: 'Source' })).toHaveAttribute('aria-pressed', 'true')
  await page.screenshot({ path: '/private/tmp/trunkline-html-source-mobile.png', animations: 'disabled' })
  await dialog.getByRole('button', { name: 'Close preview' }).click()
  await page.getByRole('button', { name: 'Send ↵', exact: true }).click()
  await expect.poll(() => state.sent.length).toBe(1)
  await expect(page.locator('#trk-chatlog').getByText('Received attachments', { exact: true })).toBeVisible()
  await page.reload()
  await page.getByRole('button', { name: 'Preview report.html' }).click()
  await expect(inner.getByRole('heading', { name: 'Attachment report' })).toBeVisible()
  await expect(dialog.getByRole('link', { name: 'Download' })).toHaveAttribute('href', /\/api\/files\/.*\/content$/)
  expect(new Set(state.errors)).toEqual(new Set([blockedRequestError]))
})

for (const sandboxOrigin of [null, 'http://127.0.0.1:5174']) {
  test(`HTML cannot render without a separate sandbox: ${sandboxOrigin}`, async ({ page }) => {
    await scenario(page, { sandboxOrigin })
    await page.getByLabel('Upload attachments').setInputFiles({ name: 'report.html', mimeType: 'text/html', buffer: Buffer.from(interactiveHtml) })
    await page.getByRole('button', { name: 'Preview report.html' }).click()
    const dialog = page.getByRole('dialog', { name: 'Preview report.html' })
    await expect(dialog.getByRole('alert')).toContainText('separate')
    await expect(dialog.locator('iframe')).toHaveCount(0)
    await dialog.getByRole('button', { name: 'Source' }).click()
    await expect(dialog.locator('pre')).toHaveText(interactiveHtml)
    await expect(dialog.locator('pre .hljs-attr').first()).toBeVisible()
    await expect(dialog.getByRole('link', { name: 'Download' })).toBeVisible()
  })
}

test('standalone HTML viewer honors file denial without rendering content', async ({ page }) => {
  await scenario(page)
  await page.goto('/artifacts/files/019b0123-4567-7000-8000-000000000009')
  await expect(page.getByRole('alert')).toHaveText('File unavailable or access denied.')
  await expect(page.locator('iframe')).toHaveCount(0)
})

test('HTML thumbnails render in the sandbox and open the full preview', async ({ page }) => {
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
  await expect(thumbnail).toHaveCount(0)
  const dialog = page.getByRole('dialog', { name: 'Preview report.html' })
  await expect(dialog.frameLocator('iframe').frameLocator('iframe').getByRole('heading', { name: 'Weekly report' })).toBeVisible()
  await dialog.getByRole('button', { name: 'Close preview' }).click()
  await expect(inner.getByRole('heading', { name: 'Weekly report' })).toBeVisible()
  await page.getByRole('button', { name: 'Send ↵', exact: true }).click()
  await expect.poll(() => state.sent.length).toBe(1)
  await expect(page.locator('#trk-chatlog').getByText('Received attachments', { exact: true })).toBeVisible()
  await page.reload()
  await expect(inner.getByRole('heading', { name: 'Weekly report' })).toBeVisible()
  expect(state.errors).toEqual([])
})
