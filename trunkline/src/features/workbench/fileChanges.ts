import { useEffect, useRef, useState } from 'react'
import { useQueryClient, type InfiniteData } from '@tanstack/react-query'
import { WorkspaceClient, WorkspaceError } from '@/lib/api/workspace'
import { useWorkbench, type WorkbenchTab } from '@/state/workbench'
import type { FileContents } from './contents'

export function useFileChanges(tabs: WorkbenchTab[]) {
  const queryClient = useQueryClient()
  const revision = useWorkbench(s => s.workspaceRevision)
  const watches = useRef(new Map<string, { controller: AbortController; check?: () => void }>())
  const [errors, setErrors] = useState<Record<string, string>>({})
  const active = new Set(tabs.flatMap(tab => {
    if (tab.kind !== 'file') return []
    const path = tab.resourcePath
    return path ? [JSON.stringify([tab.threadId, path.slice(0, path.lastIndexOf('/'))])] : []
  }))
  const directories = JSON.stringify([...active].sort())

  useEffect(() => {
    for (const [key, watch] of watches.current) {
      if (watch.controller.signal.aborted) watches.current.delete(key)
      else watch.check?.()
    }
    // A first read interrupted before path resolution has no directory watch yet.
    void queryClient.refetchQueries({ queryKey: ['workspace-file'], type: 'active', predicate: ({ state }) =>
      !state.data && state.error instanceof WorkspaceError && ['Closed', 'ConnectionFailed'].includes(state.error.code) })
  }, [queryClient, revision])

  useEffect(() => {
    const keys: string[] = JSON.parse(directories)
    const clearError = (key: string) => setErrors(current => {
      if (!(key in current)) return current
      const next = { ...current }
      delete next[key]
      return next
    })
    for (const [key, { controller }] of watches.current) {
      if (keys.includes(key)) continue
      controller.abort()
      watches.current.delete(key)
      clearError(key)
    }
    for (const key of keys) {
      if (watches.current.has(key)) continue
      const [threadId, directory]: [string, string] = JSON.parse(key)
      const controller = new AbortController()
      watches.current.set(key, { controller })
      const invalidate = (paths: string[], initial?: WorkspaceClient) => {
        if (controller.signal.aborted) return
        for (const [queryKey, data] of queryClient.getQueriesData<InfiniteData<FileContents>>({ queryKey: ['workspace-file', threadId] })) {
          const contents = data?.pages[0]
          if (!contents) continue
          const { path } = contents.resource
          const matches = initial ? path.slice(0, path.lastIndexOf('/')) === directory
            : paths.some(changed => path === changed || path.startsWith(`${changed}/`))
          if (!matches) continue
          const refresh = () => {
            if (!controller.signal.aborted) void queryClient.invalidateQueries({ queryKey, exact: true })
          }
          if (!initial || contents.kind === 'unsupported' || queryClient.getQueryState(queryKey)?.status === 'error') { refresh(); continue }
          // Close the gap between reading and subscribing without re-reading unchanged files.
          void initial.stat(contents.resource, controller.signal).then(info => {
            if (info.size !== contents.size || info.mtime !== contents.mtime || info.ctime !== contents.ctime) refresh()
          }, refresh)
        }
      }
      const failed = (error: Error) => {
        if (controller.signal.aborted) return
        setErrors(current => ({ ...current, [key]: error.message }))
        controller.abort()
      }
      void WorkspaceClient.connect(threadId, controller.signal).then(async client => {
        await client.watch({ scheme: 'vscode-remote', authority: 'octomate', path: directory },
          changes => invalidate(changes.map(change => change.resource.path)), failed, controller.signal)
        if (controller.signal.aborted) return
        watches.current.set(key, { controller, check: () => invalidate([], client) })
        clearError(key)
        invalidate([], client)
      }).catch(failed)
    }
  }, [directories, queryClient, revision])

  useEffect(() => {
    const current = watches.current
    return () => { for (const { controller } of current.values()) controller.abort(); current.clear() }
  }, [])

  return Object.entries(errors).filter(([key]) => active.has(key)).map(([, message]) => message)
}
