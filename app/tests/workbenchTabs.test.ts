import assert from 'node:assert/strict'
import { beforeEach, test } from 'node:test'
import { threadTabId, useWorkbench } from '../src/state/workbench.ts'

beforeEach(() => useWorkbench.setState({ ...useWorkbench.getInitialState(), workspaceId: 'thread' }))

test('attachments use a temporary preview without disturbing pinned files or the sidebar', () => {
  const workbench = useWorkbench.getState()
  const file = { kind: 'file', id: 'file', threadId: 'thread', name: 'notes.txt', path: '/notes.txt' } as const
  workbench.open(file)
  workbench.pin(file.id)
  workbench.setSidebar('changes')
  const first = { kind: 'attachment', id: 'attachment:a', name: file.name, url: 'a', mediaType: 'text/plain' } as const
  workbench.open(first)
  workbench.pin(first.id)
  workbench.open(first)
  assert.equal(useWorkbench.getState().previewFile, first.id)
  const second = { ...first, id: 'attachment:b', url: 'b' }
  workbench.open(second)
  assert.deepEqual(useWorkbench.getState().tabs, [second, file])
  assert.equal(useWorkbench.getState().sidebar, 'changes')
  workbench.close(second.id)
  assert.equal(useWorkbench.getState().shownFile.right, file.id)
  assert.equal(useWorkbench.getState().sidebar, 'changes')
})

test('revealing a folder preserves the current preview tab and pane layout', () => {
  const workbench = useWorkbench.getState()
  const file = { kind: 'file', id: 'file', threadId: 'thread', path: '/volume/file', name: 'file' } as const
  workbench.open(file)
  workbench.setSplit(false)
  workbench.setSidebar('timeline')
  workbench.revealFolder('thread', '/volume/src')
  const state = useWorkbench.getState()
  assert.deepEqual(state.tabs, [file])
  assert.equal(state.previewFile, file.id)
  assert.equal(state.activeFile, file.id)
  assert.equal(state.split, false)
  assert.equal(state.sidebar, 'workspace')
  assert.deepEqual(state.folder, { threadId: 'thread', path: '/volume/src' })
  workbench.reset()
  assert.equal(useWorkbench.getState().folder, null)
})

test('resolved message references and tree selections reuse the same file tab and update its line', () => {
  const workbench = useWorkbench.getState()
  const tree = { kind: 'file', id: 'tree', threadId: 'thread', path: '/volume/src/main.ts', name: 'main.ts' } as const
  workbench.open(tree)
  workbench.pin(tree.id)
  workbench.open({ ...tree, id: 'reference', path: '/volumes/project/src/main.ts', reference: true, line: 80 })
  workbench.resolveFile('reference', tree.path)
  assert.equal(useWorkbench.getState().activeFile, 'tree')
  assert.equal(useWorkbench.getState().previewFile, null)
  assert.deepEqual(useWorkbench.getState().tabs, [{ ...tree, line: 80 }])
  workbench.open(tree)
  assert.equal(useWorkbench.getState().tabs.length, 1)
  assert.deepEqual(useWorkbench.getState().tabs, [{ ...tree, line: undefined }])
})

test('search reuses a pinned reference and clears its match on ordinary navigation', () => {
  const workbench = useWorkbench.getState()
  const file = { kind: 'file', id: 'file', threadId: 'thread', path: '/volume/src/main.ts', name: 'main.ts' } as const
  const match = { resource: { scheme: 'vscode-remote', authority: 'octomate', path: file.path },
    line: 5, start: 2, end: 5, preview: '  map', preview_start: 0 } as const
  workbench.open({ ...file, id: 'link', path: 'src/main.ts', reference: true, line: 2 })
  workbench.resolveFile('link', file.path)
  workbench.pin('link')
  workbench.setSidebar('search')
  workbench.open({ ...file, match })
  assert.equal(useWorkbench.getState().activeFile, 'link')
  assert.equal(useWorkbench.getState().previewFile, null)
  assert.equal(useWorkbench.getState().sidebar, 'search')
  assert.equal(useWorkbench.getState().tabs.length, 1)
  workbench.open(file)
  assert.equal('match' in useWorkbench.getState().tabs[0], false)
  assert.equal(useWorkbench.getState().sidebar, 'workspace')
  workbench.setSidebar('search')
  workbench.open({ ...file, match })
  workbench.close('link')
  assert.equal(useWorkbench.getState().sidebar, 'search')
})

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

