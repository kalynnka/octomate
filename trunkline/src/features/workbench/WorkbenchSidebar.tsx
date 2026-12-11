import { Icon } from '@/components/Icon'
import { TextSwap } from '@/components/TextSwap'
import { useThreadSummary } from '@/lib/api/hooks'
import { useRailDrag } from '@/lib/useRailDrag'
import { useConsole } from '@/state/console'
import { useWorkbench } from '@/state/workbench'
import { TimelinePanel } from '@/features/timeline/TimelinePanel'
import './workbench.css'

export function WorkbenchSidebar() {
  const sidebar = useWorkbench(s => s.sidebar)
  const setSidebar = useWorkbench(s => s.setSidebar)
  const show = useConsole(s => (s.traceOn ?? true) && !s.mgmtSec && !s.pvOpen)
  const width = useConsole(s => s.widths.trace)
  const dragging = useConsole(s => s.railDrag === 'trace')
  const detail = useConsole(s => s.detail)
  const newThread = useConsole(s => s.ntOn)
  const threadId = useConsole(s => s.selThreadId)
  const thread = useThreadSummary(threadId)
  const threadKey = detail?.key ?? (thread?.key || thread?.tag) ?? '—'
  const dir = newThread ? undefined : detail?.cwd ?? detail?.vscode?.dir ?? detail?.project?.path
  const { toggleTrace, setRailWidth } = useConsole(s => s.actions)
  const drag = useRailDrag('trace', 'trk-trace-panel', 240, 480, true)
  const title = sidebar === 'workspace' ? 'Workspace' : 'Timeline'

  return <aside id="trk-trace-panel" className="trk-rail trk-workbench-sidebar" aria-label="Workbench sidebar"
    data-folded={show ? undefined : ''} data-dragging={dragging || undefined} inert={!show}
    style={{ width: width ? `${width}px` : 'clamp(240px,25%,330px)' }}>
    <div className="trk-workbench-sidebar-head">
      <TextSwap className="trk-workbench-sidebar-title">{title}</TextSwap>
      <TextSwap data-testid="timeline-thread-key" className="trk-workbench-sidebar-key">{threadKey}</TextSwap>
      <div role="tablist" aria-label="Sidebar view" className="trk-workbench-sidebar-tabs"
        onKeyDown={event => {
          if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return
          event.preventDefault()
          const next = event.key === 'Home' ? 'workspace' : event.key === 'End' ? 'timeline' : sidebar === 'workspace' ? 'timeline' : 'workspace'
          setSidebar(next)
          event.currentTarget.querySelector<HTMLButtonElement>(`#trk-sidebar-${next}-tab`)!.focus()
        }}>
        <button type="button" role="tab" id="trk-sidebar-workspace-tab" aria-label="Workspace" title="Workspace"
          aria-selected={sidebar === 'workspace'} aria-controls="trk-sidebar-workspace" tabIndex={sidebar === 'workspace' ? 0 : -1}
          onClick={() => setSidebar('workspace')}><Icon name="folder" size={11} /></button>
        <button type="button" role="tab" id="trk-sidebar-timeline-tab" aria-label="Timeline" title="Timeline"
          aria-selected={sidebar === 'timeline'} aria-controls="trk-sidebar-timeline" tabIndex={sidebar === 'timeline' ? 0 : -1}
          onClick={() => setSidebar('timeline')}>
          <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true"><path d="M3 12h4l3-7 4 14 3-7h4" /></svg>
        </button>
      </div>
      <button type="button" aria-label={`Close ${title.toLowerCase()}`} onClick={() => {
        toggleTrace()
        document.querySelector<HTMLButtonElement>('#trk-chathead [aria-controls="trk-trace-panel"]')?.focus()
      }} className="trk-overlay-close trk-nav-button hov-wash"><Icon name="close" /></button>
    </div>
    <div id="trk-sidebar-workspace" role="tabpanel" aria-labelledby="trk-sidebar-workspace-tab"
      className="trk-workbench-sidebar-content" hidden={sidebar !== 'workspace'}>
      <div className="trk-workbench-file-filter">
        <label><Icon name="search" size={10} /><input aria-label="Filter files" placeholder="Filter files…" disabled /></label>
      </div>
      {dir && <div className="trk-workbench-directory" title={dir}>
        <Icon name="folder" size={12} />
        <span>{detail?.project?.name ?? 'Working directory'}</span>
      </div>}
      <p className="trk-workbench-explorer-status" role="status">
        {newThread ? 'Open a thread to browse its workspace.' : !detail ? 'Loading workspace…'
          : !dir ? 'No working directory is available for this thread.' : 'File browsing is not available yet.'}
      </p>
      <div className="trk-workbench-sidebar-footer">Read-only workspace</div>
    </div>
    <div id="trk-sidebar-timeline" role="tabpanel" aria-labelledby="trk-sidebar-timeline-tab"
      className="trk-workbench-sidebar-content" hidden={sidebar !== 'timeline'}><TimelinePanel /></div>
    <div role="separator" tabIndex={show ? 0 : -1} aria-label="Resize sidebar" aria-orientation="vertical"
      aria-valuemin={240} aria-valuemax={480} aria-valuenow={width || 330} aria-valuetext={width ? `${width} pixels` : 'Automatic width'}
      onMouseDown={drag} className="trk-workbench-sidebar-resizer hov-resize" title="Drag to resize"
      onKeyDown={event => {
        if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return
        event.preventDefault()
        const current = width ?? event.currentTarget.parentElement!.offsetWidth
        const max = Math.min(480, event.currentTarget.parentElement!.parentElement!.clientWidth)
        setRailWidth('trace', event.key === 'Home' ? 240 : event.key === 'End' ? max : Math.min(max, Math.max(240, current + (event.key === 'ArrowLeft' ? 10 : -10))))
      }} />
  </aside>
}
