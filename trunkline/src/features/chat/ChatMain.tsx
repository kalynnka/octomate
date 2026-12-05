import { lazy, Suspense } from 'react'
import { AssistantRuntimeProvider } from '@assistant-ui/react'
import { useConsole } from '@/state/console'
import { useTrunklineRuntime } from './runtime'
import { ChatHeader } from './ChatHeader'
import { ProjectStrip } from './ProjectStrip'
import { NewThreadStrip } from './NewThreadStrip'
import { ActivityLine } from './ActivityLine'
import { ChatLog } from './ChatLog'
import { TurnDial } from './TurnDial'
import { Composer } from './Composer'
import { SessionBar } from './SessionBar'
import { useThreadTimeline } from '@/features/timeline/model'

const SettingsPage = lazy(() => import('@/features/settings/SettingsPage').then(module => ({ default: module.SettingsPage })))

export function ChatMain() {
  const runtime = useTrunklineRuntime()
  const mgmtSec = useConsole((s) => s.mgmtSec)
  const ntOn = useConsole((s) => s.ntOn)
  // A thread with a directory but no project still gets the strip — it is where
  // the work is, and where the VS Code hand-off goes.
  const hasWorkspace = useConsole((s) => !!s.detail?.project || !!s.detail?.vscode)
  const theme = useConsole((s) => s.theme)
  const sysDark = useConsole((s) => s.sysDark)
  const { selThreadId, dialRuns } = useThreadTimeline()
  const showDial = !mgmtSec && dialRuns.length > 0

  const isDark = theme === 'dark' || (theme === 'auto' && sysDark)
  const grainA = isDark ? 1.6 : 3.2
  const grainB = Math.round(grainA * 7.5) / 10

  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <main
        style={{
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
        {mgmtSec ? (
          <Suspense fallback={<div role="status" style={{ padding: 24 }}>Loading Settings…</div>}><SettingsPage /></Suspense>
        ) : (
          <>
            <ChatHeader />
            {!ntOn && hasWorkspace && <ProjectStrip />}
            {ntOn && <NewThreadStrip />}
            <div className="trk-chat-workspace">
              <div className="trk-chat-history" data-dial={showDial ? 'true' : undefined}>
                <ChatLog />
                <ActivityLine />
                {showDial && <TurnDial threadId={selThreadId} runs={dialRuns} />}
              </div>
              <Composer />
            </div>
            <SessionBar />
          </>
        )}
      </main>
    </AssistantRuntimeProvider>
  )
}