test('thread previews replace each other while pinned threads share the tab bar and files stay with their owner', () => {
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
  workbench.open(first)
  workbench.open(file)
  workbench.pin(file.id)
  workbench.open(third)
  assert.deepEqual(useWorkbench.getState().tabs, [third, second])
  assert.equal(useWorkbench.getState().previewThread, third.id)
  assert.equal(useWorkbench.getState().activeFile, null)
  workbench.open(second)
  assert.deepEqual(useWorkbench.getState().tabs, [third, second])
  assert.equal(useWorkbench.getState().previewThread, third.id)
  workbench.pin(third.id)
  workbench.open(first)
  assert.deepEqual(useWorkbench.getState().tabs, [first, third, second, file])
  assert.equal(useWorkbench.getState().activeFile, file.id)
  assert.equal(useWorkbench.getState().previewFile, null)
  workbench.open(second)
  workbench.close(first.id)
  assert.equal(useWorkbench.getState().previewThread, null)
  assert.deepEqual(useWorkbench.getState().tabs, [third, second])
})

test('same-path files restore independent previews, active tabs and split visibility across thread switches', () => {
  const workbench = useWorkbench.getState()
  const a = { kind: 'thread', id: 'a', threadId: 'a', channelId: 'trunkline' } as const
  const b = { ...a, id: 'b', threadId: 'b' }
  const file = { kind: 'file', id: 'a:main', threadId: 'a', path: '/main.ts', name: 'main.ts' } as const
  const other = { ...file, id: 'b:main', threadId: 'b' }
  workbench.open(a)
  workbench.pin(a.id)
  workbench.open(file)
  workbench.pin(file.id)
  workbench.open({ ...file, id: 'a:test', path: '/test.ts', name: 'test.ts' })
  workbench.open(file)
  workbench.setSplit(false)
  workbench.open(b)
  assert.deepEqual(useWorkbench.getState().shownFile, { left: null, right: null })
  assert.equal(useWorkbench.getState().previewFile, null)
  workbench.open(other)
  workbench.open(file)
  workbench.revealFolder('a', '/src')
  assert.deepEqual(useWorkbench.getState().tabs, [b, a, other])
  assert.equal(useWorkbench.getState().folder, null)
  workbench.open(a)
  const restored = useWorkbench.getState()
  assert.deepEqual(restored.tabs.map(tab => tab.id), ['b', 'a', 'a:test', 'a:main'])
  assert.equal(restored.activeFile, file.id)
  assert.equal(restored.previewFile, 'a:test')
  assert.equal(restored.shownFile.right, file.id)
  assert.equal(restored.split, false)
  workbench.open(b)
  assert.equal(useWorkbench.getState().shownFile.right, other.id)
  assert.equal(useWorkbench.getState().previewFile, other.id)
  assert.equal(useWorkbench.getState().split, true)
  workbench.close(other.id)
  workbench.open(a)
  workbench.open(b)
  assert.deepEqual(useWorkbench.getState().tabs, [b, a])
  assert.equal(useWorkbench.getState().split, false)
  workbench.reset()
  workbench.open(a)
  assert.deepEqual(useWorkbench.getState().tabs, [a])
})

test('nested conversations share workspace tabs and temporary attachment previews expire on a thread switch', () => {
  const workbench = useWorkbench.getState()
  const parent = { kind: 'thread', id: 'a', threadId: 'a', channelId: 'trunkline' } as const
  const child = { ...parent, id: threadTabId('a', 'child'), conversationId: 'child' }
  const file = { kind: 'file', id: 'a:file', threadId: 'a', path: '/a', name: 'a' } as const
  workbench.open(parent)
  workbench.open(file)
  workbench.open(child)
  assert.equal(useWorkbench.getState().shownFile.right, file.id)
  workbench.pin(file.id)
  workbench.open({ kind: 'attachment', id: 'attachment', url: 'blob:draft', name: 'notes', mediaType: 'text/plain' })
  workbench.open({ ...parent, id: 'b', threadId: 'b' })
  assert.equal(useWorkbench.getState().split, false)
  workbench.open(parent)
  assert.deepEqual(useWorkbench.getState().tabs, [parent, file])
  assert.equal(useWorkbench.getState().previewFile, null)
  assert.equal(useWorkbench.getState().shownFile.right, file.id)
})

