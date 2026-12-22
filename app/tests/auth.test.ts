import assert from 'node:assert/strict'
import { after, afterEach, before, mock, test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { createServer, type ViteDevServer } from 'vite'
import type { ApiUser } from '../src/lib/api/auth.ts'

const user: ApiUser = { id: 'alice-id', username: 'alice', name: 'Alice', nickname: null }
const browser: {
  window?: { location: Pick<Location, 'hash' | 'pathname' | 'search'> & Partial<Pick<Location, 'origin'>> }
  history?: Pick<History, 'replaceState'>
} = globalThis
let server: ViteDevServer
let useAuth: typeof import('../src/state/auth.ts').useAuth
let mcpFetch: typeof import('../src/lib/api/mcp.ts').mcpFetch
let setMcpUser: typeof import('../src/lib/api/mcp.ts').setMcpUser

before(async () => {
  const values = new Map<string, string>()
  Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, value: {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => { values.set(key, value) },
    removeItem: (key: string) => { values.delete(key) },
    clear: () => values.clear(),
  } })
  server = await createServer({
    root: fileURLToPath(new URL('../', import.meta.url)),
    mode: 'test',
    server: { middlewareMode: true, watch: null, ws: false },
    appType: 'custom',
  })
  ;({ useAuth } = await server.ssrLoadModule('/src/state/auth.ts'))
  ;({ mcpFetch, setMcpUser } = await server.ssrLoadModule('/src/lib/api/mcp.ts'))
})

after(async () => { await server?.close() })
afterEach(() => {
  mock.restoreAll()
  sessionStorage.clear()
  useAuth.setState({ status: 'booting', user: null, page: 'login', invitation: '', linkProfile: '', oauthConsent: '', notice: null, relay: 'ok' })
  delete browser.window
  delete browser.history
})

test('an invitation link opens registration and removes the code from the address bar', async () => {
  browser.window = { location: { hash: '#invitation=invite-code', pathname: '/', search: '' } }
  const replaceState = mock.fn<History['replaceState']>()
  browser.history = { replaceState }
  mock.method(globalThis, 'fetch', async () => new Response(null, { status: 401 }))
  await useAuth.getState().actions.boot()
  assert.equal(useAuth.getState().status, 'signed-out')
  assert.equal(useAuth.getState().page, 'register')
  assert.equal(useAuth.getState().invitation, 'invite-code')
  assert.deepEqual(replaceState.mock.calls[0].arguments, [null, '', '/'])
})

test('registration signs in and discards the invitation', async () => {
  useAuth.setState({ invitation: 'invite-code', page: 'register' })
  mock.method(globalThis, 'fetch', async () => Response.json(user))
  await useAuth.getState().actions.register({
    username: 'alice', name: 'Alice', password: 'Test password1!', invitation: 'invite-code',
  })
  assert.equal(useAuth.getState().status, 'signed-in')
  assert.deepEqual(useAuth.getState().user, user)
  assert.equal(useAuth.getState().invitation, '')
})

test('a profile link survives sign-in and leaves the address bar', async () => {
  browser.window = {
    location: {
      hash: '#link-profile=link-ticket',
      pathname: '/',
      search: '',
    },
  }
  const replaceState = mock.fn<History['replaceState']>()
  browser.history = { replaceState }
  mock.method(globalThis, 'fetch', async () => new Response(null, { status: 401 }))

  await useAuth.getState().actions.boot()

  assert.equal(useAuth.getState().status, 'signed-out')
  assert.equal(useAuth.getState().page, 'login')
  assert.equal(useAuth.getState().linkProfile, 'link-ticket')
  assert.deepEqual(replaceState.mock.calls[0].arguments, [null, '', '/'])

  mock.method(globalThis, 'fetch', async () => Response.json(user))
  await useAuth.getState().actions.signIn('alice', 'Test password1!')
  assert.equal(useAuth.getState().status, 'signed-in')
  assert.equal(useAuth.getState().linkProfile, 'link-ticket')
})

test('a profile link reuses an existing browser session', async () => {
  browser.window = {
    location: {
      hash: '#link-profile=link-ticket',
      pathname: '/',
      search: '',
    },
  }
  const replaceState = mock.fn<History['replaceState']>()
  browser.history = { replaceState }
  const fetch = mock.method(globalThis, 'fetch', async () => Response.json(user))

  await useAuth.getState().actions.boot()

  assert.equal(useAuth.getState().status, 'signed-in')
  assert.deepEqual(useAuth.getState().user, user)
  assert.equal(useAuth.getState().linkProfile, 'link-ticket')
  assert.equal(fetch.mock.callCount(), 1)
})

