import { lazy, Suspense, useEffect, useState } from 'react'
import { AssistantRuntimeProvider } from '@assistant-ui/react'
import { useQuery } from '@tanstack/react-query'
import { Icon } from '@/components/Icon'
import { Skeleton } from '@/components/Skeleton'
import { uploadLimitsQuery } from '@/lib/api/client'
import { useConsole } from '@/state/console'
import { threadTabId, useWorkbench } from '@/state/workbench'
import { useAppRuntime } from './runtime'
import { ChatHeader } from './ChatHeader'
import { ProjectStrip } from './ProjectStrip'
import { NewThreadStrip } from './NewThreadStrip'
import { ActivityLine } from './ActivityLine'
import { ChatLog } from './ChatLog'
import { TurnDial } from './TurnDial'
import { Composer } from './Composer'
import { SessionBar } from './SessionBar'
import { useThreadTimeline } from '@/features/timeline/model'
import { Workbench } from '@/features/workbench/Workbench'

const SettingsPage = lazy(() => import('@/features/settings/SettingsPage').then(module => ({ default: module.SettingsPage })))

const messageSkeleton = <div className="trk-messages-placeholder" role="status" aria-label="Loading thread">
  {[['72%', '51%'], ['95%', '86%', '60%'], ['58%'], ['84%', '92%', '67%']].map((lines, index) => (
    <div key={index}>
      <span className="lt-skeleton" />
      {lines.map(width => <span className="lt-skeleton" key={width} style={{ width }} />)}
    </div>
  ))}
</div>

const composerSkeleton = <div className="trk-composer-placeholder" aria-hidden="true">
  <div><span className="lt-skeleton" /></div>
  <div><span className="lt-skeleton" /></div>
  <div><span className="lt-skeleton" /><span className="lt-skeleton" /><span className="lt-skeleton" /></div>
</div>

export function ChatMain() {
  const runtime = useAppRuntime()
  const mgmtSec = useConsole((s) => s.mgmtSec)
  const ntOn = useConsole((s) => s.ntOn)
  const canMessage = useConsole(s => {
    if (s.selConversationId) return false
    if (s.ntOn) return !s.running
    if (!s.detail?.sendKey || s.detail.kind === 'native_thread' || s.gatewayMode?.threadId === s.selThreadId) return false
    return !s.running || (s.detail.live === true && s.readyThreads.includes(s.selThreadId) && !s.interruptingThreads.includes(s.selThreadId))
  })
  const [dragging, setDragging] = useState(false)
  const [uploadError, setUploadError] = useState('')
  const limits = useQuery({ ...uploadLimitsQuery, enabled: canMessage && !mgmtSec })
  const { selThreadId, dialRuns, opening, loading } = useThreadTimeline()
  const showDial = !mgmtSec && dialRuns.length > 0

  useEffect(() => setUploadError(''), [selThreadId, ntOn, canMessage])

  const addFiles = async (files: File[]) => {
    if (!files.length) return
    const data = limits.data ?? (await limits.refetch()).data
    const current = useConsole.getState()
    if (current.selThreadId !== selThreadId || current.selConversationId || current.ntOn !== ntOn) return
    if (!data) {
      setUploadError('Upload limits are unavailable. Try adding the files again in a moment.')
      return
    }
    const { max_files_per_message: maxFiles, max_file_size: maxSize } = data
    const composer = runtime.thread.composer
    const attached = composer.getState().attachments.filter(item => item.type === 'stored-file').length
    if (attached + files.length > maxFiles) {
      setUploadError(`No files added. You can attach up to ${maxFiles} ${maxFiles === 1 ? 'file' : 'files'} per message.`)
      return
    }
    const oversized = files.find(file => file.size > maxSize)
    if (oversized) {
      setUploadError(`No files added. ${oversized.name} exceeds the limit of ${maxSize.toLocaleString()} bytes per file.`)
      return
    }
    setUploadError('')
    for (const file of files) void composer.addAttachment(file)
  }

  const pinThread = () => {
    const { selThreadId, selConversationId, mgmtSec, ntOn } = useConsole.getState()
    if (mgmtSec || ntOn) return
    useWorkbench.getState().pin(threadTabId(selThreadId, selConversationId))
  }

  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <main
        className={mgmtSec ? 'trk-dot-grid' : undefined}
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
          event.dataTransfer.dropEffect = canMessage && !mgmtSec ? 'copy' : 'none'
          setDragging(canMessage && !mgmtSec)
        }}
        onDragLeave={event => { if (!(event.relatedTarget instanceof Node) || !event.currentTarget.contains(event.relatedTarget)) setDragging(false) }}
        onDrop={event => {
          if (!event.dataTransfer.types.includes('Files')) return
          event.preventDefault()
          setDragging(false)
          if (canMessage && !mgmtSec) {
            pinThread()
            addFiles(Array.from(event.dataTransfer.files))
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
        }}
      >
        {dragging && canMessage && !mgmtSec && <div className="trk-file-drop" role="status">Drop files to attach</div>}
        {mgmtSec ? (
          <Suspense fallback={<Skeleton label="Loading settings" lines={5} style={{ padding: 24 }} />}><SettingsPage /></Suspense>
        ) : (
          <>
            <ChatHeader loading={loading} />
            <Workbench opening={opening}>
              {ntOn ? <NewThreadStrip key={selThreadId} /> : <ProjectStrip loading={loading} />}
              <div className="trk-chat-workspace">
                <div className="trk-chat-history" data-dial={showDial ? 'true' : undefined}>
                  {loading ? messageSkeleton : <ChatLog />}
                  <ActivityLine />
                  {showDial && <TurnDial threadId={selThreadId} runs={dialRuns} />}
                </div>
                {uploadError && <div className="trk-attachment-error" role="alert">
                  {uploadError}
                  <button type="button" className="trk-copy-button" aria-label="Dismiss attachment error" onClick={() => setUploadError('')}><Icon name="close" size={14} /></button>
                </div>}
                {opening ? composerSkeleton : <Composer canMessage={canMessage} addFiles={addFiles} />}
              </div>
              {opening ? <div className="trk-workbench-sidebar-footer"><Skeleton label="Loading session" style={{ width: '25%' }} /></div> : <SessionBar />}
            </Workbench>
          </>
        )}
      </main>
    </AssistantRuntimeProvider>
  )
}
