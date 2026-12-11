import { useRef, type CSSProperties, type ReactNode } from 'react'
import { Icon } from '@/components/Icon'
import { ellipsis } from '@/components/text'
import { useNestedSessions, useThreadSummary } from '@/lib/api/hooks'
import { useThreadActivity } from '@/state/activity'
import { useConsole } from '@/state/console'
import { threadTabId, useWorkbench, type WorkbenchTab } from '@/state/workbench'
import { WorkspaceFile } from './WorkspaceFile'
import { useFileChanges } from './fileChanges'
import './workbench.css'

function ThreadTab({ tab, active, onClose }: {
  tab: Extract<WorkbenchTab, { kind: 'thread' }>
  active: boolean
  onClose: () => void
}) {
  const thread = useThreadSummary(tab.threadId)
  const activity = useThreadActivity(tab.threadId, tab.channelId === 'trunkline' ? thread?.key : undefined)
  const liveRunning = useConsole(s => s.selThreadId === tab.threadId && s.running)
  const threadRunning = Boolean(activity) || liveRunning
  const { data: nested } = useNestedSessions(tab.threadId, Boolean(tab.conversationId), threadRunning)
  const running = threadRunning && (!tab.conversationId || nested.some(session => session.id === tab.conversationId && session.running))
  const preview = useWorkbench(s => s.previewThread === tab.id)
  const title = tab.conversationId ? `Subagent ${tab.conversationId.slice(-6)}` : thread?.title || 'Untitled thread'
  const name = `${thread?.key || thread?.tag || tab.threadId} · ${title}`
  return <div className="trk-workbench-tab" data-active={active || undefined} data-preview={preview || undefined} data-running={running || undefined}>
    <button type="button" role="tab" aria-selected={active} aria-controls="trk-thread-pane"
      aria-description={preview ? 'Preview thread. Double-click to keep open.' : undefined}
      tabIndex={active ? 0 : -1} title={name}
      onDoubleClick={() => useWorkbench.getState().pin(tab.id)}
      onClick={() => { if (!active) void useConsole.getState().actions.selectThread(tab.channelId, tab.threadId, 'down', tab.conversationId) }}>
      <span className="trk-workbench-tab-dot" role="img" aria-label={running ? 'Running' : 'Idle'} title={running ? 'Running' : 'Idle'} />
      <span style={ellipsis}>{thread?.tag ? `${thread.tag} · ${title}` : title}</span>
    </button>
    <button type="button" className="trk-workbench-tab-close" aria-label={`Close ${title}`} onClick={onClose}>
      <Icon name="close" size={10} />
    </button>
  </div>
}

