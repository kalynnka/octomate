import assert from 'node:assert/strict'
import { after, afterEach, before, test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClientProvider } from '@tanstack/react-query'
import { createServer, type ViteDevServer } from 'vite'
import type { ApiAgentInfo, ApiProfileInfo, ApiUserProfile } from '../src/lib/api/events.ts'

let server: ViteDevServer
let queryClient: typeof import('../src/lib/queryClient.ts').queryClient
let useConsole: typeof import('../src/state/console.ts').useConsole
let useAuth: typeof import('../src/state/auth.ts').useAuth
let SettingsPage: typeof import('../src/features/settings/SettingsPage.tsx').SettingsPage
let SettingsRail: typeof import('../src/features/settings/SettingsRail.tsx').SettingsRail

const linkedProfile: ApiUserProfile = {
  id: 'discord-profile', channel_tentacle_id: 'discord', channel_user_id: '123456789012345678',
  user_id: 'alice-id', name: 'Alice on Discord', nickname: 'Ali', gender: null, age: null, title: null,
}
const profile: ApiProfileInfo = {
  user: { id: 'alice-id', username: 'alice', name: 'Alice Smith', nickname: null },
  profiles: [linkedProfile], mcps: [],
}

before(async () => {
  server = await createServer({
    root: fileURLToPath(new URL('../', import.meta.url)),
    server: { middlewareMode: true, watch: null, ws: false }, appType: 'custom',
  })
  ;({ queryClient } = await server.ssrLoadModule('/src/lib/queryClient.ts'))
  ;({ useConsole } = await server.ssrLoadModule('/src/state/console.ts'))
  ;({ useAuth } = await server.ssrLoadModule('/src/state/auth.ts'))
  ;({ SettingsPage } = await server.ssrLoadModule('/src/features/settings/SettingsPage.tsx'))
  ;({ SettingsRail } = await server.ssrLoadModule('/src/features/settings/SettingsRail.tsx'))
})
after(async () => { await server?.close() })
afterEach(() => {
  queryClient.clear()
  queryClient.setQueryDefaults(['profile'], {})
  useConsole.getInitialState().mgmtSec = ''
  useAuth.getInitialState().user = null
})

test('settings navigation has one Profile section for the account and linked channels', () => {
  useConsole.getInitialState().mgmtSec = 'profile'
  const html = renderToStaticMarkup(createElement(SettingsRail))
  const buttons = html.match(/<button\b[^>]*>.*?<\/button>/g) ?? []
  const active = buttons.filter((button) => button.includes('aria-current="page"'))
  assert.equal(active.length, 1)
  assert.ok(active[0].includes('>Profiles</span>'))
  assert.equal((html.match(/>Profiles<\/span>/g) ?? []).length, 1)
  assert.doesNotMatch(html, />Channels<\/span>/)
})

test('the status bar account menu offers Profile and Sign out alongside the Profiles page', async () => {
  const { StatusBar } = await server.ssrLoadModule('/src/features/shell/StatusBar.tsx')
  useAuth.getInitialState().user = profile.user
  const bar = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(StatusBar)))
  assert.match(bar, /@alice/)
  assert.match(bar, /aria-haspopup="menu"/)
  assert.match(bar, />Profile<\/button>/)
  assert.match(bar, />Sign out<\/button>/)
  assert.doesNotMatch(bar, /habitats/i)
  useConsole.getInitialState().mgmtSec = 'profile'
  queryClient.setQueryData(['profile'], profile)
  const page = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(SettingsPage)))
  assert.match(page, />Sign out</)
})

test('Config shows the saved update channel only when the app supports updates', () => {
  useConsole.getInitialState().mgmtSec = 'config'
  queryClient.setQueryData(['app-update-channel'], 'rc')
  const page = createElement(QueryClientProvider, { client: queryClient }, createElement(SettingsPage))
  const config = { updateChannel: async () => 'rc' }
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'window')
  Object.defineProperty(globalThis, 'window', {
    configurable: true, value: { octomateDesktop: { isDesktop: true, config } },
  })
  try {
    const html = renderToStaticMarkup(page)
    const inputs = html.match(/<input[^>]*name="update-channel"[^>]*>/g) ?? []
    assert.equal(inputs.length, 3)
    assert.deepEqual(inputs.filter(input => input.includes('checked')).map(input => input.match(/value="([^"]+)"/)?.[1]), ['rc'])
    Reflect.deleteProperty(config, 'updateChannel')
    assert.doesNotMatch(renderToStaticMarkup(page), /name="update-channel"/)
  } finally {
    if (previous) Object.defineProperty(globalThis, 'window', previous)
    else Reflect.deleteProperty(globalThis, 'window')
  }
})

