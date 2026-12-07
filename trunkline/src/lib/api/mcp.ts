import { auth, UnauthorizedError, type OAuthClientProvider, type OAuthClientInformationContext, type OAuthDiscoveryState, type StoredOAuthClientInformation, type StoredOAuthTokens } from '@modelcontextprotocol/client'
import { OAuthClientInformationSchema, OAuthMetadataSchema, OAuthTokensSchema, OAuthProtectedResourceMetadataSchema } from '@modelcontextprotocol/core'

const prefix = 'octomate.mcp.'
const clientSchema = OAuthClientInformationSchema.extend({ issuer: OAuthMetadataSchema.shape.issuer.optional() })
const tokenSchema = OAuthTokensSchema.extend({ issuer: OAuthMetadataSchema.shape.issuer.optional() })
let endpoint: Promise<URL> | undefined

/** Discover the deployment's canonical MCP endpoint through the trusted host. */
export function mcpServerUrl(): Promise<URL> {
  endpoint ??= fetch('/.well-known/oauth-protected-resource/mcp', { credentials: 'omit' }).then(async response => {
    if (!response.ok) throw new Error('MCP discovery is unavailable.')
    return new URL(OAuthProtectedResourceMetadataSchema.parse(await response.json()).resource)
  })
  return endpoint
}

/** A first-party OAuth client shared by Trunkline's MCP connections in this tab. */
class BrowserMcpAuth implements OAuthClientProvider {
  active = true
  pending?: Promise<void>
  failure?: Error

  get redirectUrl() { return `${window.location.origin}/auth/mcp/callback` }
  get clientMetadata() {
    return {
      client_name: 'Trunkline', redirect_uris: [this.redirectUrl],
      grant_types: ['authorization_code', 'refresh_token'], response_types: ['code'],
      token_endpoint_auth_method: 'none', scope: 'mcp',
    }
  }

  read(key: string) {
    if (!this.active) throw new Error('The signed-in account changed during MCP authorization.')
    return sessionStorage.getItem(prefix + key)
  }
  write(key: string, value: string) {
    if (!this.active) throw new Error('The signed-in account changed during MCP authorization.')
    sessionStorage.setItem(prefix + key, value)
  }
  clientInformation(context?: OAuthClientInformationContext) {
    const clientId: string | undefined = import.meta.env.VITE_MCP_CLIENT_ID
    const issuer: string | undefined = import.meta.env.VITE_MCP_ISSUER_URL
    if (clientId || issuer) {
      if (!clientId || !issuer) throw new Error('Configure both VITE_MCP_CLIENT_ID and VITE_MCP_ISSUER_URL.')
      if (context && context.issuer !== issuer) throw new Error('The configured MCP client belongs to a different authorization server.')
      return { client_id: clientId, issuer }
    }
    const value = this.read('client')
    return value ? clientSchema.parse(JSON.parse(value)) : undefined
  }
  saveClientInformation(value: StoredOAuthClientInformation) { this.write('client', JSON.stringify(value)) }
  tokens() {
    const value = this.read('tokens')
    return value ? tokenSchema.parse(JSON.parse(value)) : undefined
  }
  saveTokens(value: StoredOAuthTokens) { this.write('tokens', JSON.stringify(value)) }
  saveCodeVerifier(value: string) { this.write('verifier', value) }
  codeVerifier() {
    const value = this.read('verifier')
    if (!value) throw new Error('The MCP authorization request has expired. Reload to try again.')
    return value
  }
  state() {
    const value = Array.from(crypto.getRandomValues(new Uint8Array(32)), byte => byte.toString(16).padStart(2, '0')).join('')
    this.write('state', value)
    return value
  }
  saveDiscoveryState(value: OAuthDiscoveryState) {
    if (!value.authorizationServerMetadata) throw new Error('MCP authorization is not configured on this server.')
    this.write('issuer', value.authorizationServerUrl)
    this.write('metadata', JSON.stringify(value.authorizationServerMetadata))
    if (value.resourceMetadata) this.write('resource', JSON.stringify(value.resourceMetadata))
  }
  discoveryState(): OAuthDiscoveryState | undefined {
    const issuer = this.read('issuer')
    const metadata = this.read('metadata')
    const resource = this.read('resource')
    return issuer && metadata ? {
      authorizationServerUrl: issuer,
      authorizationServerMetadata: OAuthMetadataSchema.parse(JSON.parse(metadata)),
      resourceMetadata: resource ? OAuthProtectedResourceMetadataSchema.parse(JSON.parse(resource)) : undefined,
    } : undefined
  }
  redirectToAuthorization(url: URL) {
    if (!this.active) throw new Error('The signed-in account changed during MCP authorization.')
    this.write('return', window.location.href)
    window.location.assign(url)
  }
  invalidateCredentials(scope: 'all' | 'client' | 'tokens' | 'verifier' | 'discovery') {
    if (!this.active) return
    const keys = scope === 'all' ? ['client', 'tokens', 'verifier', 'state', 'issuer', 'metadata', 'resource', 'return']
      : scope === 'discovery' ? ['issuer', 'metadata', 'resource'] : [scope]
    for (const key of keys) sessionStorage.removeItem(prefix + key)
  }
  authorize(callback?: { authorizationCode: string; iss?: string }) {
    this.pending ??= mcpServerUrl().then(serverUrl => auth(this, {
      serverUrl, scope: 'mcp', ...callback,
      fetchFn: (input, init) => fetch(input, { ...init, credentials: 'omit' }),
    })).then(result => {
      if (!this.active) throw new Error('The signed-in account changed during MCP authorization.')
      if (result !== 'AUTHORIZED') throw new UnauthorizedError('Complete MCP authorization to open this App.')
    }).finally(() => { this.pending = undefined })
    return this.pending
  }
}

