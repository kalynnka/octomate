import { WorkspaceClient, WorkspaceError, type WorkspaceResource, type WorkspaceRoot } from '../../lib/api/workspace.ts'

export type TreeNode = { resource: WorkspaceResource; name: string; type: number; ignored?: boolean }
export type TreeFolder = { entries: TreeNode[]; git?: boolean; expanded: boolean; loading: boolean; error: string | null; watchError: string | null }
export type TreeLayout = { roots: string[]; expanded: string[]; selected: string }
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
  if (error.code === 'Unavailable') return 'Couldn’t access the workspace files.'
  return error.message
}

export function treeRows(snapshot: TreeSnapshot, filter: string, directory?: string): TreeRow[] {
  if (snapshot.status !== 'ready') return []
  const query = filter.trim().toLocaleLowerCase()
  const visit = (nodes: TreeNode[], level: number, parent: string | null): TreeRow[] => nodes.flatMap((node, index) => {
    const folder = snapshot.folders.get(node.resource.path)
    const descendants = folder?.expanded ? visit(folder.entries, level + 1, node.resource.path) : []
    if (query && !node.name.toLocaleLowerCase().includes(query) && !descendants.length) return []
    return [{ ...node, level, parent, position: index + 1, siblings: nodes.length }, ...descendants]
  })
  if (directory) return visit(snapshot.folders.get(directory)?.entries ?? [], 1, null)
  return visit(snapshot.roots.map(root => ({ resource: root, name: root.name, type: 2 })), 1, null)
}

/** Owns the expanded folders and their requests for one mounted browsing surface. */
export class WorkspaceTree {
  private snapshot: TreeSnapshot = { status: 'loading' }
  private lastReady?: Extract<TreeSnapshot, { status: 'ready' }>
  private readonly listeners = new Set<() => void>()
  private readonly folders = new Map<string, FolderScope>()
  private lifetime = new AbortController()
  private client: WorkspaceClient | null = null
  private refreshing: AbortController | null = null
  private readonly directory?: WorkspaceRoot
  private readonly layout?: TreeLayout
  readonly threadId: string

