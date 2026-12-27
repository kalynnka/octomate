import { create } from 'zustand'
import type { NewThreadDraft } from './console.ts'
import type { CommentNote } from '../lib/api/comments.ts'
import type { DocumentSymbol } from '../features/workbench/symbols.ts'
import { PROJECT_WORKSPACE_PREFIX, type GitDiff, type SearchMatch } from '../lib/api/workspace.ts'

export const sidebarTitles = { workspace: 'Workspace', search: 'Search', changes: 'Changes', timeline: 'Timeline' } as const
type Sidebar = keyof typeof sidebarTitles

export type Pane = 'left' | 'right'
type ActivityDiff = { scope: 'activity'; editId: string; patch: string; time: string; label: string }
export type GitSection = { scope: 'section'; group: GitDiff['scope']; volume: string; repository: string }
export interface AttachmentSource {
  name: string
  mediaType: string
  url: string
  fileId?: string
}
export type WorkbenchTab = { pane?: Pane } & (
  | { kind: 'thread'; id: string; channelId: string; threadId: string; conversationId?: string; draft?: NewThreadDraft }
  | ({ kind: 'attachment'; id: string } & AttachmentSource)
  | { kind: 'file'; id: string; threadId: string; path: string; name: string; reference?: boolean; base?: string; line?: number; match?: SearchMatch; resourcePath?: string; diff?: GitDiff | ActivityDiff | GitSection; review?: { note: CommentNote } }
)

export function tabPane(tab: WorkbenchTab): Pane {
  return tab.pane ?? (tab.kind === 'thread' ? 'left' : 'right')
}

interface FileView {
  previewFile: string | null
  activeFile: string | null
  shownFile: Record<Pane, string | null>
  split: boolean
}

const emptyFiles: FileView = { previewFile: null, activeFile: null, shownFile: { left: null, right: null }, split: false }

interface WorkbenchState extends FileView {
  tabs: WorkbenchTab[]
  previewThread: string | null
  workspaceId: string | null
  workspaceRevision: number
  parkedFiles: Record<string, FileView & { tabs: Extract<WorkbenchTab, { kind: 'file' }>[] }>
  outline: { fileId: string; symbols: DocumentSymbol[]; current?: DocumentSymbol; through?: number; jump: (symbol: DocumentSymbol) => void } | null
  ratio: number
  sidebar: Sidebar
  folder: { threadId: string; path: string } | null
  drafts: Record<string, string>
  reviews: Record<string, CommentNote[]>
  updateReview(threadId: string, remove: CommentNote[], add?: CommentNote): void
  open(tab: WorkbenchTab | null): void
  registerThread(key: string, threadId: string): void
  resumeWorkspace(): void
  move(id: string, pane: Pane, before: string | null): void
  resolveFile(id: string, path: string): void
  pin(id: string): void
  close(id: string): void
  setSplit(split: boolean): void
  setRatio(ratio: number): void
  setSidebar(sidebar: Sidebar): void
  openProject(projectId: string, volumeId: string): void
  revealFolder(threadId: string, path: string): void
  saveDraft(id: string, text: string): void
  reset(): void
}

export function threadTabId(threadId: string, conversationId?: string) {
  return conversationId ? `${threadId}/${conversationId}` : threadId
}

function switchWorkspace(state: WorkbenchState, workspaceId: string | null): WorkbenchState {
  if (state.workspaceId === workspaceId) return state
  const parkedFiles = { ...state.parkedFiles }
  const files = state.tabs.filter(tab => tab.kind === 'file')
  if (state.workspaceId && files.length) {
    const shownFile = { ...state.shownFile }
    const attachment = state.tabs.find(tab => tab.kind === 'attachment')
    if (attachment && shownFile[tabPane(attachment)] === attachment.id) {
      const pane = tabPane(attachment)
      shownFile[pane] = files.find(tab => tabPane(tab) === pane)?.id ?? null
    }
    parkedFiles[state.workspaceId] = {
      tabs: files, shownFile, split: state.split,
      activeFile: state.activeFile === attachment?.id ? shownFile.right ?? shownFile.left : state.activeFile,
      previewFile: state.previewFile === attachment?.id ? null : state.previewFile,
    }
  }
  const saved = workspaceId ? parkedFiles[workspaceId] : undefined
  if (workspaceId) delete parkedFiles[workspaceId]
  const tabs: WorkbenchTab[] = state.tabs.filter(tab => tab.kind === 'thread')
  const split = saved?.split || (state.split && tabs.some(tab => tabPane(tab) === 'right'))
  if (saved) tabs.push(...saved.tabs)
  return { ...state, ...(saved ?? emptyFiles), tabs, split, workspaceId, parkedFiles, outline: null, folder: null }
}