test('reload refreshes an expired access session before restoring the account', async () => {
  browser.window = { location: { hash: '', pathname: '/', search: '' } }
  const responses = [new Response(null, { status: 401 }), new Response(null, { status: 204 }), Response.json(user)]
  const fetch = mock.method(globalThis, 'fetch', async () => {
    const response = responses.shift()
    assert.ok(response, 'Unexpected extra request')
    return response
  })
  await useAuth.getState().actions.boot()
  assert.equal(useAuth.getState().status, 'signed-in')
  assert.deepEqual(fetch.mock.calls.map((call) => call.arguments[0]), ['/api/auth/me', '/api/auth/refresh', '/api/auth/me'])
})

test('successful logout clears the account and the address it had open', async () => {
  useAuth.setState({ status: 'signed-in', user })
  sessionStorage.setItem('octomate.mcp.user', user.id)
  sessionStorage.setItem('octomate.mcp.tokens', 'issued credentials')
  const replaceState = mock.fn<History['replaceState']>()
  browser.history = { replaceState }
  mock.method(globalThis, 'fetch', async () => new Response(null, { status: 204 }))
  await useAuth.getState().actions.signOut()
  assert.equal(useAuth.getState().status, 'signed-out')
  assert.equal(useAuth.getState().user, null)
  assert.equal(sessionStorage.getItem('octomate.mcp.tokens'), null)
  assert.equal(sessionStorage.getItem('octomate.mcp.user'), null)
  assert.deepEqual(replaceState.mock.calls.map((call) => call.arguments[2]), ['/'])
})

test('restoring another account discards the previous MCP credentials', async () => {
  browser.window = { location: { hash: '', pathname: '/', search: '' } }
  sessionStorage.setItem('octomate.mcp.user', 'previous-user')
  sessionStorage.setItem('octomate.mcp.tokens', 'previous credentials')
  sessionStorage.setItem('octomate.mcp.verifier', 'previous verifier')
  mock.method(globalThis, 'fetch', async () => Response.json(user))
  await useAuth.getState().actions.boot()
  assert.equal(useAuth.getState().status, 'signed-in')
  assert.equal(sessionStorage.getItem('octomate.mcp.user'), user.id)
  assert.equal(sessionStorage.getItem('octomate.mcp.tokens'), null)
  assert.equal(sessionStorage.getItem('octomate.mcp.verifier'), null)
})

test('closing an old MCP connection after logout does not start authorization', async () => {
  setMcpUser(user.id)
  const connectionFetch = mcpFetch()
  setMcpUser(null)
  const fetch = mock.method(globalThis, 'fetch', async () => {
    throw new Error('Unexpected authorization request after logout')
  })
  await assert.rejects(connectionFetch('https://octomate.test/mcp', { method: 'DELETE' }), /account changed/)
  assert.equal(fetch.mock.callCount(), 0)
})

test('an old MCP connection cannot borrow credentials after a new login', async () => {
  setMcpUser(user.id)
  const connectionFetch = mcpFetch()
  setMcpUser(null)
  setMcpUser('next-user')
  sessionStorage.setItem('octomate.mcp.tokens', JSON.stringify({ access_token: 'next-access', token_type: 'Bearer' }))
  const fetch = mock.method(globalThis, 'fetch', async () => new Response(null, { status: 204 }))
  for (const method of ['POST', 'DELETE']) {
    await assert.rejects(connectionFetch('https://octomate.test/mcp', { method }), /account changed/)
  }
  assert.equal(fetch.mock.callCount(), 0)
  const response = await mcpFetch()('https://octomate.test/mcp', { method: 'POST' })
  assert.equal(response.status, 204)
  assert.equal(new Headers(fetch.mock.calls[0].arguments[1]?.headers).get('Authorization'), 'Bearer next-access')
})

test('MCP teardown does not refresh an expired token or authorize without one', async () => {
  setMcpUser(user.id)
  const connectionFetch = mcpFetch()
  const fetch = mock.method(globalThis, 'fetch', async () => new Response(null, { status: 401 }))
  await assert.rejects(connectionFetch('https://octomate.test/mcp', { method: 'DELETE' }), /session has ended/)
  assert.equal(fetch.mock.callCount(), 0)
  sessionStorage.setItem('octomate.mcp.tokens', JSON.stringify({ access_token: 'expired', token_type: 'Bearer', refresh_token: 'refresh' }))
  const response = await connectionFetch('https://octomate.test/mcp', { method: 'DELETE' })
  assert.equal(response.status, 401)
  assert.equal(fetch.mock.callCount(), 1)
  assert.equal(fetch.mock.calls[0].arguments[0], 'https://octomate.test/mcp')
})

