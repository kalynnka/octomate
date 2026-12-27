import { expect, test } from '@playwright/test'
import { decodeWorkspaceFrame, encodeWorkspaceFrame, type WorkspaceRpcValue } from '../../src/lib/api/workspaceProtocol'

test('the browser exchanges binary workspace frames and disposes subscriptions', async ({ page }) => {
  const root = { scheme: 'vscode-remote', authority: 'octomate', path: '/01a188dd-9bd4-7252-ab06-dfc69e7263a9' }
  const requests: { header: unknown; body: unknown }[] = []
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  await page.route('**/workspace-rpc-test', route => route.fulfill({ contentType: 'text/html', body: '<!doctype html><title>Workspace RPC test</title>' }))
  await page.routeWebSocket(/\/api\/workspace\/rpc\?thread_id=fixture$/, socket => {
    const reply = (header: number[], body: WorkspaceRpcValue) => socket.send(Buffer.from(encodeWorkspaceFrame(header, body)))
    socket.onMessage(message => {
      expect(typeof message).not.toBe('string')
      if (typeof message === 'string') return
      const request = decodeWorkspaceFrame(Uint8Array.from(message).buffer)
      requests.push(request)
      expect(Array.isArray(request.header)).toBe(true)
      if (!Array.isArray(request.header)) return
      const [kind, id, , command] = request.header
      if (kind === 101 || kind === 103) return
      if (command === 'roots') reply([201, id], [{ ...root, name: 'kraken' }])
      if (command === 'readdir') reply([201, id], [['file.bin', 1]])
      if (command === 'stat') reply([201, id], { workspacePath: '/volumes/project/file.bin', type: 1, size: 3, ctime: 0, mtime: 0 })
      if (command === 'readFile') reply([201, id], Uint8Array.of(0, 128, 255))
      if (command === 'readFileStream') {
        reply([204, id], Uint8Array.of(0, 128))
        reply([204, id], Uint8Array.of(255))
        reply([204, id], 'end')
      }
      if (command === 'watch') {
        reply([201, id], null)
        reply([204, id - 1], [{ type: 0, resource: { ...root, path: `${root.path}/file.bin` } }])
      }
    })
    socket.send(Buffer.from('0401050332303000', 'hex'))
  })
  await page.goto('/workspace-rpc-test')
  const result = await page.evaluate(async () => {
    const path = '/src/lib/api/workspace.ts'
    const { WorkspaceClient } = await import(path)
    const client = await WorkspaceClient.connect('fixture')
    const roots = await client.roots()
    const entries = await client.readdir(roots[0])
    const file = { ...roots[0], path: `${roots[0].path}/file.bin` }
    const stat = await client.stat(file)
    const contents = [...await client.readFile(file)]
    const streamed: number[] = []
    await client.readStream(file, { limits: { size: 3 } }, (chunk: Uint8Array) => streamed.push(...chunk))
    let changed!: () => void
    const change = new Promise<void>(resolve => { changed = resolve })
    const dispose = await client.watch(roots[0], () => changed(), (error: Error) => { throw error })
    await change
    dispose()
    client.close()
    return { roots, entries, stat, contents, streamed }
  })
  expect(result).toEqual({ roots: [{ ...root, name: 'kraken' }], entries: [{ name: 'file.bin', type: 1 }],
    stat: { workspacePath: '/volumes/project/file.bin', type: 1, size: 3, ctime: 0, mtime: 0 }, contents: [0, 128, 255], streamed: [0, 128, 255] })
  expect(requests.filter(request => Array.isArray(request.header) && request.header[0] === 103).map(request => request.header)).toEqual([[103, 5], [103, 6]])
  expect(errors).toEqual([])
})
