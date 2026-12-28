import { pageOf, threadDetail } from './threadDetail'
import { test, expect, type Page, type Frame, type Route } from '@playwright/test'
import { readFileSync } from 'node:fs'
import { createHash } from 'node:crypto'
import type { ApiModelMessage, ApiThread, ApiThreadMessage } from '../../src/lib/api/events'

const parentOrigin = 'http://127.0.0.1:5174'
const sandboxOrigin = 'http://127.0.0.1:8765'
const large = 'saved-data-'.repeat(200)
const appHtml = `<!doctype html><html><body><div id="result"></div><script>
window.received = []; window.replies = {};
function send(method, params, id) { parent.postMessage({ jsonrpc: '2.0', method, params, ...(id ? { id } : {}) }, '*') }
window.send = send;
window.addEventListener('message', ({ data }) => {
  if (data.id === 'init' && data.result) {
    window.host = data.result;
    send('ui/notifications/initialized', {});
  } else if (data.method === 'ui/resource-teardown') {
    document.body.dataset.teardown = 'true';
    console.info('Fixture teardown', document.querySelector('#result').textContent);
    parent.postMessage({ jsonrpc: '2.0', id: data.id, result: {} }, '*');
  } else if (data.method) {
    window.received.push(data);
    if (data.method === 'ui/notifications/tool-result') document.querySelector('#result').textContent = data.params.structuredContent.label;
    if (data.method === 'ui/notifications/host-context-changed') {
      Object.assign(window.host.hostContext, data.params);
      document.body.dataset.theme = window.host.hostContext.theme;
    }
  } else if (data.id) { window.replies[data.id] = data; }
});
send('ui/initialize', { protocolVersion: '2026-01-26', appInfo: { name: 'Test', version: '1' }, appCapabilities: {} }, 'init');
</script></body></html>`

async function mockViews(page: Page, options: { html?: string; htmlArtifact?: boolean; captured?: boolean; title?: string; modes?: Record<string, 'wide'>; fail?: boolean; csp?: Record<string, string[]>; path?: string; listChanged?: boolean; authorize?: boolean; beforeRead?: () => Promise<void> } = {}) {
  const reads: string[] = []
  if (!options.authorize) await page.addInitScript(() => {
    if (window !== window.top || sessionStorage.getItem('octomate.mcp.tokens')) return
    sessionStorage.setItem('octomate.mcp.user', 'owner')
    sessionStorage.setItem('octomate.mcp.tokens', JSON.stringify({ access_token: 'test-access', token_type: 'Bearer', refresh_token: 'test-refresh', scope: 'mcp', issuer: location.origin + '/' }))
    sessionStorage.setItem('octomate.mcp.client', JSON.stringify({ client_id: 'trunkline', issuer: location.origin + '/' }))
  })
  // Unmocked API calls must never reach a developer's running Octomate server.
  await page.route((url) => url.pathname.startsWith('/api/') || url.pathname.startsWith('/oauth/') || url.pathname.startsWith('/.well-known/') || url.pathname === '/mcp', (route) => route.fulfill({ status: 404, json: { detail: 'Unmocked test API' } }))
  await page.route('**/api/auth/me', (route) => route.fulfill({ json: { id: 'owner', username: 'owner', name: 'Owner', nickname: null } }))
  await page.route('**/.well-known/oauth-protected-resource/mcp', route => route.fulfill({ json: {
    resource: `${parentOrigin}/mcp`, authorization_servers: [parentOrigin + '/'], scopes_supported: ['mcp'],
  } }))
  let session = 0
  await page.route(url => url.pathname === '/mcp', async route => {
    const request = route.request()
    if (request.method() === 'GET' || request.method() === 'DELETE') return route.fulfill({ status: 204 })
    const { id, method, params } = request.postDataJSON()
    if (id === undefined) return route.fulfill({ status: 202 })
    const label = request.headers()['x-octomate-artifact']!
    const results: Record<string, unknown> = {
      initialize: { protocolVersion: params?.protocolVersion, serverInfo: { name: 'Fixture', version: '1' }, capabilities: { tools: { listChanged: options.listChanged }, resources: { listChanged: options.listChanged }, prompts: { listChanged: options.listChanged } } },
      'tools/list': { tools: [{ name: 'refresh', inputSchema: { type: 'object' }, _meta: { ui: { visibility: ['app'] } } }], nextCursor: 'next', _meta: { saved: true } },
      'tools/call': { content: [{ type: 'text', text: label }], structuredContent: { label, arguments: params?.arguments }, _meta: { saved: true } },
      'resources/list': { resources: [{ uri: 'data://bundle', name: 'Bundle' }] },
      'resources/templates/list': { resourceTemplates: [{ uriTemplate: 'data://bundle/{name}', name: 'Named bundle' }] },
      'resources/read': { contents: [{ uri: params?.uri, text: 'text ✓', mimeType: 'text/plain' }, { uri: params?.uri, blob: 'AP8=', mimeType: 'application/octet-stream' }], _meta: { saved: true } },
      'prompts/list': { prompts: [{ name: 'describe', arguments: [{ name: 'value', required: true }] }] },
      'prompts/get': { messages: [{ role: 'user', content: { type: 'text', text: `Describe ${params?.arguments?.value}` } }] },
    }
    await route.fulfill({
      headers: method === 'initialize' ? { 'Mcp-Session-Id': `${label}-${++session}` } : {},
      json: { jsonrpc: '2.0', id, result: results[method] },
    })
  })
  await page.route(/\/api\/(artifacts\/[^/]+|threads\/thread\/artifacts\/row-[ab])$/, async (route) => {
    reads.push(route.request().url())
    await options.beforeRead?.()
    if (options.fail) return route.fulfill({ status: 404, json: { detail: 'Artifact installation unavailable' } })
    const label = route.request().url().split('/').at(-1)!
    const csp = options.csp ?? {}
    await route.fulfill({ json: {
      artifact: options.htmlArtifact ? { id: label, kind: 'html', title: options.title ?? label, file_id: 'stored-html', mode: options.modes?.[label] ?? null } : { id: label, kind: 'mcp_app', source: { kind: options.captured ? 'captured' : 'installed' }, title: options.title ?? label, invocation: {
        ...(!options.captured ? { tool: { name: 'create_diagram', inputSchema: { type: 'object' } } } : {}),
        arguments: { diagram: large, label },
        result: { content: [{ type: 'text', text: large }], structuredContent: { label }, isError: false, _meta: { saved: large } },
      } },
      ...(!options.htmlArtifact ? { resource: { html: options.html ?? appHtml, ui: { csp } } } : { html: options.html }),
      sandbox_origin: sandboxOrigin,
      sandbox_url: `${sandboxOrigin}/artifacts/sandbox?${new URLSearchParams({ policy: JSON.stringify({ parent_origin: parentOrigin, csp, content_kind: options.htmlArtifact ? 'html' : 'mcp_app' }) })}`,
      viewer_path: `${options.path ?? '/work/artifacts'}/${label}`,
    } })
  })
  await page.route('**/api/artifacts/config', (route) => route.fulfill({ json: { path: options.path ?? '/work/artifacts' } }))
  return reads
}

async function mockOAuthMetadata(page: Page, apiOrigin: string) {
  await page.route('**/.well-known/oauth-protected-resource/mcp', route => route.fulfill({ json: {
    resource: `${apiOrigin}/mcp`, authorization_servers: [apiOrigin + '/'], scopes_supported: ['mcp'],
  } }))
  await page.route('**/.well-known/oauth-authorization-server', route => route.fulfill({ json: {
    issuer: apiOrigin + '/', authorization_endpoint: `${apiOrigin}/oauth/authorize`,
    token_endpoint: `${apiOrigin}/oauth/token`, registration_endpoint: `${apiOrigin}/oauth/register`,
    response_types_supported: ['code'], grant_types_supported: ['authorization_code', 'refresh_token'],
    token_endpoint_auth_methods_supported: ['none'], code_challenge_methods_supported: ['S256'],
    authorization_response_iss_parameter_supported: true, scopes_supported: ['mcp'],
  } }))
}

for (const [apiOrigin, outcome] of [parentOrigin, 'http://127.0.0.1:8766'].flatMap(apiOrigin =>
  (['allow', 'deny', 'account-changed', 'wrong-state', 'wrong-issuer'] as const).map(outcome => [apiOrigin, outcome] as const),
)) {
  test(`Octomate MCP OAuth completes through the renderer: ${outcome} at ${apiOrigin}`, async ({ page }) => {
    await mockViews(page, { authorize: true })
    await mockOAuthMetadata(page, apiOrigin)
    const connected: string[] = []
    page.on('request', request => { if (new URL(request.url()).pathname === '/mcp' && request.method() === 'POST') connected.push(new URL(request.url()).origin) })
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    const documentNavigations: string[] = []
    page.on('request', request => {
      if (request.isNavigationRequest() && request.frame() === page.mainFrame()) documentNavigations.push(request.url())
    })
    let authorization: URL | undefined
    let authorizationRequests = 0
    let approvals = 0
    const registeredId = process.env.VITE_MCP_CLIENT_ID ?? 'registered-host'
    const preRegistered = outcome !== 'deny' || !!process.env.VITE_MCP_CLIENT_ID
    if (preRegistered && !process.env.VITE_MCP_CLIENT_ID) await page.addInitScript(({ clientId, issuer }) => {
      if (window !== window.top) return
      sessionStorage.setItem('octomate.mcp.user', 'owner')
      sessionStorage.setItem('octomate.mcp.client', JSON.stringify({ client_id: clientId, issuer }))
    }, { clientId: registeredId, issuer: apiOrigin + '/' })
    let exchanges = 0
    let registrations = 0
    await page.route('**/oauth/register', route => {
      registrations++
      const metadata = route.request().postDataJSON()
      expect(metadata).toMatchObject({ client_name: 'Octomate', scope: 'mcp', token_endpoint_auth_method: 'none', redirect_uris: [`${parentOrigin}/auth/mcp/callback`] })
      return route.fulfill({ status: 201, json: { ...metadata, client_id: 'trunkline' } })
    })
    await page.route('**/oauth/authorize?*', route => {
      authorizationRequests++
      authorization = new URL(route.request().url())
      expect(authorization.searchParams.get('resource')).toBe(`${apiOrigin}/mcp`)
      expect(authorization.searchParams.get('code_challenge_method')).toBe('S256')
      expect(authorization.searchParams.get('client_id')).toBe(preRegistered ? registeredId : 'trunkline')
      if (route.request().method() === 'POST') {
        expect(route.request().headers()['x-octomate-request']).toBe('1')
        return route.fulfill({ json: { ticket: 'test-ticket' } })
      }
      return route.fulfill({ status: 302, headers: { Location: `${parentOrigin}/auth/authorize#ticket=test-ticket` } })
    })
    await page.route('**/oauth/consent/inspect', route => route.fulfill({ json: {
      client_name: 'Octomate', consent_required: outcome === 'deny',
      redirect_uri: `${parentOrigin}/auth/mcp/callback`, resource: `${apiOrigin}/mcp`, scopes: ['mcp'], user_id: 'owner', username: 'owner',
    } }))
    await page.route('**/oauth/consent/decide', route => {
      approvals++
      expect(route.request().headers()['x-octomate-request']).toBe('1')
      expect(route.request().postDataJSON()).toEqual({ ticket: 'test-ticket', expected_user_id: 'owner', approve: outcome !== 'deny', ...(outcome === 'deny' ? {} : { automatic: true }) })
      if (outcome === 'account-changed') return route.fulfill({ status: 409, json: { detail: 'Your signed-in account changed. Review the request again.' } })
      const callback = new URL('/auth/mcp/callback', parentOrigin)
      callback.searchParams.set('state', outcome === 'wrong-state' ? 'wrong' : authorization!.searchParams.get('state')!)
      callback.searchParams.set('iss', outcome === 'wrong-issuer' ? 'https://other.example/' : apiOrigin + '/')
      callback.searchParams.set(outcome === 'deny' ? 'error' : 'code', outcome === 'deny' ? 'access_denied' : 'test-code')
      return route.fulfill({ json: { redirect_uri: callback.href } })
    })
    await page.route('**/oauth/token', route => {
      exchanges++
      const params = new URLSearchParams(route.request().postData()!)
      expect(params.get('grant_type')).toBe('authorization_code')
      expect(params.get('resource')).toBe(`${apiOrigin}/mcp`)
      expect(params.get('code')).toBe('test-code')
      expect(createHash('sha256').update(params.get('code_verifier')!).digest('base64url')).toBe(authorization!.searchParams.get('code_challenge'))
      return route.fulfill({ json: { access_token: 'test-access', token_type: 'Bearer', refresh_token: 'test-refresh', scope: 'mcp' } })
    })
    await page.goto('/work/artifacts/app-a')
    if (outcome === 'deny') {
      await expect(page.getByRole('heading', { name: 'Authorize access' })).toBeVisible()
      await page.getByRole('button', { name: 'Deny', exact: true }).click()
    }
    if (outcome === 'allow') {
      const app = await contentFrame(page, 'app-a')
      await app.evaluate("window.send('tools/call', { name: 'refresh' }, 'refresh')")
      await expect.poll(() => app.evaluate('window.replies.refresh?.result.structuredContent.label')).toBe('app-a')
      expect(exchanges).toBe(1)
      if (process.env.VITE_MCP_CLIENT_ID) {
        expect(documentNavigations).toEqual([`${parentOrigin}/work/artifacts/app-a`])
        expect(await page.evaluate(() => ['state', 'verifier', 'return'].map(key => sessionStorage.getItem('octomate.mcp.' + key)))).toEqual([null, null, null])
      }
      expect(connected.length).toBeGreaterThan(0)
      expect(new Set(connected)).toEqual(new Set([apiOrigin]))
      if (process.env.VITE_MCP_CLIENT_ID) {
        await page.route('**/api/auth/logout', route => route.fulfill({ status: 204 }))
        await page.route('**/api/auth/login', route => route.fulfill({ status: 204 }))
        await page.evaluate(async modulePath => {
          const { useAuth } = await import(modulePath)
          await useAuth.getState().actions.signOut()
          history.replaceState(null, '', '/work/artifacts/app-a')
        }, '/src/state/auth.ts')
        await expect(page.getByRole('heading', { name: 'Sign in.', exact: true })).toBeVisible()
        await expect(page.locator('iframe[title="app-a"]')).toHaveCount(0)
        expect(approvals).toBe(1)
        expect(authorizationRequests).toBe(1)
        await page.locator('input[name="username"]').fill('owner')
        await page.locator('input[name="password"]').fill('Test password1!')
        await page.getByRole('button', { name: 'Sign in →' }).click()
        await contentFrame(page, 'app-a')
        await expect(page.getByRole('alert')).toHaveCount(0)
        expect(approvals).toBe(2)
        expect(documentNavigations).toEqual([`${parentOrigin}/work/artifacts/app-a`])
      }
      await page.reload()
      await contentFrame(page, 'app-a')
      expect(registrations).toBe(0)
      expect(approvals).toBe(process.env.VITE_MCP_CLIENT_ID ? 2 : 1)
      await page.evaluate(() => sessionStorage.clear())
      await page.reload()
      await contentFrame(page, 'app-a')
      expect(registrations).toBe(0)
      expect(approvals).toBe(process.env.VITE_MCP_CLIENT_ID ? 3 : 2)
      await page.screenshot({ path: `/private/tmp/trunkline-first-party-${new URL(apiOrigin).port}.png` })
    } else {
      await expect(page.getByRole('alert')).toBeVisible()
      expect(exchanges).toBe(0)
      expect(await page.evaluate(() => sessionStorage.getItem('octomate.mcp.tokens'))).toBeNull()
    }
    if (outcome !== 'account-changed') await expect(page).toHaveURL(`${parentOrigin}/work/artifacts/app-a`)
    await expect(page.getByRole('heading', { name: 'Authorize access' })).toHaveCount(0)
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(errors).toEqual([])
  })
}