test('an OAuth refresh finishing after account change cannot overwrite the new credentials', async () => {
  const origin = 'http://127.0.0.1:5174'
  browser.window = { location: { hash: '', pathname: '/', search: '', origin } }
  setMcpUser(user.id)
  sessionStorage.setItem('octomate.mcp.client', JSON.stringify({ client_id: 'trunkline', issuer: origin + '/' }))
  sessionStorage.setItem('octomate.mcp.tokens', JSON.stringify({ access_token: 'expired', token_type: 'Bearer', refresh_token: 'refresh', issuer: origin + '/' }))
  sessionStorage.setItem('octomate.mcp.issuer', origin + '/')
  sessionStorage.setItem('octomate.mcp.metadata', JSON.stringify({
    issuer: origin + '/', authorization_endpoint: origin + '/oauth/authorize', token_endpoint: origin + '/oauth/token',
    response_types_supported: ['code'], token_endpoint_auth_methods_supported: ['none'],
  }))
  sessionStorage.setItem('octomate.mcp.resource', JSON.stringify({ resource: origin + '/mcp', authorization_servers: [origin + '/'] }))
  let finish!: (response: Response) => void
  const response = new Promise<Response>(resolve => { finish = resolve })
  let started!: () => void
  const refreshing = new Promise<void>(resolve => { started = resolve })
  mock.method(globalThis, 'fetch', async (input: RequestInfo | URL) => {
    if (String(input).endsWith('/.well-known/oauth-protected-resource/mcp')) return Response.json({ resource: origin + '/mcp', authorization_servers: [origin + '/'] })
    if (String(input).endsWith('/oauth/token')) { started(); return response }
    return new Response(null, { status: 401 })
  })
  const pending = mcpFetch()(origin + '/mcp', { method: 'POST', body: '{}' })
  await refreshing
  setMcpUser('next-user')
  sessionStorage.setItem('octomate.mcp.tokens', 'new credentials')
  finish(Response.json({ access_token: 'old-account-access', token_type: 'Bearer', refresh_token: 'old-account-refresh' }))
  await assert.rejects(pending, /account changed/)
  assert.equal(sessionStorage.getItem('octomate.mcp.tokens'), 'new credentials')
  assert.equal(sessionStorage.getItem('octomate.mcp.user'), 'next-user')
})

for (const status of [401, 500, 'offline'] as const) {
  test(`logout failure (${status}) keeps the account visible for retry`, async () => {
    useAuth.setState({ status: 'signed-in', user })
    mock.method(globalThis, 'fetch', async () => {
      if (status === 'offline') throw new TypeError('Network unavailable')
      return new Response(null, { status })
    })
    await assert.rejects(useAuth.getState().actions.signOut())
    assert.equal(useAuth.getState().status, 'signed-in')
    assert.deepEqual(useAuth.getState().user, user)
  })
}

test('password change returns to login with a confirmation', async () => {
  useAuth.setState({ status: 'signed-in', user })
  const fetch = mock.method(globalThis, 'fetch', async () => new Response(null, { status: 204 }))
  const body = { current_password: 'Old password1!', password: 'New password1!' }
  await useAuth.getState().actions.changePassword(body)
  assert.equal(useAuth.getState().status, 'signed-out')
  assert.equal(useAuth.getState().user, null)
  const notice = useAuth.getState().notice
  assert.ok(notice)
  assert.match(notice, /Password changed/)
  assert.equal(fetch.mock.calls[0].arguments[1]?.body, JSON.stringify(body))
})

test('wrong current password leaves the user signed in', async () => {
  useAuth.setState({ status: 'signed-in', user })
  mock.method(globalThis, 'fetch', async () => Response.json({ detail: 'Current password is incorrect' }, { status: 403 }))
  await assert.rejects(useAuth.getState().actions.changePassword({ current_password: 'wrong', password: 'New password1!' }))
  assert.equal(useAuth.getState().status, 'signed-in')
})

for (const signedIn of [false, true]) {
  test(`an OAuth ticket survives entry and sign-in (existing session: ${signedIn})`, async () => {
    browser.window = { location: { hash: '#ticket=consent-ticket', pathname: '/auth/authorize', search: '' } }
    const replaceState = mock.fn<History['replaceState']>()
    browser.history = { replaceState }
    mock.method(globalThis, 'fetch', async () => signedIn
      ? Response.json(user) : new Response(null, { status: 401 }))
    await useAuth.getState().actions.boot()
    assert.equal(useAuth.getState().status, signedIn ? 'signed-in' : 'signed-out')
    assert.equal(useAuth.getState().oauthConsent, 'consent-ticket')
    assert.deepEqual(replaceState.mock.calls[0].arguments, [null, '', '/auth/authorize'])
    if (!signedIn) {
      mock.method(globalThis, 'fetch', async () => Response.json(user))
      await useAuth.getState().actions.signIn('alice', 'Test password1!')
    }
    assert.equal(useAuth.getState().status, 'signed-in')
    assert.equal(useAuth.getState().oauthConsent, 'consent-ticket')
  })
}
