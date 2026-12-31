import { useEffect, useState } from 'react'
import type { ReactNode } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { useConsole } from '@/state/console'
import { useAgents, useChannels, useManagedProjects, useMcpServers, useMcpTentacles, useProfile } from '@/lib/api/hooks'
import { refusalText } from '@/lib/api/auth'
import { enableMcp, fetchAgentOptions, fetchProviders, preferencesQuery, uninstallMcp } from '@/lib/api/client'
import { fetchSkillPacks } from '@/lib/api/skills'
import { queryClient } from '@/lib/queryClient'
import type { SettingsSection } from '@/state/console'
import { Button } from '@/components/Button'
import { BracketTabs } from '@/components/BracketTabs'
import { Skeleton } from '@/components/Skeleton'
import { Table } from '@/components/Table'
import type { TableColumn } from '@/components/Table'
import {
  display,
  ellipsis,
  label,
  microSection,
  mono,
  statusNote,
} from '@/components/text'
import { AccountPanel, ApiKeysPanel } from '@/features/auth/AccountPanel'
import { Refusal } from '@/features/auth/parts'
import type {
  ApiMcpServerSummary,
  ApiMcp,
  ApiMcpTentacle,
} from '@/lib/api/events'
import { AgentsPanel } from './AgentsPanel'
import { AppearancePanel } from './AppearancePanel'
import { SkillsPanel } from './SkillsPanel'
import { McpInstallDialog } from './McpInstallDialog'
import { McpAuthorizationDialog } from './McpAuthorizationDialog'
import { McpCatalogCell, McpCatalogRefresh } from './McpCatalogCell'
import { McpNamespaceCell } from './McpNamespaceCell'
import { settingsHints, settingsOrder } from './sections'
import { HabitatsPanel } from './HabitatsPanel'
import { ProjectsPanel } from './ProjectsPanel'
import { TelemetryPanel } from './TelemetryPanel'
import { isDesktopApp, type UpdateChannel } from '@/lib/desktop'

const pages: Record<Exclude<SettingsSection, ''>, { title: string; desc: string }> = {
  projects: {
    title: 'Projects',
    desc: 'Your persistent project volumes. Create, rename, describe, or archive projects without deleting their files.',
  },
  agents: {
    title: 'Agents',
    desc: 'Your default agent for new chats and the settings each agent uses across projects.',
  },
  channels: {
    title: 'Channels',
    desc: 'Messaging channels connected to this server and the profiles you’ve linked to each one.',
  },
  mcp: {
    title: 'MCP Servers',
    desc: 'Your installed MCPs and the configured tentacles you can connect to.',
  },
  skills: { title: 'Skills', desc: 'Install standard skills and inspect the instructions and files in your account.' },
  profile: {
    title: 'Profiles',
    desc: 'Your Octomate account and linked channel profiles. Select a profile to bring its card to the front.',
  },
  keys: { title: 'API Keys', desc: 'Manage access for clients and native session hooks.' },
  dashboard: { title: 'Dashboard', desc: 'Agents, routes and your connected services at a glance.' },
  habitats: { title: 'Habitats', desc: 'Your named execution environments and their current states.' },
  appearance: { title: 'Appearance', desc: 'Choose how Octomate looks on this device.' },
  composer: { title: 'Composer', desc: 'How Octomate sends follow-up messages.' },
  config: { title: 'Config', desc: 'Manage the files that configure your local Octomate service.' },
  telemetry: {
    title: 'Telemetry',
    desc: 'Configure Logfire or your own OpenTelemetry collector for the app.',
  },
}

function Updates({ channel }: { channel: (value?: UpdateChannel) => Promise<UpdateChannel> }) {
  const queryKey = ['app-update-channel']
  const current = useQuery({ queryKey, queryFn: () => channel(), retry: false })
  const save = useMutation({
    mutationFn: (value: UpdateChannel) => channel(value),
    onSuccess: (value) => queryClient.setQueryData(queryKey, value),
  })
  const selected = save.isPending ? save.variables : current.data
  return (
    <fieldset className="trk-setting" disabled={current.isPending || save.isPending}>
      <legend style={label(11)}>Updates</legend>
      <p className="trk-settings-note">Choose which releases appear in Help → Check for Updates. Switching channels never downgrades the app.</p>
      <div className="trk-setting-options">
        {([
          ['stable', 'Stable', 'Stable releases only'],
          ['rc', 'RC', 'Includes release candidates'],
          ['beta', 'Beta', 'Includes RCs and betas'],
        ] as const).map(([value, name, note]) => (
          <label key={value} className="trk-setting-option" data-selected={selected === value}>
            <input type="radio" name="update-channel" value={value} checked={selected === value} onChange={() => save.mutate(value)} />
            <span style={mono(12, 700)}>{name}</span>
            <span style={{ ...mono(10), color: 'var(--fg-2)' }}>{note}</span>
          </label>
        ))}
      </div>
      {save.isError && <p role="alert">Could not save your update channel. Try again.</p>}
      {current.isError && !save.isError && <p role="alert">Could not read your update channel. Choose a channel to save it again.</p>}
    </fieldset>
  )
}