async function contentFrame(page: Page, label = 'row-a'): Promise<Frame> {
  const frame = page.frameLocator(`iframe[title="${label}"]`).frameLocator('iframe')
  await expect(frame.locator('#result')).toHaveText(label)
  // The card stays behind its placeholder until the app's height is known, then opens to it.
  const shown = page.locator(`dialog.trk-artifact-frame:has(> iframe[title="${label}"])`)
  await expect(shown).not.toHaveAttribute('inert')
  await expect.poll(() => shown.evaluate(el => el.getAnimations().length)).toBe(0)
  // Match the containing frame element rather than relying on load order.
  for (const candidate of page.frames().filter((one) => one.url() === 'about:srcdoc')) {
    if (await candidate.locator('#result').textContent() === label) return candidate
  }
  throw new Error(`Missing app frame: ${label}`)
}

for (const width of [1280, 390]) {
  test(`artifact skeleton precedes the lazy viewer at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    await page.route('https://fonts.googleapis.com/**', route => route.fulfill({ contentType: 'text/css', body: '' }))
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
    await mockViews(page)
    let release!: () => void
    const gate = new Promise<void>(resolve => { release = resolve })
    await page.route('**/src/features/artifacts/ArtifactViewer.tsx', async route => {
      await gate
      await route.continue()
    })
    try {
      await page.goto('/tests/browser/harness.html', { waitUntil: 'domcontentloaded' })
      const skeleton = page.locator('#pm-row-a').getByRole('status', { name: 'Loading artifact' })
      await expect(skeleton).toBeVisible()
      await expect(skeleton).toBeEmpty()
      await expect(skeleton).toHaveCSS('height', '240px')
      await expect(skeleton).toHaveClass(/lt-skeleton/)
      await page.screenshot({ path: `/private/tmp/trunkline-status/artifact-hint-${width}.png` })
      release()
      await contentFrame(page)
      await page.reload()
      await contentFrame(page)
      await expect(page.locator('vite-error-overlay')).toHaveCount(0)
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
      expect(errors).toEqual([])
    } finally {
      release()
    }
  })
}

test('page refresh keeps an early-saved artifact after its originating tool card', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 900 })
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({ contentType: 'text/css', body: '' }))
  await mockViews(page, { htmlArtifact: true, html: '<p id="result">Saved chart</p>' })
  await page.routeWebSocket(/\/api\/live/, () => {})
  const at = '2026-11-04T02:00:00Z'
  const thread: ApiThread = {
    id: 'thread', kind: 'thread', chat_type: 'thread', chat_id: 'owner',
    channel_tentacle_id: 'trunkline', channel_thread_id: 'artifact-thread', title: 'Artifact order',
    project_id: null, status: 'active', created_at: at, updated_at: at, handoffs: [],
  }
  const artifact: ApiThreadMessage = {
    id: 'row-a', kind: 'artifact', artifact_id: 'app-a', thread_id: thread.id,
    platform_message_id: null, reply_id: '', happened_at: at, created_at: at,
    direction: 'outbound', actor_kind: 'agent', agent_tentacle_id: 'codex', sender: null, segments: [], message_text: '',
  }
  // The artifact was committed during the call, before the model messages at turn end.
  const messages: ApiModelMessage[] = [
    { id: 'zzz1', run_id: 'run', kind: 'response', timestamp: at, thread_messages: [artifact], parts: [
      { part_kind: 'text', content: 'Creating the chart.' },
      { part_kind: 'builtin-tool-call', tool_name: 'codex_mcp_tool_call', tool_call_id: 'chart-call', args: {} },
      { part_kind: 'builtin-tool-return', tool_name: 'codex_mcp_tool_call', tool_call_id: 'chart-call', content: 'Chart ready' },
    ] },
    { id: 'zzz2', run_id: 'run', kind: 'response', timestamp: at, thread_messages: [], parts: [{ part_kind: 'text', content: 'The chart is ready.' }] },
  ]
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const path = new URL(route.request().url()).pathname
    if (path.includes('/artifacts/')) return route.fallback()
    if (path === '/api/threads') return route.fulfill({ json: { items: [thread], total: 1, has_more: false, next_cursor: '' } })
    if (path.endsWith('/detail')) return route.fulfill({ json: threadDetail(thread, { model: pageOf([...messages].reverse()), unbound: pageOf([artifact]) }) })
    if (path === '/api/threads/thread') return route.fulfill({ json: thread })
    const items = path.endsWith('/conversations/messages') ? [...messages].reverse() : [artifact]
    if (path.endsWith('/messages')) return route.fulfill({ json: { items, total: items.length, has_more: false, next_cursor: null } })
    if (path.endsWith('/projects')) return route.fulfill({ json: [] })
    if (path.endsWith('/usage') || path.endsWith('/permissions')) return route.fulfill({ json: {} })
    if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
    if (path.endsWith('/operations')) return route.fulfill({ json: { source: null, barred: {}, teleport: { destinations: [], here: null, routes: {} }, summon: { destinations: [], here: null, routes: {} } } })
    return route.fulfill({ json: [] })
  })
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
  let release!: () => void
  const loading = new Promise<void>(resolve => { release = resolve })
  await page.route('**/src/features/artifacts/ArtifactViewer.tsx', async route => {
    await loading
    await route.continue()
  })
  try {
    await page.goto('/threads/thread', { waitUntil: 'domcontentloaded' })
    const skeleton = page.locator('#pm-row-a').getByRole('status', { name: 'Loading artifact' })
    await expect(skeleton).toBeVisible()
    await expect(skeleton).toHaveClass(/lt-skeleton/)
    await page.screenshot({ animations: 'disabled', path: '/private/tmp/trunkline-status/artifact-loading-console.png' })
  } finally {
    release()
  }
  for (const reload of [false, true]) {
    if (reload) await page.reload()
    const card = page.locator('#pm-row-a')
    await expect(card.frameLocator('iframe').frameLocator('iframe').locator('#result')).toHaveText('Saved chart')
    await expect(card).toHaveCount(1)
    expect(await card.evaluate(el => el.previousElementSibling?.id)).toBe('pm-zzz1.1')
    expect(await card.evaluate(el => el.nextElementSibling?.id)).toBe('pm-zzz2.0')
  }
  await expect(page).toHaveURL(/\/threads\/thread$/)
  await expect(page).toHaveTitle('Octomate')
  await expect(page.locator('vite-error-overlay')).toHaveCount(0)
  await page.screenshot({ animations: 'disabled', path: '/private/tmp/trunkline-status/artifact-reloaded.png' })
  expect(errors).toEqual([])
})

test('two ledger cards initialize independently and receive complete input before result', async ({ page }) => {
  const reads = await mockViews(page)
  await page.goto('/tests/browser/harness.html')
  const a = await contentFrame(page)
  const b = await contentFrame(page, 'row-b')
  const messages = await a.evaluate<Array<{ method: string; params: { arguments: { diagram: string }; _meta: { saved: string }; content: { text: string }[]; isError: boolean } }>>("window.received.filter(m => m.method !== 'ui/notifications/host-context-changed')")
  expect(messages.map((message: { method: string }) => message.method)).toEqual(['ui/notifications/tool-input', 'ui/notifications/tool-result'])
  expect(messages[0].params.arguments.diagram).toBe(large)
  expect(messages[1].params._meta.saved).toBe(large)
  expect(messages[1].params.content[0].text).toBe(large)
  expect(messages[1].params.isError).toBe(false)
  expect(await b.evaluate("window.received.find(m => m.method === 'ui/notifications/tool-input').params.arguments.label")).toBe('row-b')
  expect(reads).toHaveLength(2)
})

test('captured apps replay without a tool descriptor and reopen in the same viewer', async ({ page }) => {
  const reads = await mockViews(page, { captured: true })
  await page.goto('/tests/browser/harness.html')
  const app = await contentFrame(page)
  expect(await app.evaluate('window.host.hostContext.toolInfo')).toBeUndefined()
  expect(await app.evaluate("window.received.filter(m => m.method.startsWith('ui/notifications/tool-')).map(m => m.method)")).toEqual([
    'ui/notifications/tool-input', 'ui/notifications/tool-result',
  ])
  expect(await app.evaluate("window.received.find(m => m.method === 'ui/notifications/tool-result').params._meta.saved")).toBe(large)
  await app.evaluate("document.querySelector('#result').textContent = 'local change'")
  await page.getByRole('button', { name: 'Reload' }).first().click()
  await contentFrame(page)
  await expect.poll(() => reads.length).toBe(3)
  await page.goto('/work/artifacts/row-a')
  await contentFrame(page)
})

for (const htmlArtifact of [false, true]) {
  test(`${htmlArtifact ? 'HTML' : 'MCP app'} skeleton covers fetching, sandbox startup and reload`, async ({ page }) => {
    let releaseRead!: () => void
    let readGate = new Promise<void>(resolve => { releaseRead = resolve })
    let releaseSandbox!: () => void
    const sandboxGate = new Promise<void>(resolve => { releaseSandbox = resolve })
    await mockViews(page, {
      htmlArtifact, html: htmlArtifact ? '<div id="result">Saved chart</div>' : appHtml,
      beforeRead: () => readGate,
    })
    await page.route(`${sandboxOrigin}/artifacts/sandbox.js`, async route => {
      await sandboxGate
      await route.continue()
    })
    await page.goto('/tests/browser/harness.html')
    const card = page.locator('#pm-row-a')
    const skeleton = card.getByRole('status', { name: 'Loading artifact' })
    try {
      await expect(skeleton).toBeVisible()
      await expect(skeleton).toHaveCSS('height', '240px')
      await expect(skeleton).toHaveCSS('border-radius', '0px')
      await expect(card).toHaveCSS('width', '640px')
      await expect(card.locator('iframe')).toHaveCount(0)
      expect(await skeleton.evaluate(el => getComputedStyle(el, '::after').animationName)).toBe('lt-sheen')
      await page.emulateMedia({ reducedMotion: 'reduce' })
      expect(await skeleton.evaluate(el => getComputedStyle(el, '::after').animationName)).toBe('none')
      await page.emulateMedia({ reducedMotion: 'no-preference' })
      releaseRead()
      await expect(card.locator('iframe')).toHaveCount(1)
      await expect(skeleton).toBeVisible()
      await expect(card.locator('.trk-artifact-stage')).toHaveAttribute('aria-busy', 'true')
      await expect(card.locator('.trk-artifact-frame')).toHaveAttribute('inert', '')
      await expect(card.locator('.trk-artifact-frame')).toHaveCSS('opacity', '0')
      await card.screenshot({ path: test.info().outputPath('artifact-loading.png') })
      releaseSandbox()
      await expect(skeleton).toHaveCount(0)
      await expect(card.locator('.trk-artifact-stage')).toHaveAttribute('aria-busy', 'false')
      await expect(card.locator('.trk-artifact-frame')).not.toHaveAttribute('inert')
      await expect(card.locator('.trk-artifact-frame')).toBeVisible()
      await expect(card).toHaveCSS('width', '640px')
      const content = card.frameLocator('iframe').frameLocator('iframe')
      await expect(content.locator('#result')).toHaveText(htmlArtifact ? 'Saved chart' : 'row-a')
      readGate = new Promise<void>(resolve => { releaseRead = resolve })
      await card.hover()
      await card.getByRole('button', { name: 'Reload', exact: true }).click()
      await expect(skeleton).toBeVisible()
      releaseRead()
      await expect(skeleton).toHaveCount(0)
      await expect(content.locator('#result')).toHaveText(htmlArtifact ? 'Saved chart' : 'row-a')
    } finally {
      releaseRead()
      releaseSandbox()
    }
  })
}

test('wide HTML uses the chat width independently and stays responsive after reload', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await mockViews(page, {
    htmlArtifact: true, modes: { 'row-a': 'wide' },
    html: '<style>body { margin: 0; } #result { height: 120px; }</style><div id="result">Saved chart</div>',
  })
  await page.goto('/tests/browser/harness.html')
  const wide = page.locator('#pm-row-a')
  const normal = page.locator('#pm-row-b')
  const frame = wide.frameLocator('iframe').frameLocator('iframe')
  await expect(frame.locator('#result')).toHaveText('Saved chart')
  await expect(normal.getByRole('status')).toHaveCount(0)
  const availableWidth = await page.locator('#trk-chatlog').evaluate(el => el.clientWidth)
  expect(availableWidth).toBeGreaterThan(640)
  await expect(wide).toHaveCSS('width', `${availableWidth}px`)
  await expect(normal).toHaveCSS('width', '640px')
  await expect(frame.locator('body')).toHaveCSS('width', `${await wide.locator('iframe').evaluate(el => el.clientWidth)}px`)
  await wide.hover()
  await wide.getByRole('button', { name: 'Reload', exact: true }).click()
  await expect(frame.locator('#result')).toHaveText('Saved chart')
  await expect(wide).toHaveCSS('width', `${availableWidth}px`)
  await page.setViewportSize({ width: 390, height: 600 })
  const narrowWidth = await page.locator('#trk-chatlog').evaluate(el => el.clientWidth)
  expect(narrowWidth).toBeLessThanOrEqual(390)
  await expect(wide).toHaveCSS('width', `${narrowWidth}px`)
  await expect(normal).toHaveCSS('width', `${narrowWidth}px`)
  await expect(frame.locator('body')).toHaveCSS('width', `${await wide.locator('iframe').evaluate(el => el.clientWidth)}px`)
  expect(await page.locator('html').evaluate(el => el.scrollWidth)).toBe(390)
  await page.setViewportSize({ width: 1440, height: 900 })
  await expect(wide).toHaveCSS('width', `${availableWidth}px`)
  await expect(normal).toHaveCSS('width', '640px')
})

test('captured HTML interacts, resizes and reloads without an MCP app implementation', async ({ page }) => {
  const html = `<style>body { margin: 0; font: 14px sans-serif; } #result { height: 120px; }</style>
    <div id="result">Saved chart</div><button onclick="document.querySelector('#result').textContent = 'Changed'; document.querySelector('#result').style.height = '420px'">Update chart</button>`
  const reads = await mockViews(page, { htmlArtifact: true, html })
  await page.goto('/tests/browser/harness.html')
  const card = page.locator('#pm-row-a')
  const frame = card.frameLocator('iframe').frameLocator('iframe')
  await expect(frame.locator('#result')).toHaveText('Saved chart')
  await expect(card.getByRole('status')).toHaveCount(0)
  await expect(frame.locator('html')).toHaveCSS('background-color', 'rgb(237, 230, 214)')
  await frame.getByRole('button', { name: 'Update chart' }).click()
  await expect(frame.locator('#result')).toHaveText('Changed')
  await expect.poll(() => card.locator('iframe').evaluate(el => el.getBoundingClientRect().height)).toBeGreaterThan(420)
  await card.getByRole('button', { name: 'Fold', exact: true }).click()
  await card.getByRole('button', { name: 'Unfold', exact: true }).click()
  await expect(frame.locator('#result')).toHaveText('Changed')
  await page.getByRole('button', { name: 'Dark', exact: true }).click()
  await expect(frame.locator('html')).toHaveAttribute('data-theme', 'dark')
  await expect(frame.locator('html')).toHaveCSS('background-color', 'rgb(52, 49, 44)')
  await card.hover()
  await card.getByRole('button', { name: 'Reload', exact: true }).click()
  await expect(frame.locator('#result')).toHaveText('Saved chart')
  expect(reads).toHaveLength(3)
})

test('chat HTML keeps its header above the widget when expanded and folded', async ({ page }) => {
  await mockViews(page, { htmlArtifact: true, title: 'Compact layout test with a long artifact title', html: '<div style="height: 180px">Saved chart</div>' })
  await page.goto('/tests/browser/harness.html')
  const card = page.locator('#pm-row-a .trk-artifact')
  const header = card.locator(':scope > header')
  await expect(card.getByRole('status')).toHaveCount(0)
  await page.mouse.move(0, 0)
  await expect(card).toHaveCSS('width', '640px')
  await expect(header).toHaveCSS('opacity', '1')
  await expect(header.locator('strong')).toBeVisible()
  expect(await card.locator('iframe').evaluate(el => el.getBoundingClientRect().top)).toBeGreaterThanOrEqual(await header.evaluate(el => el.getBoundingClientRect().bottom))
  await card.screenshot({ path: test.info().outputPath('html-toolbar-light.png') })
  await page.getByRole('button', { name: 'Dark', exact: true }).focus()
  await page.keyboard.press('Tab')
  await expect(card.getByRole('button', { name: 'Fold', exact: true })).toBeFocused()
  await expect(card.getByRole('button', { name: 'Fold', exact: true })).toHaveCSS('outline-style', 'solid')
  expect(await card.getByRole('button', { name: 'Fold', exact: true }).evaluate(el => el.getBoundingClientRect().width)).toBeLessThan(40)
  await card.getByRole('button', { name: 'Fold', exact: true }).click()
  await page.getByRole('button', { name: 'Dark', exact: true }).focus()
  await page.mouse.move(0, 0)
  await expect(header).toHaveCSS('opacity', '1')
  await expect(header.locator('strong')).toBeVisible()
  await expect(card).toHaveCSS('border-radius', '0px')
  await page.getByRole('button', { name: 'Dark', exact: true }).click()
  await card.screenshot({ path: test.info().outputPath('html-folded-dark.png') })
  await page.setViewportSize({ width: 390, height: 600 })
  await expect(header.locator('.trk-artifact-heading')).toHaveAttribute('title', 'Compact layout test with a long artifact title')
  expect(await header.locator('strong').evaluate(el => el.scrollWidth > el.clientWidth)).toBe(true)
  expect(await page.locator('html').evaluate(el => el.scrollWidth)).toBe(390)
  await expect(card.getByRole('link', { name: 'Open', exact: true })).toBeVisible()
  await expect(card.getByRole('button', { name: 'Reload', exact: true })).toBeVisible()
  await card.screenshot({ path: test.info().outputPath('html-folded-narrow.png') })
  await card.getByRole('button', { name: 'Unfold', exact: true }).click()
  expect(await header.evaluate(el => el.getBoundingClientRect().right)).toBeLessThanOrEqual(390)
  await page.getByRole('button', { name: 'Dark', exact: true }).focus()
  await page.mouse.move(0, 0)
  await expect(header).toHaveCSS('opacity', '1')
  await expect(header.locator('strong')).toBeVisible()
  await card.screenshot({ path: test.info().outputPath('html-inline.png') })
})

test.describe('touch HTML controls', () => {
  test.use({ hasTouch: true })
  test('remain visible without hover and leave the content unobstructed', async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 600 })
    await mockViews(page, { htmlArtifact: true, html: '<button>Chart control</button>' })
    await page.goto('/tests/browser/harness.html')
    const card = page.locator('#pm-row-a')
    const header = card.locator('.trk-artifact > header')
    await expect(card.getByRole('status')).toHaveCount(0)
    await expect(header).toHaveCSS('opacity', '1')
    const clearance = await card.evaluate(el => el.querySelector('iframe')!.getBoundingClientRect().top - el.querySelector('.trk-artifact > header')!.getBoundingClientRect().bottom)
    expect(clearance).toBeGreaterThanOrEqual(0)
    await card.getByRole('button', { name: 'Fold', exact: true }).tap()
    await card.getByRole('button', { name: 'Unfold', exact: true }).tap()
    await card.frameLocator('iframe').frameLocator('iframe').getByRole('button', { name: 'Chart control' }).tap()
  })
})

test('HTML height includes authored spacing and shrinks with its content', async ({ page }) => {
  await mockViews(page, { htmlArtifact: true, html: '<style>body { margin: 12px; padding: 10px; border: 2px solid; } #result { height: 40px; }</style><div id="result">Chart</div>' })
  await page.goto('/tests/browser/harness.html')
  const card = page.locator('#pm-row-a')
  const content = card.frameLocator('iframe').frameLocator('iframe')
  await expect(content.locator('#result')).toHaveText('Chart')
  await expect(card.locator('iframe')).toHaveCSS('height', '88px')
  await content.locator('#result').evaluate(el => { el.style.height = '400px' })
  await expect(card.locator('iframe')).toHaveCSS('height', '448px')
  await content.locator('#result').evaluate(el => { el.style.height = '1400px' })
  await expect(card.locator('iframe')).toHaveCSS('height', '1000px')
  expect(await content.locator('html').evaluate(el => el.scrollHeight)).toBeGreaterThan(1000)
  await content.locator('#result').evaluate(el => { el.style.height = '40px' })
  await expect(card.locator('iframe')).toHaveCSS('height', '88px')
})

test('standalone captured HTML remains isolated from the console and network', async ({ page }) => {
  await mockViews(page, { htmlArtifact: true, html: '<div id="result">Saved chart</div>' })
  await page.goto('/work/artifacts/html-one')
  const content = page.frameLocator('iframe').frameLocator('iframe')
  await expect(content.locator('#result')).toHaveText('Saved chart')
  await expect(page.getByRole('button', { name: /^(Fold|Unfold)$/ })).toHaveCount(0)
  await expect(page.locator('.trk-artifact > header strong')).toHaveText('html-one')
  await page.locator('.trk-artifact-heading').click()
  await expect(content.locator('#result')).toBeVisible()
  expect(await page.locator('iframe').evaluate(el => el.clientWidth)).toBeGreaterThan(640)
  const sandboxed = await content.locator('body').evaluate(async () => {
    let parentBlocked = false
    try { void window.parent.document } catch { parentBlocked = true }
    let networkBlocked = false
    try { await fetch('https://console.example/private') } catch { networkBlocked = true }
    return { parentBlocked, networkBlocked }
  })
  expect(sandboxed).toEqual({ parentBlocked: true, networkBlocked: true })
  await expect(page.getByRole('alert')).toHaveCount(0)
})

for (const surface of ['html', 'body']) {
  test(`captured HTML preserves authored ${surface} colors when the host theme changes`, async ({ page }) => {
    await mockViews(page, { htmlArtifact: true, html: `<style>
      ${surface} { background: #f3f5fa; color: #17213b; }
      main { background: white; padding: 16px; }
      #themed { color: var(--color-text-primary); }
    </style><main><h1>Counter</h1><output>0</output></main><p id="themed">Theme-aware text</p>` })
    await page.goto('/tests/browser/harness.html')
    const content = page.locator('#pm-row-a').frameLocator('iframe').frameLocator('iframe')
    await expect(content.locator('main')).toHaveCSS('color', 'rgb(23, 33, 59)')
    await expect(content.locator(surface)).toHaveCSS('background-color', 'rgb(243, 245, 250)')
    await expect(content.locator('#themed')).toHaveCSS('color', 'rgb(75, 73, 66)')
    await page.getByRole('button', { name: 'Dark', exact: true }).click()
    await expect(content.locator('html')).toHaveAttribute('data-theme', 'dark')
    await expect(content.locator('main')).toHaveCSS('background-color', 'rgb(255, 255, 255)')
    await expect(content.locator('main')).toHaveCSS('color', 'rgb(23, 33, 59)')
    await expect(content.locator(surface)).toHaveCSS('background-color', 'rgb(243, 245, 250)')
    await expect(content.locator('#themed')).toHaveCSS('color', 'rgb(236, 228, 212)')
    await page.locator('#pm-row-a').hover()
    await page.locator('#pm-row-a').screenshot({ path: test.info().outputPath('html-authored-colors.png') })
  })
}

test('folding preserves app state and hides only that card until it is unfolded', async ({ page }) => {
  const reads = await mockViews(page, { html: appHtml.replace('<body>', '<body><input aria-label="Diagram note">') })
  await page.goto('/tests/browser/harness.html')
  await page.addStyleTag({ content: readFileSync('src/styles/motion.css', 'utf8') })
  const app = await contentFrame(page)
  const other = await contentFrame(page, 'row-b')
  const card = page.locator('#pm-row-a')
  const fold = card.getByRole('button', { name: 'Fold', exact: true })
  const contentId = await fold.getAttribute('aria-controls')
  await app.getByRole('textbox', { name: 'Diagram note' }).fill('Unsaved edit')
  await app.evaluate("window.send('ui/notifications/size-changed', { height: 300 })")
  await fold.press('Enter')
  await expect(card.getByRole('button', { name: 'Unfold', exact: true })).toHaveAttribute('aria-expanded', 'false')
  await expect(card.getByRole('button', { name: 'Unfold', exact: true })).toBeFocused()
  const toggleRight = await card.getByRole('button', { name: 'Unfold', exact: true }).evaluate(el => el.getBoundingClientRect().right)
  for (const control of [card.getByRole('link', { name: 'Open', exact: true }), card.getByRole('button', { name: 'Reload', exact: true })]) {
    expect(await control.evaluate(el => el.getBoundingClientRect().left)).toBeGreaterThan(toggleRight)
  }
  await page.keyboard.press('Tab')
  await expect(card.getByRole('link', { name: 'Open', exact: true })).toBeFocused()
  await expect(page.locator(`[id="${contentId}"]`)).toHaveAttribute('inert', '')
  await expect(page.locator(`[id="${contentId}"]`)).toHaveAttribute('aria-hidden', 'true')
  await expect.poll(() => card.evaluate(el => el.getBoundingClientRect().height)).toBeLessThan(60)
  await expect(card.locator('iframe')).toHaveCount(1)
  await expect(other.locator('#result')).toBeVisible()
  await expect(page.locator('#pm-row-b').getByRole('button', { name: 'Fold', exact: true })).toHaveAttribute('aria-expanded', 'true')
  await app.evaluate(`window.send('ui/request-display-mode', { mode: 'fullscreen' }, 'folded-fullscreen');
    window.send('ui/open-link', { url: 'https://external.test/' }, 'folded-link');
    window.send('ui/download-file', { contents: [{ type: 'resource', resource: { uri: 'file:///hidden.txt', text: 'hidden' } }] }, 'folded-download')`)
  await expect.poll(() => app.evaluate("window.replies['folded-fullscreen']?.result.mode")).toBe('inline')
  await expect.poll(() => app.evaluate("window.replies['folded-link']?.result.isError")).toBe(true)
  await expect.poll(() => app.evaluate("window.replies['folded-download']?.result.isError")).toBe(true)
  await card.screenshot({ path: test.info().outputPath('artifact-folded.png') })
  await card.getByRole('button', { name: 'Unfold', exact: true }).click()
  await expect(card.getByRole('button', { name: 'Fold', exact: true })).toHaveAttribute('aria-expanded', 'true')
  await expect(app.getByRole('textbox', { name: 'Diagram note' })).toBeVisible()
  await expect(app.getByRole('textbox', { name: 'Diagram note' })).toHaveValue('Unsaved edit')
  await expect(card.locator('iframe')).toHaveCSS('height', '300px')
  expect(await app.evaluate("window.received.filter(m => m.method === 'ui/notifications/tool-result').length")).toBe(1)
  expect(await app.evaluate('document.body.dataset.teardown')).toBeUndefined()
  expect(reads).toHaveLength(2)
})

for (const path of ['/artifacts', '/work/artifacts']) {
  test(`standalone ${path} route reloads the saved artifact and keeps its URL`, async ({ page }) => {
    const reads = await mockViews(page, { path })
    await page.goto(`${path}/app-a`)
    await contentFrame(page, 'app-a')
    await expect(page.getByRole('button', { name: /^(Fold|Unfold)$/ })).toHaveCount(0)
    await page.locator('.trk-artifact-heading').click()
    await expect(page.locator('.trk-artifact')).not.toHaveAttribute('data-folded')
    await page.getByRole('button', { name: 'Reload', exact: true }).click()
    await contentFrame(page, 'app-a')
    await page.reload()
    await contentFrame(page, 'app-a')
    expect(page.url()).toBe(`${parentOrigin}${path}/app-a`)
    expect(reads.length).toBeGreaterThanOrEqual(3)
    expect(reads.every((url) => url.endsWith('/api/artifacts/app-a'))).toBe(true)
  })
}

test('an app that reports its height opens from the placeholder straight to that height', async ({ page }) => {
  const label = "document.querySelector('#result').textContent = data.params.structuredContent.label;"
  await mockViews(page, { html: appHtml.replace(label, `${label} send('ui/notifications/size-changed', { height: 300 });`) })
  await page.addInitScript(() => {
    const heights: number[] = []
    Object.assign(window, { heights })
    const sample = () => {
      const stage = document.querySelector('#pm-row-a .trk-artifact-stage')
      if (stage) heights.push(Math.round(stage.getBoundingClientRect().height))
      requestAnimationFrame(sample)
    }
    requestAnimationFrame(sample)
  })
  await page.goto('/tests/browser/harness.html')
  await page.addStyleTag({ content: readFileSync('src/styles/motion.css', 'utf8') })
  await contentFrame(page)
  const stage = page.locator('#pm-row-a .trk-artifact-stage')
  await expect(stage).toHaveAttribute('aria-busy', 'false')
  await expect(stage).toHaveCSS('height', '300px')
  const heights = await page.evaluate(() => (window as unknown as { heights: number[] }).heights)
  // Never the 480px guess: the placeholder's 240px, then one move to the reported 300px.
  expect(heights[0]).toBe(240)
  expect(Math.max(...heights)).toBe(300)
  expect(heights).toEqual([...heights].sort((a, b) => a - b))
})

for (const width of [1280, 390]) {
  test(`App document sizing does not inherit the initial iframe height at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    const result = "document.querySelector('#result').textContent = data.params.structuredContent.label;"
    const html = appHtml.replace(result, `${result} requestAnimationFrame(() => send('ui/notifications/size-changed', { height: document.documentElement.scrollHeight }));`).replace('</body>', `
      <div id="toolbar">Viewer controls</div>
      <style>
        * { box-sizing: border-box; }
        body { margin: 0; padding: 8px; }
        #result { height: 320px; background: #222; color: white; }
        #toolbar { height: 40px; margin-top: 10px; }
        @media (max-width: 420px) { #toolbar { height: 80px; } }
      </style></body>`)
    await mockViews(page, { html })
    await page.goto('/tests/browser/harness.html')
    const app = await contentFrame(page)
    const frame = page.locator('iframe[title="row-a"]')
    const expected = width === 390 ? 426 : 386
    await expect(frame).toHaveCSS('height', `${expected}px`)
    expect(await app.locator('body').evaluate(el => el.getBoundingClientRect().height)).toBe(expected)
    await expect(page.locator('#pm-row-a .trk-artifact-frame')).toHaveCSS('border-radius', '0px')
    await page.locator('#pm-row-a').screenshot({ path: `/private/tmp/artifact-sizing-${width}.png` })
  })
}

