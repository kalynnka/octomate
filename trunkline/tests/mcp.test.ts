import assert from 'node:assert/strict'
import { after, afterEach, before, mock, test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClientProvider } from '@tanstack/react-query'
import { createServer, type ViteDevServer } from 'vite'
import type { ApiMcp, ApiMcpAuthorization, ApiMcpAuthorizationResult, ApiProfileInfo } from '../src/lib/api/events.ts'

let server: ViteDevServer
let connectMcp: typeof import('../src/lib/api/client.ts').connectMcp
let confirmMcp: typeof import('../src/lib/api/client.ts').confirmMcp
let fetchMcpAuthorization: typeof import('../src/lib/api/client.ts').fetchMcpAuthorization
let cancelMcpAuthorization: typeof import('../src/lib/api/client.ts').cancelMcpAuthorization
let uninstallMcp: typeof import('../src/lib/api/client.ts').uninstallMcp
let queryClient: typeof import('../src/lib/queryClient.ts').queryClient
let useConsole: typeof import('../src/state/console.ts').useConsole
let SettingsPage: typeof import('../src/features/settings/SettingsPage.tsx').SettingsPage
let McpAuthorizationDialog: typeof import('../src/features/settings/McpAuthorizationDialog.tsx').McpAuthorizationDialog

const mcp: ApiMcp = {
  id: 'work-id', name: 'Work', namespace: 'personal/work', url: 'https://mcp.example/mcp',
  instructions: '', tentacle_id: 'github', enabled: true, auth_kind: 'oauth',
  created_at: '2026-09-11T00:00:00Z', updated_at: '2026-09-11T00:00:00Z',
}
const profile: ApiProfileInfo = {
  user: { id: 'alice-id', username: 'alice', name: 'Alice', nickname: null }, profiles: [], mcps: [],
}

before(async () => {
  server = await createServer({
    root: fileURLToPath(new URL('../', import.meta.url)),
    server: { middlewareMode: true, watch: null, ws: false }, appType: 'custom',
  })
  ;({ connectMcp, confirmMcp, fetchMcpAuthorization, cancelMcpAuthorization, uninstallMcp } = await server.ssrLoadModule('/src/lib/api/client.ts'))
  ;({ queryClient } = await server.ssrLoadModule('/src/lib/queryClient.ts'))
  ;({ useConsole } = await server.ssrLoadModule('/src/state/console.ts'))
  ;({ SettingsPage } = await server.ssrLoadModule('/src/features/settings/SettingsPage.tsx'))
  ;({ McpAuthorizationDialog } = await server.ssrLoadModule('/src/features/settings/McpAuthorizationDialog.tsx'))
})
after(async () => { await server?.close() })
afterEach(() => { mock.restoreAll(); queryClient.clear(); useConsole.getInitialState().mgmtSec = '' })

test('authorization and confirmation keep the authenticated request contract and device delay', async () => {
  const responses = [
    Response.json({ operation_id: 'op', expires_at: '2026-09-11T01:00:00Z', authorization_uri: 'https://relay.example/oauth/start/op' }),
    Response.json({ status: 'pending_device', retry_after_seconds: 7 }),
  ]
  const fetch = mock.method(globalThis, 'fetch', async () => {
    const response = responses.shift()
    assert.ok(response, 'Unexpected extra request')
    return response
  })
  await connectMcp(mcp.id, 'authorization_code')
  assert.deepEqual(await confirmMcp(mcp.id), { status: 'pending_device', retry_after_seconds: 7 })
  assert.deepEqual(fetch.mock.calls.map((call) => call.arguments[0]), [
    '/api/mcp/work-id/connect?flow=authorization_code', '/api/mcp/work-id/confirm',
  ])
  for (const call of fetch.mock.calls) {
    const init = call.arguments[1]
    assert.equal(init?.method, 'POST')
    assert.equal(new Request('https://relay.example', init).credentials, 'same-origin')
    assert.equal(new Headers(init?.headers).get('X-Octomate-Request'), '1')
  }
})

test('a refused connection surfaces the server error without replaying the request', async () => {
  const fetch = mock.method(globalThis, 'fetch', async () => Response.json({ detail: 'MCP instance unavailable' }, { status: 404 }))
  await assert.rejects(connectMcp('foreign-id', 'device'), /MCP instance unavailable/)
  assert.equal(fetch.mock.callCount(), 1)
})

test('restoring and cancelling authorization use its authenticated endpoint', async () => {
  const authorization: ApiMcpAuthorization = {
    operation_id: 'op', expires_at: '2026-09-11T01:00:00Z',
    verification_uri: 'https://provider.example/device', verification_uri_complete: null,
    user_code: 'ABCD-EFGH', interval_seconds: 5,
  }
  const responses = [Response.json(authorization), new Response(null, { status: 204 })]
  const fetch = mock.method(globalThis, 'fetch', async () => {
    const response = responses.shift()
    assert.ok(response, 'Unexpected extra request')
    return response
  })
  assert.deepEqual(await fetchMcpAuthorization('work/id'), authorization)
  await cancelMcpAuthorization('work/id')
  assert.deepEqual(fetch.mock.calls.map((call) => call.arguments[0]), [
    '/api/mcp/work%2Fid/authorization', '/api/mcp/work%2Fid/authorization',
  ])
  assert.equal(fetch.mock.calls[0].arguments[1]?.method ?? 'GET', 'GET')
  const init = fetch.mock.calls[1].arguments[1]
  assert.equal(init?.method, 'DELETE')
  assert.equal(new Request('https://relay.example', init).credentials, 'same-origin')
  assert.equal(new Headers(init?.headers).get('X-Octomate-Request'), '1')
})

