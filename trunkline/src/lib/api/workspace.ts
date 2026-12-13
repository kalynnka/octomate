import { decodeWorkspaceFrame, encodeWorkspaceFrame, type WorkspaceRpcValue } from './workspaceProtocol.ts'

export type WorkspaceResource = { scheme: 'vscode-remote'; authority: 'octomate'; path: string }
export type WorkspaceRoot = WorkspaceResource & { name: string }
export type WorkspaceEntry = { name: string; type: number }
export type WorkspaceStat = { workspacePath?: string; type: number; size: number; ctime: number; mtime: number; permissions?: number }
export type WorkspaceChange = { type: 0 | 1 | 2; resource: WorkspaceResource }
export type WorkspaceReadOptions = { position?: number; length?: number; limits?: { size: number } }

export type GitCounts = { additions: number; deletions: number } | { binary: true }
export type GitFile = { path: string; status: string; original: string | null; staged?: GitCounts; unstaged?: GitCounts }
export type GitRepository = { repository: string; branch: string; files: GitFile[] }
export type GitDiff = { volume: string; repository: string; path: string; original: string | null; scope: 'staged' | 'unstaged' | 'untracked' | 'conflict' }
export type GitUpdate = { repository: string; scope: GitDiff['scope']; action: 'stage' | 'unstage' | 'discard'; paths: string[] }

type Request = {
  kind: 100 | 102
  next(value: unknown): void
  fail(error: Error): void
  detach(): void
}

export class WorkspaceError extends Error {
  readonly code: string
  constructor(code: string, message: string) {
    super(message)
    this.name = 'WorkspaceError'
    this.code = code
  }
}

function record(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value) || value instanceof Uint8Array) throw new Error('Invalid workspace RPC object')
  return value as Record<string, unknown>
}

function gitCounts(value: unknown): GitCounts {
  const { binary, additions, deletions } = record(value)
  if (binary === true) return { binary }
  if (typeof additions !== 'number' || !Number.isSafeInteger(additions) || additions < 0
    || typeof deletions !== 'number' || !Number.isSafeInteger(deletions) || deletions < 0) throw new Error('Invalid Git counts')
  return { additions, deletions }
}

function resource(value: unknown): WorkspaceResource {
  const item = record(value)
  if (item.scheme !== 'vscode-remote' || item.authority !== 'octomate' || typeof item.path !== 'string' || !item.path.startsWith('/')) {
    throw new Error('Invalid workspace resource')
  }
  return { scheme: item.scheme, authority: item.authority, path: item.path }
}

function failure(value: unknown): WorkspaceError {
  const error = record(value)
  if (typeof error.code !== 'string' || typeof error.message !== 'string') throw new Error('Invalid workspace error')
  return new WorkspaceError(error.code, error.message)
}

/** One browsing surface owns this connection; closing it releases all reads and watches. */
export class WorkspaceClient {
  private readonly socket: WebSocket
  private readonly requests = new Map<number, Request>()
  private nextId = 0
  private error: Error | null = null
  private initialized = false
  private readonly ready: Promise<void>
  private resolveReady!: () => void
  private rejectReady!: (error: Error) => void
  private readonly detach: () => void

  private constructor(threadId: string, signal?: AbortSignal) {
    const scheme = location.protocol === 'https:' ? 'wss' : 'ws'
    this.socket = new WebSocket(`${scheme}://${location.host}/api/threads/${encodeURIComponent(threadId)}/workspace/rpc`)
    this.socket.binaryType = 'arraybuffer'
    this.ready = new Promise((resolve, reject) => { this.resolveReady = resolve; this.rejectReady = reject })
    const abort = () => this.close(new DOMException('Workspace connection aborted', 'AbortError'))
    this.detach = () => signal?.removeEventListener('abort', abort)
    signal?.addEventListener('abort', abort, { once: true })
    const disconnected = (event?: CloseEvent) => {
      if (this.initialized) this.close(new WorkspaceError('Closed', 'Lost connection to the workspace.'))
      else if (event?.code === 4409) this.close(new WorkspaceError('NoWorkspace', event.reason))
      else if (event?.code === 4410) this.close(new WorkspaceError('AgentUnavailable', event.reason))
      else this.close(new WorkspaceError('ConnectionFailed', event?.code === 1011
        ? 'The server couldn’t open this workspace.' : 'Couldn’t connect to the workspace.'))
    }
    this.socket.onerror = () => disconnected()
    this.socket.onclose = disconnected
    this.socket.onmessage = event => {
      try {
        if (!(event.data instanceof ArrayBuffer)) throw new Error('Workspace RPC requires binary frames')
        const { header, body } = decodeWorkspaceFrame(event.data)
        if (!Array.isArray(header)) throw new Error('Invalid workspace RPC header')
        if (!this.initialized && header.length === 1 && header[0] === 200 && body === null) {
          this.initialized = true
          this.resolveReady()
          return
        }
        const [kind, id] = header
        if (!this.initialized || header.length !== 2 || typeof kind !== 'number' || ![201, 202, 204].includes(kind)
          || typeof id !== 'number' || !Number.isSafeInteger(id) || id < 0) {
          throw new Error('Unexpected workspace RPC response')
        }
        const request = this.requests.get(id)
        if (!request) return // A cancelled request can still have a response in flight.
        if ((kind === 204) !== (request.kind === 102)) throw new Error('Workspace RPC response kind mismatch')
        const error = kind === 202 ? failure(body) : null
        if (kind !== 204) { this.requests.delete(id); request.detach() }
        if (error) request.fail(error)
        else request.next(body)
      } catch (error) {
        this.close(new WorkspaceError('ProtocolError', error instanceof Error ? error.message : 'Invalid workspace RPC frame'))
      }
    }
  }