test('resize is bounded, theme is updated, and removing cards tears down frames', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 1000 })
  await mockViews(page)
  await page.goto('/tests/browser/harness.html')
  const app = await contentFrame(page)
  const frame = page.locator('iframe[title="row-a"]')
  await expect(frame).toHaveCSS('height', '480px')
  await app.evaluate("window.send('ui/notifications/size-changed', { height: 5000 })")
  await expect(frame).toHaveCSS('height', '1000px')
  await expect(page.locator('#pm-row-a')).toHaveCSS('width', '640px')
  await expect.poll(() => app.evaluate('window.host.hostContext.containerDimensions.width')).toBe(await frame.evaluate(el => el.clientWidth))
  expect(await app.evaluate('window.host.hostContext.containerDimensions.maxHeight')).toBe(1000)
  await page.setViewportSize({ width: 390, height: 600 })
  await expect(frame).toHaveCSS('height', '1000px')
  expect(await frame.evaluate(el => el.getBoundingClientRect().right)).toBeLessThanOrEqual(390)
  await expect.poll(() => app.evaluate('window.host.hostContext.containerDimensions.width')).toBe(await frame.evaluate(el => el.clientWidth))
  await expect.poll(() => app.evaluate('window.host.hostContext.containerDimensions.maxHeight')).toBe(1000)
  await page.setViewportSize({ width: 1440, height: 1000 })
  await expect(frame).toHaveCSS('height', '1000px')
  await app.evaluate("window.send('ui/notifications/size-changed', { height: 0 })")
  await expect(frame).toHaveCSS('height', '100px')
  await page.getByRole('button', { name: 'Dark', exact: true }).click()
  await expect(app.locator('body')).toHaveAttribute('data-theme', 'dark')
  await page.getByRole('button', { name: 'Remove cards' }).click()
  await expect(page.locator('iframe')).toHaveCount(0)
})

