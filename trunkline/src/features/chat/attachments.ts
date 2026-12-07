import type { AttachmentAdapter, PendingAttachment } from '@assistant-ui/react'
import { uploadFile } from '@/lib/api/client'

let uploadSequence = 0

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
        const stored = await uploadFile(file, controller.signal)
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
