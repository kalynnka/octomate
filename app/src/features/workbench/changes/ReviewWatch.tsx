import { useEffect, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { WorkspaceClient } from '@/lib/api/workspace'
import { useWorkbench } from '@/state/workbench'

export function ReviewWatch({
  threadId,
  onFailureChange,
}: {
  threadId: string
  onFailureChange?: (threadId: string, failed: boolean) => void
}) {
  const client = useQueryClient()
  const revision = useWorkbench(s => s.workspaceRevision)
  const checked = useRef(revision)
  const [failed, setFailed] = useState(false)

  useEffect(() => {
    onFailureChange?.(threadId, failed)
  }, [threadId, failed, onFailureChange])

  useEffect(() => () => {
    onFailureChange?.(threadId, false)
  }, [threadId, onFailureChange])

  useEffect(() => {
    const lifetime = new AbortController()
    const { signal } = lifetime
    let timer: number | undefined
    const refresh = () => {
      window.clearTimeout(timer)
      timer = window.setTimeout(() => {
        void client.invalidateQueries({ queryKey: ['workspace-review', threadId] })
      }, 250)
    }
    const fail = () => {
      if (signal.aborted) return
      lifetime.abort()
      setFailed(true)
    }
    void WorkspaceClient.connect(threadId, signal).then(async connection => {
      const roots = await connection.roots(signal)
      await Promise.all(roots.map(root => connection.watch(root, refresh, fail, signal, {
        recursive: true,
        excludes: ['**/.git/objects/**', '**/.git/logs/**', '**/.git/*.lock', '**/node_modules/**', '**/.venv/**'],
      })))
      if (signal.aborted) return
      setFailed(false)
      if (checked.current !== revision) {
        checked.current = revision
        refresh()
      }
    }).catch(fail)
    return () => {
      lifetime.abort()
      window.clearTimeout(timer)
    }
  }, [client, threadId, revision])

  if (onFailureChange) return null
  return failed ? <p role="alert" className="trk-review-warning">Live Git updates stopped. Refresh to check for changes.</p> : null
}
