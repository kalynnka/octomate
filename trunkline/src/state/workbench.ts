import { create } from 'zustand'

export type WorkbenchTab =
  | { kind: 'thread'; id: string; channelId: string; threadId: string; conversationId?: string }
  | { kind: 'file'; id: string; threadId: string; path: string; name: string; reference?: boolean; base?: string; line?: number; resourcePath?: string }

interface WorkbenchState {
  tabs: WorkbenchTab[]
  previewThread: string | null
  previewFile: string | null
  activeFile: string | null
  split: boolean
  ratio: number
  sidebar: 'workspace' | 'timeline'
  folder: { threadId: string; path: string } | null
  drafts: Record<string, string>
  open(tab: WorkbenchTab): void
  resolveFile(id: string, path: string): void
  pin(id: string): void
  close(id: string): void
  setSplit(split: boolean): void
  setRatio(ratio: number): void
  setSidebar(sidebar: 'workspace' | 'timeline'): void
  revealFolder(threadId: string, path: string): void
  saveDraft(id: string, text: string): void
  reset(): void
}

export function threadTabId(threadId: string, conversationId?: string) {
  return conversationId ? `${threadId}/${conversationId}` : threadId
}

export const useWorkbench = create<WorkbenchState>((set) => ({
  tabs: [],
  previewThread: null,
  previewFile: null,
  activeFile: null,
  split: false,
  ratio: 50,
  sidebar: 'timeline',
  folder: null,
  drafts: {},
  open: tab => set(state => {
    if (tab.kind === 'file') {
      const existing = state.tabs.find(item => item.id === tab.id || (item.kind === 'file' && item.threadId === tab.threadId
        && !tab.reference && (item.resourcePath ?? item.path) === tab.path))
      return { tabs: existing ? state.tabs.map(item => item.id === existing.id ? { ...item, line: tab.line } : item)
        : [...state.tabs.filter(item => item.kind === 'thread'), tab, ...state.tabs.filter(item => item.kind === 'file' && item.id !== state.previewFile)],
        previewFile: existing ? state.previewFile : tab.id,
        activeFile: existing?.id ?? tab.id, split: true, sidebar: 'workspace' }
    }
    if (state.tabs.some(item => item.id === tab.id)) return state
    const drafts = { ...state.drafts }
    if (state.previewThread) delete drafts[state.previewThread]
    return {
      tabs: [tab, ...state.tabs.filter(item => item.id !== state.previewThread)],
      previewThread: tab.id,
      drafts,
    }
  }),
  resolveFile: (id, path) => set(state => {
    const current = state.tabs.find(tab => tab.id === id)
    if (current?.kind !== 'file') return state
    const existing = state.tabs.find(tab => tab.kind === 'file' && tab.id !== id && tab.threadId === current.threadId
      && (tab.resourcePath ?? (!tab.reference ? tab.path : null)) === path)
    return existing ? {
      tabs: state.tabs.filter(tab => tab.id !== id).map(tab => tab.id === existing.id ? { ...tab, line: current.line } : tab),
      activeFile: state.activeFile === id ? existing.id : state.activeFile,
      previewFile: state.previewFile === id || state.previewFile === existing.id ? null : state.previewFile,
    } : { tabs: state.tabs.map(tab => tab.id === id ? { ...tab, resourcePath: path } : tab) }
  }),
  pin: id => set(state => ({
    previewThread: state.previewThread === id ? null : state.previewThread,
    previewFile: state.previewFile === id ? null : state.previewFile,
  })),
  close: id => set(state => {
    const index = state.tabs.findIndex(tab => tab.id === id)
    const tabs = state.tabs.filter(tab => tab.id !== id)
    const files = tabs.filter(tab => tab.kind === 'file')
    const drafts = { ...state.drafts }
    delete drafts[id]
    return {
      tabs,
      drafts,
      previewThread: state.previewThread === id ? null : state.previewThread,
      previewFile: state.previewFile === id ? null : state.previewFile,
      activeFile: state.activeFile === id
        ? files.find(tab => state.tabs.indexOf(tab) >= index)?.id ?? files.at(-1)?.id ?? null
        : state.activeFile,
      split: state.tabs[index]?.kind === 'file' && !files.length ? false : state.split,
      sidebar: state.tabs[index]?.kind === 'file' && !files.length ? 'timeline' : state.sidebar,
    }
  }),
  setSplit: split => set({ split }),
  setRatio: ratio => set({ ratio: Math.min(75, Math.max(25, ratio)) }),
  setSidebar: sidebar => set({ sidebar }),
  revealFolder: (threadId, path) => set({ folder: { threadId, path }, sidebar: 'workspace' }),
  saveDraft: (id, text) => set(state => ({ drafts: { ...state.drafts, [id]: text } })),
  reset: () => set({ tabs: [], previewThread: null, previewFile: null, activeFile: null, split: false, ratio: 50, sidebar: 'timeline', folder: null, drafts: {} }),
}))