test('Guide is an app-only Help dialog and keeps the current settings page selected', () => {
  const rail = createElement(SettingsRail)
  assert.doesNotMatch(renderToStaticMarkup(rail), /trk-settings-cat-help/)
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'window')
  Object.defineProperty(globalThis, 'window', {
    configurable: true, value: { octomateDesktop: { isDesktop: true, toggleGuides() {} } },
  })
  try {
    useConsole.getInitialState().mgmtSec = 'appearance'
    const navigation = renderToStaticMarkup(rail)
    assert.match(navigation, /aria-current="page"[^>]*>.*?>Appearance</)
    assert.match(navigation, /id="trk-settings-cat-help"[^>]*>Help<.*id="desktop-guide-trigger"[^>]*aria-haspopup="dialog".*>Guide<.*>Docs</)
    assert.equal(navigation.match(/aria-current="page"/g)?.length, 1)
  } finally {
    if (previous) Object.defineProperty(globalThis, 'window', previous)
    else Reflect.deleteProperty(globalThis, 'window')
  }
})

test('the app hides the actions when Telemetry is off', () => {
  useConsole.getInitialState().mgmtSec = 'telemetry'
  const rail = createElement(SettingsRail)
  assert.doesNotMatch(renderToStaticMarkup(rail), /Observability|Telemetry/)
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'window')
  Object.defineProperty(globalThis, 'window', {
    configurable: true, value: { octomateDesktop: { isDesktop: true } },
  })
  try {
    const navigation = renderToStaticMarkup(rail)
    assert.match(navigation, />Preferences<.*>Observability<.*aria-current="page".*>Telemetry</)
    queryClient.setQueryData(['desktop-telemetry'], {
      mode: 'off', service_name: 'octomate', environment: 'development',
      base_url: null, otlp_endpoint: null, has_logfire_token: false, has_otlp_headers: false,
      instrument: { pydantic_ai: false, httpx: false, sqlalchemy: false }, restart_required: false,
    })
    const page = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(SettingsPage)))
    assert.match(page, /name="telemetry-mode"/)
    assert.doesNotMatch(page, /trk-agent-actions|>Cancel<|>Save</)
  } finally {
    if (previous) Object.defineProperty(globalThis, 'window', previous)
    else Reflect.deleteProperty(globalThis, 'window')
  }
})

test('habitats have their own settings page and are absent from the dashboard', () => {
  useConsole.getInitialState().mgmtSec = 'habitats'
  const navigation = renderToStaticMarkup(createElement(SettingsRail))
  const active = navigation.match(/<button\b[^>]*aria-current="page"[^>]*>.*?<\/button>/g) ?? []
  assert.equal(active.length, 1)
  assert.match(active[0], />Habitats<\/span>/)
  const render = () => renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(SettingsPage)))
  assert.match(render(), /aria-label="Your habitats"/)
  useConsole.getInitialState().mgmtSec = 'dashboard'
  const dashboard = render()
  assert.match(dashboard, /Settings \/ Dashboard/)
  assert.doesNotMatch(dashboard, /aria-label="Your habitats"/)
})

test('projects have their own settings page in settings navigation', () => {
  useConsole.getInitialState().mgmtSec = 'projects'
  const navigation = renderToStaticMarkup(createElement(SettingsRail))
  const active = navigation.match(/<button\b[^>]*aria-current="page"[^>]*>.*?<\/button>/g) ?? []
  assert.equal(active.length, 1)
  assert.match(active[0], />Projects<\/span>/)
  for (const category of ['Overview', 'Environment', 'Tentacles', 'Capabilities', 'Account', 'Preferences']) {
    assert.ok(navigation.includes(`>${category}</div>`), `Missing settings category: ${category}`)
  }
  const page = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(SettingsPage)))
  assert.match(page, /Settings \/ Projects/)
  assert.match(page, /aria-label="Your projects"/)
})