test('a tall second diagram grows independently without being limited by the window height', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 740 })
  await mockViews(page)
  await page.goto('/tests/browser/harness.html')
  const first = await contentFrame(page)
  const second = await contentFrame(page, 'row-b')
  await first.evaluate("window.send('ui/notifications/size-changed', { height: 256 })")
  await second.evaluate("window.send('ui/notifications/size-changed', { height: 950 })")
  await expect.poll(() => page.locator('iframe[title="row-a"]').evaluate(el => parseFloat(getComputedStyle(el).height))).toBeCloseTo(256, 1)
  await expect(page.locator('iframe[title="row-b"]')).toHaveCSS('height', '950px')
  await second.evaluate("window.send('ui/notifications/size-changed', { height: 480 })")
  await expect(page.locator('iframe[title="row-b"]')).toHaveCSS('height', '480px')
})

test('artifact resize and folding keep the reader on the current card', async ({ page }) => {
  await mockViews(page, { html: appHtml.replace('</body>', `<button id="resize" onclick="window.expanded = !window.expanded; document.querySelector('#result').style.height = window.expanded ? '850px' : '200px'; window.send('ui/notifications/size-changed', { height: document.body.offsetHeight })">Resize diagram</button>
    <style>body { margin: 0; } #result { height: 200px; }</style></body>`) })
  await page.goto('/tests/browser/harness.html')
  await page.addStyleTag({ content: readFileSync('src/styles/motion.css', 'utf8') + `
    #trk-chatlog { height: 600px; overflow-y: auto; zoom: 0.9; }
    #trk-chatlog::before, #trk-chatlog::after { content: ''; display: block; height: 1000px; }
  ` })
  const app = await contentFrame(page)
  await contentFrame(page, 'row-b')
  const card = page.locator('#pm-row-a')
  const log = page.locator('#trk-chatlog')
  await card.evaluate(async el => { await Promise.all(el.getAnimations().map(animation => animation.finished)) })
  await app.getByRole('button', { name: 'Resize diagram' }).focus()
  await log.evaluate(el => { el.scrollTop = 940 })
  const top = await card.evaluate(el => el.getBoundingClientRect().top)
  await app.getByRole('button', { name: 'Resize diagram' }).press('Enter')
  await expect.poll(() => card.evaluate(el => el.clientHeight)).toBeGreaterThan(850)
  expect(await card.evaluate(el => el.getBoundingClientRect().top)).toBeCloseTo(top, 0)
  await card.getByRole('button', { name: 'Fold', exact: true }).click()
  await expect.poll(() => card.evaluate(el => el.clientHeight)).toBeLessThan(60)
  expect(await card.evaluate(el => el.getBoundingClientRect().top)).toBeCloseTo(top, 0)
  await card.getByRole('button', { name: 'Unfold', exact: true }).click()
  await expect.poll(() => card.evaluate(el => el.clientHeight)).toBeGreaterThan(850)
  expect(await card.locator('.trk-artifact > header').evaluate(el => el.getBoundingClientRect().top)).toBeCloseTo(await log.evaluate(el => el.getBoundingClientRect().top), 0)
  await app.getByRole('button', { name: 'Resize diagram' }).scrollIntoViewIfNeeded()
  await app.getByRole('button', { name: 'Resize diagram' }).press('Enter')
  await expect.poll(() => card.evaluate(el => el.clientHeight)).toBeLessThan(300)
  expect(await card.evaluate(el => el.getBoundingClientRect().bottom)).toBeGreaterThan(await log.evaluate(el => el.getBoundingClientRect().top + 40))
})