test('closing an active file selects its neighbor and closes the last file pane', () => {
  const workbench = useWorkbench.getState()
  for (const path of ['/one/README.md', '/two/README.md', '/three/README.md']) {
    workbench.open({ kind: 'file', id: path, threadId: 'thread', path, name: 'README.md' })
    workbench.pin(path)
  }
  workbench.open({ kind: 'file', id: '/two/README.md', threadId: 'thread', path: '/two/README.md', name: 'README.md' })
  workbench.close('/two/README.md')
  assert.equal(useWorkbench.getState().sidebar, 'workspace')
  assert.equal(useWorkbench.getState().activeFile, '/one/README.md')
  workbench.close('/three/README.md')
  assert.equal(useWorkbench.getState().activeFile, '/one/README.md')
  workbench.close('/one/README.md')
  assert.equal(useWorkbench.getState().activeFile, null)
  assert.equal(useWorkbench.getState().split, false)
  assert.equal(useWorkbench.getState().sidebar, 'timeline')
})

test('hiding a file pane keeps its tabs, while signing out clears all workbench state', () => {
  const workbench = useWorkbench.getState()
  workbench.open({ kind: 'file', id: 'file', threadId: 'thread', path: '/volume/file', name: 'file' })
  workbench.saveDraft('thread', 'Private draft')
  workbench.setSidebar('workspace')
  workbench.setSplit(false)
  assert.equal(useWorkbench.getState().activeFile, 'file')
  assert.equal(useWorkbench.getState().tabs.length, 1)
  assert.equal(useWorkbench.getState().sidebar, 'workspace')
  workbench.setSidebar('timeline')
  workbench.open({ kind: 'file', id: 'file', threadId: 'thread', path: '/volume/file', name: 'file' })
  assert.equal(useWorkbench.getState().sidebar, 'workspace')
  workbench.reset()
  assert.deepEqual(useWorkbench.getState().tabs, [])
  assert.deepEqual(useWorkbench.getState().drafts, {})
  assert.equal(useWorkbench.getState().activeFile, null)
  assert.equal(useWorkbench.getState().previewThread, null)
  assert.equal(useWorkbench.getState().previewFile, null)
  assert.equal(useWorkbench.getState().sidebar, 'timeline')
})

test('file previews replace only the first file tab and keep pinned files and thread previews', () => {
  const workbench = useWorkbench.getState()
  const thread = { kind: 'thread', id: 'thread', threadId: 'thread', channelId: 'trunkline' } as const
  const first = { kind: 'file', id: 'first', threadId: 'thread', path: '/first.ts', name: 'first.ts' } as const
  const second = { ...first, id: 'second', path: '/second.ts', name: 'second.ts' }
  const third = { ...first, id: 'third', path: '/third.ts', name: 'third.ts' }
  workbench.open(thread)
  workbench.open(first)
  workbench.open(second)
  assert.deepEqual(useWorkbench.getState().tabs, [thread, second])
  assert.equal(useWorkbench.getState().previewFile, second.id)
  workbench.pin(second.id)
  workbench.open(first)
  workbench.open(second)
  assert.equal(useWorkbench.getState().previewFile, first.id)
  workbench.open(third)
  assert.deepEqual(useWorkbench.getState().tabs, [thread, third, { ...second, line: undefined }])
  assert.equal(useWorkbench.getState().previewThread, thread.id)
  assert.equal(useWorkbench.getState().previewFile, third.id)
  workbench.close(third.id)
  assert.equal(useWorkbench.getState().previewFile, null)
  assert.equal(useWorkbench.getState().activeFile, second.id)
})