test('Profile offers native OAuth channels without requiring an installed MCP', () => {
  useConsole.getInitialState().mgmtSec = 'profile'
  useAuth.getInitialState().user = profile.user
  queryClient.setQueryData(['profile'], { ...profile, profiles: [] })
  queryClient.setQueryData(['profile-authorizations'], [{ id: 'discord-dev', type: 'discord' }])
  const html = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(SettingsPage)))
  assert.ok(html.includes('Link a channel'))
  assert.ok(html.includes('Connect Discord'))
  assert.ok(html.includes('discord-dev'))
  assert.ok(!html.includes('Connect Slack'))
  assert.match(html, /<button[^>]*>[^]*?Connect Discord/)
})

for (const channelId of ['discord', 'discord-development-with-a-long-instance-name']) {
  test(`channel authorization uses the indented wrapping layout for ${channelId}`, () => {
    useConsole.getInitialState().mgmtSec = 'profile'
    useAuth.getInitialState().user = profile.user
    queryClient.setQueryData(['profile'], { ...profile, profiles: [] })
    queryClient.setQueryData(['profile-authorizations'], [{ id: channelId, type: 'discord' }])
    const html = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(SettingsPage)))
    const button = (html.match(/<button\b.*?<\/button>/g) ?? []).find((button) => button.includes('Connect Discord'))
    assert.ok(button)
    assert.match(button, /class="trk-profile-picker-connect"/)
    assert.match(html, /<div style="margin-top:16px;margin-left:18px;padding-top:12px;border-top:1px solid var\(--line-divider\)"><p[^>]*margin:0 10px 8px[^>]*>Link a channel<\/p>/)
    assert.match(button, /class="trk-profile-picker-index"[^>]*>\+<\/span>/)
    assert.doesNotMatch(button, /Authorize, then confirm the profile/)
    if (channelId !== 'discord') assert.ok(button.includes(channelId))
  })
}

test('linked channels hide their Connect button and the empty linking section', () => {
  useConsole.getInitialState().mgmtSec = 'profile'
  useAuth.getInitialState().user = profile.user
  queryClient.setQueryData(['profile'], profile)
  queryClient.setQueryData(['profile-authorizations'], [{ id: 'discord', type: 'discord' }])
  const html = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(SettingsPage)))
  assert.ok(html.includes('Show Discord profile for Alice on Discord'))
  assert.doesNotMatch(html, /Connect Discord|Link a channel|trk-profile-picker-connect/)
})

test('unlinked channels remain available when another channel is linked', () => {
  useConsole.getInitialState().mgmtSec = 'profile'
  useAuth.getInitialState().user = profile.user
  queryClient.setQueryData(['profile'], profile)
  queryClient.setQueryData(['profile-authorizations'], [{ id: 'discord', type: 'discord' }, { id: 'slack', type: 'slack' }])
  const html = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(SettingsPage)))
  assert.ok(html.includes('Link a channel'))
  assert.ok(html.includes('Connect Slack'))
  assert.doesNotMatch(html, /Connect Discord/)
})

test('link availability matches the channel instance rather than its platform', () => {
  useConsole.getInitialState().mgmtSec = 'profile'
  useAuth.getInitialState().user = profile.user
  queryClient.setQueryData(['profile'], profile)
  queryClient.setQueryData(['profile-authorizations'], [{ id: 'discord', type: 'discord' }, { id: 'discord-dev', type: 'discord' }])
  const html = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(SettingsPage)))
  assert.equal((html.match(/Connect Discord/g) ?? []).length, 1)
  assert.ok(html.includes('discord-dev'))
})

test('removing a linked profile makes its Connect button available again', () => {
  useConsole.getInitialState().mgmtSec = 'profile'
  useAuth.getInitialState().user = profile.user
  queryClient.setQueryData(['profile'], profile)
  queryClient.setQueryData(['profile-authorizations'], [{ id: 'discord', type: 'discord' }])
  const page = createElement(QueryClientProvider, { client: queryClient }, createElement(SettingsPage))
  assert.doesNotMatch(renderToStaticMarkup(page), /Connect Discord/)
  queryClient.setQueryData(['profile'], { ...profile, profiles: [] })
  const html = renderToStaticMarkup(page)
  assert.ok(html.includes('Connect Discord'))
  assert.ok(html.includes('Link a channel'))
})

