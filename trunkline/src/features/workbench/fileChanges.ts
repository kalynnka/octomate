import { useEffect, useRef, useState } from 'react'
import { useQueryClient, type InfiniteData } from '@tanstack/react-query'
import { WorkspaceClient } from '@/lib/api/workspace'
import type { WorkbenchTab } from '@/state/workbench'
import type { FileContents } from './contents'

export function useFileChanges(tabs: WorkbenchTab[]) {
  const queryClient = useQueryClient()
  const watches = useRef(new Map<string, AbortController>())
  const [errors, setErrors] = useState<Record<string, string>>({})
  const directories = JSON.stringify([...new Set(tabs.flatMap(tab => {
    if (tab.kind !== 'file') return []
    const path = tab.resourcePath
    return path ? [JSON.stringify([tab.threadId, path.slice(0, path.lastIndexOf('/'))])] : []
  }))].sort())

  useEffect(() => {
    const keys: string[] = JSON.parse(directories)
    for (const [key, controller] of watches.current) {
      if (keys.includes(key)) continue
      controller.abort()
      watches.current.delete(key)
      setErrors(current => { const next = { ...current }; delete next[key]; return next })
    }
    for (const key of keys) {
      if (watches.current.has(key)) continue
      const [threadId, directory]: [string, string] = JSON.parse(key)
      const controller = new AbortController()
      watches.current.set(key, controller)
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
          if (!initial || contents.kind === 'unsupported') { refresh(); continue }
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
        invalidate([], client)
      }).catch(failed)
    }
  }, [directories, queryClient])

  useEffect(() => {
    const current = watches.current
    return () => { for (const controller of current.values()) controller.abort(); current.clear() }
  }, [])

  return Object.values(errors)
}
