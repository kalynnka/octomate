import { WorkspaceClient, WorkspaceError, type WorkspaceResource, type WorkspaceRoot } from '../../lib/api/workspace.ts'

export type TreeNode = { resource: WorkspaceResource; name: string; type: number }
export type TreeFolder = { entries: TreeNode[]; loading: boolean; error: string | null; watchError: string | null }
export type TreeSnapshot =
  | { status: 'loading' }
  | { status: 'error'; message: string }
  | { status: 'ready'; roots: WorkspaceRoot[]; folders: Map<string, TreeFolder> }
export type TreeRow = TreeNode & { level: number; parent: string | null; position: number; siblings: number }
type FolderScope = { resource: WorkspaceResource; lifetime: AbortController; reading?: AbortController; stopWatch?: () => void }

const names = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' })

function message(error: unknown): string {
  if (!(error instanceof WorkspaceError)) return error instanceof Error ? error.message : 'Could not read workspace.'
  if (error.code === 'NoPermissions') return 'Access denied.'
  if (error.code === 'EntryNotFound') return 'Folder no longer exists.'
  if (error.code === 'Unavailable' || error.code === 'Closed') return 'Workspace is unavailable.'
  return error.message
}

export function treeRows(snapshot: TreeSnapshot, filter: string): TreeRow[] {
  if (snapshot.status !== 'ready') return []
  const query = filter.trim().toLocaleLowerCase()
  const visit = (nodes: TreeNode[], level: number, parent: string | null): TreeRow[] => nodes.flatMap((node, index) => {
    const children = snapshot.folders.get(node.resource.path)?.entries ?? []
    const descendants = visit(children, level + 1, node.resource.path)
    if (query && !node.name.toLocaleLowerCase().includes(query) && !descendants.length) return []
    return [{ ...node, level, parent, position: index + 1, siblings: nodes.length }, ...descendants]
  })
  return visit(snapshot.roots.map(root => ({ resource: root, name: root.name, type: 2 })), 1, null)
}

/** Owns the expanded folders and their requests for one mounted browsing surface. */
export class WorkspaceTree {
  private snapshot: TreeSnapshot = { status: 'loading' }
  private readonly listeners = new Set<() => void>()
  private readonly folders = new Map<string, FolderScope>()
  private lifetime = new AbortController()
  private client: WorkspaceClient | null = null
  private refreshing: AbortController | null = null
  readonly threadId: string

