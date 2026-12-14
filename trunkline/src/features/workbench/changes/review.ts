import type { GitDiff, GitFile, GitUpdate } from '../../../lib/api/workspace.ts'
import type { RecordedEdit } from '../../../lib/api/types.ts'

export const comparisons = {
  conflict: 'Ours → working tree',
  staged: 'HEAD → index',
  unstaged: 'Index → working tree',
  untracked: 'Empty → working tree',
} as const

type Scope = GitDiff['scope']

export function recordedPatch({ kind, diff }: RecordedEdit['files'][number]) {
  if (kind === 'update') {
    return { patch: diff, status: 'M', adds: diff.match(/^\+/gm)?.length ?? 0, dels: diff.match(/^-/gm)?.length ?? 0 }
  }
  // Codex sends the whole file for additions and deletions, and unified hunks for updates.
  const lines = diff.split('\n')
  if (!lines.at(-1)) lines.pop()
  const added = kind === 'add'
  const range = added ? `-0,0 +1,${lines.length}` : `-1,${lines.length} +0,0`
  const patch = lines.length ? `@@ ${range} @@\n` + lines.map(line => (added ? '+' : '-') + line).join('\n') : 'Empty file'
  return { patch, status: added ? 'A' : 'D', adds: added ? lines.length : 0, dels: added ? 0 : lines.length }
}

export function groupChanges(files: GitFile[], pending?: GitUpdate) {
  const groups: Record<Scope, (GitFile & { moving?: boolean })[]> = { conflict: [], staged: [], unstaged: [], untracked: [] }
  const moving = pending && pending.action !== 'discard' ? new Set(pending.paths) : undefined
  for (const file of files) {
    const { status, path, original } = file
    if (moving?.has(path)) {
      // Project the whole file once, even when it has changes on both sides of the index.
      const code = status[1] === 'D' || status[0] === ' ' ? status[1] : status[0]
      if (pending?.action === 'stage') {
        groups.staged.push({ path, original, status: status === '??' ? 'A ' : code + ' ', moving: true })
      } else if (status === '??' || 'ACR'.includes(status[0])) {
        groups.untracked.push({ path, original: null, status: '??', moving: true })
        if (status[0] === 'R' && original) groups.unstaged.push({ path: original, original: null, status: ' D', moving: true })
      } else {
        groups.unstaged.push({ path, original: null, status: ' ' + code, moving: true })
      }
      continue
    }
    if (status === '??') groups.untracked.push(file)
    else if (status.includes('U') || status === 'AA' || status === 'DD') groups.conflict.push(file)
    else {
      if (status[0] !== ' ') groups.staged.push(file)
      if (status[1] !== ' ') groups.unstaged.push(file)
    }
  }
  return groups
}

type PatchRow = {
  text: string
  kind: 'add' | 'delete' | 'context' | 'hunk' | 'note'
  before?: number
  after?: number
  highlight?: [string, string, string]
}

// Only pair equal-sized runs so inserted or removed lines cannot shift the comparison.
function highlightReplacements(rows: PatchRow[]) {
  for (let i = 0; i < rows.length;) {
    if (rows[i].kind !== 'delete') { i++; continue }
    const start = i
    while (rows[i]?.kind === 'delete') i++
    const added = i
    while (rows[i]?.kind === 'add') i++
    if (added - start !== i - added) continue
    for (let j = 0; j < i - added; j++) {
      const left = rows[start + j]
      const right = rows[added + j]
      const a = [...left.text]
      const b = [...right.text]
      const length = Math.min(a.length, b.length)
      let prefix = 0
      let suffix = 0
      while (prefix < length && a[prefix] === b[prefix]) prefix++
      while (suffix < length - prefix && a.at(-1 - suffix) === b.at(-1 - suffix)) suffix++
      if (!prefix && !suffix) continue
      const split = (text: string[]): [string, string, string] => [
        text.slice(0, prefix).join(''), text.slice(prefix, text.length - suffix).join(''), text.slice(text.length - suffix).join(''),
      ]
      if (prefix + suffix < a.length) left.highlight = split(a)
      if (prefix + suffix < b.length) right.highlight = split(b)
    }
  }
}

export function parsePatch(patch: string) {
  let before = 0
  let after = 0
  let adds = 0
  let dels = 0
  const rows: PatchRow[] = []
  const lines = patch.split('\n')
  if (!lines.at(-1)) lines.pop()
  let inHunk = false
  for (const line of lines) {
    const hunk = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line)
    if (hunk) {
      before = Number(hunk[1])
      after = Number(hunk[2])
      inHunk = true
      rows.push({ kind: 'hunk', text: line })
    } else if (line.startsWith('diff --git ')) {
      inHunk = false
    } else if (inHunk && line.startsWith('+')) {
      rows.push({ kind: 'add', text: line.slice(1), after: after++ })
      adds++
    } else if (inHunk && line.startsWith('-')) {
      rows.push({ kind: 'delete', text: line.slice(1), before: before++ })
      dels++
    } else if (inHunk && line.startsWith(' ')) {
      rows.push({ kind: 'context', text: line.slice(1), before: before++, after: after++ })
    } else if (!/^(index |--- |\+\+\+ )/.test(line)) {
      rows.push({ kind: 'note', text: line.startsWith('Binary files ') ? 'Binary files differ. No text preview.' : line })
    }
  }
  highlightReplacements(rows)
  return { rows, adds, dels }
}