export const useWorkbench = create<WorkbenchState>((set) => ({
  ...emptyFiles,
  tabs: [],
  previewThread: null,
  workspaceId: null,
  workspaceRevision: 0,
  parkedFiles: {},
  outline: null,
  ratio: 50,
  sidebar: 'timeline',
  folder: null,
  drafts: {},
  reviews: {},
  updateReview: (threadId, remove, add) => set(state => {
    const current = state.reviews[threadId] ?? []
    const notes = current.filter(note => !remove.includes(note))
    if (add) notes.splice(remove.length ? current.indexOf(remove[0]) : notes.length, 0, add)
    const tabs = state.tabs.map(tab => tab.kind === 'file' && tab.threadId === threadId && tab.review && remove.includes(tab.review.note)
      ? { ...tab, review: undefined } : tab)
    return { tabs, reviews: { ...state.reviews, [threadId]: notes } }
  }),
  open: tab => set(state => {
    if (tab && tab.kind !== 'thread') {
      if (tab.kind === 'file' && tab.threadId !== state.workspaceId) return state
      const existing = state.tabs.find(item => item.id === tab.id || (tab.kind === 'file' && item.kind === 'file' && item.threadId === tab.threadId
        && !tab.diff && !item.diff && !tab.reference && (item.resourcePath ?? item.path) === tab.path))
      const pane = tabPane(existing ?? tab)
      const sidebar = tab.kind === 'attachment' || tab.match ? state.sidebar : tab.diff ? 'changes' : 'workspace'
      const keep = (item: WorkbenchTab) => item.kind === 'attachment'
        ? tab.kind !== 'attachment' && tabPane(item) !== pane
        : item.id !== state.previewFile || tabPane(item) !== pane
      return { tabs: existing ? state.tabs.map(item => {
        if (tab.kind !== 'file' || item.kind !== 'file' || item.id !== existing.id) return item
        if (tab.match) return { ...tab, id: item.id, pane: item.pane, resourcePath: tab.path }
        const next = { ...item, line: tab.line }
        delete next.match
        if (tab.review) next.review = tab.review
        else delete next.review
        return next
      })
        : [...state.tabs.filter(item => tabPane(item) === 'left' && keep(item)), tab, ...state.tabs.filter(item => tabPane(item) === 'right' && keep(item))],
        previewFile: existing ? state.previewFile : tab.id,
        shownFile: { ...state.shownFile, [pane]: existing?.id ?? tab.id },
        activeFile: existing?.id ?? tab.id, split: pane === 'right' || state.split, sidebar }
    }
    const workspace = switchWorkspace(state, tab?.threadId ?? null)
    if (!tab) return workspace
    const existing = workspace.tabs.find(item => item.id === tab.id)
    const pane = tabPane(existing ?? tab)
    const shownFile = { ...workspace.shownFile, [pane]: null }
    if (existing) return { ...workspace, shownFile, split: pane === 'right' || workspace.split }
    if (tab.draft) {
      const tabs = [...workspace.tabs]
      const right = tabs.findIndex(item => tabPane(item) === 'right')
      tabs.splice(right < 0 ? tabs.length : right, 0, tab)
      return { ...workspace, tabs, shownFile }
    }
    const drafts = { ...state.drafts }
    if (state.previewThread) delete drafts[state.previewThread]
    return {
      ...workspace,
      tabs: [tab, ...workspace.tabs.filter(item => item.id !== state.previewThread)],
      previewThread: tab.id,
      shownFile,
      drafts,
    }
  }),
  registerThread: (key, threadId) => set(state => {
    const draft = state.tabs.find(tab => tab.id === key)
    if (draft?.kind !== 'thread' || !draft.draft) return state
    const drafts = { ...state.drafts }
    delete drafts[key]
    return {
      workspaceId: state.workspaceId === key ? threadId : state.workspaceId,
      tabs: state.tabs.filter(tab => tab.id !== threadId).map(tab => tab === draft
        ? { ...draft, draft: undefined, id: threadId, threadId } : tab),
      previewThread: state.previewThread === threadId ? null : state.previewThread,
      drafts,
    }
  }),
  resumeWorkspace: () => set(state => ({ workspaceRevision: state.workspaceRevision + 1 })),
  move: (id, pane, before) => set(state => {
    const tab = state.tabs.find(item => item.id === id)
    if (!tab || before === id) return state
    const tabs = state.tabs.filter(item => item.id !== id)
    const index = tabs.findIndex(item => item.id === before && tabPane(item) === pane)
    const right = tabs.findIndex(item => tabPane(item) === 'right')
    const end = pane === 'left' && right !== -1 ? right : tabs.length
    tabs.splice(index < 0 ? end : index, 0, { ...tab, pane })
    const shownFile = { ...state.shownFile }
    if (shownFile[tabPane(tab)] === id) shownFile[tabPane(tab)] = null
    shownFile[pane] = tab.kind !== 'thread' ? id : null
    return {
      tabs, shownFile, split: pane === 'right' || (state.split && tabs.some(item => tabPane(item) === 'right')),
      activeFile: tab.kind !== 'thread' ? id : state.activeFile,
      previewFile: state.previewFile === id && tab.kind === 'file' ? null : state.previewFile,
      previewThread: state.previewThread === id ? null : state.previewThread,
    }
  }),
  resolveFile: (id, path) => set(state => {
    const current = state.tabs.find(tab => tab.id === id)
    if (current?.kind !== 'file') return state
    if (current.resourcePath === path) return state
    const existing = state.tabs.find(tab => tab.kind === 'file' && !tab.diff && tab.id !== id && tab.threadId === current.threadId
      && (tab.resourcePath ?? (!tab.reference ? tab.path : null)) === path)
    return existing ? {
      tabs: state.tabs.filter(tab => tab.id !== id).map(tab => {
        if (tab.kind !== 'file' || tab.id !== existing.id) return tab
        const next = { ...tab, line: current.line }
        delete next.match
        return next
      }),
      activeFile: state.activeFile === id ? existing.id : state.activeFile,
      shownFile: { ...state.shownFile, [tabPane(existing)]: existing.id },
      previewFile: state.previewFile === id || state.previewFile === existing.id ? null : state.previewFile,
    } : { tabs: state.tabs.map(tab => tab.id === id ? { ...tab, resourcePath: path } : tab) }
  }),
  pin: id => set(state => state.tabs.some(tab => tab.id === id && tab.kind === 'attachment') ? state : ({
    previewThread: state.previewThread === id ? null : state.previewThread,
    previewFile: state.previewFile === id ? null : state.previewFile,
  })),
  close: id => set(state => {
    const index = state.tabs.findIndex(tab => tab.id === id)
    const tabs = state.tabs.filter(tab => tab.id !== id)
    const files = tabs.filter(tab => tab.kind !== 'thread')
    const current = state.tabs[index]
    if (!current) return state
    const pane = tabPane(current)
    const siblings = files.filter(tab => tabPane(tab) === pane)
    const neighbor = siblings.find(tab => state.tabs.indexOf(tab) >= index) ?? siblings.at(-1)
    const drafts = { ...state.drafts }
    delete drafts[id]
    const reviews = { ...state.reviews }
    delete reviews[id]
    return {
      tabs,
      drafts,
      reviews,
      previewThread: state.previewThread === id ? null : state.previewThread,
      previewFile: state.previewFile === id ? null : state.previewFile,
      activeFile: state.activeFile === id ? neighbor?.id ?? files.at(-1)?.id ?? null : state.activeFile,
      shownFile: state.shownFile[pane] === id ? { ...state.shownFile, [pane]: neighbor?.id ?? null } : state.shownFile,
      split: state.split && tabs.some(tab => tabPane(tab) === 'right'),
      sidebar: current.kind === 'file' && !current.diff && !files.length && state.sidebar !== 'search' ? 'timeline' : state.sidebar,
    }
  }),
  setSplit: split => set({ split }),
  setRatio: ratio => set({ ratio: Math.min(75, Math.max(25, ratio)) }),
  setSidebar: sidebar => set({ sidebar }),
  openProject: (projectId, volumeId) => set(state => {
    const workspaceId = `${PROJECT_WORKSPACE_PREFIX}${projectId}`
    return { ...switchWorkspace(state, workspaceId), sidebar: 'workspace', folder: { threadId: workspaceId, path: `/${volumeId}` } }
  }),
  revealFolder: (threadId, path) => set(state => state.workspaceId !== threadId
    ? state : { folder: { threadId, path }, sidebar: 'workspace' }),
  saveDraft: (id, text) => set(state => ({ drafts: { ...state.drafts, [id]: text } })),
  reset: () => set(useWorkbench.getInitialState()),
}))