export function Workbench({ children }: { children: ReactNode }) {
  const threadId = useConsole(s => s.selThreadId)
  const conversationId = useConsole(s => s.selConversationId)
  const newThread = useConsole(s => s.ntOn)
  const tabs = useWorkbench(s => s.tabs)
  const watchErrors = useFileChanges(tabs)
  const split = useWorkbench(s => s.split)
  const ratio = useWorkbench(s => s.ratio)
  const activeFile = useWorkbench(s => s.activeFile)
  const previewFile = useWorkbench(s => s.previewFile)
  const { open, close, setSplit, setRatio } = useWorkbench.getState()
  const container = useRef<HTMLDivElement>(null)
  const selected = threadTabId(threadId, conversationId)
  const threads = tabs.filter(tab => tab.kind === 'thread')
  const showThreadTabs = threads.length > 0 || newThread
  const files = tabs.filter(tab => tab.kind === 'file')
  const file = files.find(tab => tab.id === activeFile)

  const closeThread = async (id: string) => {
    if (id === selected && !newThread) {
      const index = threads.findIndex(tab => tab.id === id)
      const next = threads[index + 1] ?? threads[index - 1]
      if (next) await useConsole.getState().actions.selectThread(next.channelId, next.threadId, 'down', next.conversationId)
      else useConsole.getState().actions.startNewThread()
    }
    close(id)
  }

  return <div ref={container} className="trk-workbench-panes" data-split={split || undefined}
    style={{ '--workbench-ratio': `${ratio}%` } as CSSProperties}>
    <section className="trk-workbench-thread">
      {showThreadTabs && <div className="trk-workbench-tabbar">
        <div className="trk-workbench-tablist trk-quiet-scroll" role="tablist" aria-label="Thread tabs"
          onKeyDown={event => {
            const buttons = [...event.currentTarget.querySelectorAll<HTMLButtonElement>('[role="tab"]')]
            const index = buttons.indexOf(document.activeElement as HTMLButtonElement)
            if (index < 0) return
            const next = event.key === 'ArrowRight' ? (index + 1) % buttons.length
              : event.key === 'ArrowLeft' ? (index + buttons.length - 1) % buttons.length
                : event.key === 'Home' ? 0 : event.key === 'End' ? buttons.length - 1 : -1
            if (next < 0) return
            event.preventDefault()
            buttons[next].focus()
            buttons[next].click()
          }}>
          {threads.map(tab => <ThreadTab key={tab.id} tab={tab} active={!newThread && tab.id === selected} onClose={() => void closeThread(tab.id)} />)}
          {newThread && <div className="trk-workbench-tab" data-active>
            <button type="button" role="tab" aria-selected="true" aria-controls="trk-thread-pane">New thread</button>
          </div>}
        </div>
        <button type="button" className="trk-workbench-pane-action" aria-label={split ? 'Close file pane' : 'Open file pane'}
          aria-expanded={split} aria-controls="trk-file-pane" onClick={() => setSplit(!split)}>
          <Icon name="panelRight" size={13} />
        </button>
      </div>}
      <div id="trk-thread-pane" role="tabpanel" aria-label="Thread" className="trk-workbench-thread-body">{children}</div>
    </section>
    {split && <>
      <div className="trk-workbench-resizer" role="separator" tabIndex={0} aria-label="Resize workbench panes"
        aria-orientation="vertical" aria-valuemin={25} aria-valuemax={75} aria-valuenow={Math.round(ratio)}
        onDoubleClick={() => setRatio(50)}
        onKeyDown={event => {
          if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return
          event.preventDefault()
          setRatio(event.key === 'Home' ? 25 : event.key === 'End' ? 75 : ratio + (event.key === 'ArrowLeft' ? -5 : 5))
        }}
        onPointerDown={event => { if (event.button === 0) { event.preventDefault(); event.currentTarget.setPointerCapture(event.pointerId) } }}
        onPointerMove={event => {
          if (!event.currentTarget.hasPointerCapture(event.pointerId)) return
          const bounds = container.current!.getBoundingClientRect()
          setRatio((event.clientX - bounds.left) / bounds.width * 100)
        }}
        onPointerUp={event => { if (event.currentTarget.hasPointerCapture(event.pointerId)) event.currentTarget.releasePointerCapture(event.pointerId) }} />
      <section id="trk-file-pane" className="trk-workbench-files" aria-label="File pane">
        <div className="trk-workbench-tabbar">
          <div className="trk-workbench-tablist trk-quiet-scroll" role="tablist" aria-label="File tabs">
            {files.map(tab => <div key={tab.id} className="trk-workbench-tab" data-active={tab.id === activeFile || undefined} data-preview={tab.id === previewFile || undefined}>
              <button type="button" role="tab" aria-selected={tab.id === activeFile} aria-controls="trk-file-panel" title={tab.path}
                aria-description={tab.id === previewFile ? 'Preview file. Double-click to keep open.' : undefined}
                onDoubleClick={() => useWorkbench.getState().pin(tab.id)} onClick={() => open(tab)}>
                <Icon name="file" size={12} /><span style={ellipsis}>{tab.name}</span>
              </button>
              <button type="button" className="trk-workbench-tab-close" aria-label={`Close ${tab.name}`} onClick={() => close(tab.id)}><Icon name="close" size={10} /></button>
            </div>)}
          </div>
          <button type="button" className="trk-workbench-pane-action" aria-label="Close file pane" onClick={() => setSplit(false)}><Icon name="close" size={12} /></button>
        </div>
        <div id="trk-file-panel" role="tabpanel" aria-label={file?.name ?? 'Files'} className="trk-workbench-file-panel">
          {watchErrors.length > 0 && <p role="alert" className="trk-workbench-empty">Live file updates stopped: {watchErrors.join('; ')}. Use Refresh to read the latest contents.</p>}
          {file ? <WorkspaceFile key={`${file.id}:${file.line ?? ''}`} file={file} /> : <p className="trk-workbench-empty">No file selected</p>}
        </div>
      </section>
    </>}
  </div>
}
