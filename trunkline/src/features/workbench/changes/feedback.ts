import type { GitDiff } from '../../../lib/api/workspace.ts'
import type { LedgerItem } from '../../../lib/api/types.ts'
import { recordedPatch } from './review.ts'
import type { FileTab } from '../contents.ts'

export type Side = 'old' | 'new' | 'file'
type ReadLine = (side: Side, n: number) => string | undefined
type Selection = { side: Side; start: number; end: number; excerpt: string }
export type ReviewTarget = { path: string; revision: string } & (
  | { source: 'file'; workspacePath?: string }
  | { source: 'git'; git: GitDiff; context: 3 | 20 }
  | { source: 'agent'; time: string }
)
export type ReviewNote = ReviewTarget & { range?: Selection; comment: string }

export const editTime = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit', second: '2-digit' })
const heading = 'Code review\n'

export function reviewText(notes: ReviewNote[], instructions: string) {
  return heading + JSON.stringify(notes) + (instructions.trim() ? '\n\n' + instructions.trim() : '')
}

function isNote(value: unknown): value is ReviewNote {
  if (!value || typeof value !== 'object') return false
  const note = value as Record<string, unknown>
  if (typeof note.path !== 'string' || !note.path || typeof note.revision !== 'string' || typeof note.comment !== 'string') return false
  if (note.range !== undefined) {
    const range = note.range as Partial<Selection>
    if (!range || typeof range.excerpt !== 'string' || !Number.isSafeInteger(range.start) || !Number.isSafeInteger(range.end)
      || !range.start || range.start < 1 || !range.end || range.end < range.start
      || range.end - range.start !== range.excerpt.split('\n').length - 1
      || (note.source === 'file' ? range.side !== 'file' : range.side !== 'old' && range.side !== 'new')) return false
  }
  switch (note.source) {
    case 'file': return note.workspacePath === undefined || typeof note.workspacePath === 'string'
    case 'agent': return typeof note.time === 'string'
    case 'git': {
      const git = note.git as Partial<GitDiff>
      return !!git && (note.context === 3 || note.context === 20)
        && typeof git.volume === 'string' && typeof git.repository === 'string' && typeof git.path === 'string'
        && (git.original === null || typeof git.original === 'string')
        && (git.scope === 'staged' || git.scope === 'unstaged' || git.scope === 'untracked' || git.scope === 'conflict')
        && note.path === '/' + git.volume + '/' + (git.repository === '.' ? '' : git.repository + '/') + git.path
    }
    default: return false
  }
}

export function readReview(text: string) {
  if (!text.startsWith(heading)) return null
  const end = text.indexOf('\n\n', heading.length)
  try {
    const notes: unknown = JSON.parse(text.slice(heading.length, end < 0 ? undefined : end))
    if (!Array.isArray(notes) || !notes.length || !notes.every(isNote)) return null
    return { notes, instructions: end < 0 ? '' : text.slice(end + 2) }
  } catch { return null }
}

export function reviewLabel(note: ReviewNote) {
  const { range, path } = note
  const source = note.source === 'git' ? note.git.scope : note.source === 'agent' ? 'Agent ' + note.time : 'file'
  const location = range ? ':' + range.start + (range.end === range.start ? '' : '–' + range.end) : ''
  const name = note.source === 'git' ? note.git.path : note.source === 'file' ? path.slice(path.indexOf('/', 1) + 1) : path
  return name + location + ' · ' + source + (range && range.side !== 'file' ? ' ' + range.side : '')
}

function sameTarget(note: ReviewNote, target: ReviewTarget) {
  return note.path === target.path && note.source === target.source && note.revision === target.revision
    && (note.source !== 'git' || (target.source === 'git' && note.git.scope === target.git.scope && note.git.original === target.git.original))
}

export function reviewRange(side: Side, from: number, to: number, line: ReadLine) {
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

export function matchesReview(note: ReviewNote, target: ReviewTarget, line: ReadLine) {
  const range = note.range
  return sameTarget(note, target) && (!range || reviewRange(range.side, range.start, range.end, line)?.excerpt === range.excerpt)
}

export function reviewTab(threadId: string, note: ReviewNote, items: LedgerItem[]): FileTab | undefined {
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
