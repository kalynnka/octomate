import { useEffect, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { WorkspaceClient } from '@/lib/api/workspace'

export function ReviewWatch({ threadId }: { threadId: string }) {
  const client = useQueryClient()
  const [failed, setFailed] = useState(false)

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
      if (!signal.aborted) setFailed(true)
    }
    void WorkspaceClient.connect(threadId, signal).then(async connection => {
      const roots = await connection.roots(signal)
      await Promise.all(roots.map(root => connection.watch(root, refresh, fail, signal, {
        recursive: true,
        excludes: ['**/.git/objects/**', '**/.git/logs/**', '**/.git/*.lock', '**/node_modules/**', '**/.venv/**'],
      })))
    }).catch(fail)
    return () => {
      lifetime.abort()
      window.clearTimeout(timer)
    }
  }, [client, threadId])

  return failed ? <p role="alert" className="trk-review-warning">Live Git updates stopped. Refresh to check for changes.</p> : null
}