test('Profile explains when no channel OAuth is configured', () => {
  useConsole.getInitialState().mgmtSec = 'profile'
  useAuth.getInitialState().user = profile.user
  queryClient.setQueryData(['profile-authorizations'], [])
  const html = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(SettingsPage)))
  assert.ok(html.includes('No channel OAuth is configured.'))
  assert.ok(!html.includes('Connect Discord'))
})

test('Profile starts with the account card in front and its technical ID always visible', () => {
  useConsole.getInitialState().mgmtSec = 'profile'
  useAuth.getInitialState().user = profile.user
  queryClient.setQueryData(['profile'], profile)
  const html = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(SettingsPage)))
  for (const text of ['Octomate account', 'Alice Smith', '@alice', 'Change password', 'User ID']) {
    assert.ok(html.includes(text), `Missing profile content: ${text}`)
  }
  const accountCard = html.match(/<article\b[^>]*id="trk-profile-card-account".*?<\/article>/)?.[0]
  assert.ok(accountCard)
  assert.match(accountCard, /aria-hidden="false" data-front="true"/)
  assert.match(accountCard, /aria-hidden="true">AS<\/div>/)
  assert.match(accountCard, /<h2 id="trk-profile-card-account-name">Alice Smith<span aria-hidden="true"/)
  assert.ok(accountCard.includes('trk-account-masthead'))
  assert.ok(accountCard.includes('Personal account'))
  assert.ok(accountCard.includes('solid var(--trk-bracket)'))
  assert.doesNotMatch(accountCard, /<details\b|\binert\b|Also known as/)
  assert.ok(accountCard.includes(profile.user.id))
  assert.match(html, /aria-label="Show Octomate profile for Alice Smith" aria-pressed="true"/)
})

test('the profile card uses the username when the display name is missing and shows an optional nickname', () => {
  useConsole.getInitialState().mgmtSec = 'profile'
  useAuth.getInitialState().user = { ...profile.user, name: '', nickname: 'Ali' }
  const html = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(SettingsPage)))
  assert.match(html, /<h2 id="trk-profile-card-account-name">alice<span aria-hidden="true"/)
  assert.ok(html.includes('Also known as Ali'))
})

for (const [name, escaped] of [
  ['<script>Alice</script>', '&lt;script&gt;Alice&lt;/script&gt;'],
  ['<SCRIPT>Alice</SCRIPT>', '&lt;SCRIPT&gt;Alice&lt;/SCRIPT&gt;'],
  ['<ScRiPt src=x>Alice</sCrIpT>', '&lt;ScRiPt src=x&gt;Alice&lt;/sCrIpT&gt;'],
]) {
  test(`the profile card escapes ${name} and omits a duplicate nickname`, () => {
    useConsole.getInitialState().mgmtSec = 'profile'
    useAuth.getInitialState().user = { ...profile.user, name, nickname: name }
    const html = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(SettingsPage)))
    assert.ok(html.includes(escaped))
    assert.doesNotMatch(html, /<script\b/i)
    assert.doesNotMatch(html, /Also known as/)
  })
}

test('profiles share a fixed decorative stack, with inactive cards inert and hidden from assistive technology', () => {
  useConsole.getInitialState().mgmtSec = 'profile'
  useAuth.getInitialState().user = profile.user
  queryClient.setQueryData(['profile'], { ...profile, profiles: [{ ...linkedProfile, title: 'Designer', age: 0 }] })
  const html = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(SettingsPage)))
  assert.ok(html.includes('Discord'))
  assert.ok(html.includes('Alice on Discord'))
  assert.match(html, /aria-label="Show Discord profile for Alice on Discord" aria-pressed="false" aria-controls="trk-profile-card-discord-profile"/)
  const cards = html.match(/<article\b.*?<\/article>/g) ?? []
  assert.equal(cards.length, 2)
  assert.match(cards[1], /aria-hidden="true" inert="" data-front="false"/)
  assert.match(html, /class="trk-profile-back" aria-hidden="true" style="z-index:-1;transform:translate\(12px, 12px\)"/)
  for (const detail of ['Designer', 'Gender', 'Age', 'Account ID', 'Profile ID', 'Channel identity', linkedProfile.id, linkedProfile.channel_user_id]) {
    assert.ok(cards[1].includes(detail), `Missing channel detail: ${detail}`)
  }
  assert.match(cards[1], /<dd[^>]*>0<\/dd>/)
  assert.doesNotMatch(cards[1], /Change password|<details\b|User ID|alice-id/)
  assert.doesNotMatch(cards[1].match(/^<article\b[^>]*>/)?.[0] ?? '', /transform:/)
  assert.doesNotMatch(html, /trk-profile-detail|<table\b/)
})