function DotCell({ color, children }: { color: string; children: ReactNode }) {
  return (
    <span style={{
      display: 'inline-flex', alignItems: 'center', gap: 6, fontWeight: 600,
      color: `color-mix(in srgb, ${color} 50%, var(--fg-1))`,
    }}>
      <i style={{ width: 6, height: 6, background: color, display: 'block', flexShrink: 0 }} />
      {children}
    </span>
  )
}

const serverColumns: TableColumn<ApiMcp>[] = [
  {
    key: 'name',
    label: 'Name',
    mono: true,
    width: '16%',
    render: (m) => <span style={{ color: 'var(--fg-1)', fontWeight: 700 }}>{m.name}</span>,
  },
  {
    key: 'namespace',
    label: 'Namespace',
    mono: true,
    width: '17%',
    render: (m) => <McpNamespaceCell mcp={m} />,
  },
  {
    key: 'url',
    label: 'Endpoint',
    mono: true,
    width: '20%',
    render: (m) => <span title={m.url} style={{ ...ellipsis, display: 'block', maxWidth: 240, fontWeight: 400 }}>{m.url}</span>,
  },
  { key: 'auth', label: 'Auth', mono: true, width: '8%', render: (m) => m.auth_kind },
  {
    key: 'source',
    label: 'Tentacle',
    mono: true,
    width: '10%',
    render: (m) => m.tentacle_id ?? '—',
  },
]

const builtinMcps = [
  { id: 'gateway', name: 'Gateway', description: 'Route conversations, send messages, and coordinate agents.' },
  { id: 'projects', name: 'Projects', description: 'Discover and manage your project workspaces.' },
  { id: 'history', name: 'History', description: 'Search and read conversation history.' },
  { id: 'tentacles', name: 'MCP management', description: 'Discover, install, and authorize MCP integrations.' },
  { id: 'skills', name: 'Skills', description: 'Discover and read your installed skills.' },
]

const builtinColumns: TableColumn<(typeof builtinMcps)[number]>[] = [
  { key: 'name', label: 'Name', mono: true, width: '24%', render: mcp => <strong>{mcp.name}</strong> },
  { key: 'description', label: 'Description', render: mcp => mcp.description },
  { key: 'status', label: 'Status', mono: true, width: '16%', render: () => <span title="Included with Octomate; cannot be disabled or removed">Built-in</span> },
]

const tentacleColumns: TableColumn<ApiMcpTentacle>[] = [
  {
    key: 'name',
    label: 'Name',
    mono: true,
    width: '22%',
    render: (t) => <span style={{ color: 'var(--fg-1)', fontWeight: 700 }}>{t.name}</span>,
  },
  { key: 'id', label: 'ID', mono: true, render: (t) => t.id },
  {
    key: 'url',
    label: 'Endpoint',
    mono: true,
    render: (t) => <span title={t.url} style={{ ...ellipsis, display: 'block', maxWidth: 280, fontWeight: 400 }}>{t.url}</span>,
  },
  { key: 'auth', label: 'Auth', mono: true, render: (t) => t.auth_kind },
]

