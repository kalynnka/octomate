import assert from 'node:assert/strict'
import { beforeEach, test } from 'node:test'
import { threadTabId, useWorkbench } from '../src/state/workbench.ts'

beforeEach(() => useWorkbench.getState().reset())

test('parent and child tabs keep distinct identities and drafts', () => {
  const workbench = useWorkbench.getState()
  const parent = { kind: 'thread', id: threadTabId('parent'), threadId: 'parent', channelId: 'trunkline' } as const
  const child = { ...parent, id: threadTabId('parent', 'child'), conversationId: 'child' }
  workbench.open(parent)
  workbench.pin(parent.id)
  workbench.open(child)
  workbench.open(parent)
  workbench.saveDraft(parent.id, 'Parent draft')
  workbench.saveDraft(child.id, 'Child draft')
  workbench.close(child.id)
  assert.deepEqual(useWorkbench.getState().tabs, [parent])
  assert.deepEqual(useWorkbench.getState().drafts, { parent: 'Parent draft' })
})

test('new previews replace the first tab while pinned threads and files stay open', () => {
  const workbench = useWorkbench.getState()
  const first = { kind: 'thread', id: 'first', threadId: 'first', channelId: 'trunkline' } as const
  const second = { ...first, id: 'second', threadId: 'second' }
  const third = { ...first, id: 'third', threadId: 'third' }
  const file = { kind: 'file', id: 'file', threadId: 'first', path: '/README.md', name: 'README.md' } as const
  workbench.open(first)
  workbench.saveDraft(first.id, '')
  workbench.open(second)
  assert.deepEqual(useWorkbench.getState().tabs, [second])
  assert.deepEqual(useWorkbench.getState().drafts, {})
  workbench.pin(second.id)
  workbench.open(file)
  workbench.open(first)
  workbench.open(third)
  assert.deepEqual(useWorkbench.getState().tabs, [third, second, file])
  assert.equal(useWorkbench.getState().previewThread, third.id)
  assert.equal(useWorkbench.getState().activeFile, file.id)
  workbench.open(second)
  assert.deepEqual(useWorkbench.getState().tabs, [third, second, file])
  assert.equal(useWorkbench.getState().previewThread, third.id)
  workbench.pin(third.id)
  workbench.open(first)
  assert.deepEqual(useWorkbench.getState().tabs, [first, third, second, file])
  workbench.close(first.id)
  assert.equal(useWorkbench.getState().previewThread, null)
  assert.deepEqual(useWorkbench.getState().tabs, [third, second, file])
})

test('closing an active file selects its neighbor and closes the last file pane', () => {
  const workbench = useWorkbench.getState()
  for (const path of ['/one/README.md', '/two/README.md', '/three/README.md']) {
    workbench.open({ kind: 'file', id: path, threadId: 'thread', path, name: 'README.md' })
  }
  workbench.open({ kind: 'file', id: '/two/README.md', threadId: 'thread', path: '/two/README.md', name: 'README.md' })
  workbench.close('/two/README.md')
  assert.equal(useWorkbench.getState().activeFile, '/three/README.md')
  workbench.close('/three/README.md')
  assert.equal(useWorkbench.getState().activeFile, '/one/README.md')
  workbench.close('/one/README.md')
  assert.equal(useWorkbench.getState().activeFile, null)
  assert.equal(useWorkbench.getState().split, false)
})

test('hiding a file pane keeps its tabs, while signing out clears all workbench state', () => {
  const workbench = useWorkbench.getState()
  workbench.open({ kind: 'file', id: 'file', threadId: 'thread', path: '/volume/file', name: 'file' })
  workbench.saveDraft('thread', 'Private draft')
  workbench.setSidebar('workspace')
  workbench.setSplit(false)
  assert.equal(useWorkbench.getState().activeFile, 'file')
  assert.equal(useWorkbench.getState().tabs.length, 1)
  workbench.reset()
  assert.deepEqual(useWorkbench.getState().tabs, [])
  assert.deepEqual(useWorkbench.getState().drafts, {})
  assert.equal(useWorkbench.getState().activeFile, null)
  assert.equal(useWorkbench.getState().previewThread, null)
  assert.equal(useWorkbench.getState().sidebar, 'timeline')
})
