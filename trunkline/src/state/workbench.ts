import { create } from 'zustand'

export type WorkbenchTab =
  | { kind: 'thread'; id: string; channelId: string; threadId: string; conversationId?: string }
  | { kind: 'file'; id: string; threadId: string; path: string; name: string }

interface WorkbenchState {
  tabs: WorkbenchTab[]
  previewThread: string | null
  activeFile: string | null
  split: boolean
  ratio: number
  sidebar: 'workspace' | 'timeline'
  drafts: Record<string, string>
  open(tab: WorkbenchTab): void
  pin(id: string): void
  close(id: string): void
  setSplit(split: boolean): void
  setRatio(ratio: number): void
  setSidebar(sidebar: 'workspace' | 'timeline'): void
  saveDraft(id: string, text: string): void
  reset(): void
}

export function threadTabId(threadId: string, conversationId?: string) {
  return conversationId ? `${threadId}/${conversationId}` : threadId
}

export const useWorkbench = create<WorkbenchState>((set) => ({
  tabs: [],
  previewThread: null,
  activeFile: null,
  split: false,
  ratio: 50,
  sidebar: 'timeline',
  drafts: {},
  open: tab => set(state => {
    const exists = state.tabs.some(item => item.id === tab.id)
    if (tab.kind === 'file') return {
      tabs: exists ? state.tabs : [...state.tabs, tab], activeFile: tab.id, split: true,
    }
    if (exists) return state
    const drafts = { ...state.drafts }
    if (state.previewThread) delete drafts[state.previewThread]
    return {
      tabs: [tab, ...state.tabs.filter(item => item.id !== state.previewThread)],
      previewThread: tab.id,
      drafts,
    }
  }),
  pin: id => set(state => state.previewThread === id ? { previewThread: null } : state),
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
      activeFile: state.activeFile === id
        ? files.find(tab => state.tabs.indexOf(tab) >= index)?.id ?? files.at(-1)?.id ?? null
        : state.activeFile,
      split: state.tabs[index]?.kind === 'file' && !files.length ? false : state.split,
    }
  }),
  setSplit: split => set({ split }),
  setRatio: ratio => set({ ratio: Math.min(75, Math.max(25, ratio)) }),
  setSidebar: sidebar => set({ sidebar }),
  saveDraft: (id, text) => set(state => ({ drafts: { ...state.drafts, [id]: text } })),
  reset: () => set({ tabs: [], previewThread: null, activeFile: null, split: false, ratio: 50, sidebar: 'timeline', drafts: {} }),
}))