test('multiple profiles on one channel have distinct selectors and cards', () => {
  useConsole.getInitialState().mgmtSec = 'profile'
  useAuth.getInitialState().user = profile.user
  queryClient.setQueryData(['profile'], { ...profile, profiles: [linkedProfile, {
    ...linkedProfile, id: 'second-discord', name: 'Work Alice', channel_user_id: '987654321',
  }] })
  const html = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(SettingsPage)))
  assert.match(html, /aria-controls="trk-profile-card-discord-profile"/)
  assert.match(html, /aria-controls="trk-profile-card-second-discord"/)
  assert.ok(html.includes('Show Discord profile for Work Alice'))
  assert.equal((html.match(/<article\b/g) ?? []).length, 3)
  const cards = html.match(/<article\b.*?<\/article>/g) ?? []
  for (const card of cards) assert.doesNotMatch(card.match(/^<article\b[^>]*>/)?.[0] ?? '', /transform:/)
  assert.equal((html.match(/class="trk-profile-back"/g) ?? []).length, 2)
  assert.ok(html.includes('translate(12px, 12px)'))
  assert.ok(html.includes('translate(24px, 24px)'))
  assert.ok(html.includes('margin-right:24px'))
  assert.ok(html.includes('margin-bottom:24px'))
})

test('channel selectors are nested and only external profiles offer disconnect', () => {
  useConsole.getInitialState().mgmtSec = 'profile'
  useAuth.getInitialState().user = profile.user
  queryClient.setQueryData(['profile'], { ...profile, profiles: [linkedProfile, {
    ...linkedProfile, id: 'trunkline-profile', channel_tentacle_id: 'trunkline',
  }] })
  const html = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(SettingsPage)))
  const buttons = html.match(/<button\b.*?<\/button>/g) ?? []
  assert.match(html, /trk-profile-picker-heading[^>]*><span[^>]*>Channels<\/span><span[^>]*>02<\/span>/)
  assert.match(buttons.find((button) => button.includes('Show Octomate')) ?? '', /data-channel="false"/)
  assert.match(buttons.find((button) => button.includes('Show Octomate')) ?? '', />U01<\/span>/)
  for (const name of ['Discord', 'Trunkline']) {
    const button = buttons.find((button) => button.includes(`Show ${name}`)) ?? ''
    assert.match(button, /data-channel="true"/)
    assert.match(button, /trk-profile-picker-index/)
    assert.match(button, /trk-profile-picker-status/)
    assert.doesNotMatch(button, /trk-profile-picker-arrow|trk-profile-picker-mark|↗/)
  }
  const discord = html.match(/<article\b[^>]*id="trk-profile-card-discord-profile".*?<\/article>/)?.[0] ?? ''
  const trunkline = html.match(/<article\b[^>]*id="trk-profile-card-trunkline-profile".*?<\/article>/)?.[0] ?? ''
  assert.ok(discord.includes('Disconnect profile'))
  assert.doesNotMatch(trunkline, /Disconnect profile/)
  assert.ok(trunkline.includes('Uses your signed-in Octomate account directly.'))
})

test('channel names blend their brand colors with theme text for a muted palette', () => {
  const channels = [
    { id: 'trunkline', name: 'Trunkline', color: 'var(--color-accent)' },
    { id: 'discord', name: 'Discord', color: '#5865F2' },
    { id: 'slack', name: 'Slack', color: '#746576' },
    { id: 'lark', name: 'Lark', color: '#666D82' },
    { id: 'napcat', name: 'Napcat', color: '#6A828B' },
    { id: 'claude', name: 'Claude', color: '#98796A' },
    { id: 'codex', name: 'Codex', color: '#677D73' },
    { id: 'deepseek', name: 'DeepSeek', color: '#66709B' },
    { id: 'custom', name: 'Custom', color: 'var(--fg-3)' },
  ]
  useConsole.getInitialState().mgmtSec = 'profile'
  useAuth.getInitialState().user = profile.user
  queryClient.setQueryData(['profile'], {
    ...profile, profiles: channels.map((channel) => ({ ...linkedProfile, id: channel.id, channel_tentacle_id: channel.id })),
  })
  const html = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(SettingsPage)))
  const buttons = html.match(/<button\b.*?<\/button>/g) ?? []
  for (const channel of channels) {
    const button = buttons.find((button) => button.includes(`Show ${channel.name} profile for`))
    assert.ok(button, `Missing channel name: ${channel.name}`)
    assert.ok(button.includes(`color:color-mix(in srgb, ${channel.color} 50%, var(--fg-1))`), `Missing muted text color for ${channel.name}`)
  }
})