  static async connect(threadId: string, signal?: AbortSignal): Promise<WorkspaceClient> {
    // Let synchronous effect cleanup cancel before opening a server connection.
    await Promise.resolve()
    signal?.throwIfAborted()
    const client = new WorkspaceClient(threadId, signal)
    await client.ready
    return client
  }

  close(error: Error = new WorkspaceError('Closed', 'Workspace connection closed')): void {
    if (this.error) return
    this.error = error
    this.detach()
    this.socket.onmessage = this.socket.onerror = this.socket.onclose = null
    this.socket.close()
    this.rejectReady(error)
    const requests = [...this.requests.values()]
    this.requests.clear()
    for (const request of requests) { request.detach(); request.fail(error) }
  }

  private request(kind: 100 | 102, channel: string, command: string, args: WorkspaceRpcValue,
    next: Request['next'], fail: Request['fail'], signal?: AbortSignal): () => void {
    signal?.throwIfAborted()
    if (this.error) throw this.error
    if (this.requests.size >= 64) throw new WorkspaceError('Busy', 'Too many pending workspace requests')
    const id = ++this.nextId
    const dispose = () => {
      if (!this.requests.delete(id)) return
      detach()
      this.socket.send(encodeWorkspaceFrame([kind === 100 ? 101 : 103, id], null))
    }
    const abort = () => { dispose(); fail(new DOMException('Workspace request aborted', 'AbortError')) }
    const detach = () => signal?.removeEventListener('abort', abort)
    this.requests.set(id, { kind, next, fail, detach })
    signal?.addEventListener('abort', abort, { once: true })
    try {
      this.socket.send(encodeWorkspaceFrame([kind, id, channel, command], args))
    } catch (error) {
      this.requests.delete(id)
      detach()
      throw error
    }
    return dispose
  }

  private call(channel: string, command: string, args: WorkspaceRpcValue, signal?: AbortSignal): Promise<unknown> {
    return new Promise((resolve, reject) => { this.request(100, channel, command, args, resolve, reject, signal) })
  }

  async roots(signal?: AbortSignal): Promise<WorkspaceRoot[]> {
    const value = await this.call('workspace', 'roots', null, signal)
    if (!Array.isArray(value)) throw new Error('Invalid workspace roots')
    return value.map(item => {
      const root = resource(item)
      const { name } = record(item)
      if (typeof name !== 'string') throw new Error('Invalid workspace root name')
      return { ...root, name }
    })
  }

  async changes(volume: string, signal?: AbortSignal): Promise<GitRepository[]> {
    const value = await this.call('git', 'changes', [volume], signal)
    if (!Array.isArray(value)) throw new Error('Invalid workspace changes')
    return value.map(item => {
      const { repository, branch, files } = record(item)
      if (typeof repository !== 'string' || typeof branch !== 'string' || !Array.isArray(files)) throw new Error('Invalid Git repository')
      return { repository, branch, files: files.map(file => {
        const { path, status, original, staged, unstaged } = record(file)
        if (typeof path !== 'string' || typeof status !== 'string' || status.length !== 2
          || (original !== null && typeof original !== 'string')) throw new Error('Invalid Git status')
        return { path, status, original,
          ...(staged !== undefined && { staged: gitCounts(staged) }),
          ...(unstaged !== undefined && { unstaged: gitCounts(unstaged) }),
        }
      }) }
    })
  }

