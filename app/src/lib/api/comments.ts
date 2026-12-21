import type { GitDiff } from './workspace.ts'
import type { WireSegment } from './events.ts'

type Selection = { start: number; end: number; excerpt: string }
type FileRange = Selection & { side: 'file' }
type DiffRange = Selection & { side: 'old' | 'new' }
export type Side = (FileRange | DiffRange)['side']
type Target = { path: string; revision: string }
type FileTarget = Target & { source: 'file'; workspacePath?: string }
type DiffTarget = Target & (
  | { source: 'git'; git: GitDiff; context: 3 | 20 }
  | { source: 'agent'; time: string }
)
export type CommentTarget = FileTarget | DiffTarget
export type CommentNote = { comment: string } & (
  | (FileTarget & { range?: FileRange })
  | (DiffTarget & { range?: DiffRange })
)

const heading = 'Code review\n'

export function isCommentNote(value: unknown): value is CommentNote {
  if (!value || typeof value !== 'object') return false
  const note = value as Record<string, unknown>
  if (typeof note.path !== 'string' || !note.path || typeof note.revision !== 'string' || typeof note.comment !== 'string') return false
  if (note.range !== undefined) {
    const range = note.range as Partial<FileRange | DiffRange>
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

export function readReview(text: string, segments: WireSegment[]) {
  const reviews = segments.flatMap(segment => segment.type === 'review' && isCommentNote(segment.data) ? [segment.data] : [])
  if (reviews.length) return { text, reviews }

  // Older clients stored annotations in the first two lines of the message.
  if (!text.startsWith(heading)) return null
  const end = text.indexOf('\n\n', heading.length)
  try {
    const notes: unknown = JSON.parse(text.slice(heading.length, end < 0 ? undefined : end))
    if (!Array.isArray(notes) || !notes.length || !notes.every(isCommentNote)) return null
    return { reviews: notes, text: end < 0 ? '' : text.slice(end + 2) }
  } catch { return null }
}