test('an account without linked profiles has a single front card and the empty channel notice', () => {
  useConsole.getInitialState().mgmtSec = 'profile'
  useAuth.getInitialState().user = profile.user
  queryClient.setQueryData(['profile'], { ...profile, profiles: [] })
  const html = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(SettingsPage)))
  assert.ok(html.includes('No channel identities are linked to your account.'))
  assert.equal((html.match(/<article\b/g) ?? []).length, 1)
  assert.doesNotMatch(html, /class="trk-profile-back"/)
  assert.ok(html.includes('margin-bottom:0'))
})

for (const failed of [false, true]) {
  test(`the account card stays available when channels are ${failed ? 'unavailable' : 'loading'}`, () => {
    useConsole.getInitialState().mgmtSec = 'profile'
    useAuth.getInitialState().user = profile.user
    if (failed) {
      queryClient.setQueryDefaults(['profile'], { retryOnMount: false })
      queryClient.getQueryCache().build(queryClient, { queryKey: ['profile'] }).setState({
        status: 'error', error: new Error('Unavailable'), fetchStatus: 'idle',
      })
    }
    const html = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(SettingsPage)))
    assert.ok(html.includes('Change password'))
    assert.ok(html.includes(profile.user.id))
    assert.ok(html.includes(failed ? 'Could not load channels.' : 'aria-label="Loading channels"'))
    assert.ok(html.includes('aria-label="Loading sign-in options"'))
  })
}

test('Expandable agent rows include provider, habitat, models, permissions and defaults', async () => {
  const { AgentsPanel } = await server.ssrLoadModule('/src/features/settings/AgentsPanel.tsx')
  useConsole.getInitialState().mgmtSec = 'agents'
  const agent: ApiAgentInfo = {
    id: 'auditor', description: 'Review agent', gateway: false,
    default_model: 'first', driven_sessions: 0, native_sessions: 0,
    routes: [
      { agent_id: 'auditor', model: 'first', meta: { description: 'Model summary', efforts: ['low', 'high'], default_effort: 'high' } },
      { agent_id: 'auditor', model: 'second', meta: { description: '', efforts: ['low'], default_effort: null } },
    ],
    default_permission_mode: 'audit-only',
    permission_modes: [
      { value: 'audit-only', name: 'Read & review', description: 'No edits allowed.' },
      { value: 'workspace-write', name: 'Workspace edits', description: null },
    ],
  }
  queryClient.setQueryData(['agents'], [agent])
  const page = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(SettingsPage)))
  assert.match(page, /aria-expanded="false"/)
  assert.match(page, />Auditor</)
  assert.match(page, />Provider</)
  assert.match(page, />Habitat</)
  assert.match(page, />Mode</)
  assert.match(page, />Default model</)
  assert.match(page, /Models &amp; effort/)
  assert.match(page, />Providers</)
  assert.doesNotMatch(page, /Review agent|Model summary|title="Default model"/)
  assert.doesNotMatch(page, /lt-disclose/)
  assert.match(page, />Permissions</)
  assert.match(page, />Workspace edits</)
  assert.match(page, /No edits allowed\./)
  assert.match(page, /aria-label="Read &amp; review \(default permission mode\)">Read &amp; review<\/mark>/)
  assert.match(page, /aria-label="first \(default model\)">first<\/mark>/)
  assert.match(page, /aria-label="High \(default thinking level\)">High<\/mark>/)
  assert.match(page, /aria-label="Auto \(default thinking level\)">Auto<\/mark>/)
  assert.equal((page.match(/<mark /g) ?? []).length, 4)
  const providers = renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient }, createElement(AgentsPanel, {
    view: 'providers', loading: false, error: false,
    providers: [
      { name: 'glm', type: 'openai-chat', api_format: 'openai-chat', source: 'operator', auth_type: 'api_key', base_url: 'https://glm.example/v1' },
      { name: 'subscription', type: 'openai', api_format: 'openai-responses', source: 'personal', auth_type: 'oauth', base_url: null },
      { name: 'deepseek-account', type: 'host', api_format: 'anthropic-messages', source: 'operator', auth_type: 'subscription', base_url: 'https://api.deepseek.com/anthropic' },
      { name: 'cloud', type: 'vertex', api_format: 'gemini-generate-content', source: 'operator', auth_type: null, base_url: null },
      { name: 'aws', type: 'bedrock', api_format: 'converse', source: 'operator', auth_type: null, base_url: null },
      { name: 'octomate-codex', display_name: 'openai', type: 'host', api_format: null, source: 'operator', description: 'Detected on the server host.', auth_type: null, base_url: null },
    ],
  })))
  assert.match(providers, />API format</)
  assert.match(providers, />glm</)
  assert.match(providers, />OpenAI Chat Completions</)
  assert.match(providers, />OpenAI Responses</)
  assert.match(providers, />Gemini GenerateContent</)
  assert.match(providers, />Amazon Bedrock Converse</)
  assert.match(providers, />Authentication</)
  assert.match(providers, />API key</)
  assert.match(providers, />OAuth</)
  assert.match(providers, />Subscription</)
  assert.match(providers, />Base URL</)
  assert.ok(providers.includes('>https://glm.example/v1<'))
  assert.match(providers, />SDK default</)
  assert.match(providers, />Source</)
  assert.match(providers, />Config</)
  assert.match(providers, />Host</)
  assert.match(providers, />Personal</)
  assert.match(providers, />openai\(host\)</)
  assert.doesNotMatch(providers, /octomate-codex/)
  assert.match(providers, /title="openai\(host\) — Detected on the server host\."/)
  assert.doesNotMatch(providers, /CLI-managed|CLI credentials/)
  assert.equal((providers.match(/>—</g) ?? []).length, 3)
})

