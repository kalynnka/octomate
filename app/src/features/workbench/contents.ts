import { WorkspaceClient, WorkspaceError, type WorkspaceResource } from '../../lib/api/workspace.ts'
import type { WorkbenchTab } from '../../state/workbench.ts'

export type FileTab = Extract<WorkbenchTab, { kind: 'file' }>
export type TextCursor = { position: number; size: number; mtime: number; ctime: number }
export type FileContents = { resource: WorkspaceResource; workspacePath?: string; size: number } & (
  | { kind: 'text'; rows: string[]; next?: TextCursor; mtime: number; ctime: number }
  | { kind: 'media'; blob: Blob; mtime: number; ctime: number }
  | { kind: 'unsupported'; message: string }
)

export const mediaTypes: Record<string, string> = {
  png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', gif: 'image/gif', webp: 'image/webp',
  avif: 'image/avif', bmp: 'image/bmp', ico: 'image/x-icon', apng: 'image/apng',
  pdf: 'application/pdf', mp3: 'audio/mpeg', wav: 'audio/wav', m4a: 'audio/mp4', aac: 'audio/aac',
  ogg: 'audio/ogg', oga: 'audio/ogg', opus: 'audio/ogg', flac: 'audio/flac', weba: 'audio/webm',
  mp4: 'video/mp4', m4v: 'video/mp4', webm: 'video/webm', mov: 'video/quicktime', ogv: 'video/ogg',
  mkv: 'video/x-matroska', avi: 'video/x-msvideo',
}

export async function readBlob(client: WorkspaceClient, resource: WorkspaceResource, limit: number, type: string, signal: AbortSignal) {
  const chunks: Blob[] = []
  let size = 0
  await client.readStream(resource, { limits: { size: limit } }, chunk => {
    size += chunk.length
    if (size > limit) throw new WorkspaceError('EntryTooLarge', 'File grew beyond the requested size. Refresh and try again.')
    chunks.push(new Blob([chunk.slice()]))
  }, signal)
  return new Blob(chunks, { type })
}

export async function readPreview(
  file: Pick<FileTab, 'threadId' | 'path' | 'name' | 'reference' | 'base'>, cursor: TextCursor | null, signal: AbortSignal,
): Promise<FileContents> {
  const client = await WorkspaceClient.connect(file.threadId, signal)
  try {
    const base = file.base ? { scheme: 'vscode-remote' as const, authority: 'octomate' as const, path: file.base } : null
    const resource: WorkspaceResource = file.reference ? await client.resolvePath(file.path, base, signal)
      : { scheme: 'vscode-remote', authority: 'octomate', path: file.path }
    const info = await client.stat(resource, signal)
    if (info.type & 2) throw new Error('This path is a folder. Open it in the workspace tree.')
    const extension = file.name.split('.').at(-1)?.toLowerCase() ?? ''
    const type = Object.hasOwn(mediaTypes, extension) && file.name.includes('.') ? mediaTypes[extension] : ''
    const { size, mtime, ctime } = info
    if (cursor && (cursor.size !== size || cursor.mtime !== mtime || cursor.ctime !== ctime)) {
      throw new Error('The file changed while reading. Refresh to load the new version.')
    }
    const metadata = { resource, workspacePath: info.workspacePath, size, mtime, ctime }
    const unavailable = (message: string): FileContents => ({ ...metadata, kind: 'unsupported', message })
    if (!size) return { ...metadata, kind: 'text', rows: [] }
    if (type) {
      const limit = 32 * 1024 * 1024
      if (size > limit) return unavailable('This file exceeds the 32 MiB media preview limit.')
      const blob = await readBlob(client, resource, limit, type, signal)
      return { ...metadata, kind: 'media', blob }
    }

    const position = cursor?.position ?? 0
    const document = /\.(?:md|markdown|x?html?)$/i.test(file.name) && size <= 1024 * 1024
    const length = Math.min(size - position, document ? size : 64 * 1024)
    const bytes = new Uint8Array(length)
    let received = 0
    await client.readStream(resource, { position, length }, chunk => {
      bytes.set(chunk, received)
      received += chunk.length
    }, signal)
    if (received !== length) throw new Error('The file changed while reading. Refresh to load the new version.')
    if (bytes.includes(0)) return unavailable('This is a binary file. A text preview is not available.')
    // Restart at the last complete line so a range boundary never splits a UTF-8 character.
    const more = position + length < size
    const end = more ? bytes.lastIndexOf(10) : length
    if (end < 0) return unavailable('A single line exceeds the 64 KiB source preview limit.')
    let text: string
    try { text = new TextDecoder('utf-8', { fatal: true, ignoreBOM: position > 0 }).decode(bytes.subarray(0, end)) }
    catch { return unavailable('This file is not UTF-8 text. A text preview is not available.') }
    const next = more ? { position: position + end + 1, size, mtime, ctime } : undefined
    return { ...metadata, kind: 'text', rows: text.split('\n'), next }
  } finally { client.close() }
}