function McpConnection({ mcp, grant, loading, onConnect }: {
  mcp: ApiMcp
  grant?: ApiMcpServerSummary
  loading: boolean
  onConnect: () => void
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const status = grant?.oauth?.status
  const pending = status === 'pending_browser' || status === 'pending_device'
  const ready = mcp.enabled && (mcp.auth_kind !== 'oauth' || status === 'active')
  const unavailable = mcp.auth_kind === 'oauth' && !grant?.oauth
  const text = !mcp.enabled ? 'Disabled' : ready ? 'Ready'
    : loading ? <Skeleton label="Loading connection" /> : 'Unavailable'
  const color = ready ? 'var(--color-teal)' : 'var(--fg-3)'

  const enable = async () => {
    if (busy) return
    setBusy(true)
    setError(null)
    try {
      await enableMcp(mcp.id)
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['mcp-servers'] }),
        queryClient.invalidateQueries({ queryKey: ['profile'] }),
      ])
    } catch (caught) {
      setError(refusalText(caught) ?? 'The MCP could not be enabled.')
    } finally { setBusy(false) }
  }

  return (
    <div className="trk-mcp-connection">
      {!mcp.enabled ? (
        <button
          type="button"
          className="trk-mcp-status hov-wash"
          disabled={busy}
          title="Enable MCP"
          onClick={() => void enable()}
        >
          <DotCell color={color}>{busy ? 'Enabling…' : text}</DotCell>
        </button>
      ) : ready || unavailable ? (
        <DotCell color={color}>{text}</DotCell>
      ) : (
        <Button style={{
          color: 'color-mix(in srgb, var(--color-teal) 60%, var(--fg-1))',
          borderColor: 'var(--color-teal)',
          background: 'color-mix(in srgb, var(--color-teal) 10%, transparent)',
        }} onClick={onConnect}>{pending ? 'Continue' : 'Connect'}</Button>
      )}
      {error && <div role="alert"><Refusal>{error}</Refusal></div>}
    </div>
  )
}

function McpRemoval({ mcp, onRemoved }: { mcp: ApiMcp; onRemoved: () => void }) {
  const [arming, setArming] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (!arming || busy) return
    const timer = window.setTimeout(() => setArming(false), 3000)
    return () => window.clearTimeout(timer)
  }, [arming, busy])

  const remove = async () => {
    if (busy) return
    setError(null)
    if (!arming) {
      setArming(true)
      return
    }
    setBusy(true)
    try {
      await uninstallMcp(mcp.id)
      onRemoved()
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['mcp-servers'] }),
        queryClient.invalidateQueries({ queryKey: ['profile'] }),
      ])
    } catch (caught) {
      setError(refusalText(caught) ?? 'The MCP could not be removed.')
    } finally {
      setBusy(false)
      setArming(false)
    }
  }

  return (
    <div>
      <Button
        disabled={busy}
        variant={arming ? 'confirm' : 'danger'}
        ariaLabel={busy ? 'Removing…' : arming ? 'Confirm remove' : `Remove ${mcp.name} (${mcp.namespace})`}
        title={arming ? `Click again to remove ${mcp.name} (${mcp.namespace})` : `Remove ${mcp.name} (${mcp.namespace})`}
        onClick={() => void remove()}
      >{busy ? 'Removing…' : arming ? 'Confirm' : 'Remove'}</Button>
      {error && <div role="alert"><Refusal>{error}</Refusal></div>}
    </div>
  )
}

/** The comp's masthead: the section's number and title over an accent hairline, its
 *  standing on the right, and the rules that close the block. */
