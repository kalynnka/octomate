import { useEffect, useRef, useState, type CSSProperties, type DragEvent, type ReactNode } from 'react'
import { Icon } from '@/components/Icon'
import { display, ellipsis, mono } from '@/components/text'
import { AttachmentTab } from '@/features/chat/FilePreview'
import { useNestedSessions, useThreadSummary } from '@/lib/api/hooks'
import { useThreadActivity } from '@/state/activity'
import { isWorkbenchEmpty, useConsole } from '@/state/console'
import { tabPane, threadTabId, useWorkbench, type GitSection, type Pane, type WorkbenchTab } from '@/state/workbench'
import { FileIcon } from './FileIcon'
import { WorkspaceDiff, WorkspaceSection } from './changes/WorkspaceDiff'
import { useSection } from './changes/useChanges'
import { WorkspaceFile } from './WorkspaceFile'
import { useFileChanges } from './fileChanges'
import './workbench.css'

function fileTitle(tab: Exclude<WorkbenchTab, { kind: 'thread' }>) {
  if (tab.kind === 'attachment') return tab.name
  const { name, diff } = tab
  if (diff?.scope === 'section') return 'Git: ' + name
  return diff ? name + ' · ' + (diff.scope === 'activity' ? diff.time : diff.scope) : name
}

function SectionCount({ threadId, section }: { threadId: string; section: GitSection }) {
  const { files } = useSection(threadId, section, false)
  return files ? ` (${files.length} ${files.length === 1 ? 'file' : 'files'})` : null
}

function activateThread(tab: Extract<WorkbenchTab, { kind: 'thread' }>) {
  const state = useConsole.getState()
  if (threadTabId(state.selThreadId, state.selConversationId) === tab.id) useWorkbench.getState().open(tab)
  else void state.actions.selectThread(tab.channelId, tab.threadId, 'down', tab.conversationId)
}

function EmptyThreadPane() {
  const folded = useConsole(s => s.sbFold)
  const { toggleSidebar, startNewThread } = useConsole(s => s.actions)
  return <div className="trk-thread-empty lt-fade-in">
    <div className="trk-thread-empty-mark" aria-hidden="true"><Icon name="comment" size={24} /></div>
    <h2 style={{ ...display(18, 600), margin: 0 }}>No thread open</h2>
    <div style={{ ...mono(10), lineHeight: 1.8, color: 'var(--fg-2)' }}>
      {folded ? <button type="button" onClick={toggleSidebar}>Browse threads</button> : 'Choose a thread in the sidebar'}
      {' or '}<button type="button" onClick={() => startNewThread()}>start a new thread</button>.
    </div>
  </div>
}

function ThreadTab({ tab, active, focusable, before, onClose }: {
  tab: Extract<WorkbenchTab, { kind: 'thread' }>
  active: boolean
  focusable: boolean
  before: boolean
  onClose: () => void
}) {
  const thread = useThreadSummary(tab.threadId)
  const activity = useThreadActivity(tab.threadId, tab.draft ? tab.id : tab.channelId === 'trunkline' ? thread?.key : undefined, !!tab.draft || thread?.archived === false)
  const liveRunning = useConsole(s => s.selThreadId === tab.threadId && s.running)
  const threadRunning = Boolean(activity) || liveRunning
  const { data: nested } = useNestedSessions(tab.threadId, Boolean(tab.conversationId))
  const running = threadRunning && (!tab.conversationId || nested.some(session => session.id === tab.conversationId && session.running))
  const preview = useWorkbench(s => s.previewThread === tab.id)
  const draftTitle = useConsole(s => s.selThreadId === tab.id ? s.ntTitle : tab.draft?.ntTitle)
  const title = tab.draft ? draftTitle || 'New thread'
    : tab.conversationId ? `Subagent ${tab.conversationId.slice(-6)}` : thread?.title || 'Untitled thread'
  const name = `${thread?.key || thread?.tag || tab.threadId} · ${title}`
  return <div className="trk-workbench-tab" data-tab-id={tab.id} data-draft={tab.draft && !draftTitle || undefined} data-before={before || undefined} data-active={active || undefined} data-preview={preview || undefined} data-running={running || undefined}>
    <button type="button" role="tab" draggable aria-selected={active} aria-controls="trk-thread-pane"
      aria-description={preview ? 'Preview thread. Double-click to keep open.' : undefined}
      tabIndex={active || focusable ? 0 : -1} title={name}
      onDoubleClick={() => useWorkbench.getState().pin(tab.id)}
      onClick={() => { if (!active) activateThread(tab) }}>
      <span className="trk-workbench-tab-dot" role="img" aria-label={running ? 'Running' : 'Idle'} title={running ? 'Running' : 'Idle'} />
      <span style={ellipsis}>{thread?.tag ? `${thread.tag} · ${title}` : title}</span>
    </button>
    <button type="button" className="trk-workbench-tab-close" aria-label={`Close ${title}`} onClick={onClose}>
      <Icon name="close" size={10} />
    </button>
  </div>
}