for (const htmlArtifact of [false, true]) {
  test(`${htmlArtifact ? 'HTML' : 'MCP app'} expansion reveals its header from the bottom of a scaled chat`, async ({ page }) => {
    await mockViews(page, { htmlArtifact, html: htmlArtifact
      ? '<style>body { margin: 0; } #result { height: 850px; }</style><div id="result">row-a</div>' : appHtml })
    await page.goto('/tests/browser/harness.html')
    await page.addStyleTag({ content: `
      #trk-chatlog { height: 480px; overflow-y: auto; zoom: 0.9; }
      #trk-chatlog::before, #trk-chatlog::after { content: ''; display: block; height: 800px; }
    ` })
    const card = page.locator('#pm-row-a')
    const header = card.locator('.trk-artifact > header')
    const log = page.locator('#trk-chatlog')
    const content = card.frameLocator('iframe').frameLocator('iframe')
    await expect(content.locator('#result')).toHaveText('row-a')
    if (!htmlArtifact) await content.locator('body').evaluate(() => {
      parent.postMessage({ jsonrpc: '2.0', method: 'ui/notifications/size-changed', params: { height: 850 } }, '*')
    })
    await expect.poll(() => card.locator('iframe').evaluate(el => Math.abs(parseFloat(getComputedStyle(el).height) - 850))).toBeLessThan(1.1)
    expect(await log.evaluate(el => el.scrollTop)).toBe(0)
    for (const reducedMotion of ['no-preference', 'reduce'] as const) {
      await page.emulateMedia({ reducedMotion })
      await card.getByRole('button', { name: 'Fold', exact: true }).click()
      await expect.poll(() => card.evaluate(el => el.clientHeight)).toBeLessThan(60)
      await log.evaluate(el => {
        const scale = el.getBoundingClientRect().height / el.clientHeight
        el.scrollTop += (el.querySelector('#pm-row-a')!.getBoundingClientRect().top - el.getBoundingClientRect().bottom) / scale + 48
      })
      await card.getByRole('button', { name: 'Unfold', exact: true }).click()
      await expect.poll(() => card.evaluate(el => el.clientHeight)).toBeGreaterThan(890)
      await expect.poll(async () => await header.evaluate(el => el.getBoundingClientRect().top) - await log.evaluate(el => el.getBoundingClientRect().top)).toBeCloseTo(0, 0)
      expect(await page.evaluate(() => window.scrollY)).toBe(0)
      await expect(content.locator('#result')).toHaveText('row-a')
    }
  })
}

test('artifact motion animates the host frame and respects reduced motion', async ({ page }) => {
  await mockViews(page)
  await page.goto('/tests/browser/harness.html')
  const app = await contentFrame(page)
  const card = page.locator('#pm-row-a')
  const frame = card.locator('.trk-artifact-frame')
  await app.evaluate("window.send('ui/notifications/size-changed', { height: 300 })")
  await expect(frame).toHaveCSS('height', '300px')
  await app.evaluate("window.send('ui/notifications/size-changed', { height: 800 })")
  await expect(card.locator('iframe')).toHaveCSS('height', '800px')
  const motion = await frame.evaluate(el => {
    const animation = el.getAnimations()[0]
    if (!animation?.effect) throw new Error('Expected a frame height transition')
    const duration = animation.effect.getComputedTiming().duration
    if (typeof duration !== 'number') throw new Error('Expected a finite transition duration')
    animation.pause()
    animation.currentTime = duration / 2
    const height = el.getBoundingClientRect().height
    animation.finish()
    return { height, duration }
  })
  expect(motion.height).toBeGreaterThan(300)
  expect(motion.height).toBeLessThan(800)
  expect(motion.duration).toBe(380)
  await expect(frame).toHaveCSS('height', '800px')
  await expect(card.locator('.lt-fold')).toHaveCSS('transition-duration', '0.38s')
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await app.evaluate("window.send('ui/notifications/size-changed', { height: 300 })")
  await expect(frame).toHaveCSS('height', '300px')
  expect(await frame.evaluate(el => el.getAnimations().length)).toBe(0)
  await card.getByRole('button', { name: 'Fold', exact: true }).click()
  expect(await card.evaluate(el => el.getBoundingClientRect().height)).toBeLessThan(60)
})

test('opaque iframe cannot read the console or proxy and CSP blocks undeclared fetches and frames', async ({ page }) => {
  await mockViews(page)
  const blocked: string[] = []
  page.on('request', (request) => { if (/forbidden|blocked\.test/.test(request.url())) blocked.push(request.url()) })
  await page.goto('/tests/browser/harness.html')
  const app = await contentFrame(page)
  expect(await app.evaluate(() => {
    const blocked = []
    try { void parent.document; blocked.push(false) } catch { blocked.push(true) }
    try { void top!.document; blocked.push(false) } catch { blocked.push(true) }
    try { void localStorage; blocked.push(false) } catch { blocked.push(true) }
    return blocked
  })).toEqual([true, true, true])
  expect(await app.evaluate(`Promise.all(['${parentOrigin}/forbidden', 'http://blocked.test/forbidden'].map(url => fetch(url).then(() => false, () => true)))`)).toEqual([true, true])
  await app.evaluate(`const f = document.createElement('iframe'); f.src = 'http://blocked.test/frame'; document.body.append(f)`)
  await expect.poll(() => blocked.length).toBe(0)
  expect(await app.evaluate("window.host.hostCapabilities.sandbox.permissions")).toEqual({})
})

test('declared resources and connections work while reserved sandbox messages are discarded', async ({ page }) => {
  await mockViews(page, { csp: { resourceDomains: ['http://allowed.test'], connectDomains: ['http://allowed.test'] } })
  await page.route('http://allowed.test/**', (route) => route.fulfill({ headers: { 'Access-Control-Allow-Origin': '*' }, body: 'allowed' }))
  await page.goto('/tests/browser/harness.html')
  const app = await contentFrame(page)
  expect(await app.evaluate("fetch('http://allowed.test/data').then(r => r.text())")).toBe('allowed')
  await app.evaluate("window.send('ui/notifications/sandbox-resource-ready', { html: '<p>spoofed</p>' }); window.send('ui/notifications/sandbox-proxy-ready', {})")
  await expect(app.locator('#result')).toHaveText('row-a')
  expect(await app.evaluate("window.received.filter(m => m.method !== 'ui/notifications/host-context-changed').length")).toBe(2)
})

test('conversation and sampling operations remain unavailable', async ({ page }) => {
  await mockViews(page)
  await page.goto('/tests/browser/harness.html')
  const app = await contentFrame(page)
  const methods = ['ui/message', 'ui/update-model-context', 'sampling/createMessage']
  for (const method of methods) await app.evaluate(([method]) => {
    parent.postMessage({ jsonrpc: '2.0', method, params: {}, id: method }, '*')
  }, [method])
  await expect.poll(() => app.evaluate('Object.keys(window.replies).length')).toBe(methods.length)
  for (const method of methods) expect(await app.evaluate(`window.replies[${JSON.stringify(method)}].error.code`)).toBe(-32601)
  expect(await app.evaluate('Object.keys(window.host.hostCapabilities).sort()')).toEqual(['downloadFile', 'logging', 'openLinks', 'sandbox', 'serverResources', 'serverTools'])
})

test('saved Apps forward tools, resources, and prompts through the shared authenticated endpoint', async ({ page }) => {
  await mockViews(page)
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
  const calls: { path: string; method: string; params: unknown; headers: Record<string, string> }[] = []
  page.on('request', request => {
    if (!request.url().endsWith('/mcp') || request.method() !== 'POST') return
    const { method, params } = request.postDataJSON()
    calls.push({ path: new URL(request.url()).pathname, method, params, headers: request.headers() })
  })
  await page.goto('/tests/browser/harness.html')
  const app = await contentFrame(page)
  const other = await contentFrame(page, 'row-b')
  const operations = [
    ['tools/list', { cursor: 'page-two' }],
    ['tools/call', { name: 'refresh', arguments: { value: 'updated' }, _meta: { vendor: 'preserved' } }],
    ['resources/list', {}],
    ['resources/templates/list', {}],
    ['resources/read', { uri: 'data://bundle' }],
    ['prompts/list', {}],
    ['prompts/get', { name: 'describe', arguments: { value: 'this' } }],
  ] as const
  expect(calls.filter(call => call.method === 'tools/call')).toEqual([])
  for (const [method, params] of operations) {
    await app.evaluate(([method, params]) => parent.postMessage({ jsonrpc: '2.0', method, params, id: method }, '*'), [method, params])
    await expect.poll(() => app.evaluate(method => Reflect.get(window, 'replies')[method]?.result, method)).toBeTruthy()
    expect(calls.find(call => call.method === method)).toMatchObject({ path: '/mcp', params, headers: { authorization: 'Bearer test-access', 'x-octomate-artifact': 'row-a' } })
  }
  expect(await app.evaluate("window.replies['tools/list'].result.nextCursor")).toBe('next')
  expect(await app.evaluate("window.replies['tools/call'].result")).toEqual({ content: [{ type: 'text', text: 'row-a' }], structuredContent: { label: 'row-a', arguments: { value: 'updated' } }, _meta: { saved: true } })
  expect(await app.evaluate("window.replies['resources/read'].result.contents.map(item => item.text ?? item.blob)")).toEqual(['text ✓', 'AP8='])
  expect(await app.evaluate("window.replies['prompts/get'].result.messages[0].content.text")).toBe('Describe this')
  await other.evaluate("window.send('tools/call', { name: 'refresh' }, 'refresh')")
  await expect.poll(() => other.evaluate('window.replies.refresh?.result.structuredContent.label')).toBe('row-b')
  expect(calls.filter(call => call.method === 'initialize').every(call => call.headers.authorization === 'Bearer test-access')).toBe(true)
  expect(calls.find(call => call.method === 'initialize')?.params).toMatchObject({ capabilities: { extensions: { 'io.modelcontextprotocol/ui': { mimeTypes: ['text/html;profile=mcp-app'] } } } })
  await expect(page).toHaveTitle('Artifact test host')
  await expect(page).toHaveURL(/\/tests\/browser\/harness.html$/)
  await expect(page.locator('vite-error-overlay')).toHaveCount(0)
  await page.screenshot({ path: '/private/tmp/trunkline-artifact-mcp.png' })
  expect(errors).toEqual([])
})

test('captured Apps replay without connecting or advertising server operations', async ({ page }) => {
  await mockViews(page, { captured: true })
  const calls: string[] = []
  page.on('request', request => { if (request.url().endsWith('/mcp')) calls.push(request.url()) })
  await page.goto('/tests/browser/harness.html')
  const app = await contentFrame(page)
  await app.evaluate("window.send('tools/list', {}, 'tools')")
  await expect.poll(() => app.evaluate('window.replies.tools?.error.code')).toBe(-32601)
  expect(await app.evaluate('Object.keys(window.host.hostCapabilities).sort()')).toEqual(['downloadFile', 'logging', 'openLinks', 'sandbox'])
  expect(calls).toEqual([])
})