function Masthead({
  num,
  title,
  side,
  menu,
  desc,
  meta,
}: {
  num: string
  title: string
  side: string
  menu: string
  desc: string
  meta: string
}) {
  return (
    <>
      <div style={{ display: 'flex', alignItems: 'flex-end', flexWrap: 'wrap', gap: '10px 22px', marginTop: 14 }}>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 5, minWidth: 0 }}>
          <div style={{ display: 'flex', alignItems: 'flex-end', gap: 22, minWidth: 0 }}>
            <div style={{ display: 'flex', alignItems: 'flex-start', gap: 1, flexShrink: 0 }}>
              <span
                style={{
                  ...display(38),
                  lineHeight: 0.86,
                  letterSpacing: '-.03em',
                  color: 'var(--fg-1)',
                }}
              >
                {num}
              </span>
              <span style={{ ...display(38), lineHeight: 0.86, color: 'var(--trk-settings-accent)' }}>
                .
              </span>
            </div>
            <div style={{ display: 'flex', alignItems: 'flex-start', gap: 8, minWidth: 0 }}>
              <span
                style={{ ...label(7.5), color: 'var(--fg-3)', paddingTop: 3, flexShrink: 0 }}
              >
                Title
              </span>
              <span
                style={{
                  ...display(26),
                  lineHeight: 1,
                  letterSpacing: '-.02em',
                  color: 'var(--fg-1)',
                }}
              >
                {title}
              </span>
            </div>
          </div>
          <i
            style={{
              display: 'block',
              height: 2,
              width: 'calc(100% + 34px)',
              background: 'var(--trk-settings-accent)',
            }}
          />
        </div>
        <span style={{ flex: 1 }} />
        <div
          style={{
            display: 'flex',
            flexDirection: 'column',
            alignItems: 'flex-end',
            marginBottom: 9,
            flexShrink: 0,
          }}
        >
          <span style={{ ...label(7.5), color: 'var(--fg-3)' }}>{side}</span>
          <span
            style={{
              ...display(16),
              lineHeight: 1.15,
              letterSpacing: '-.02em',
              color: 'var(--fg-1)',
            }}
          >
            {menu}
          </span>
        </div>
      </div>
      <div style={{ margin: '1px 0 7px' }}>
        <i style={{ display: 'block', height: 2, width: '100%', background: 'var(--trk-bracket)' }} />
      </div>
      <div style={{ display: 'flex', alignItems: 'center', gap: 14, flexWrap: 'wrap' }}>
        <span style={{ fontSize: 9.5, color: 'var(--fg-3)' }}>{desc}</span>
        <span style={{ flex: 1 }} />
        <span style={{ ...label(9, '.12em'), color: 'var(--fg-2)' }}>{meta}</span>
      </div>
    </>
  )
}

function Awaiting({ note }: { note: string }) {
  return (
    <div style={{ padding: '26px 16px', textAlign: 'center', ...statusNote, color: 'var(--fg-3)' }}>
      {note}
    </div>
  )
}

type McpView = 'installed' | 'tentacles'

