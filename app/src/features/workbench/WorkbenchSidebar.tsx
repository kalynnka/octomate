import { useCallback, useEffect, useState } from 'react'
import { Icon } from '@/components/Icon'
import { TextSwap } from '@/components/TextSwap'
import { PROJECT_WORKSPACE_PREFIX } from '@/lib/api/workspace'
import { useThreadSummary } from '@/lib/api/hooks'
import { useRailDrag } from '@/lib/useRailDrag'
import { useConsole } from '@/state/console'
import { sidebarTitles, threadTabId, useWorkbench } from '@/state/workbench'
import { TimelinePanel } from '@/features/timeline/TimelinePanel'
import { ReviewWatch } from './changes/ReviewWatch'
import { WorkspaceChanges } from './changes/WorkspaceChanges'
import { SidebarToggle } from './SidebarToggle'
import { WorkspaceExplorer } from './WorkspaceExplorer'
import { WorkspaceSearchPanel } from './WorkspaceSearchPanel'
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
  const workspaceId = useWorkbench(s => s.workspaceId) ?? ''
  const project = workspaceId.startsWith(PROJECT_WORKSPACE_PREFIX)
  const target = newThread && !project ? '' : workspaceId
  const conversationId = useConsole(s => s.selConversationId)
  const thread = useThreadSummary(threadId)
  const threadKey = detail?.key ?? (thread?.key || thread?.tag) ?? '—'
  const { setRailWidth } = useConsole(s => s.actions)
  const drag = useRailDrag('trace', 'trk-trace-panel', 240, 480, true)
  const title = sidebarTitles[sidebar]
  const tabs = useWorkbench(s => s.tabs)
  const shown = useWorkbench(s => s.shownFile)
  const split = useWorkbench(s => s.split)
  const hasSearchTab = tabs.some(tab => tab.kind === 'file' && tab.threadId === target && tab.match)
  const reviews = new Set(tabs.flatMap(tab => tab.kind === 'file' && tab.diff && tab.diff.scope !== 'activity'
    && (tab.id === shown.left || (split && tab.id === shown.right)) ? [tab.threadId] : []))
  if (show && sidebar === 'changes' && target) reviews.add(target)
  const [failedWatches, setFailedWatches] = useState<Record<string, boolean>>({})
  const onWatchFailure = useCallback((id: string, failed: boolean) => {
    setFailedWatches(prev => {
      if (Boolean(prev[id]) === failed) return prev
      if (!failed) {
        const next = { ...prev }
        delete next[id]
        return next
      }
      return { ...prev, [id]: true }
    })
  }, [])
  const reviewWatchFailed = [...reviews].some(id => failedWatches[id])

  useEffect(() => {
    function shortcut(event: KeyboardEvent) {
      if (event.defaultPrevented || event.altKey || !(event.ctrlKey || event.metaKey) || !event.shiftKey || event.key.toLowerCase() !== 'f') return
      const state = useConsole.getState()
      if (state.mgmtSec || state.pvOpen || !target) return
      event.preventDefault()
      if (state.traceOn === false) state.actions.toggleTrace()
      setSidebar('search')
      requestAnimationFrame(() => document.getElementById('trk-search-query')?.focus())
    }
    window.addEventListener('keydown', shortcut)
    return () => window.removeEventListener('keydown', shortcut)
  }, [setSidebar, target])

  const viewSwitch = <div role="tablist" aria-label="Sidebar view" className="trk-workbench-sidebar-tabs"
    onKeyDown={event => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return
      event.preventDefault()
      const views = Object.keys(sidebarTitles) as (keyof typeof sidebarTitles)[]
      const next = event.key === 'Home' ? 'workspace' : event.key === 'End' ? 'timeline'
        : views[(views.indexOf(sidebar) + (event.key === 'ArrowLeft' ? -1 : 1) + views.length) % views.length]
      setSidebar(next)
      requestAnimationFrame(() => document.getElementById(`trk-sidebar-${next}-tab`)?.focus())
    }}>
    <button type="button" role="tab" id="trk-sidebar-workspace-tab" aria-label="Workspace" title="Workspace"
      aria-selected={sidebar === 'workspace'} aria-controls="trk-sidebar-workspace" tabIndex={sidebar === 'workspace' ? 0 : -1}
      onClick={() => setSidebar('workspace')}><Icon name="folder" size={11} /></button>
    <button type="button" role="tab" id="trk-sidebar-search-tab" aria-label="Search" title="Search workspace (Ctrl/⌘ Shift F)"
      aria-keyshortcuts="Control+Shift+F Meta+Shift+F" aria-selected={sidebar === 'search'} aria-controls="trk-sidebar-search"
      tabIndex={sidebar === 'search' ? 0 : -1} onClick={() => setSidebar('search')}><Icon name="search" size={11} /></button>
    <button type="button" role="tab" id="trk-sidebar-changes-tab" aria-label="Changes" title="Changes"
      aria-selected={sidebar === 'changes'} aria-controls="trk-sidebar-changes" tabIndex={sidebar === 'changes' ? 0 : -1}
      onClick={() => setSidebar('changes')}><Icon name="git" size={12} /></button>
    <button type="button" role="tab" id="trk-sidebar-timeline-tab" aria-label="Timeline" title="Timeline"
      aria-selected={sidebar === 'timeline'} aria-controls="trk-sidebar-timeline" tabIndex={sidebar === 'timeline' ? 0 : -1}
      onClick={() => setSidebar('timeline')}>
      <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true"><path d="M3 12h4l3-7 4 14 3-7h4" /></svg>
    </button>
  </div>

  return <aside id="trk-trace-panel" className="trk-rail trk-workbench-sidebar" aria-label="Workbench sidebar"
    data-folded={show ? undefined : ''} data-dragging={dragging || undefined} inert={!show}
    style={{ width: width ? `${width}px` : 'clamp(240px,25%,330px)' }}>
    <div className="trk-workbench-sidebar-head">
      {show && <SidebarToggle expanded />}
      <TextSwap className="trk-workbench-sidebar-title">{title}</TextSwap>
      {sidebar === 'changes' && reviewWatchFailed && (
        <p role="alert" className="trk-review-warning" title="Live Git updates stopped. Refresh to check for changes.">
          Live Git updates stopped. Refresh to check for changes.
        </p>
      )}
      {threadId && (!project || sidebar === 'timeline') && <TextSwap data-testid="timeline-thread-key" className="trk-workbench-sidebar-key">{threadKey}</TextSwap>}
    </div>
    <div id="trk-sidebar-workspace" role="tabpanel" aria-labelledby="trk-sidebar-workspace-tab"
      className="trk-workbench-sidebar-content" hidden={sidebar !== 'workspace'}>
      {show && sidebar === 'workspace' && <WorkspaceExplorer key={target} threadId={target} actions={viewSwitch} />}
    </div>
    <div id="trk-sidebar-search" role="tabpanel" aria-labelledby="trk-sidebar-search-tab"
      className="trk-workbench-sidebar-content" hidden={sidebar !== 'search'}>
      {(show || hasSearchTab) && sidebar === 'search' && <WorkspaceSearchPanel key={target} threadId={target} actions={viewSwitch} />}
    </div>
    <div id="trk-sidebar-changes" role="tabpanel" aria-labelledby="trk-sidebar-changes-tab"
      className="trk-workbench-sidebar-content" hidden={sidebar !== 'changes'}>
      {[...reviews].map(id => <ReviewWatch key={id} threadId={id} onFailureChange={onWatchFailure} />)}
      {show && sidebar === 'changes' && <WorkspaceChanges key={target} threadId={target} actions={viewSwitch} />}
    </div>
    <div id="trk-sidebar-timeline" role="tabpanel" aria-labelledby="trk-sidebar-timeline-tab"
      className="trk-workbench-sidebar-content" hidden={sidebar !== 'timeline'}>
      <TimelinePanel key={newThread ? 'new' : threadTabId(threadId, conversationId)} actions={sidebar === 'timeline' ? viewSwitch : undefined} />
    </div>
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