for (const status of [404, 500]) {
  test(`cancelling authorization failure (${status}) surfaces the error without replay`, async () => {
    const fetch = mock.method(globalThis, 'fetch', async () => Response.json({ detail: 'Authorization could not be cancelled' }, { status }))
    await assert.rejects(cancelMcpAuthorization(mcp.id), /Authorization could not be cancelled/)
    assert.equal(fetch.mock.callCount(), 1)
  })
}

test('uninstall deletes only the selected MCP and accepts an empty response', async () => {
  const fetch = mock.method(globalThis, 'fetch', async () => new Response(null, { status: 204 }))
  await uninstallMcp('work/id')
  assert.equal(fetch.mock.callCount(), 1)
  const [path, init] = fetch.mock.calls[0].arguments
  assert.equal(path, '/api/mcp/work%2Fid')
  assert.equal(init?.method, 'DELETE')
  assert.equal(new Request('https://relay.example', init).credentials, 'same-origin')
  assert.equal(new Headers(init?.headers).get('X-Octomate-Request'), '1')
})

for (const status of [404, 500]) {
  test(`uninstall failure (${status}) surfaces the error without replaying the deletion`, async () => {
    const fetch = mock.method(globalThis, 'fetch', async () => Response.json({ detail: 'MCP could not be removed' }, { status }))
    await assert.rejects(uninstallMcp(mcp.id), /MCP could not be removed/)
    assert.equal(fetch.mock.callCount(), 1)
  })
}

const cases: { auth: ApiMcp['auth_kind']; status: ApiMcpAuthorizationResult['status'] | 'unavailable'; enabled: boolean; text: string; action: string | null }[] = [
  { auth: 'none', status: null, enabled: true, text: 'Ready', action: null },
  { auth: 'bearer', status: null, enabled: true, text: 'Ready', action: null },
  { auth: 'oauth', status: 'active', enabled: true, text: 'Ready', action: null },
  { auth: 'oauth', status: 'pending_browser', enabled: true, text: 'Continue', action: 'Continue' },
  { auth: 'oauth', status: 'pending_device', enabled: true, text: 'Continue', action: 'Continue' },
  { auth: 'oauth', status: 'invalid', enabled: true, text: 'Connect', action: 'Connect' },
  { auth: 'oauth', status: null, enabled: true, text: 'Connect', action: 'Connect' },
  { auth: 'oauth', status: 'active', enabled: false, text: 'Disabled', action: null },
  { auth: 'oauth', status: 'unavailable', enabled: true, text: 'Unavailable', action: null },
]

for (const item of cases) {
  test(`MCP tentacle row: ${item.auth}/${item.status}/${item.enabled} shows ${item.text}`, () => {
    useConsole.getInitialState().mgmtSec = 'mcp'
    queryClient.setQueryData(['mcp-servers'], [{ ...mcp, auth_kind: item.auth, enabled: item.enabled }])
    queryClient.setQueryData(['mcp-tentacles'], [{ id: mcp.tentacle_id, name: mcp.name, url: mcp.url, auth_kind: item.auth }])
    queryClient.setQueryData(['profile'], { ...profile, mcps: [{ ...mcp,
      oauth: item.auth !== 'oauth' || item.status === 'unavailable' ? null : { status: item.status, flows: ['device', 'authorization_code'] },
    }] })
    const html = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(SettingsPage)))
    assert.match(html, new RegExp(`>${item.text}<`))
    assert.doesNotMatch(html, />(Not connected|Pending)</)
    if (item.action) assert.match(html, new RegExp(`>${item.action}(?:</span>)*</button>`))
    else assert.doesNotMatch(html, />(Connect|Continue|Reconnect|Enable)(?:<\/span>)*<\/button>/)
  })
}

test('authorization offers both configured methods for this installation', () => {
  queryClient.setQueryData(['profile'], { ...profile, mcps: [{ ...mcp, oauth: { status: null, flows: ['device', 'authorization_code'] } }] })
  const html = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient },
    createElement(McpAuthorizationDialog, { mcp, onClose: () => {} })))
  assert.match(html, />Device code<\/option>/)
  assert.match(html, />Browser<\/option>/)
  assert.match(html, /personal\/work/)
})

for (const device of [true, false]) {
  test(`reopening ${device ? 'device' : 'browser'} authorization shows the saved attempt and cancellation`, () => {
    const authorization: ApiMcpAuthorization = {
      operation_id: 'saved-op', expires_at: '2026-09-11T01:00:00Z',
      ...(device ? {
        verification_uri: 'https://provider.example/device', verification_uri_complete: null,
        user_code: 'ABCD-EFGH', interval_seconds: 5,
      } : { authorization_uri: 'https://relay.example/oauth/start/saved-op' }),
    }
    queryClient.setQueryData(['profile'], { ...profile, mcps: [{ ...mcp,
      oauth: { status: device ? 'pending_device' : 'pending_browser', flows: ['device', 'authorization_code'] },
    }] })
    queryClient.setQueryData(['mcp-authorization', mcp.id], authorization)
    const html = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient },
      createElement(McpAuthorizationDialog, { mcp, onClose: () => {} })))
    assert.match(html, />Open authorization ↗<\/a>/)
    assert.match(html, />Cancel authorization(?:<\/span>)*<\/button>/)
    assert.match(html, />Close(?:<\/span>)*<\/button>/)
    assert.match(html, />Check status(?:<\/span>)*<\/button>/)
    assert.doesNotMatch(html, />Continue(?:<\/span>)*<\/button>/)
    if (device) {
      assert.match(html, /value="ABCD-EFGH"/)
      assert.match(html, /title="Copy device code"/)
      assert.match(html, /href="https:\/\/provider.example\/device"/)
    } else {
      assert.match(html, /href="https:\/\/relay.example\/oauth\/start\/saved-op"/)
    }
  })
}
