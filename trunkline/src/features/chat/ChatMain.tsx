import { lazy, Suspense, useState } from 'react'
import { AssistantRuntimeProvider } from '@assistant-ui/react'
import { useConsole } from '@/state/console'
import { threadTabId, useWorkbench } from '@/state/workbench'
import { useTrunklineRuntime } from './runtime'
import { ChatHeader } from './ChatHeader'
import { NewThreadStrip } from './NewThreadStrip'
import { ActivityLine } from './ActivityLine'
import { ChatLog } from './ChatLog'
import { TurnDial } from './TurnDial'
import { Composer } from './Composer'
import { SessionBar } from './SessionBar'
import { useThreadTimeline } from '@/features/timeline/model'
import { Workbench } from '@/features/workbench/Workbench'

const SettingsPage = lazy(() => import('@/features/settings/SettingsPage').then(module => ({ default: module.SettingsPage })))

export function ChatMain() {
  const runtime = useTrunklineRuntime()
  const mgmtSec = useConsole((s) => s.mgmtSec)
  const ntOn = useConsole((s) => s.ntOn)
  const canAttach = useConsole(s => !s.running && !s.selConversationId && (s.ntOn || (!!s.detail?.sendKey && s.detail.kind !== 'native_thread' && s.gatewayMode?.threadId !== s.selThreadId)))
  const [dragging, setDragging] = useState(false)
  const theme = useConsole((s) => s.theme)
  const sysDark = useConsole((s) => s.sysDark)
  const { selThreadId, dialRuns } = useThreadTimeline()
  const showDial = !mgmtSec && dialRuns.length > 0

  const isDark = theme === 'dark' || (theme === 'auto' && sysDark)
  const grainA = isDark ? 1.6 : 3.2
  const grainB = Math.round(grainA * 7.5) / 10
  const pinThread = () => {
    const { selThreadId, selConversationId, mgmtSec, ntOn } = useConsole.getState()
    if (mgmtSec || ntOn) return
    useWorkbench.getState().pin(threadTabId(selThreadId, selConversationId))
  }

  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <main
        onInputCapture={pinThread}
        onPasteCapture={pinThread}
        onClickCapture={event => {
          if (!(event.target instanceof Element)) return
          if (event.target.closest('#trk-thread-pane, #trk-chathead')
            && event.target.closest('button, a, select, [role="button"]')) pinThread()
        }}
        onDragOver={event => {
          if (!event.dataTransfer.types.includes('Files')) return
          event.preventDefault()
          event.dataTransfer.dropEffect = canAttach && !mgmtSec ? 'copy' : 'none'
          setDragging(canAttach && !mgmtSec)
        }}
        onDragLeave={event => { if (!(event.relatedTarget instanceof Node) || !event.currentTarget.contains(event.relatedTarget)) setDragging(false) }}
        onDrop={event => {
          if (!event.dataTransfer.types.includes('Files')) return
          event.preventDefault()
          setDragging(false)
          if (canAttach && !mgmtSec) {
            pinThread()
            void Promise.all(Array.from(event.dataTransfer.files, file => runtime.thread.composer.addAttachment(file)))
          }
        }}
        style={{
          position: 'relative',
          flex: 1,
          minWidth: 'min(340px,100%)',
          overflow: 'hidden',
          display: 'flex',
          flexDirection: 'column',
          backgroundColor: 'var(--page-bg)',
          backgroundImage: `radial-gradient(color-mix(in srgb, var(--color-ink) ${grainA}%, transparent) 0.5px, transparent 0.6px), radial-gradient(color-mix(in srgb, var(--color-ink) ${grainB}%, transparent) 0.5px, transparent 0.6px)`,
          backgroundSize: '4px 4px, 7px 7px',
          backgroundPosition: '0 0, 2px 3px',
        }}
      >
        {dragging && canAttach && !mgmtSec && <div className="trk-file-drop" role="status">Drop files to attach</div>}
        {mgmtSec ? (
          <Suspense fallback={<div role="status" style={{ padding: 24 }}>Loading Settings…</div>}><SettingsPage /></Suspense>
        ) : (
          <>
            <ChatHeader />
            {ntOn && <NewThreadStrip />}
            <Workbench>
              <div className="trk-chat-workspace">
                <div className="trk-chat-history" data-dial={showDial ? 'true' : undefined}>
                  <ChatLog />
                  <ActivityLine />
                  {showDial && <TurnDial threadId={selThreadId} runs={dialRuns} />}
                </div>
                <Composer />
              </div>
              <SessionBar />
            </Workbench>
          </>
        )}
      </main>
    </AssistantRuntimeProvider>
  )
}
