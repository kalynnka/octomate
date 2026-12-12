import assert from 'node:assert/strict'
import { test } from 'node:test'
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