let provider = new BrowserMcpAuth()
let completing: Promise<void> | undefined

/** Discard this tab's MCP credentials when its signed-in account changes. */
export function setMcpUser(userId: string | null) {
  if (userId !== null && sessionStorage.getItem(prefix + 'user') === userId) return
  provider.invalidateCredentials('all')
  provider.active = false
  provider = new BrowserMcpAuth()
  if (userId === null) sessionStorage.removeItem(prefix + 'user')
  else sessionStorage.setItem(prefix + 'user', userId)
}

/** Complete the SDK's PKCE flow before rendering the page that requested access. */
export function finishMcpAuthorization(): Promise<void> {
  if (completing) return completing
  if (window.location.pathname !== '/auth/mcp/callback') return Promise.resolve()
  const current = provider
  const params = new URLSearchParams(window.location.search)
  const returnUrl = new URL(current.read('return') ?? '/', window.location.origin)
  history.replaceState(null, '', returnUrl.origin === window.location.origin ? returnUrl.href : '/')
  completing = (async () => {
    try {
      if (!params.get('state') || params.get('state') !== current.read('state')) throw new Error('The MCP authorization response did not match this tab. Reload to try again.')
      if (params.has('error')) throw new Error('MCP access was not authorized. Reload to try again.')
      const code = params.get('code')
      if (!code) throw new Error('The MCP authorization response did not include a code.')
      await current.authorize({ authorizationCode: code, iss: params.get('iss') ?? undefined })
    } catch (error) {
      current.failure = new UnauthorizedError(error instanceof Error ? error.message : 'MCP authorization failed.')
    } finally {
      if (current.active) {
        for (const key of ['state', 'verifier', 'return']) sessionStorage.removeItem(prefix + key)
      }
    }
  })().finally(() => { completing = undefined })
  return completing
}

/** Supply bearer credentials and serialize refresh-token rotation across connections. */
export async function mcpFetch(input: RequestInfo | URL, init: RequestInit = {}): Promise<Response> {
  const current = provider
  if (current.failure) throw current.failure
  if (!current.tokens()) await current.authorize()
  const send = () => {
    if (!current.active) throw new Error('The signed-in account changed.')
    const headers = new Headers(init.headers)
    headers.set('Authorization', `Bearer ${current.tokens()!.access_token}`)
    return fetch(input, { ...init, headers, credentials: 'omit' })
  }
  const previous = current.tokens()!.access_token
  let response = await send()
  if (response.status !== 401) return response
  if (current.tokens()?.access_token === previous) await current.authorize()
  response = await send()
  return response
}