for (const listChanged of [false, true]) {
  test(`catalog notifications follow server support (${listChanged}) and stay within each App`, async ({ page }) => {
    await mockViews(page, { listChanged })
    const methods = ['notifications/tools/list_changed', 'notifications/resources/list_changed', 'notifications/prompts/list_changed']
    await page.route(url => url.pathname === '/mcp', async route => {
      const request = route.request()
      if (request.method() !== 'POST') return route.fallback()
      const { id, method } = request.postDataJSON()
      if (method !== 'tools/call') return route.fallback()
      const messages = [
        ...methods.map(method => ({ jsonrpc: '2.0', method, params: {} })),
        { jsonrpc: '2.0', id, result: { content: [{ type: 'text', text: 'updated' }] } },
      ]
      await route.fulfill({ contentType: 'text/event-stream', body: messages.map(message => `event: message\ndata: ${JSON.stringify(message)}\n\n`).join('') })
    })
    await page.goto('/tests/browser/harness.html')
    const app = await contentFrame(page)
    const other = await contentFrame(page, 'row-b')
    expect(await app.evaluate('window.host.hostCapabilities.serverTools.listChanged')).toBe(listChanged)
    expect(await app.evaluate('window.host.hostCapabilities.serverResources.listChanged')).toBe(listChanged)
    await app.evaluate("window.send('tools/call', { name: 'refresh' }, 'refresh')")
    await expect.poll(() => app.evaluate('window.replies.refresh?.result.content[0].text')).toBe('updated')
    expect(await app.evaluate("window.received.filter(message => message.method.endsWith('/list_changed')).map(message => message.method)")).toEqual(listChanged ? methods : [])
    expect(await other.evaluate("window.received.filter(message => message.method.endsWith('/list_changed'))")).toEqual([])
    await app.evaluate("window.send('ui/notifications/request-teardown', {})")
    await expect(page.locator('iframe[title="row-a"]')).toHaveCount(0)
    await other.evaluate("window.send('tools/call', { name: 'refresh' }, 'refresh')")
    await expect.poll(() => other.evaluate('window.replies.refresh?.result.content[0].text')).toBe('updated')
    expect(await other.evaluate("window.received.filter(message => message.method.endsWith('/list_changed')).map(message => message.method)")).toEqual(listChanged ? methods : [])
  })
}

test('App cancellation and teardown cancel server work and close only that connection', async ({ page }) => {
  await mockViews(page)
  const pending: Route[] = []
  const cancelled: number[] = []
  const closed: string[] = []
  await page.route(url => url.pathname === '/mcp', async route => {
    const request = route.request()
    if (request.method() === 'DELETE') closed.push(request.headers()['mcp-session-id'])
    if (request.method() !== 'POST') return route.fallback()
    const body = request.postDataJSON()
    if (body.method === 'notifications/cancelled') cancelled.push(body.params.requestId)
    if (body.method === 'tools/call' && body.params.name === 'slow') { pending.push(route); return }
    await route.fallback()
  })
  await page.goto('/tests/browser/harness.html')
  const app = await contentFrame(page)
  const other = await contentFrame(page, 'row-b')
  await app.evaluate("window.send('tools/call', { name: 'slow' }, 'cancel')")
  await expect.poll(() => pending.length).toBe(1)
  await app.evaluate("window.send('notifications/cancelled', { requestId: 'cancel', reason: 'User cancelled' })")
  await expect.poll(() => cancelled).toContain(pending[0].request().postDataJSON().id)
  await app.evaluate("window.send('tools/call', { name: 'slow' }, 'close')")
  await expect.poll(() => pending.length).toBe(2)
  const session = pending[1].request().headers()['mcp-session-id']
  await app.evaluate("window.send('ui/notifications/request-teardown', {})")
  await expect.poll(() => cancelled).toContain(pending[1].request().postDataJSON().id)
  await expect.poll(() => closed).toEqual([session])
  await expect(page.locator('#pm-row-a').getByRole('status')).toHaveText('Artifact closed. Reload to reopen.')
  await other.evaluate("window.send('tools/call', { name: 'refresh' }, 'refresh')")
  await expect.poll(() => other.evaluate('window.replies.refresh?.result.structuredContent.label')).toBe('row-b')
  await page.locator('#pm-row-a').getByRole('button', { name: 'Reload', exact: true }).click()
  const reopened = await contentFrame(page)
  await reopened.evaluate("window.send('tools/call', { name: 'refresh' }, 'refresh')")
  await expect.poll(() => reopened.evaluate('window.replies.refresh?.result.structuredContent.label')).toBe('row-a')
  await page.getByRole('button', { name: 'Remove cards', exact: true }).click()
  await expect.poll(() => closed.length).toBe(3)
  expect(new Set(closed).size).toBe(3)
  await expect(page.locator('.trk-artifact iframe')).toHaveCount(0)
})

test('concurrent MCP calls share OAuth refresh and server errors reach each App', async ({ page }) => {
  await mockViews(page)
  let refreshes = 0
  let calls = 0
  const expired: Route[] = []
  await mockOAuthMetadata(page, parentOrigin)
  await page.route('**/oauth/token', route => {
    refreshes++
    expect(new URLSearchParams(route.request().postData()!).get('grant_type')).toBe('refresh_token')
    return route.fulfill({ json: { access_token: 'renewed-access', token_type: 'Bearer', refresh_token: 'renewed-refresh', scope: 'mcp' } })
  })
  await page.route(url => url.pathname === '/mcp', async route => {
    const request = route.request()
    if (request.method() !== 'POST') return route.fallback()
    const { id, method } = request.postDataJSON()
    if (method !== 'tools/call') return route.fallback()
    calls++
    if (request.headers().authorization === 'Bearer test-access') {
      expired.push(route)
      if (expired.length === 2) await Promise.all(expired.map(call => call.fulfill({ status: 401 })))
      return
    }
    expect(request.headers().authorization).toBe('Bearer renewed-access')
    await route.fulfill({ json: { jsonrpc: '2.0', id, error: { code: -32001, message: 'Artifact installation unavailable' } } })
  })
  await page.goto('/tests/browser/harness.html')
  const app = await contentFrame(page)
  const other = await contentFrame(page, 'row-b')
  await Promise.all([app, other].map(frame => frame.evaluate("window.send('tools/call', { name: 'refresh' }, 'refresh')")))
  await expect.poll(() => app.evaluate('window.replies.refresh?.error')).toMatchObject({ code: -32001, message: expect.stringContaining('Artifact installation unavailable') })
  await expect.poll(() => other.evaluate('window.replies.refresh?.error.code')).toBe(-32001)
  expect(refreshes).toBe(1)
  expect(calls).toBe(4)
  await expect(app.locator('#result')).toHaveText('row-a')
})

test('failed MCP initialization stays behind an error and a removed card never starts its sandbox', async ({ page }) => {
  await mockViews(page)
  let initialize: Route | undefined
  await page.route(url => url.pathname === '/mcp', route => {
    if (route.request().headers()['x-octomate-artifact'] === 'row-a') return route.fulfill({ status: 403 })
    initialize = route
  })
  await page.goto('/tests/browser/harness.html')
  await expect(page.locator('#pm-row-a').getByRole('alert')).toHaveText('The artifact connection could not be opened.')
  await expect.poll(() => initialize !== undefined).toBe(true)
  await page.getByRole('button', { name: 'Remove cards', exact: true }).click()
  await expect(page.locator('.trk-artifact iframe')).toHaveCount(0)
  expect(page.frames().filter(frame => frame.url().includes('/artifacts/sandbox'))).toHaveLength(0)
})

test('links open outside the sandbox without an opener or referrer', async ({ page, context }) => {
  await mockViews(page)
  await context.route('https://external.test/**', route => route.fulfill({ body: '<title>External</title>' }))
  await page.goto('/tests/browser/harness.html')
  const app = await contentFrame(page)
  const opened = page.waitForEvent('popup')
  await app.evaluate("window.send('ui/open-link', { url: 'https://external.test/diagram#saved' }, 'link')")
  const popup = await opened
  await popup.waitForURL('https://external.test/diagram#saved')
  expect(await popup.evaluate('window.opener')).toBeNull()
  expect(await popup.evaluate('document.referrer')).toBe('')
  await expect.poll(() => app.evaluate('window.replies.link?.result')).toEqual({})
  await popup.close()
  for (const url of ['javascript:alert(1)', 'data:text/html,unsafe', 'file:///tmp/test', 'https://user:secret@external.test/', `${parentOrigin}/api/`, `${sandboxOrigin}/artifacts/sandbox`]) {
    await app.evaluate(url => { parent.postMessage({ jsonrpc: '2.0', method: 'ui/open-link', params: { url }, id: url }, '*') }, url)
    await expect.poll(() => app.evaluate(url => Reflect.get(window, 'replies')[url]?.result?.isError, url)).toBe(true)
  }
  await expect(app.locator('#result')).toHaveText('row-a')
})

test('a blocked popup offers a host link and cancellation stays within its card', async ({ page, context }) => {
  await mockViews(page)
  await context.route('https://external.test/**', route => route.fulfill({ body: '<title>External</title>' }))
  await page.goto('/tests/browser/harness.html')
  const a = await contentFrame(page)
  const b = await contentFrame(page, 'row-b')
  await page.evaluate(() => { window.open = () => null })
  await a.evaluate("window.send('ui/open-link', { url: 'https://external.test/a' }, 'link')")
  await b.evaluate("window.send('ui/open-link', { url: 'https://external.test/b' }, 'link')")
  await page.locator('#pm-row-a').getByRole('button', { name: 'Cancel', exact: true }).click()
  await expect.poll(() => a.evaluate('window.replies.link?.result.isError')).toBe(true)
  const opened = page.waitForEvent('popup')
  await page.locator('#pm-row-b').getByRole('link', { name: 'Open external.test', exact: true }).click()
  const popup = await opened
  await popup.waitForURL('https://external.test/b')
  expect(await popup.evaluate('window.opener')).toBeNull()
  await expect.poll(() => b.evaluate('window.replies.link?.result.isError')).toBe(false)
  await popup.close()
  await expect(page.getByRole('group', { name: 'Artifact browser action' })).toHaveCount(0)
})

test('embedded text and binary downloads require host clicks and preserve their bytes', async ({ page }) => {
  await mockViews(page)
  await page.goto('/tests/browser/harness.html')
  const app = await contentFrame(page)
  await app.evaluate(`window.send('ui/download-file', { contents: [
    { type: 'resource', resource: { uri: 'file:///exports/hello.txt', mimeType: 'text/plain', text: 'Hello, 世界!' } },
    { type: 'resource', resource: { uri: 'file:///exports/%2E%2E%2Fdiagram.bin', mimeType: 'application/octet-stream', blob: 'AAECA/8=' } }
  ] }, 'download')`)
  expect(await app.evaluate('window.replies.download')).toBeUndefined()
  for (const [name, bytes] of [['hello.txt', Buffer.from('Hello, 世界!')], ['_diagram.bin', Buffer.from([0, 1, 2, 3, 255])]] as const) {
    const downloading = page.waitForEvent('download')
    await page.getByRole('link', { name: `Download ${name}`, exact: true }).click()
    const download = await downloading
    expect(download.suggestedFilename()).toBe(name)
    const saved = await download.path()
    expect(readFileSync(saved!)).toEqual(bytes)
  }
  await expect.poll(() => app.evaluate('window.replies.download?.result.isError')).toBe(false)
  await expect(page.getByRole('group', { name: 'Artifact browser action' })).toHaveCount(0)
})

test('invalid, linked, oversized, and cancelled downloads produce errors without fetching', async ({ page }) => {
  await mockViews(page)
  await page.goto('/tests/browser/harness.html')
  const app = await contentFrame(page)
  const fetched: string[] = []
  page.on('request', request => { if (request.url().includes('external.test')) fetched.push(request.url()) })
  for (const [id, contents] of [
    ['linked', [{ type: 'resource_link', uri: 'https://external.test/file', name: 'file' }]],
    ['invalid', [{ type: 'resource', resource: { uri: 'file:///bad', blob: '!invalid!' } }]],
    ['empty', []],
  ] as const) {
    await app.evaluate(([id, contents]) => parent.postMessage({ jsonrpc: '2.0', method: 'ui/download-file', params: { contents }, id }, '*'), [id, contents])
    await expect.poll(() => app.evaluate(id => {
      const reply = Reflect.get(window, 'replies')[id]
      return reply?.result?.isError === true || reply?.error?.code === -32602
    }, id)).toBe(true)
  }
  await app.evaluate("window.send('ui/download-file', { contents: [{ type: 'resource', resource: { uri: 'file:///large.txt', text: 'x'.repeat(20 * 1024 * 1024 + 1) } }] }, 'large')")
  await expect.poll(() => app.evaluate('window.replies.large?.result.isError')).toBe(true)
  await app.evaluate("window.send('ui/download-file', { contents: [{ type: 'resource', resource: { uri: 'file:///cancel.txt', text: 'cancel' } }] }, 'cancel')")
  await page.getByRole('button', { name: 'Cancel', exact: true }).click()
  await expect.poll(() => app.evaluate('window.replies.cancel?.result.isError')).toBe(true)
  expect(fetched).toEqual([])
  await expect(app.locator('#result')).toHaveText('row-a')
})