test('breadcrumb navigation replaces previews in the originating pane and preserves the other pane', () => {
  const workbench = useWorkbench.getState()
  const file = { kind: 'file', id: 'a', threadId: 'thread', path: '/volume/a', name: 'a' } as const
  workbench.open(file)
  workbench.open({ ...file, pane: 'left', id: 'b', path: '/volume/b', name: 'b' })
  workbench.open({ ...file, pane: 'left', id: 'c', path: '/volume/c', name: 'c' })
  assert.deepEqual(useWorkbench.getState().tabs.map(tab => tab.id), ['c', 'a'])
  assert.deepEqual(useWorkbench.getState().shownFile, { left: 'c', right: 'a' })
})

test('moving a preview pins it and closing it preserves the other pane', () => {
  const workbench = useWorkbench.getState()
  const thread = { kind: 'thread', id: 'thread', threadId: 'thread', channelId: 'trunkline' } as const
  const file = { kind: 'file', id: 'a', threadId: 'thread', path: '/a', name: 'a' } as const
  workbench.open(thread)
  workbench.open(file)
  workbench.move('a', 'left', thread.id)
  assert.equal(useWorkbench.getState().previewFile, null)
  assert.equal(useWorkbench.getState().split, false)
  workbench.open({ ...file, id: 'b', path: '/b', name: 'b' })
  assert.deepEqual(useWorkbench.getState().shownFile, { left: 'a', right: 'b' })
  workbench.move(thread.id, 'right', 'b')
  assert.equal(useWorkbench.getState().previewThread, null)
  assert.deepEqual(useWorkbench.getState().tabs.map(tab => tab.id), ['a', 'thread', 'b'])
  workbench.close('b')
  assert.deepEqual(useWorkbench.getState().shownFile, { left: 'a', right: null })
  assert.equal(useWorkbench.getState().split, true)
  workbench.move(thread.id, 'left', null)
  assert.equal(useWorkbench.getState().split, false)
  assert.equal(useWorkbench.getState().shownFile.left, null)
  workbench.open({ ...file, id: 'c', path: '/c', name: 'c' })
  workbench.setSplit(false)
  workbench.move(thread.id, 'left', 'a')
  assert.equal(useWorkbench.getState().split, false)
})

test('working files and their pinned Git comparisons stay distinct when resolving chat links', () => {
  const workbench = useWorkbench.getState()
  const file = { kind: 'file', id: 'working', threadId: 'thread', path: '/volume/main.ts', name: 'main.ts' } as const
  const diff = { volume: 'volume', repository: '.', path: file.name, original: null, scope: 'staged' } as const
  workbench.open({ ...file, id: 'staged', diff })
  workbench.pin('staged')
  workbench.open({ ...file, id: 'unstaged', diff: { ...diff, scope: 'unstaged' } })
  assert.equal(useWorkbench.getState().sidebar, 'changes')
  workbench.pin('unstaged')
  workbench.open(file)
  workbench.pin(file.id)
  workbench.open({ ...file, id: 'reference', reference: true, path: 'main.ts', line: 10 })
  workbench.resolveFile('reference', file.path)
  assert.equal(useWorkbench.getState().activeFile, file.id)
  assert.deepEqual(useWorkbench.getState().tabs.map(tab => tab.id), ['working', 'unstaged', 'staged'])
  assert.equal(useWorkbench.getState().sidebar, 'workspace')
})

test('review drafts stay with their thread and only submitted notes clear on acceptance', () => {
  const workbench = useWorkbench.getState()
  const note = { source: 'file', path: '/vol/notes', revision: '1', comment: 'change this' } as const
  workbench.open({ kind: 'thread', channelId: 'trunkline', threadId: 'a', id: 'a' })
  workbench.pin('a')
  workbench.updateReview('a', [], note)
  const pending = useWorkbench.getState().reviews.a
  workbench.open({ kind: 'thread', channelId: 'trunkline', threadId: 'b', id: 'b' })
  assert.equal(useWorkbench.getState().reviews.b, undefined)
  const edited = { ...note, comment: 'edited' }
  workbench.updateReview('a', pending, edited)
  workbench.updateReview('a', pending)
  assert.deepEqual(useWorkbench.getState().reviews.a, [edited])
  workbench.close('a')
  assert.equal(useWorkbench.getState().reviews.a, undefined)
})