export function Workbench({ children, opening }: { children: ReactNode; opening: boolean }) {
  const threadId = useConsole(s => s.selThreadId)
  const empty = useConsole(isWorkbenchEmpty)
  const conversationId = useConsole(s => s.selConversationId)
  const tabs = useWorkbench(s => s.tabs)
  const watchErrors = useFileChanges(tabs)
  const split = useWorkbench(s => s.split)
  const ratio = useWorkbench(s => s.ratio)
  const shownFile = useWorkbench(s => s.shownFile)
  const previewFile = useWorkbench(s => s.previewFile)
  const { open, close, move, setSplit, setRatio } = useWorkbench.getState()
  const container = useRef<HTMLDivElement>(null)
  const [dragged, setDragged] = useState<WorkbenchTab | null>(null)
  const [drop, setDrop] = useState<{ pane: Pane; before: string | null } | null>(null)
  const selected = threadTabId(threadId, conversationId)
  const threads = tabs.filter(tab => tab.kind === 'thread')
  const current = threads.find(tab => tab.id === selected)
  const chatPane = current ? tabPane(current) : 'left'

  useEffect(() => {
    container.current?.querySelector('.trk-workbench-tab[data-active] [aria-controls="trk-thread-pane"]')
      ?.scrollIntoView({ block: 'nearest', inline: 'nearest' })
  }, [selected, chatPane])

  const closeTab = (tab: WorkbenchTab) => {
    if (tab === current) {
      const index = threads.indexOf(tab)
      const next = threads[index + 1] ?? threads[index - 1]
      if (next) activateThread(next)
      else void useConsole.getState().actions.selectThread()
    }
    close(tab.id)
    requestAnimationFrame(() => {
      const selector = tabPane(tab) === 'left' ? '.trk-workbench-thread' : '.trk-workbench-files'
      const focus = container.current?.querySelector<HTMLButtonElement>(selector + ' .trk-workbench-tablist [aria-selected="true"]')
        ?? container.current?.querySelector<HTMLButtonElement>('.trk-workbench-tablist [aria-selected="true"]')
      focus?.focus()
    })
  }

  const dragOver = (event: DragEvent, pane: Pane) => {
    if (!dragged) return
    event.preventDefault()
    event.dataTransfer.dropEffect = 'move'
    const target = [...event.currentTarget.querySelectorAll<HTMLElement>('[data-tab-id]')].find(element => {
      const rect = element.getBoundingClientRect()
      return event.clientX < rect.left + rect.width / 2
    })
    const before = target?.dataset.tabId ?? null
    if (drop?.pane !== pane || drop.before !== before) setDrop({ pane, before })
  }

  const dropTab = (event: DragEvent) => {
    if (!dragged || !drop) return
    event.preventDefault()
    setDragged(null)
    setDrop(null)
    move(dragged.id, drop.pane, drop.before)
    if (dragged.kind === 'thread') activateThread(dragged)
  }

  const closePane = () => {
    if (current && chatPane === 'right') move(current.id, 'left', null)
    setSplit(false)
  }

  const renderPane = (pane: Pane) => {
    const left = pane === 'left'
    const group = tabs.filter(tab => tabPane(tab) === pane)
    const chat = chatPane === pane
    const files = group.filter(tab => tab.kind !== 'thread')
    const file = files.find(item => item.id === shownFile[pane]) ?? (!chat || !current ? files[0] : undefined)
    const panel = left ? 'trk-left-file-panel' : 'trk-file-panel'
    return <section id={left ? undefined : 'trk-file-pane'} className={left ? 'trk-workbench-thread' : 'trk-workbench-files'} aria-label={left ? undefined : 'File pane'}>
      <div className="trk-workbench-tabbar">
        <div className="trk-workbench-tablist trk-quiet-scroll" role="tablist" aria-label={left ? 'Thread tabs' : 'File tabs'}
          data-drop={drop?.pane === pane || undefined}
          onDragStart={event => {
            if (!(event.target instanceof Element)) return
            const id = event.target.closest<HTMLElement>('[data-tab-id]')?.dataset.tabId
            const tab = group.find(tab => tab.id === id)
            if (!tab) return
            setDragged(tab)
            event.dataTransfer.effectAllowed = 'move'
            event.dataTransfer.setData('application/x-workbench-tab', tab.id)
          }}
          onDragOver={event => dragOver(event, pane)}
          onDragLeave={event => { if (!(event.relatedTarget instanceof Node) || !event.currentTarget.contains(event.relatedTarget)) setDrop(null) }}
          onDragEnd={() => { setDragged(null); setDrop(null) }}
          onDrop={dropTab}
          onKeyDown={event => {
            const buttons = [...event.currentTarget.querySelectorAll<HTMLButtonElement>('[role="tab"]')]
            const index = buttons.indexOf(document.activeElement as HTMLButtonElement)
            if (index < 0) return
            if (event.key === 'Delete' && group[index]) {
              event.preventDefault()
              closeTab(group[index])
              return
            }
            const next = event.key === 'ArrowRight' ? (index + 1) % buttons.length
              : event.key === 'ArrowLeft' ? (index + buttons.length - 1) % buttons.length
                : event.key === 'Home' ? 0 : event.key === 'End' ? buttons.length - 1 : -1
            if (next < 0) return
            event.preventDefault()
            buttons[next].focus()
            buttons[next].click()
          }}>
          {chat && opening && <div className="trk-tab-placeholder" aria-hidden="true"><span className="lt-skeleton" /></div>}
          {group.map(tab => tab.kind === 'thread'
            ? <ThreadTab key={tab.id} tab={tab} before={drop?.before === tab.id} active={!file && tab.id === selected}
              focusable={(!chat || !current) && !file && tab === group[0]} onClose={() => closeTab(tab)} />
            : <div key={tab.id} className="trk-workbench-tab" data-section={tab.kind === 'file' && tab.diff?.scope === 'section' || undefined} data-tab-id={tab.id} data-before={drop?.before === tab.id || undefined} data-active={tab === file || undefined} data-preview={tab.kind === 'attachment' || tab.id === previewFile || undefined}>
              <button type="button" role="tab" draggable tabIndex={tab === file ? 0 : -1} aria-selected={tab === file} aria-controls={panel} title={tab.kind === 'attachment' ? tab.name : tab.path}
                aria-description={tab.kind === 'attachment' ? 'Temporary read-only attachment' : tab.id === previewFile ? 'Preview file. Double-click to keep open.' : undefined}
                onDoubleClick={() => useWorkbench.getState().pin(tab.id)} onClick={() => open(tab)}>
                {tab.kind === 'file' && tab.diff?.scope === 'section' ? <Icon name="fileDiff" /> : <FileIcon name={tab.name} />}
                <span style={ellipsis}>{fileTitle(tab)}{tab.kind === 'file' && tab.diff?.scope === 'section' && <SectionCount threadId={tab.threadId} section={tab.diff} />}</span>
              </button>
              <button type="button" className="trk-workbench-tab-close" aria-label={`Close ${fileTitle(tab)}`} onClick={() => closeTab(tab)}><Icon name="close" size={10} /></button>
            </div>)}
        </div>
        {!left && <button type="button" className="trk-workbench-pane-action" aria-label="Close file pane" onClick={closePane}><Icon name="close" size={12} /></button>}
      </div>
      {chat && <div hidden={!!file} id="trk-thread-pane" role="tabpanel" aria-label="Thread" className="trk-workbench-thread-body trk-dot-grid">
        {(current || opening) && children}
        {empty && !file && <EmptyThreadPane />}
      </div>}
      {(file || !chat) && <div id={panel} role="tabpanel" aria-label={file ? fileTitle(file) : 'Files'} className="trk-workbench-file-panel trk-dot-grid">
        {file?.kind !== 'attachment' && watchErrors.length > 0 && <p role="alert" className="trk-workbench-empty">Live file updates stopped: {watchErrors.join('; ')}. Use Refresh to read the latest contents.</p>}
        {file?.kind === 'attachment' ? <AttachmentTab key={file.id} file={file} />
          : file?.diff?.scope === 'section' ? <WorkspaceSection key={file.id} file={file} section={file.diff} />
          : file?.diff ? <WorkspaceDiff key={file.id} file={file} target={file.diff} /> : file ? <WorkspaceFile
            key={`${file.id}:${file.match?.line ?? file.line ?? ''}:${file.match?.start ?? ''}`} file={file} watchFailed={watchErrors.length > 0} /> : <p className="trk-workbench-empty">{group.length ? 'Select a thread' : 'No file selected'}</p>}
      </div>}
    </section>
  }

  return <div ref={container} className="trk-workbench-panes" data-split={split || undefined}
    style={{ '--workbench-ratio': `${ratio}%`, '--thread-fraction': split ? ratio / 100 : 1 } as CSSProperties}>
    {renderPane('left')}
    {dragged && !split && <div className="trk-workbench-split-target" data-drop={drop?.pane === 'right' || undefined}
      onDragOver={event => dragOver(event, 'right')} onDragLeave={() => setDrop(null)} onDrop={dropTab}>
      Split right
    </div>}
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
      {renderPane('right')}
    </>}
  </div>
}