test('fullscreen and Escape preserve the iframe, saved replay, and inline size', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 900 })
  const reads = await mockViews(page)
  await page.goto('/tests/browser/harness.html')
  await page.addStyleTag({ content: readFileSync('src/styles/console.css', 'utf8') })
  await page.addStyleTag({ content: readFileSync('src/styles/motion.css', 'utf8') })
  const app = await contentFrame(page)
  await app.evaluate("window.kept = 'transient'; window.send('ui/notifications/size-changed', { height: 256 }); window.send('ui/request-display-mode', { mode: 'fullscreen' }, 'full')")
  await expect.poll(() => app.evaluate('window.replies.full?.result.mode')).toBe('fullscreen')
  const dialog = page.getByRole('dialog', { name: 'row-a', exact: true })
  expect(await dialog.evaluate(el => el.matches(':modal'))).toBe(true)
  const frame = page.locator('iframe[title="row-a"]')
  const bounds = (await frame.boundingBox())!
  expect(bounds.height).toBeGreaterThan(600)
  expect(bounds.x + bounds.width).toBeLessThanOrEqual(1281)
  expect(bounds.y + bounds.height).toBeLessThanOrEqual(901)
  await dialog.screenshot({ path: test.info().outputPath('artifact-fullscreen.png') })
  await app.evaluate("window.send('ui/request-display-mode', { mode: 'pip' }, 'pip')")
  await expect.poll(() => app.evaluate('window.replies.pip?.result.mode')).toBe('fullscreen')
  await page.keyboard.press('Escape')
  await expect(dialog).toHaveAttribute('data-display-mode', 'inline')
  await expect.poll(() => frame.evaluate(el => parseFloat(getComputedStyle(el).height))).toBeCloseTo(256, 1)
  expect(await app.evaluate('window.kept')).toBe('transient')
  expect(await app.evaluate("window.received.filter(m => m.method === 'ui/notifications/tool-result').length")).toBe(1)
  await expect.poll(() => app.evaluate("window.received.filter(m => m.method === 'ui/notifications/host-context-changed').at(-1).params.displayMode")).toBe('inline')
  expect(reads).toHaveLength(2)
  await app.evaluate("window.send('ui/request-display-mode', { mode: 'fullscreen' }, 'again')")
  await page.getByRole('button', { name: 'Back to inline', exact: true }).click()
  await expect.poll(() => frame.evaluate(el => parseFloat(getComputedStyle(el).height))).toBeCloseTo(256, 1)
})

test('display modes respect the app declaration', async ({ page }) => {
  await mockViews(page, { html: appHtml.replace('appCapabilities: {}', "appCapabilities: { availableDisplayModes: ['inline'] }") })
  await page.goto('/tests/browser/harness.html')
  const app = await contentFrame(page)
  await app.evaluate("window.send('ui/request-display-mode', { mode: 'fullscreen' }, 'full')")
  await expect.poll(() => app.evaluate('window.replies.full?.result.mode')).toBe('inline')
})

test('logs identify the artifact and app teardown closes only its own card', async ({ page }) => {
  const logs: string[] = []
  const teardowns: string[] = []
  page.on('console', message => { if (message.type() === 'warning') logs.push(message.text()) })
  page.on('console', message => { if (message.text().startsWith('Fixture teardown')) teardowns.push(message.text()) })
  await mockViews(page)
  await page.goto('/tests/browser/harness.html')
  const a = await contentFrame(page)
  const b = await contentFrame(page, 'row-b')
  await a.evaluate("window.send('notifications/message', { level: 'warning', logger: 'canvas', data: 'Sample warning' })")
  await expect.poll(() => logs).toContain('[Artifact row-a / canvas] Sample warning')
  await a.evaluate("window.send('ui/notifications/request-teardown', {})")
  await expect(page.locator('#pm-row-a').getByRole('status')).toHaveText('Artifact closed. Reload to reopen.')
  await expect(page.locator('iframe[title="row-a"]')).toHaveCount(0)
  expect(teardowns).toEqual(['Fixture teardown row-a'])
  await expect(b.locator('#result')).toHaveText('row-b')
  await page.locator('#pm-row-a').getByRole('button', { name: 'Reload', exact: true }).click()
  await contentFrame(page)
})

test('request cancellation and card removal clear pending browser actions', async ({ page }) => {
  await mockViews(page)
  await page.goto('/tests/browser/harness.html')
  const app = await contentFrame(page)
  const download = "window.send('ui/download-file', { contents: [{ type: 'resource', resource: { uri: 'file:///pending.txt', text: 'pending' } }] }, 'pending')"
  await app.evaluate(download)
  await expect(page.getByRole('link', { name: 'Download pending.txt', exact: true })).toBeVisible()
  await app.evaluate("window.send('notifications/cancelled', { requestId: 'pending', reason: 'User cancelled' })")
  await expect(page.getByRole('group', { name: 'Artifact browser action' })).toHaveCount(0)
  await app.evaluate(download)
  await expect(page.getByRole('link', { name: 'Download pending.txt', exact: true })).toBeVisible()
  await page.getByRole('button', { name: 'Remove cards', exact: true }).click()
  await expect(page.getByRole('group', { name: 'Artifact browser action' })).toHaveCount(0)
  await expect(page.locator('iframe')).toHaveCount(0)
})

test('messages from another window or origin cannot resize a card', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 900 })
  await mockViews(page)
  await page.goto('/tests/browser/harness.html')
  await contentFrame(page)
  await page.evaluate(() => {
    const source = document.querySelector('iframe')!.contentWindow
    const data = { jsonrpc: '2.0', method: 'ui/notifications/size-changed', params: { height: 900 } }
    const spoof = new Event('message')
    Object.defineProperties(spoof, { source: { value: source }, origin: { value: 'https://wrong.test' }, data: { value: data } })
    window.dispatchEvent(spoof)
    window.postMessage(data, window.location.origin)
  })
  await expect(page.locator('iframe[title="row-a"]')).toHaveCSS('height', '480px')
})

test('resource errors stay visible without mounting a sandbox', async ({ page }) => {
  const reads = await mockViews(page, { fail: true })
  await page.goto('/tests/browser/harness.html')
  await expect(page.getByRole('alert')).toHaveCount(2)
  await expect(page.getByRole('alert').first()).toHaveText('Artifact installation unavailable')
  await expect(page.getByRole('alert').first()).toHaveCSS('font-family', /Fira Code/)
  await expect(page.getByRole('alert').first()).toHaveCSS('font-size', '8px')
  await expect(page.locator('iframe')).toHaveCount(0)
  expect(reads).toHaveLength(2)
})

test('an official SDK app receives design tokens at initialization and on theme changes', async ({ page }) => {
  const sdk = readFileSync(new URL(import.meta.resolve('@modelcontextprotocol/ext-apps/app-with-deps')), 'utf8')
  await mockViews(page, { csp: { resourceDomains: ['http://allowed.test'] }, html: `
    <!doctype html><style>
      body { background: var(--color-background-primary); color: var(--color-text-primary); font-family: var(--font-sans); }
      #result { background: var(--color-background-secondary); border: 1px solid var(--color-border-primary); border-radius: var(--border-radius-lg); }
    </style><div id="result"></div><script type="module">
    import { App, PostMessageTransport, applyHostStyleVariables, applyDocumentTheme } from 'http://allowed.test/sdk.js';
    const app = new App({ name: 'SDK fixture', version: '1' }, {});
    function applyStyles(ctx) {
      if (ctx.theme) applyDocumentTheme(ctx.theme);
      if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
    }
    app.onhostcontextchanged = applyStyles;
    app.addEventListener('toolinput', ({ arguments: args }) => { document.body.dataset.input = args.diagram });
    app.addEventListener('toolresult', (result) => { document.getElementById('result').textContent = result.structuredContent.label });
    app.onerror = error => { document.getElementById('result').textContent = error.message };
    await app.connect(new PostMessageTransport(window.parent, window.parent));
    applyStyles(app.getHostContext());
    </script>` })
  await page.route('http://allowed.test/sdk.js', (route) => route.fulfill({ contentType: 'text/javascript', headers: { 'Access-Control-Allow-Origin': '*' }, body: sdk }))
  await page.goto('/tests/browser/harness.html')
  const app = await contentFrame(page)
  await expect(app.locator('body')).toHaveAttribute('data-input', large)
  await expect(app.locator('body')).toHaveCSS('background-color', 'rgb(237, 230, 214)')
  await expect(app.locator('body')).toHaveCSS('color', 'rgb(75, 73, 66)')
  await expect(app.locator('#result')).toHaveCSS('border-radius', '14px')
  await page.getByRole('button', { name: 'Dark', exact: true }).click()
  await expect(app.locator('body')).toHaveCSS('background-color', 'rgb(52, 49, 44)')
  await expect(app.locator('body')).toHaveCSS('color', 'rgb(236, 228, 212)')
  await expect(app.locator('#result')).toHaveCSS('background-color', 'rgb(38, 36, 32)')
  await expect(app.locator('#result')).toHaveCSS('border-color', 'rgba(83, 78, 69, 0.8)')
  await expect(app.locator('html')).toHaveAttribute('data-theme', 'dark')
  expect(await app.locator('body').evaluate(el => getComputedStyle(el).fontFamily)).toContain('Plus Jakarta Sans')
  await page.evaluate(() => { document.documentElement.dataset.theme = 'light' })
  await expect(app.locator('body')).toHaveCSS('background-color', 'rgb(237, 230, 214)')
})