/** Full-column Settings page shown in the main column when a section is picked. */
export function SettingsPage() {
  const desktop = isDesktopApp() ? window.octomateDesktop : undefined
  const mgmtSec = useConsole((s) => s.mgmtSec)
  const { goChat, openSettings } = useConsole((s) => s.actions)
  const [agentView, setAgentView] = useState<'agents' | 'providers'>('agents')
  const [mcpView, setMcpView] = useState<McpView>('installed')
  const [installSource, setInstallSource] = useState<ApiMcpTentacle | 'custom' | null>(null)
  const [authorization, setAuthorization] = useState<ApiMcp | null>(null)
  const [installed, setInstalled] = useState<ApiMcp | null>(null)
  const [skillPackId, setSkillPackId] = useState<string | null>(null)

  const agentsQuery = useAgents()
  const channelsQuery = useChannels()
  const showAgents = mgmtSec === 'agents' && agentView === 'agents'
  const showProviders = mgmtSec === 'agents' && agentView === 'providers'
  const options = useQuery({ queryKey: ['agent-options'], queryFn: fetchAgentOptions, enabled: showAgents, retry: false })
  const preferences = useQuery({ ...preferencesQuery, enabled: showAgents })
  const settingsNotice = preferences.isError
    ? refusalText(preferences.error) ?? 'Could not load your saved preferences.'
    : options.isError ? 'Could not load provider and habitat choices.' : undefined
  const providersQuery = useQuery({ queryKey: ['providers'], queryFn: fetchProviders, enabled: mgmtSec === 'agents' })
  const serversQuery = useMcpServers()
  const tentaclesQuery = useMcpTentacles()
  const profileQuery = useProfile()
  const skillsQuery = useQuery({ queryKey: ['skill-packs'], queryFn: fetchSkillPacks, enabled: mgmtSec === 'skills', refetchInterval: 15_000 })
  const activeProjectsQuery = useManagedProjects('active', '', mgmtSec === 'projects')
  const agents = agentsQuery.data
  const servers = serversQuery.data
  const tentacles = tentaclesQuery.data
  const profile = profileQuery.data

  if (!mgmtSec) return null
  const page = pages[mgmtSec]
  const num = String(settingsOrder.indexOf(mgmtSec) + 1).padStart(2, '0')
  const routeCount = agents?.reduce((n, a) => n + a.routes.length, 0)
  const enabledCount = servers?.filter((s) => s.enabled).length
  const grants = new Map(profile?.mcps.map((mcp) => [mcp.id, mcp]))
  const installedColumns: TableColumn<ApiMcp>[] = [
    ...serverColumns,
    {
      key: 'connection',
      label: 'Connection',
      mono: true,
      width: '11%',
      render: (mcp) => <McpConnection mcp={mcp} grant={grants.get(mcp.id)} loading={profileQuery.isPending} onConnect={() => setAuthorization(mcp)} />,
    },
    {
      key: 'catalog',
      label: 'Catalog',
      mono: true,
      width: '10%',
      render: (mcp) => <McpCatalogCell mcp={mcp} connected={mcp.auth_kind !== 'oauth' || grants.get(mcp.id)?.oauth?.status === 'active'} />,
    },
    {
      key: 'actions',
      label: 'Actions',
      width: 144,
      render: (mcp) => <div className="trk-table-actions">
        <McpCatalogRefresh mcp={mcp} connected={mcp.auth_kind !== 'oauth' || grants.get(mcp.id)?.oauth?.status === 'active'} />
        <McpRemoval mcp={mcp} onRemoved={() => {
          if (installed?.id === mcp.id) setInstalled(null)
        }} />
      </div>,
    },
  ]
  const presetColumns: TableColumn<ApiMcpTentacle>[] = [
    ...tentacleColumns,
    {
      key: 'installation',
      label: 'Status',
      mono: true,
      render: (tentacle) => {
        const mcps = servers?.filter((mcp) => mcp.tentacle_id === tentacle.id)
        return mcps === undefined ? (
          serversQuery.isPending ? <Skeleton label="Loading installations" /> : <DotCell color="var(--fg-3)">Unavailable</DotCell>
        ) : mcps.length > 0 ? (
          <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'flex-start', gap: 8 }}>
            {mcps.map((mcp) => (
              <div key={mcp.id} style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                {mcps.length > 1 && <span title={mcp.namespace} style={{ ...ellipsis, maxWidth: 160 }}>{mcp.namespace}</span>}
                <McpConnection mcp={mcp} grant={grants.get(mcp.id)} loading={profileQuery.isPending} onConnect={() => setAuthorization(mcp)} />
              </div>
            ))}
          </div>
        ) : (
          <Button
            style={{
              color: 'color-mix(in srgb, var(--color-accent) 60%, var(--fg-1))',
              borderColor: 'var(--color-accent)',
              background: 'color-mix(in srgb, var(--color-accent) 10%, transparent)',
            }}
            title={`Install ${tentacle.name}`}
            onClick={() => {
              setInstalled(null)
              setInstallSource(tentacle)
            }}
          >Install</Button>
        )
      },
    },
  ]
  const activeProjectsTotal = activeProjectsQuery.data?.pages[0]?.total
  const count =
    mgmtSec === 'channels' ? channelsQuery.data?.length
    : mgmtSec === 'agents' ? (showProviders ? providersQuery.data?.length : agents?.length)
      : mgmtSec === 'projects' ? activeProjectsTotal
        : mgmtSec === 'mcp' ? (mcpView === 'installed' ? servers && servers.length + builtinMcps.length : tentacles?.length)
          : mgmtSec === 'skills' ? (skillsQuery.data?.find(pack => pack.id === skillPackId)?.skills.length ?? skillsQuery.data?.length) : undefined
  const menu =
    mgmtSec === 'channels' ? `${count ?? '—'} Connected`
    : mgmtSec === 'agents' ? (showProviders ? `${count ?? '—'} Providers` : `${routeCount ?? '—'} Routes`)
      : mgmtSec === 'projects' ? `${activeProjectsTotal ?? '—'} Active`
        : mgmtSec === 'mcp' ? `${enabledCount ?? '—'} Enabled`
          : mgmtSec === 'skills' ? `${skillsQuery.data?.reduce((total, pack) => total + pack.skills.length, 0) ?? '—'} Installed`
            : mgmtSec === 'profile' && profile ? `@${profile.user.username}`
              : mgmtSec === 'telemetry' || mgmtSec === 'config' ? 'This Mac'
                : mgmtSec === 'appearance' || mgmtSec === 'composer' ? 'This browser' : ''

  return (
    <div className="trk-settings-page">
      <div id="trk-page" className="lt-entry trk-settings-card">
        <header className="trk-settings-header">
          <Button variant="ghost" onClick={goChat} style={{ marginLeft: -10, padding: '4px 9px', fontSize: 9, lineHeight: '12px' }}>
            <span className="trk-settings-arrow" aria-hidden="true">←</span>Back
          </Button>
          <Masthead
            num={num}
            title={page.title}
            side={`Settings / ${page.title}`}
            menu={menu}
            desc={showProviders ? 'Config lists providers set up by the operator. Host lists providers detected on the server.' : page.desc}
            meta={showProviders ? 'providers' : settingsHints[mgmtSec]}
          />
        </header>

        <div className="trk-settings-content" key={mgmtSec}>
          {mgmtSec === 'agents' && (
            <AgentsPanel view={agentView} onView={setAgentView} agents={agents} providers={providersQuery.data}
              options={options.data} preferences={settingsNotice ? undefined : preferences.data} notice={settingsNotice}
              loading={showProviders ? providersQuery.isFetching : agentsQuery.isFetching || options.isPending || preferences.isPending}
              error={showProviders ? providersQuery.isError : agentsQuery.isError} />
          )}

          {mgmtSec === 'channels' && (
            <>
              <Button style={{ alignSelf: 'flex-end', marginBottom: 16 }} onClick={() => openSettings('profile')}>
                Manage profiles
              </Button>
              <Table className="trk-quiet-scroll trk-agent-table" dense
                rows={channelsQuery.data ?? []} rowKey={channel => channel.id}
                loading={channelsQuery.isFetching}
                empty={channelsQuery.isError ? 'Could not load channels.' : 'No channels are connected.'}
                columns={[
                  { key: 'id', label: 'Channel', mono: true, render: channel => <strong title={channel.id}>{channel.id}</strong> },
                  { key: 'kind', label: 'Type', mono: true, render: channel => channel.kind?.replace(/Tentacle$/, '') },
                  {
                    key: 'profiles', label: 'Your linked profiles', mono: true,
                    render: channel => {
                      if (!profile) return profileQuery.isError ? 'Could not load profiles.' : '…'
                      const names = profile.profiles.filter(item => item.channel_tentacle_id === channel.id)
                        .map(item => item.name || item.channel_user_id).join(', ')
                      return names ? <span title={names}>{names}</span> : '—'
                    },
                  },
                ]} />
            </>
          )}

          {mgmtSec === 'mcp' && (
            <>
              <div style={{ maxWidth: 360, flexShrink: 0, marginBottom: 16 }}>
                <BracketTabs
                  tabs={[
                    { id: 'installed', label: 'Installed' },
                    { id: 'tentacles', label: 'Tentacles' },
                  ]}
                  current={mcpView}
                  onPick={setMcpView}
                />
              </div>
              <p className="trk-settings-note">
                {mcpView === 'installed'
                  ? 'Your MCP installations and the built-in tools included with Octomate.'
                  : 'Connect integrated apps to your account and use their tools in your conversations.'}
              </p>
              {installed && (
                <p className="trk-settings-note" role="status">
                  Installed {installed.name} as <strong>{installed.namespace}</strong>.
                </p>
              )}
              {installSource && (
                <McpInstallDialog
                  preset={installSource === 'custom' ? undefined : installSource}
                  onClose={() => setInstallSource(null)}
                  onInstalled={(mcp) => {
                    setInstalled(mcp)
                    setMcpView('installed')
                    setInstallSource(null)
                    if (mcp.auth_kind === 'oauth') setAuthorization(mcp)
                  }}
                />
              )}
              {authorization && <McpAuthorizationDialog key={authorization.id} mcp={authorization} onClose={() => setAuthorization(null)} />}
              <button type="button" className="trk-create-button hov-accent-border-wash" onClick={() => {
                setInstalled(null)
                setInstallSource('custom')
              }}>+ Install MCP</button>
              {mcpView === 'installed' ? (
                <div className="trk-settings-scroll trk-mcp-tab trk-mcp-tab-installed">
                  {servers || !serversQuery.isError ? (
                    <Table
                      key="installed"
                      columns={installedColumns}
                      rows={servers ?? []}
                      loading={serversQuery.isFetching}
                      rowKey={(m) => m.id}
                      dense
                      empty="You have not installed any MCPs."
                    />
                  ) : (
                    <Awaiting note="Could not load installed MCPs." />
                  )}
                  <p className="trk-settings-note" style={{ margin: '8px 0' }}>Built-in tools are included with Octomate and cannot be disabled or removed.</p>
                  <Table columns={builtinColumns} rows={builtinMcps} rowKey={mcp => mcp.id} dense />
                </div>
              ) : (tentacles || !tentaclesQuery.isError ? (
                <Table
                  key="tentacles"
                  className="trk-mcp-tab"
                  columns={presetColumns}
                  rows={tentacles ?? []}
                  loading={tentaclesQuery.isFetching}
                  rowKey={(t) => t.id}
                  dense
                  empty="No configured tentacles supply an MCP."
                />
              ) : (
                <Awaiting note="Could not load tentacles." />
              ))}
            </>
          )}

          {mgmtSec === 'profile' && <AccountPanel profiles={profile?.profiles} profilesError={profileQuery.isError} />}
          {mgmtSec === 'keys' && <ApiKeysPanel />}

          {mgmtSec === 'dashboard' && (
            <div className="trk-settings-scroll">
              <div className="trk-dashboard-stats">
                {[
                  { label: 'Agents', value: agents?.length, detail: 'Registered tentacles', error: agentsQuery.isError },
                  { label: 'Model routes', value: routeCount, detail: 'Available to dispatch', error: agentsQuery.isError },
                  { label: 'Enabled MCPs', value: enabledCount, detail: 'Installed by you', error: serversQuery.isError },
                  { label: 'Channels', value: channelsQuery.data?.length, detail: 'Connected to this server', error: channelsQuery.isError },
                ].map((stat) => (
                  <div key={stat.label}>
                    <span style={{ ...microSection, color: 'var(--fg-3)' }}>{stat.label}</span>
                    <div style={{ ...display(32), color: 'var(--fg-1)', margin: '8px 0' }}>{stat.value ?? '—'}</div>
                    <span style={{ ...mono(10), color: 'var(--fg-3)' }}>{stat.error ? 'Could not load' : stat.detail}</span>
                  </div>
                ))}
              </div>
            </div>
          )}
          {mgmtSec === 'projects' && <ProjectsPanel />}
          {mgmtSec === 'habitats' && <div className="trk-settings-scroll"><HabitatsPanel /></div>}
          {mgmtSec === 'appearance' && <AppearancePanel />}
          {mgmtSec === 'composer' && (
            <div className="trk-settings-scroll">
              <fieldset className="trk-setting">
                <legend style={label(11)}>Default follow-up action</legend>
                <p className="trk-settings-note">During an active turn, press Enter to send a message. In the expanded composer, press Command+Enter or Ctrl+Enter.</p>
                <div className="trk-setting-options">
                  <label className="trk-setting-option" data-selected="true">
                    <input type="radio" name="follow-up" value="steer" defaultChecked onClick={() => {
                      try { localStorage.setItem('trk-follow-up', 'steer') } catch { /* Browser storage can be disabled. */ }
                    }} />
                    <span style={mono(12, 700)}>Steer</span>
                    <span style={{ ...mono(10), color: 'var(--fg-2)' }}>Send immediately to the agent</span>
                  </label>
                </div>
              </fieldset>
            </div>
          )}
          {mgmtSec === 'skills' && <SkillsPanel packs={skillsQuery.data} loading={skillsQuery.isFetching} error={skillsQuery.error} packId={skillPackId} onPackChange={setSkillPackId} />}
          {mgmtSec === 'telemetry' && desktop && <TelemetryPanel />}
          {mgmtSec === 'config' && desktop?.config && (
            <div className="trk-settings-scroll">
              {desktop.config.updateChannel && <Updates channel={desktop.config.updateChannel} />}
              <section className="trk-setting">
                <h3 style={label(11)}>Configuration files</h3>
                <p className="trk-settings-note">Open the active config folder and edit the YAML files in your preferred editor.</p>
                <Button onClick={() => desktop.config?.openFolder()}>
                  {desktop.platform === 'darwin' ? 'Open in Finder' : 'Open folder'}
                </Button>
              </section>
              <section className="trk-setting">
                <h3 style={label(11)}>Apply changes</h3>
                <p className="trk-settings-note">Restart the app to reload saved changes. Active runs and imports will be interrupted.</p>
                <Button onClick={() => desktop.config?.restart()}>Restart app…</Button>
              </section>
            </div>
          )}
        </div>

        <footer className="trk-settings-footer">
          <span>{count === undefined ? page.title : `${count} records`}</span>
          <span>Octomate</span>
        </footer>
      </div>
    </div>
  )
}
