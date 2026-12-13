import assert from 'node:assert/strict'
import { test } from 'node:test'
import { matchesReview, readReview, reviewRange, reviewTab, reviewText, type ReviewNote } from '../src/features/workbench/changes/feedback.ts'
import { groupChanges, parsePatch, recordedPatch } from '../src/features/workbench/changes/review.ts'

test('recorded creations and deletions keep literal prefixes, empty lines and line numbers', () => {
  for (const kind of ['add', 'delete'] as const) {
    const change = recordedPatch({ kind, path: 'a', diff: '+first\n\n-last\n' })
    const { rows, adds, dels } = parsePatch(change.patch)
    assert.deepEqual([adds, dels], kind === 'add' ? [3, 0] : [0, 3])
    assert.deepEqual([change.adds, change.dels], [adds, dels])
    assert.deepEqual(rows.slice(1).map(row => row.text), ['+first', '', '-last'])
    assert.equal(kind === 'add' ? rows[3].after : rows[3].before, 3)
  }
})

test('partially staged files appear twice and unmerged paths only appear as conflicts', () => {
  const files = ['MM', 'R ', ' D', '??', 'AA', 'DD', 'DU', 'UU'].map(status => ({ status, path: 'file', original: null }))
  assert.deepEqual(groupChanges(files), {
    staged: files.slice(0, 2), unstaged: [files[0], files[2]], untracked: [files[3]], conflict: files.slice(4),
  })
})

test('pending moves combine partial changes and leave the confirmed Git status intact', () => {
  const files = [
    { path: 'main.ts', status: 'MM', original: null },
    { path: 'new.ts', status: '??', original: null },
    { path: 'after.ts', status: 'R ', original: 'before.ts' },
  ]
  const stage = groupChanges(files, { repository: '.', action: 'stage', scope: 'unstaged', paths: ['main.ts'] })
  assert.equal(stage.unstaged.length, 0)
  assert.deepEqual(stage.staged, [{ ...files[0], status: 'M ', moving: true }, files[2]])
  const unstage = groupChanges(files, { repository: '.', action: 'unstage', scope: 'staged', paths: ['main.ts', 'after.ts'] })
  assert.deepEqual(unstage.unstaged.map(file => file.path), ['main.ts', 'before.ts'])
  assert.deepEqual(unstage.untracked.map(file => file.path), ['new.ts', 'after.ts'])
  assert.deepEqual(groupChanges(files).unstaged, [{ path: 'main.ts', status: 'MM', original: null }])
})

test('diff gutters reset for each hunk and only count lines inside the patch', () => {
  const patch = ['diff --git a/f b/f', '--- a/f', '+++ b/f', '@@ -1,2 +1,2 @@', ' same', '--- old', '+++ new',
    '@@ -10,0 +11 @@', '+', '\\ No newline at end of file', ''].join('\n')
  const { rows, adds, dels } = parsePatch(patch)
  assert.equal(adds, 2)
  assert.equal(dels, 1)
  assert.deepEqual(rows[1], { kind: 'context', text: 'same', before: 1, after: 1 })
  assert.deepEqual(rows[2], { kind: 'delete', text: '-- old', before: 2 })
  assert.deepEqual(rows[3], { kind: 'add', text: '++ new', after: 2 })
  assert.deepEqual(rows[5], { kind: 'add', text: '', after: 11 })
  assert.equal(rows[6].kind, 'note')
})

test('inline replacements preserve Unicode and skip unpaired runs', () => {
  const { rows } = parsePatch('@@ -1,5 +1,4 @@\n-status 😁!\n-ab\n+status 😎!\n+a+b\n same\n-one\n-two\n+three\n')
  assert.deepEqual(rows[1].highlight, ['status ', '😁', '!'])
  assert.deepEqual(rows[3].highlight, ['status ', '😎', '!'])
  assert.deepEqual(rows[4].highlight, ['a', '+', 'b'])
  assert.equal(rows[2].highlight, undefined)
  assert.equal(rows[8].highlight, undefined)
})

test('binary and rename metadata are preserved without inventing text changes', () => {
  const { rows, adds, dels } = parsePatch('diff --git a/a b/b\nrename from a\nrename to b\nBinary files a/a and b/b differ\n')
  assert.deepEqual(rows.map(row => row.text), ['rename from a', 'rename to b', 'Binary files differ. No text preview.'])
  assert.equal(adds + dels, 0)
})

test('feedback preserves literal code, paths and multiline comments through chat text', () => {
  const line = ['<tag>', '', '```']
  const range = reviewRange('file', 3, 1, (_, n) => line[n - 1])
  const note: ReviewNote = { source: 'file', path: '/volume/a b.ts', revision: '1/2/3', range, comment: '💬\n\nAnother line' }
  assert.equal(range?.excerpt, line.join('\n'))
  for (const instructions of ['', 'Next\n\nthing']) {
    assert.deepEqual(readReview(reviewText([note], instructions)), { notes: [note], instructions })
  }
  assert.equal(readReview('Code review\nnot a serialized review'), null)
  assert.equal(readReview('Code review\n[{"source":"file"}]'), null)
  assert.equal(readReview(reviewText([{ ...note, range: { side: 'old', start: 1, end: 1, excerpt: '' } }], '')), null)
  assert.equal(matchesReview(note, note, (_, n) => line[n - 1]), true)
  assert.equal(matchesReview(note, { ...note, revision: 'updated' }, (_, n) => line[n - 1]), false)
  assert.equal(matchesReview(note, note, () => 'changed'), false)
})

test('deleted lines stay on the old side and a range cannot bridge a missing hunk', () => {
  const git = { volume: 'vol', repository: 'repo', path: 'after', original: 'before', scope: 'staged' } as const
  const old = new Map([[1, 'old'], [3, 'end']])
  const range = reviewRange('old', 1, 1, (_, n) => old.get(n))
  const note: ReviewNote = { source: 'git', path: '/vol/repo/after', revision: 'a..b', git, context: 20, range, comment: 'restore' }
  assert.equal(reviewRange('old', 1, 3, (_, n) => old.get(n)), undefined)
  assert.deepEqual(readReview(reviewText([note], ''))?.notes, [note])
  assert.equal(matchesReview(note, note, (side, n) => side === 'old' ? old.get(n) : 'new'), true)
  assert.equal(matchesReview(note, { ...note, git: { ...git, scope: 'unstaged' } }, () => 'old'), false)
  assert.deepEqual(reviewTab('thread', note, [])?.diff, git)
  assert.equal(reviewTab('thread', { source: 'agent', revision: 'missing', path: 'after', time: '12:00', comment: '' }, []), undefined)
})
