import { WorkspaceClient, type SearchMatch, type SearchRequest, type SearchSummary } from '../../lib/api/workspace.ts'

type SearchGroups = ReadonlyMap<string, readonly SearchMatch[]>
export type SearchSnapshot =
  | { status: 'idle' }
  | { status: 'searching'; groups: SearchGroups }
  | { status: 'complete'; groups: SearchGroups; summary: SearchSummary }
  | { status: 'error'; message: string }

export class WorkspaceSearch {
  private readonly publish: (snapshot: SearchSnapshot) => void
  private active?: AbortController

  constructor(publish: (snapshot: SearchSnapshot) => void) {
    this.publish = publish
  }

  cancel(): void {
    this.active?.abort()
    this.active = undefined
    this.publish({ status: 'idle' })
  }

  async start(threadId: string, request: SearchRequest): Promise<void> {
    if (!threadId || !request.query) return this.cancel()
    this.active?.abort()
    this.active = new AbortController()
    const { signal } = this.active
    let groups = new Map<string, SearchMatch[]>()
    this.publish({ status: 'searching', groups })
    let client: WorkspaceClient | undefined
    try {
      client = await WorkspaceClient.connect(threadId, signal)
      const summary = await client.search(request, match => {
        const { path } = match.resource
        groups = new Map(groups).set(path, [...groups.get(path) ?? [], match])
        this.publish({ status: 'searching', groups })
      }, signal)
      if (!signal.aborted) this.publish({ status: 'complete', groups, summary })
    } catch (error) {
      if (!signal.aborted) this.publish({ status: 'error', message: error instanceof Error ? error.message : 'Workspace search failed.' })
    } finally {
      client?.close()
    }
  }
}