for (const htmlArtifact of [false, true]) {
  test(`${htmlArtifact ? 'HTML' : 'MCP app'} shares typography and controls while authored styles win`, async ({ page }) => {
    const content = `<style>
      main { padding: 16px; }
      @layer widget { :where(#custom, #custom-select, #custom-cell) { background: #fff; color: #17213b; border-radius: 0; font: 12px serif; } }
    </style><main><h2>Shared theme</h2><p id="result">Saved chart</p>
      <label>Note <input aria-label="Note" placeholder="Write a note"></label>
      <label><input type="checkbox" checked> Enabled</label>
      <p><button id="increment" onclick="document.querySelector('output').textContent = Number(document.querySelector('output').textContent) + 1">Increment</button>
      <output>0</output> <button disabled>Disabled</button></p>
      <p><label>Step size <select aria-label="Step size" onchange="document.querySelector('output').textContent = this.value"><option>1</option><option>2</option><option>5</option><option>10</option></select></label>
      <select id="custom-select" aria-label="Authored selector"><option>Custom</option></select></p>
      <p><a href="#result">Details</a></p><pre><code>shared theme tokens</code></pre>
      <button id="custom">Authored style</button>
      <fieldset><legend>Preferences</legend>
        <label>Email <input type="email" required aria-label="Email"></label>
        <label>Reference <input readonly value="Saved reference" aria-label="Reference"></label>
        <label>Attachment <input type="file" aria-label="Attachment"></label>
      </fieldset>
      <table aria-label="Usage"><caption>Usage overview</caption><thead><tr><th>Resource</th><th>Value</th></tr></thead>
        <tbody><tr><td>Messages</td><td>12</td></tr><tr><td>Source</td><td id="custom-cell">${'saved-resource-'.repeat(6)}</td></tr></tbody></table>
      <blockquote>Keep the widget's content and interactions.</blockquote>
      <ul><li>First item</li><li>Second item</li></ul><dl><dt>Mode</dt><dd>Preview</dd></dl>
      <details><summary>More details</summary><p>Extra information with <mark>highlighting</mark> and <kbd>Enter</kbd>.</p></details>
      <p><label>Progress <progress value="6" max="10"></progress></label> <meter min="0" max="10" value="7">7 of 10</meter></p>
      <div role="tablist" aria-label="Views"><button role="tab" aria-selected="true">Overview</button><button role="tab" aria-selected="false">Activity</button></div>
      <div role="tablist" hidden><button role="tab">Hidden tab</button></div>
      <p role="tooltip">Helpful context</p>
      <button onclick="document.querySelector('dialog').showModal()">Open information</button>
      <dialog aria-label="Widget information"><h4>Widget information</h4><p>Shared colors, native interaction.</p><button onclick="this.closest('dialog').close()">Close information</button></dialog>
      </main>`
    await mockViews(page, { htmlArtifact, html: htmlArtifact ? content : appHtml.replace('<div id="result"></div>', content) })
    await page.goto('/tests/browser/harness.html')
    const card = page.locator('#pm-row-a')
    const frame = card.frameLocator('iframe').frameLocator('iframe')
    await expect(frame.locator('#result')).toHaveText(htmlArtifact ? 'Saved chart' : 'row-a')
    // Typing reaches the app only once its card has been revealed.
    await expect(card.locator('dialog.trk-artifact-frame')).not.toHaveAttribute('inert')
    await expect(frame.locator('body')).toHaveCSS('background-color', 'rgb(237, 230, 214)')
    await expect(frame.locator('#increment')).toHaveCSS('background-color', 'rgb(246, 241, 229)')
    await expect(frame.getByLabel('Note')).toHaveCSS('background-color', 'rgb(220, 210, 188)')
    const select = frame.getByRole('combobox', { name: 'Step size' })
    await expect(select).toHaveCSS('background-color', 'rgb(220, 210, 188)')
    const customPicker = await select.evaluate(() => CSS.supports('appearance', 'base-select'))
    if (customPicker) {
      await select.click()
      await expect(frame.getByRole('option', { name: '5', exact: true })).toBeVisible()
      await card.screenshot({ path: test.info().outputPath('shared-select-light.png') })
      await frame.getByRole('option', { name: '5', exact: true }).click()
    } else await select.selectOption('5')
    await expect(frame.locator('output')).toHaveText('5')
    await expect(frame.getByRole('link', { name: 'Details' })).toHaveCSS('color', 'rgb(60, 75, 90)')
    await frame.getByLabel('Note').fill('Kept across theme changes')
    await expect(frame.getByRole('columnheader', { name: 'Resource' })).toHaveCSS('background-color', 'rgb(220, 210, 188)')
    await expect(frame.getByRole('tab', { name: 'Hidden tab', includeHidden: true })).toBeHidden()
    await expect(frame.getByRole('dialog', { name: 'Widget information', includeHidden: true })).toBeHidden()
    const email = frame.getByLabel('Email')
    await expect(email).not.toHaveCSS('border-color', 'rgb(163, 51, 50)')
    await email.fill('invalid-address')
    await email.press('Tab')
    await expect(email).toHaveCSS('border-color', 'rgb(163, 51, 50)')
    await email.fill('reader@example.com')
    await email.press('Tab')
    await expect(email).not.toHaveCSS('border-color', 'rgb(163, 51, 50)')
    await frame.locator('summary').focus()
    await frame.locator('summary').press('Enter')
    await expect(frame.locator('details')).toHaveAttribute('open', '')
    const loadedFonts = await frame.locator('body').evaluate(async () => {
      await document.fonts.ready
      return [...document.fonts].filter(font => font.status === 'loaded').map(font => font.family.replaceAll('"', ''))
    })
    expect(loadedFonts).toEqual(expect.arrayContaining(['Plus Jakarta Sans', 'Fira Code']))
    await card.screenshot({ path: test.info().outputPath('shared-styles-light.png') })
    await page.getByRole('button', { name: 'Dark', exact: true }).click()
    await expect(frame.locator('body')).toHaveCSS('background-color', 'rgb(52, 49, 44)')
    await expect(frame.locator('#increment')).toHaveCSS('background-color', 'rgb(63, 59, 52)')
    await expect(frame.getByLabel('Note')).toHaveCSS('background-color', 'rgb(38, 36, 32)')
    await expect(select).toHaveCSS('background-color', 'rgb(38, 36, 32)')
    await expect(select).toHaveValue('5')
    await expect(frame.getByLabel('Authored selector')).toHaveCSS('background-color', 'rgb(255, 255, 255)')
    await expect(frame.getByLabel('Authored selector')).toHaveCSS('color', 'rgb(23, 33, 59)')
    if (customPicker) {
      await select.click()
      await expect(frame.getByRole('option', { name: '5', exact: true })).toBeVisible()
      await card.screenshot({ path: test.info().outputPath('shared-select-dark.png') })
      await select.press('Escape')
    }
    await expect(frame.getByRole('link', { name: 'Details' })).toHaveCSS('color', 'rgb(210, 218, 226)')
    await expect(frame.locator('#custom')).toHaveCSS('background-color', 'rgb(255, 255, 255)')
    await expect(frame.locator('#custom')).toHaveCSS('color', 'rgb(23, 33, 59)')
    await expect(frame.locator('#custom')).toHaveCSS('border-radius', '0px')
    await frame.locator('#custom').hover()
    await expect(frame.locator('#custom')).toHaveCSS('background-color', 'rgb(255, 255, 255)')
    await frame.getByRole('button', { name: 'Increment', exact: true }).click()
    await expect(frame.locator('output')).toHaveText('6')
    await expect(frame.getByLabel('Note')).toHaveValue('Kept across theme changes')
    await expect(frame.getByRole('button', { name: 'Disabled', exact: true })).toBeDisabled()
    await expect(frame.locator('details')).toHaveAttribute('open', '')
    await expect(frame.getByRole('columnheader', { name: 'Resource' })).toHaveCSS('background-color', 'rgb(38, 36, 32)')
    await expect(frame.locator('#custom-cell')).toHaveCSS('background-color', 'rgb(255, 255, 255)')
    await expect(frame.locator('#custom-cell')).toHaveCSS('color', 'rgb(23, 33, 59)')
    await frame.getByRole('button', { name: 'Open information' }).click()
    const dialog = frame.getByRole('dialog', { name: 'Widget information' })
    await expect(dialog).toBeVisible()
    await expect(dialog).toHaveCSS('background-color', 'rgb(63, 59, 52)')
    await expect(dialog).toHaveCSS('color', 'rgb(236, 228, 212)')
    await dialog.getByRole('button', { name: 'Close information' }).press('Enter')
    await expect(dialog).toBeHidden()
    await page.setViewportSize({ width: 390, height: 800 })
    expect(await frame.locator('html').evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThan(2)
    await frame.getByRole('table', { name: 'Usage' }).scrollIntoViewIfNeeded()
    await card.screenshot({ path: test.info().outputPath('shared-styles-dark.png') })
  })
}

test('shared document theming preserves authored app colors and standard size reports', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 1000 })
  await mockViews(page, { html: appHtml.replace('<body>', `<body><style>
    body { margin: 0; padding: 8px; background: #111; color: #ddd; }
    #result { height: 200px; background: #1f1f1f; }
    #toolbar { height: 32px; margin-top: 8px; background: var(--color-background-secondary); }
  </style><div id="toolbar">App toolbar</div>`) })
  await page.goto('/tests/browser/harness.html')
  const app = await contentFrame(page)
  const frame = page.locator('iframe[title="row-a"]')
  await expect(app.locator('body')).toHaveCSS('background-color', 'rgb(17, 17, 17)')
  await expect(app.locator('html')).toHaveCSS('background-color', 'rgb(237, 230, 214)')
  await expect(app.locator('#toolbar')).toHaveCSS('background-color', 'rgb(220, 210, 188)')
  await page.getByRole('button', { name: 'Dark', exact: true }).click()
  await expect(app.locator('body')).toHaveCSS('background-color', 'rgb(17, 17, 17)')
  await expect(app.locator('body')).toHaveCSS('color', 'rgb(221, 221, 221)')
  await expect(app.locator('html')).toHaveAttribute('data-theme', 'dark')
  await expect(app.locator('html')).toHaveCSS('color-scheme', 'dark')
  await expect(app.locator('#toolbar')).toHaveCSS('background-color', 'rgb(38, 36, 32)')
  await expect(app.locator('#result')).toHaveCSS('background-color', 'rgb(31, 31, 31)')
  await app.evaluate("window.send('ui/notifications/size-changed', { height: 600 })")
  await expect(frame).toHaveCSS('height', '600px')
  // The host uses the app's report, even when it exceeds the visible content.
  expect(await app.locator('body').evaluate(el => el.getBoundingClientRect().height)).toBe(256)
  await app.evaluate("window.send('ui/notifications/size-changed', { height: 256 })")
  await expect.poll(() => frame.evaluate(el => parseFloat(getComputedStyle(el).height))).toBeCloseTo(256, 1)
  await page.evaluate(() => { document.documentElement.dataset.theme = 'light' })
  await expect(app.locator('body')).toHaveCSS('background-color', 'rgb(17, 17, 17)')
  await expect.poll(() => frame.evaluate(el => parseFloat(getComputedStyle(el).height))).toBeCloseTo(256, 1)
})

test('shared theming accepts only context from the sandbox parent', async ({ page }) => {
  await mockViews(page)
  await page.goto('/tests/browser/harness.html')
  const app = await contentFrame(page)
  await expect(app.locator('body')).toHaveCSS('background-color', 'rgb(237, 230, 214)')
  await app.evaluate(() => {
    const data = { jsonrpc: '2.0', method: 'ui/notifications/host-context-changed', params: {
      theme: 'dark', styles: { variables: { '--color-background-primary': 'red' } },
    } }
    const spoof = new Event('message')
    Object.defineProperties(spoof, { source: { value: parent }, origin: { value: 'https://wrong.test' }, data: { value: data } })
    window.dispatchEvent(spoof)
    window.postMessage(data, '*')
  })
  // A round trip ensures the queued spoof was processed before checking styles.
  await app.evaluate("window.send('ui/request-display-mode', { mode: 'inline' }, 'roundtrip')")
  await expect.poll(() => app.evaluate('window.replies.roundtrip?.result.mode')).toBe('inline')
  await expect(app.locator('body')).toHaveCSS('background-color', 'rgb(237, 230, 214)')
  await expect(app.locator('html')).toHaveAttribute('data-theme', 'light')
})

test('the card border stays outside the iframe at each interface scale after resizing', async ({ page }) => {
  await mockViews(page)
  await page.goto('/tests/browser/harness.html')
  await page.addStyleTag({ content: readFileSync('src/styles/console.css', 'utf8') })
  await page.getByRole('button', { name: 'Dark', exact: true }).click()
  const app = await contentFrame(page)
  const card = page.locator('#pm-row-a .trk-artifact')
  for (const size of ['small', 'medium', 'large']) {
    await page.evaluate(size => { document.documentElement.dataset.interfaceSize = size }, size)
    await app.evaluate("window.send('ui/notifications/size-changed', { height: 256 })")
    await expect.poll(() => page.locator('iframe[title="row-a"]').evaluate(el => parseFloat(getComputedStyle(el).height))).toBeCloseTo(256, 1)
    await expect.poll(() => card.locator('.trk-artifact-frame').evaluate(el => el.getAnimations().length)).toBe(0)
    await card.scrollIntoViewIfNeeded()
    const frame = await card.evaluate(el => {
      const border = getComputedStyle(el)
      const rect = el.getBoundingClientRect()
      const content = el.querySelector('iframe')!.getBoundingClientRect()
      return {
        border: border.borderTopStyle, color: border.borderTopColor,
        bottomGap: rect.bottom - content.bottom,
        edge: el.contains(document.elementFromPoint(rect.x + rect.width / 2, rect.bottom - 1)),
      }
    })
    expect(frame.border).toBe('solid')
    expect(frame.color).toBe('rgba(83, 78, 69, 0.8)')
    expect(frame.bottomGap).toBeGreaterThanOrEqual(0.9)
    expect(frame.edge).toBe(true)
    await card.screenshot({ path: test.info().outputPath(`artifact-${size}.png`) })
  }
  await page.locator('#pm-row-a').getByRole('button', { name: 'Reload', exact: true }).click()
  await contentFrame(page)
})

test('a missing handshake becomes a visible loading error', async ({ page }) => {
  await page.clock.install()
  await mockViews(page, { html: '<p>No app handshake</p>' })
  await page.goto('/tests/browser/harness.html')
  await expect(page.locator('iframe')).toHaveCount(2)
  await expect(page.getByRole('status', { name: 'Loading artifact' })).toHaveCount(2)
  await page.clock.fastForward(16000)
  await expect(page.getByRole('alert')).toHaveCount(2)
  await expect(page.getByRole('alert').first()).toHaveText('The artifact did not finish loading.')
  await expect(page.locator('iframe')).toHaveCount(0)
  await expect(page.getByRole('status', { name: 'Loading artifact' })).toHaveCount(0)
})


test('captured agent HTML supports source view and download', async ({ page }) => {
  const html = '<h1 id="result">Generated report</h1><button onclick="this.textContent = \'Clicked\'">Try report</button>'
  await mockViews(page, { htmlArtifact: true, html })
  await page.goto('/work/artifacts/generated-report', { waitUntil: 'domcontentloaded' })
  const frame = page.frameLocator('iframe').frameLocator('iframe')
  await expect(frame.locator('#result')).toHaveText('Generated report')
  await expect(page.getByRole('status', { name: 'Loading artifact' })).toHaveCount(0)
  // Playwright reports unscaled coordinates inside nested frames at fractional interface zoom.
  const button = await frame.getByRole('button', { name: 'Try report' }).evaluate(el => {
    const rect = el.getBoundingClientRect()
    return { x: (rect.left + rect.width / 2) / innerWidth, y: (rect.top + rect.height / 2) / innerHeight }
  })
  const bounds = (await page.locator('iframe').boundingBox())!
  await page.mouse.click(bounds.x + button.x * bounds.width, bounds.y + button.y * bounds.height)
  await expect(frame.getByRole('button', { name: 'Clicked' })).toBeVisible()
  await page.getByRole('button', { name: 'View source' }).click()
  await expect(page.locator('.trk-html-source')).toHaveText(html)
  await expect(page.locator('.trk-html-source .hljs-attr').first()).toBeVisible()
  await expect(page.locator('iframe')).toHaveCount(0)
  await expect(page.getByRole('link', { name: 'Download' })).toHaveAttribute('href', '/api/files/stored-html/content')
  await page.getByRole('button', { name: 'Preview', exact: true }).click()
  await expect(frame.getByRole('button', { name: 'Try report' })).toBeVisible()
})
