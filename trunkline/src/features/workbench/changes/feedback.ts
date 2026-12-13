import type { CommentNote, CommentTarget, Side } from '../../../lib/api/comments.ts'
import type { LedgerItem } from '../../../lib/api/types.ts'
import { recordedPatch } from './review.ts'
import type { FileTab } from '../contents.ts'

type ReadLine = (side: Side, n: number) => string | undefined

export const editTime = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit', second: '2-digit' })

export function commentLocation(range: CommentNote['range']) {
  return range ? ':' + range.start + (range.end === range.start ? '' : '–' + range.end) : ''
}

export function commentLabel(note: CommentNote) {
  const { range, path } = note
  const source = note.source === 'git' ? note.git.scope : note.source === 'agent' ? 'Agent ' + note.time : 'file'
  const name = note.source === 'git' ? note.git.path : note.source === 'file' ? path.slice(path.indexOf('/', 1) + 1) : path
  return name + commentLocation(range) + ' · ' + source + (range && range.side !== 'file' ? ' ' + range.side : '')
}

function sameTarget(note: CommentNote, target: CommentTarget) {
  return note.path === target.path && note.source === target.source && note.revision === target.revision
    && (note.source !== 'git' || (target.source === 'git' && note.git.scope === target.git.scope && note.git.original === target.git.original))
}

export function commentRange<S extends Side>(side: S, from: number, to: number, line: ReadLine) {
  const start = Math.min(from, to)
  const end = Math.max(from, to)
  const lines: string[] = []
  for (let n = start; n <= end; n++) {
    const text = line(side, n)
    if (text === undefined) return
    lines.push(text)
  }
  return { side, start, end, excerpt: lines.join('\n') }
}

export function matchesComment(note: CommentNote, target: CommentTarget, line: ReadLine) {
  const range = note.range
  return sameTarget(note, target) && (!range || commentRange(range.side, range.start, range.end, line)?.excerpt === range.excerpt)
}

export function commentTab(threadId: string, note: CommentNote, items: LedgerItem[]): FileTab | undefined {
  const { path } = note
  const name = path.split('/').at(-1) || path
  const base = { kind: 'file' as const, threadId, path, name, review: { note } }
  switch (note.source) {
    case 'file': return { ...base, id: threadId + ':' + path }
    case 'git': return { ...base, id: JSON.stringify([threadId, note.git.scope, path, note.git.original]), diff: note.git }
    case 'agent': {
      const id = JSON.stringify([threadId, 'activity', note.revision, path])
      for (const item of items) {
        if (item.kind !== 'tool' || item.edit?.id !== note.revision) continue
        const file = item.edit.files.find(file => file.path === path)
        if (!file) continue
        const time = editTime.format(item.edit.time)
        return { ...base, id, diff: { scope: 'activity', editId: note.revision, patch: recordedPatch(file).patch, time, label: time } }
      }
      return
    }
  }
}