test('permission selection and cycling share mode IDs and start from the configured default', async () => {
  queryClient.setQueryData(['permission-modes'], {
    auditor: { default: 'audit-only', modes: [
      { value: 'audit-only', name: 'Read & review', description: null },
      { value: 'workspace-write', name: 'Workspace edits', description: null },
    ] },
  })
  useConsole.setState({ ntOn: true, ntAgent: 'auditor', ntPermissionMode: null })
  await useConsole.getState().actions.cyclePermissionMode()
  assert.equal(useConsole.getState().ntPermissionMode, 'workspace-write')
  await useConsole.getState().actions.cyclePermissionMode()
  assert.equal(useConsole.getState().ntPermissionMode, 'audit-only')
  await useConsole.getState().actions.cyclePermissionMode()
  assert.equal(useConsole.getState().ntPermissionMode, 'workspace-write')
  await useConsole.getState().actions.setPermissionMode('audit-only')
  assert.equal(useConsole.getState().ntPermissionMode, 'audit-only')
  await useConsole.getState().actions.cyclePermissionMode()
  assert.equal(useConsole.getState().ntPermissionMode, 'workspace-write')
  queryClient.setQueryData(['profile-preferences'], { agents: { auditor: { permission_mode: 'workspace-write' } } })
  useConsole.setState({ ntPermissionMode: null })
  await useConsole.getState().actions.cyclePermissionMode()
  assert.equal(useConsole.getState().ntPermissionMode, 'audit-only')
  useConsole.setState({ ntOn: false, ntAgent: '', ntPermissionMode: null })
})

test('rediscover appears alongside both tabs only in the local app', async () => {
  const { AgentsPanel } = await server.ssrLoadModule('/src/features/settings/AgentsPanel.tsx')
  const render = (view: string) => renderToStaticMarkup(createElement(QueryClientProvider, { client: queryClient },
    createElement(AgentsPanel, { view, loading: false, error: false })))
  assert.doesNotMatch(render('agents'), /Rediscover/)
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'window')
  Object.defineProperty(globalThis, 'window', {
    configurable: true, value: { octomateDesktop: { isDesktop: true, config: { rediscoverAgents: async () => {} } } },
  })
  try {
    assert.match(render('agents'), /Rediscover/)
    assert.match(render('providers'), /Rediscover/)
  } finally {
    if (previous) Object.defineProperty(globalThis, 'window', previous)
    else Reflect.deleteProperty(globalThis, 'window')
  }
})