  constructor(threadId: string, cached?: TreeSnapshot, directory?: WorkspaceRoot, layout?: TreeLayout) {
    this.threadId = threadId
    this.directory = directory
    this.layout = layout
    if (cached?.status !== 'ready') return
    if (!directory) { this.snapshot = cached; return }
    const folder = cached.folders.get(directory.path)
    if (folder) this.snapshot = { status: 'ready', roots: [directory], folders: new Map([[directory.path, { ...folder, expanded: true }]]) }
  }
  getSnapshot = (): TreeSnapshot => this.snapshot
  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener)
    return () => { this.listeners.delete(listener) }
  }
  private publish(snapshot: TreeSnapshot): void {
    if (snapshot.status === 'ready') this.lastReady = snapshot
    this.snapshot = snapshot
    this.listeners.forEach(listener => listener())
  }
  private fail(error: unknown): void {
    this.close()
    const code = error instanceof WorkspaceError ? error.code : null
    let text = message(error)
    if (!this.directory && code === 'Closed') text += ' Select Refresh to reconnect.'
    if (!this.directory && (code === 'ConnectionFailed' || code === 'Unavailable')) text += ' Select Refresh to try again.'
    this.publish({ status: 'error', message: text })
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
    if (this.snapshot.status !== 'ready') this.publish({ status: 'loading' })
    if (!this.threadId) { this.publish({ status: 'ready', roots: [], folders: new Map() }); return }
    try {
      const client = await WorkspaceClient.connect(this.threadId, lifetime.signal)
      if (lifetime.signal.aborted) return
      const roots = this.directory ? [this.directory] : await client.roots(lifetime.signal)
      if (lifetime.signal.aborted) return
      this.client = client
      const cached = this.snapshot.status === 'ready' ? this.snapshot : this.lastReady
      const folders = new Map(cached?.folders)
      for (const path of cached ? [] : this.layout?.expanded ?? []) {
        folders.set(path, { entries: [], expanded: true, loading: false, error: null, watchError: null })
      }
      for (const path of folders.keys()) {
        if (!roots.some(root => path === root.path || path.startsWith(`${root.path}/`))) folders.delete(path)
      }
      this.publish({ status: 'ready', roots, folders })
      for (const root of roots) if (folders.get(root.path)?.expanded) this.expand(root)
      const previous = cached?.roots.map(root => root.path) ?? this.layout?.roots
      if (roots[0] && !roots.some(root => previous?.includes(root.path))) this.expand(roots[0])
    } catch (error) {
      if (!lifetime.signal.aborted) this.fail(error)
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
    if (this.snapshot.status !== 'ready' || this.folders.has(resource.path)) return
    const cached = this.snapshot.folders.get(resource.path)
    this.publish({ ...this.snapshot, folders: new Map(this.snapshot.folders).set(resource.path,
      { entries: cached?.entries ?? [], git: cached?.git, expanded: true, loading: true, error: null, watchError: null }) })
    if (!this.client) return
    const scope: FolderScope = { resource, lifetime: new AbortController() }
    this.folders.set(resource.path, scope)
    this.watch(scope)
    void this.load(scope)
  }

  async create(parent: WorkspaceResource, name: string, kind: 'file' | 'folder'): Promise<WorkspaceResource> {
    if (!name.trim() || ['.', '..', '.git'].includes(name) || /[/\0]/.test(name)) throw new Error('Enter a single file or folder name.')
    if (!this.client || this.snapshot.status !== 'ready') throw new Error('Workspace disconnected. Refresh to reconnect.')
    const resource = { ...parent, path: `${parent.path}/${name}` }
    try {
      await this.client.create(resource, kind, this.lifetime.signal)
    } catch (error) {
      if (error instanceof WorkspaceError && error.code === 'EntryExists') throw new Error('That name is already in use.')
      throw new Error(message(error))
    }
    const scope = this.folders.get(parent.path)
    if (scope) await this.load(scope)
    else this.expand(parent)
    return resource
  }

  collapse(path?: string): void {
    if (this.snapshot.status !== 'ready') return
    const folders = new Map(this.snapshot.folders)
    for (const [key, folder] of folders) {
      if (path && key !== path && !key.startsWith(`${path}/`)) continue
      const scope = this.folders.get(key)
      scope?.reading?.abort()
      scope?.lifetime.abort()
      this.folders.delete(key)
      folders.set(key, { ...folder, expanded: false, loading: false })
    }
    this.publish({ ...this.snapshot, folders })
  }

  private remove(path: string): void {
    this.collapse(path)
    if (this.snapshot.status !== 'ready') return
    const folders = new Map([...this.snapshot.folders].filter(([key]) => key !== path && !key.startsWith(`${path}/`)))
    this.publish({ ...this.snapshot, folders })
  }

  private watch(scope: FolderScope): void {
    if (!this.client) return
    scope.stopWatch?.()
    if (this.snapshot.status === 'ready' && this.snapshot.folders.get(scope.resource.path)?.watchError) {
      this.update(scope.resource.path, { watchError: null })
    }
    const failed = (error: unknown) => {
      if (scope.lifetime.signal.aborted) return
      if (error instanceof WorkspaceError && ['Closed', 'ProtocolError'].includes(error.code)) {
        this.fail(error)
        return
      }
      this.update(scope.resource.path, { watchError: error instanceof WorkspaceError && error.code === 'Unavailable'
        ? 'Live updates stopped.' : `Live updates stopped: ${message(error)}` })
    }
    void this.client.watch(scope.resource, changes => {
      void this.load(scope)
      if (!changes.some(change => change.resource.path.endsWith('/.gitignore'))) return
      for (const [path, child] of this.folders) {
        if (path.startsWith(scope.resource.path + '/')) void this.load(child)
      }
    }, failed, scope.lifetime.signal).then(stop => {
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
    if (this.snapshot.status === 'ready' && !this.snapshot.folders.get(scope.resource.path)?.loading) {
      this.update(scope.resource.path, { loading: true, error: null })
    }
    try {
      const items = await client.readdir(scope.resource, reading.signal)
      if (reading.signal.aborted || scope.lifetime.signal.aborted) return
      const entries = items.filter(item => item.name !== '.git').map(item => {
        if (!item.name || item.name === '.' || item.name === '..' || /[/\0]/.test(item.name)) throw new Error('Invalid workspace filename')
        return { ...item, resource: { ...scope.resource, path: `${scope.resource.path}/${item.name}` } }
      }).sort((a, b) => Number(Boolean(b.type & 2)) - Number(Boolean(a.type & 2)) || names.compare(a.name, b.name))
      const directories = new Set(entries.filter(entry => entry.type & 2).map(entry => entry.resource.path))
      if (this.snapshot.status !== 'ready') return
      const children = [...this.snapshot.folders.keys()].filter(path => path.slice(0, path.lastIndexOf('/')) === scope.resource.path)
      for (const path of children) if (!directories.has(path)) this.remove(path)
      const parent = scope.resource.path.slice(0, scope.resource.path.lastIndexOf('/'))
      const git = entries.length !== items.length || this.snapshot.folders.get(parent)?.git ||
        Boolean(parent && this.directory?.path === scope.resource.path)
      this.update(scope.resource.path, { entries, git, loading: false })
      // Restore cached branches only once their parent confirms they still exist.
      for (const path of children) {
        if (this.snapshot.folders.get(path)?.expanded) this.expand({ ...scope.resource, path })
      }
      if (!git || !entries.length) return
      // Git decorations are optional and must never delay or replace the directory listing.
      void client.ignored(scope.resource, reading.signal).then(ignored => {
        if (reading.signal.aborted || !ignored.size) return
        this.update(scope.resource.path, { entries: entries.map(entry => ({ ...entry, ignored: ignored.has(entry.name) })) })
      }).catch(error => {
        if (!reading.signal.aborted && !(error instanceof WorkspaceError)) console.error(error)
      })
    } catch (error) {
      if (reading.signal.aborted || scope.lifetime.signal.aborted) return
      const descendants = this.snapshot.status === 'ready' ? [...this.snapshot.folders.keys()].filter(path => path.startsWith(`${scope.resource.path}/`)) : []
      for (const path of descendants) this.remove(path)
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
      for (const old of this.snapshot.roots) if (!roots.some(root => root.path === old.path)) this.remove(old.path)
      this.publish({ ...this.snapshot, roots })
      const reads = []
      for (const scope of this.folders.values()) {
        if (this.snapshot.folders.get(scope.resource.path)?.watchError) this.watch(scope)
        reads.push(this.load(scope))
      }
      await Promise.all(reads)
    } catch (error) {
      if (!refreshing.signal.aborted) this.fail(error)
    }
  }
}
