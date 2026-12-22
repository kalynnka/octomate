import { useQuery } from '@tanstack/react-query'
import { WorkspaceClient, WorkspaceError } from '@/lib/api/workspace'
import type { GitSection } from '@/state/workbench'
import { groupChanges } from './review'

export function useChanges(threadId: string, enabled = true) {
  return useQuery({
    queryKey: ['workspace-review', threadId, 'changes'],
    enabled: enabled && !!threadId,
    retry: false,
    queryFn: async ({ signal }) => {
      const connection = await WorkspaceClient.connect(threadId, signal)
      try {
        const roots = await connection.roots(signal)
        return await Promise.all(roots.map(async root => {
          try {
            return { root, repos: await connection.changes(root.path.slice(1), signal) }
          } catch (error) {
            if (!(error instanceof WorkspaceError)) throw error
            return { root, error }
          }
        }))
      } finally { connection.close() }
    },
  })
}

export function useSection(threadId: string, section: GitSection, enabled = true) {
  const query = useChanges(threadId, enabled)
  const root = query.data?.find(item => item.root.path === '/' + section.volume)
  const repo = root?.repos?.find(item => item.repository === section.repository)
  const files = repo && groupChanges(repo.files)[section.group]
  return { files, loading: query.isPending, error: query.error ?? root?.error }
}
