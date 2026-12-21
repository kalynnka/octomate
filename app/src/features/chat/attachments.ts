import type { AttachmentAdapter, PendingAttachment } from '@assistant-ui/react'
import { uploadFile } from '@/lib/api/client'

let uploadSequence = 0
const maxEdge = 360

async function drawFrame(file: File, canvas: HTMLCanvasElement, signal: AbortSignal) {
  const source = file.type.startsWith('video/') ? document.createElement('video') : new Image()
  const url = URL.createObjectURL(file)
  try {
    if (source instanceof HTMLVideoElement) {
      const deadline = AbortSignal.any([signal, AbortSignal.timeout(5000)])
      await new Promise<void>((resolve, reject) => {
        source.onloadeddata = () => resolve()
        source.onerror = reject
        deadline.onabort = () => reject(deadline.reason)
        source.muted = true
        source.preload = 'auto'
        source.src = url
      })
    } else {
      source.src = url
      await source.decode()
    }
    const [width, height] = source instanceof HTMLVideoElement
      ? [source.videoWidth, source.videoHeight] : [source.naturalWidth, source.naturalHeight]
    if (!width || !height) throw new Error('No image frame')
    const scale = Math.min(1, maxEdge / Math.max(width, height))
    canvas.width = Math.max(1, Math.round(width * scale))
    canvas.height = Math.max(1, Math.round(height * scale))
    canvas.getContext('2d')!.drawImage(source, 0, 0, canvas.width, canvas.height)
  } finally {
    URL.revokeObjectURL(url)
    if (source instanceof HTMLVideoElement) {
      source.removeAttribute('src')
      source.load()
    }
  }
}

async function thumbnail(file: File, signal: AbortSignal): Promise<Blob | null> {
  if (!/^(image|video)\//.test(file.type) && file.type !== 'application/pdf') return null
  const canvas = document.createElement('canvas')
  try {
    if (file.type === 'application/pdf') {
      const { renderFirstPage } = await import('./pdf')
      await renderFirstPage(file, canvas, maxEdge)
    } else {
      await drawFrame(file, canvas, signal)
    }
    const blob = await new Promise<Blob | null>(resolve => canvas.toBlob(resolve, 'image/webp', 0.75))
    return blob?.type === 'image/webp' ? blob : null
  } catch {
    // The server generates a preview when the browser cannot decode or encode one.
    return null
  }
}

export function attachmentAdapter(): AttachmentAdapter {
  const pending = new Map<string, AbortController>()
  return {
    accept: '*',
    async *add({ file }) {
      const id = `upload-${++uploadSequence}`
      const controller = new AbortController()
      pending.set(id, controller)
      const attachment: PendingAttachment = {
        id, type: 'stored-file', name: file.name, contentType: file.type, file,
        status: { type: 'running', reason: 'uploading', progress: 0 },
      }
      yield attachment
      try {
        const preview = await thumbnail(file, controller.signal)
        controller.signal.throwIfAborted()
        const stored = await uploadFile(file, controller.signal, preview)
        yield {
          ...attachment,
          name: stored.name,
          contentType: stored.media_type,
          content: [{ type: 'file', filename: stored.name, mimeType: stored.media_type, data: stored.id, sourceType: 'id' }],
          status: { type: 'requires-action', reason: 'composer-send' },
        }
      } catch (error) {
        yield {
          ...attachment,
          status: { type: 'incomplete', reason: 'error', message: error instanceof Error ? error.message : 'Upload failed. Remove the file and try again.' },
        }
      } finally {
        pending.delete(id)
      }
    },
    async remove(attachment) {
      pending.get(attachment.id)?.abort()
    },
    async send(attachment) {
      if (attachment.status.type !== 'requires-action' || !attachment.content?.length) throw new Error('Wait for all attachments to upload.')
      return { ...attachment, content: attachment.content, status: { type: 'complete' } }
    },
  }
}