  async ignored(directory: WorkspaceResource, signal?: AbortSignal): Promise<Set<string>> {
    const [, volume, ...parts] = directory.path.split('/')
    const value = await this.call('git', 'ignored', [volume, parts.join('/') || '.'], signal)
    if (!Array.isArray(value) || !value.every(name => typeof name === 'string')) throw new Error('Invalid Git ignore list')
    return new Set(value)
  }

  async updateChanges(volume: string, update: GitUpdate): Promise<void> {
    await this.call('git', 'update', [volume, update])
  }

  async diff({ volume, ...target }: GitDiff, context: 3 | 20, signal?: AbortSignal): Promise<string> {
    const patch = await this.call('git', 'diff', [volume, { ...target, context }], signal)
    if (typeof patch !== 'string') throw new Error('Invalid Git patch')
    return patch
  }

  async readdir(directory: WorkspaceResource, signal?: AbortSignal): Promise<WorkspaceEntry[]> {
    const value = await this.call('remoteFilesystem', 'readdir', [directory], signal)
    if (!Array.isArray(value)) throw new Error('Invalid workspace directory')
    return value.map(item => {
      if (!Array.isArray(item) || item.length !== 2 || typeof item[0] !== 'string' || !Number.isInteger(item[1])) throw new Error('Invalid workspace entry')
      return { name: item[0], type: item[1] }
    })
  }

  async resolvePath(path: string, base: WorkspaceResource | null, signal?: AbortSignal): Promise<WorkspaceResource> {
    return resource(await this.call('workspace', 'resolve', [path, base], signal))
  }

  async stat(file: WorkspaceResource, signal?: AbortSignal): Promise<WorkspaceStat> {
    const value = record(await this.call('remoteFilesystem', 'stat', [file], signal))
    const { workspacePath, type, size, ctime, mtime, permissions } = value
    if ((workspacePath !== undefined && (typeof workspacePath !== 'string' || !workspacePath.startsWith('/')))
      || typeof type !== 'number' || !Number.isInteger(type) || typeof size !== 'number' || size < 0 || !Number.isSafeInteger(size)
      || typeof ctime !== 'number' || !Number.isFinite(ctime) || typeof mtime !== 'number' || !Number.isFinite(mtime)
      || (permissions !== undefined && (typeof permissions !== 'number' || !Number.isInteger(permissions)))) throw new Error('Invalid workspace metadata')
    return { workspacePath, type, size, ctime, mtime, ...(typeof permissions === 'number' ? { permissions } : {}) }
  }

  async readFile(file: WorkspaceResource, signal?: AbortSignal): Promise<Uint8Array> {
    const value = await this.call('remoteFilesystem', 'readFile', [file, {}], signal)
    if (!(value instanceof Uint8Array)) throw new Error('Invalid workspace file contents')
    return value
  }

  readStream(file: WorkspaceResource, options: WorkspaceReadOptions, onChunk: (chunk: Uint8Array) => void, signal?: AbortSignal): Promise<void> {
    return new Promise((resolve, reject) => {
      const dispose = this.request(102, 'remoteFilesystem', 'readFileStream', [file, options], value => {
        if (value instanceof Uint8Array) { onChunk(value); return }
        const error = value === 'end' ? null : failure(value)
        dispose()
        if (error) reject(error)
        else resolve()
      }, reject, signal)
    })
  }

  async watch(directory: WorkspaceResource, onChange: (changes: WorkspaceChange[]) => void,
    onError: (error: Error) => void, signal?: AbortSignal,
    options: { recursive: boolean; excludes: string[] } = { recursive: false, excludes: [] }): Promise<() => void> {
    const session = String(this.nextId + 1)
    const dispose = this.request(102, 'remoteFilesystem', 'fileChange', [session], value => {
      if (typeof value === 'string') { dispose(); onError(new WorkspaceError('Unavailable', value)); return }
      if (!Array.isArray(value)) throw new Error('Invalid workspace changes')
      onChange(value.map(item => {
        const change = record(item)
        if (change.type !== 0 && change.type !== 1 && change.type !== 2) throw new Error('Invalid workspace change type')
        return { type: change.type, resource: resource(change.resource) }
      }))
    }, onError, signal)
    try {
      await this.call('remoteFilesystem', 'watch', [session, session, directory, options], signal)
      return dispose
    } catch (error) {
      dispose()
      throw error
    }
  }
}
