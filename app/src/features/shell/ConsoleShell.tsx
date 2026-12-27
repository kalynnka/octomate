import { useEffect, useRef, useState, type ReactNode } from 'react'
import { Button } from '@/components/Button'
import { TextSwap } from '@/components/TextSwap'
import { useConsole } from '@/state/console'
import { useWorkbench } from '@/state/workbench'
import { followAddress } from '@/state/url'
import { watchThreads } from '@/state/threads'
import { resumeActivity } from '@/state/activity'
import { ThreadsSidebar } from '@/features/threads/ThreadsSidebar'
import { SettingsRail } from '@/features/settings/SettingsRail'
import { ReviewPanel } from '@/features/review/ReviewPanel'
import { ChatMain } from '@/features/chat/ChatMain'
import { ChatRows, useChatPage } from '@/features/chat/useChatRows'
import { WorkbenchSidebar } from '@/features/workbench/WorkbenchSidebar'
import { StatusBar } from './StatusBar'

function ChatRowsProvider({ children }: { children: ReactNode }) {
  const page = useChatPage()
  return <ChatRows value={page}>{children}</ChatRows>
}

export function ConsoleShell({ signedIn }: { signedIn: boolean }) {
  const [threadListError, setThreadListError] = useState<string | null>(null)
  const [reconnecting, setReconnecting] = useState(false)
  const [connected, setConnected] = useState(false)
  const [connectionAttempt, setConnectionAttempt] = useState(0)
  // Whether live updates were lost: only coming back from that is worth announcing.
  const dropped = useRef(false)
  const actions = useConsole((s) => s.actions)
  const { applyViewport, closeOverlays, cyclePermissionMode, resumeLiveUpdates } = actions
  useEffect(() => {
    if (!signedIn) return
    let disconnected = true
    let stop: (() => void) | undefined
    const resume = () => {
      if (document.visibilityState !== 'visible') return
      if (disconnected) {
        stop?.()
        disconnected = false
        setReconnecting(true)
        setConnected(false)
        stop = watchThreads(message => {
          disconnected = true
          dropped.current = true
          setReconnecting(false)
          setConnected(false)
          setThreadListError(message)
        }, () => {
          setReconnecting(false)
          setThreadListError(null)
          setConnected(dropped.current)
          dropped.current = false
        }, dropped.current)
      }
      resumeActivity()
      void resumeLiveUpdates()
      useWorkbench.getState().resumeWorkspace()
    }
    resume()
    document.addEventListener('visibilitychange', resume)
    window.addEventListener('focus', resume)
    window.addEventListener('online', resume)
    return () => {
      document.removeEventListener('visibilitychange', resume)
      window.removeEventListener('focus', resume)
      window.removeEventListener('online', resume)
      stop?.()
    }
  }, [signedIn, resumeLiveUpdates, connectionAttempt])
  useEffect(() => {
    if (!connected) return
    // Long enough to read, then for the banner's exit to play out.
    const timeout = window.setTimeout(() => setConnected(false), 1200)
    return () => window.clearTimeout(timeout)
  }, [connected])
  const overlayOpen = useConsole(
    (s) => !s.sbFold || (!s.mgmtSec && (s.mgmtOpen || (s.traceOn === true && !s.pvOpen))),
  )
  // Boot into what the address names, else the newest live thread; an empty or
  // unreachable relay opens the new-thread flow (the status bar carries the
  // offline state). Reattach when hot reload replaces the store's actions.
  useEffect(() => signedIn ? followAddress() : undefined, [signedIn, actions])
  useEffect(() => {
    const measure = () => applyViewport(window.innerWidth)
    measure()
    window.addEventListener('resize', measure)
    return () => window.removeEventListener('resize', measure)
  }, [applyViewport])
  // ⇧⇥ steps the approval posture, as it does in the agents' own terminals, and
  // from anywhere: the composer is where it is reached for, and a shortcut that
  // only worked while the caret sat there would be the one that failed at the
  // moment a card is on screen. It costs the console reverse tab-navigation,
  // which is the trade the shortcut is worth.
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !event.defaultPrevented && overlayOpen && window.matchMedia('(max-width: 599px), (max-height: 519px) and (max-width: 999px)').matches) {
        const state = useConsole.getState()
        const target = state.traceOn ? '[aria-controls="trk-trace-panel"]' : !state.sbFold ? '[aria-controls="trk-channel-list"]' : '[aria-label="Settings"]'
        closeOverlays()
        requestAnimationFrame(() => document.querySelector<HTMLElement>(target)?.focus())
        return
      }
      if (!signedIn || useConsole.getState().mgmtSec) return
      if (event.key !== 'Tab' || !event.shiftKey) return
      if (event.ctrlKey || event.metaKey || event.altKey) return
      event.preventDefault()
      void cyclePermissionMode()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [signedIn, cyclePermissionMode, closeOverlays, overlayOpen])
  return (
    <div
      className="paper-texture"
      style={{
        display: 'flex',
        flexDirection: 'column',
        height: 'calc(100dvh / var(--trk-zoom, 1))',
        overflow: 'hidden',
        position: 'relative',
        background: 'var(--page-bg)',
        color: 'var(--fg-1)',
        fontFamily: 'var(--font-sans)',
      }}
    >
      {(threadListError || connected) && (
        <div className="trk-connection-motion"><div><div className="trk-thread-list-alert" data-connected={connected || undefined} role={reconnecting || connected ? 'status' : 'alert'}>
          <svg className={reconnecting ? 'lt-spin' : undefined} aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
            {connected ? <path d="m5 12 4 4L19 6" /> : reconnecting ? <path d="M20 12a8 8 0 1 1-8-8" /> : <>
              <path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z" />
              <path d="M12 9v4M12 17h.01" />
            </>}
          </svg>
          <div className="trk-thread-list-alert-copy">
            <strong><TextSwap>{connected ? 'Live updates connected.' : reconnecting ? 'Reconnecting…' : threadListError!}</TextSwap></strong>
            {!connected && <span>{reconnecting ? 'Restoring thread-list updates.' : 'Reconnect to resume live updates.'}</span>}
          </div>
          {!connected && <Button disabled={reconnecting} onClick={() => setConnectionAttempt(attempt => attempt + 1)} style={{ flexShrink: 0 }}>
            {reconnecting ? 'Connecting…' : 'Reconnect'}
          </Button>}
        </div></div></div>
      )}
      <div className="trk-shell-row" style={{ display: 'flex', flex: 1, minHeight: 0, position: 'relative' }}>
        <ThreadsSidebar signedIn={signedIn} />
        {signedIn && <SettingsRail />}
        {signedIn && <ReviewPanel />}
        <ChatRowsProvider>
          <ChatMain />
          <WorkbenchSidebar />
        </ChatRowsProvider>
      </div>
      <StatusBar />
      {/* Covers the status bar as well as the row: a touch anywhere outside
          the open overlay dismisses it. */}
      {overlayOpen && <div className="trk-scrim" onClick={closeOverlays} />}
    </div>
  )
}
