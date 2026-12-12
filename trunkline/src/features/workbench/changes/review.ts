import type { GitDiff, GitFile } from '../../../lib/api/workspace.ts'

export const comparisons = {
  conflict: 'Ours → working tree',
  staged: 'HEAD → index',
  unstaged: 'Index → working tree',
  untracked: 'Empty → working tree',
} as const

type Scope = GitDiff['scope']

export function groupChanges(files: GitFile[]) {
  const groups: Record<Scope, GitFile[]> = { conflict: [], staged: [], unstaged: [], untracked: [] }
  for (const file of files) {
    const { status } = file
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