  constructor(threadId: string) { this.threadId = threadId }
  getSnapshot = (): TreeSnapshot => this.snapshot
  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener)
    return () => { this.listeners.delete(listener) }
  }
  private publish(snapshot: TreeSnapshot): void {
    this.snapshot = snapshot
    this.listeners.forEach(listener => listener())
  }
  private update(path: string, patch: Partial<TreeFolder>): void {
    if (this.snapshot.status !== 'ready') return
    const folder = this.snapshot.folders.get(path)
    if (!folder) return
    this.publish({ ...this.snapshot, folders: new Map(this.snapshot.folders).set(path, { ...folder, ...patch }) })
  }

  async start(): Promise<void> {
    this.close()
    const lifetime = new AbortController()
    this.lifetime = lifetime
    this.publish({ status: 'loading' })
    if (!this.threadId) { this.publish({ status: 'ready', roots: [], folders: new Map() }); return }
    try {
      const client = await WorkspaceClient.connect(this.threadId, lifetime.signal)
      if (lifetime.signal.aborted) return
      this.client = client
      const roots = await client.roots(lifetime.signal)
      if (lifetime.signal.aborted) return
      this.publish({ status: 'ready', roots, folders: new Map() })
      if (roots[0]) this.expand(roots[0])
    } catch (error) {
      if (!lifetime.signal.aborted) { this.close(); this.publish({ status: 'error', message: message(error) }) }
    }
  }

  close(): void {
    this.refreshing?.abort()
    this.lifetime.abort()
    for (const scope of this.folders.values()) { scope.reading?.abort(); scope.lifetime.abort() }
    this.folders.clear()
    this.client = null
  }

  expand(resource: WorkspaceResource): void {
    if (!this.client || this.snapshot.status !== 'ready' || this.folders.has(resource.path)) return
    const scope: FolderScope = { resource, lifetime: new AbortController() }
    this.folders.set(resource.path, scope)
    this.publish({ ...this.snapshot, folders: new Map(this.snapshot.folders).set(resource.path,
      { entries: [], loading: true, error: null, watchError: null }) })
    this.watch(scope)
    void this.load(scope)
  }

  collapse(path: string): void {
    if (this.snapshot.status !== 'ready') return
    const folders = new Map(this.snapshot.folders)
    for (const [key, scope] of this.folders) {
      if (key !== path && !key.startsWith(`${path}/`)) continue
      scope.reading?.abort()
      scope.lifetime.abort()
      this.folders.delete(key)
      folders.delete(key)
    }
    this.publish({ ...this.snapshot, folders })
  }

  private watch(scope: FolderScope): void {
    if (!this.client) return
    scope.stopWatch?.()
    this.update(scope.resource.path, { watchError: null })
    const failed = (error: unknown) => {
      if (scope.lifetime.signal.aborted) return
      if (error instanceof WorkspaceError && ['Unavailable', 'Closed', 'ProtocolError'].includes(error.code)) {
        this.close()
        this.publish({ status: 'error', message: message(error) })
        return
      }
      this.update(scope.resource.path, { watchError: `Live updates stopped: ${message(error)}` })
    }
    void this.client.watch(scope.resource, () => { void this.load(scope) }, failed, scope.lifetime.signal).then(stop => {
      if (scope.lifetime.signal.aborted) stop()
      else scope.stopWatch = stop
    }).catch(failed)
  }

  private async load(scope: FolderScope): Promise<void> {
    const client = this.client
    if (!client || scope.lifetime.signal.aborted) return
    scope.reading?.abort()
    const reading = new AbortController()
    scope.reading = reading
    this.update(scope.resource.path, { loading: true, error: null })
    try {
      const items = await client.readdir(scope.resource, reading.signal)
      if (reading.signal.aborted || scope.lifetime.signal.aborted) return
      const entries = items.map(item => {
        if (!item.name || item.name === '.' || item.name === '..' || /[/\0]/.test(item.name)) throw new Error('Invalid workspace filename')
        return { ...item, resource: { ...scope.resource, path: `${scope.resource.path}/${item.name}` } }
      }).sort((a, b) => Number(Boolean(b.type & 2)) - Number(Boolean(a.type & 2)) || names.compare(a.name, b.name))
      const directories = new Set(entries.filter(entry => entry.type & 2).map(entry => entry.resource.path))
      const children = [...this.folders.keys()].filter(path => path.slice(0, path.lastIndexOf('/')) === scope.resource.path)
      for (const path of children) if (!directories.has(path)) this.collapse(path)
      this.update(scope.resource.path, { entries, loading: false })
    } catch (error) {
      if (reading.signal.aborted || scope.lifetime.signal.aborted) return
      for (const path of [...this.folders.keys()]) if (path.startsWith(`${scope.resource.path}/`)) this.collapse(path)
      this.update(scope.resource.path, { entries: [], loading: false, error: message(error) })
    }
  }

  async refresh(): Promise<void> {
    if (!this.client || this.snapshot.status !== 'ready') { await this.start(); return }
    this.refreshing?.abort()
    const refreshing = new AbortController()
    this.refreshing = refreshing
    try {
      const roots = await this.client.roots(refreshing.signal)
      if (refreshing.signal.aborted || this.snapshot.status !== 'ready') return
      for (const old of this.snapshot.roots) if (!roots.some(root => root.path === old.path)) this.collapse(old.path)
      this.publish({ ...this.snapshot, roots })
      for (const scope of this.folders.values()) {
        if (this.snapshot.folders.get(scope.resource.path)?.watchError) this.watch(scope)
        void this.load(scope)
      }
    } catch (error) {
      if (!refreshing.signal.aborted) { this.close(); this.publish({ status: 'error', message: message(error) }) }
    }
  }
}
