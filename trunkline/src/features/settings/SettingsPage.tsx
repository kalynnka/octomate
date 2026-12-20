import { useEffect, useState } from 'react'
import type { ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { useConsole } from '@/state/console'
import { useAgents, useManagedProjects, useMcpServers, useMcpTentacles, useProfile } from '@/lib/api/hooks'
import { refusalText } from '@/lib/api/auth'
import { enableMcp, uninstallMcp } from '@/lib/api/client'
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
  ApiAgentInfo,
  ApiMcpServerSummary,
  ApiMcp,
  ApiMcpTentacle,
} from '@/lib/api/events'
import type { EffortStep } from '@/lib/api/types'
import { AppearancePanel } from './AppearancePanel'
import { SkillsPanel } from './SkillsPanel'
import { McpInstallDialog } from './McpInstallDialog'
import { McpAuthorizationDialog } from './McpAuthorizationDialog'
import { McpCatalogCell, McpCatalogRefresh } from './McpCatalogCell'
import { McpNamespaceCell } from './McpNamespaceCell'
import { settingsHints, settingsOrder } from './sections'
import { HabitatsPanel } from './HabitatsPanel'
import { ProjectsPanel } from './ProjectsPanel'

const pages: Record<Exclude<SettingsSection, ''>, { title: string; desc: string }> = {
  projects: {
    title: 'Projects',
    desc: 'Your persistent project volumes. Create, rename, describe, or archive projects without deleting their files.',
  },
  agents: {
    title: 'Agents',
    desc: 'Routed agents, the models each answers on, and the effort each route takes.',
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
  appearance: { title: 'Appearance', desc: 'Choose how Trunkline looks on this browser.' },
  composer: { title: 'Composer', desc: 'How Trunkline sends follow-up messages.' },
}

function Effort({ efforts }: { efforts: EffortStep[] }) {
  const description = efforts.length
    ? `Supported effort: ${efforts.join(', ')}`
    : 'No configurable effort'
  return (
    <span
      className="trk-effort"
      role="img"
      tabIndex={0}
      title={description}
      aria-label={description}
    >
      {efforts.map((step) => (
        <span key={step} title={step} data-supported={true} />
      ))}
    </span>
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

/** Stacked cell — one line per model, so the models and effort columns line up
 *  row for row against the agent beside them. */
function Stacked({ children }: { children: ReactNode }) {
  return <span style={{ display: 'flex', flexDirection: 'column', gap: 4, lineHeight: '20px' }}>{children}</span>
}

function agentState(agent: ApiAgentInfo): { text: string; color: string } {
  if (agent.driven_sessions > 0) {
    return { text: `driving ${agent.driven_sessions}`, color: 'var(--color-accent)' }
  }
  if (agent.native_sessions > 0) {
    return { text: `reading ${agent.native_sessions}`, color: 'var(--color-teal)' }
  }
  return { text: 'idle', color: 'var(--fg-3)' }
}

const agentColumns: TableColumn<ApiAgentInfo>[] = [
  {
    key: 'id',
    label: 'Agent',
    mono: true,
    width: '25%',
    render: (a) => {
      const name = a.id.charAt(0).toUpperCase() + a.id.slice(1)
      const { text, color } = agentState(a)
      const detail = `${a.description}\nGateway: ${a.gateway ? 'on' : 'off'}\nActivity: ${text}`
      return (
        <span title={detail} tabIndex={0} aria-label={`${name}. ${detail}`} className="trk-agent-name">
          <i style={{ background: color }} />
          <span style={{ ...ellipsis, color: 'var(--fg-1)', fontWeight: 700 }}>{name}</span>
        </span>
      )
    },
  },
  {
    key: 'models',
    label: 'Models',
    mono: true,
    render: (a) => (
      <Stacked>
        {a.routes.map((m) => (
          <span
            key={m.model}
            style={{
              display: 'flex', alignItems: 'center', gap: 4, minWidth: 0,
              color: m.model === a.default_model ? 'var(--fg-1)' : 'var(--fg-2)',
              fontWeight: m.model === a.default_model ? 700 : 500,
            }}
          >
            <span style={ellipsis}>{m.model}</span>
            {m.model === a.default_model && (
              <span
                style={{ color: 'var(--color-accent)', flexShrink: 0 }}
                role="img"
                aria-label="Default model"
              >
                ★
              </span>
            )}
          </span>
        ))}
      </Stacked>
    ),
  },
  {
    key: 'effort',
    label: 'Effort',
    width: 86,
    render: (a) => (
      <Stacked>
        {a.routes.map((m) => (
          <Effort key={m.model} efforts={m.meta.efforts} />
        ))}
      </Stacked>
    ),
  },
  {
    key: 'permissions',
    label: 'Permissions',
    width: '25%',
    render: (a) => (
      <Stacked>
        {a.permission_modes.length === 0 ? '—' : a.permission_modes.map((mode) => (
          <span
            key={mode.value}
            title={[mode.value, mode.description].filter(Boolean).join('\n')}
            style={{
              display: 'flex', alignItems: 'center', gap: 4, minWidth: 0,
              color: mode.value === a.default_permission_mode ? 'var(--fg-1)' : 'var(--fg-2)',
              fontWeight: mode.value === a.default_permission_mode ? 700 : 500,
            }}
          >
            <span style={ellipsis}>{mode.name}</span>
            {mode.value === a.default_permission_mode && (
              <span style={{ color: 'var(--color-accent)', flexShrink: 0 }} role="img" aria-label="Default permission mode">★</span>
            )}
          </span>
        ))}
      </Stacked>
    ),
  },
]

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
      <div style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 6 }}>
        <Button
          disabled={busy}
          title={arming ? `Click again to remove ${mcp.name} (${mcp.namespace})` : `Remove ${mcp.name} (${mcp.namespace})`}
          style={{
            color: arming ? 'var(--trk-on-fill)' : 'color-mix(in srgb, var(--color-red) 60%, var(--fg-1))',
            borderColor: 'var(--color-red)',
            background: arming ? 'var(--color-red)' : 'color-mix(in srgb, var(--color-red) 10%, transparent)',
          }}
          onClick={() => void remove()}
        >{busy ? 'Removing…' : arming ? 'Confirm remove' : (
          <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" role="img" aria-label={`Remove ${mcp.name} (${mcp.namespace})`}>
            <path d="M5 12h14" />
          </svg>
        )}</Button>
      </div>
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
              <span style={{ ...display(38), lineHeight: 0.86, color: 'var(--color-accent)' }}>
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
              background: 'color-mix(in srgb, var(--color-accent) 70%, white)',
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
        <i style={{ display: 'block', height: 2, width: '100%', background: 'var(--color-ink)' }} />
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
  const mgmtSec = useConsole((s) => s.mgmtSec)
  const { goChat } = useConsole((s) => s.actions)
  const [mcpView, setMcpView] = useState<McpView>('installed')
  const [installSource, setInstallSource] = useState<ApiMcpTentacle | 'custom' | null>(null)
  const [authorization, setAuthorization] = useState<ApiMcp | null>(null)
  const [installed, setInstalled] = useState<ApiMcp | null>(null)
  const [skillPackId, setSkillPackId] = useState<string | null>(null)

  const agentsQuery = useAgents()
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
      width: '8%',
      render: (mcp) => <div className="trk-mcp-actions">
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
    mgmtSec === 'agents' ? agents?.length
      : mgmtSec === 'projects' ? activeProjectsTotal
        : mgmtSec === 'mcp' ? (mcpView === 'installed' ? servers && servers.length + builtinMcps.length : tentacles?.length)
          : mgmtSec === 'skills' ? (skillsQuery.data?.find(pack => pack.id === skillPackId)?.skills.length ?? skillsQuery.data?.length) : undefined
  const menu =
    mgmtSec === 'agents' ? `${routeCount ?? '—'} Routes`
      : mgmtSec === 'projects' ? `${activeProjectsTotal ?? '—'} Active`
        : mgmtSec === 'mcp' ? `${enabledCount ?? '—'} Enabled`
          : mgmtSec === 'skills' ? `${skillsQuery.data?.reduce((total, pack) => total + pack.skills.length, 0) ?? '—'} Installed`
            : mgmtSec === 'profile' && profile ? `@${profile.user.username}`
              : mgmtSec === 'appearance' || mgmtSec === 'composer' ? 'This browser' : ''

  return (
    <div className="trk-settings-page">
      <div id="trk-page" className="lt-entry trk-settings-card">
        <header className="trk-settings-header">
          <Button variant="ghost" onClick={goChat} style={{ padding: '4px 9px', fontSize: 9 }}>
            ← Back to chat
          </Button>
          <Masthead
            num={num}
            title={page.title}
            side={`Settings / ${page.title}`}
            menu={menu}
            desc={page.desc}
            meta={settingsHints[mgmtSec]}
          />
        </header>

        <div className="trk-settings-content" key={mgmtSec}>
          {mgmtSec === 'agents' && (agents || !agentsQuery.isError ? (
            <Table
              className="trk-quiet-scroll trk-agent-table"
              columns={agentColumns}
              rows={agents ?? []}
              loading={agentsQuery.isFetching}
              rowKey={(a) => a.id}
              dense
              empty="No agents are registered."
            />
          ) : (
            <Awaiting note="Could not load agents." />
          ))}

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
                  { label: 'Channels', value: profile?.profiles.length, detail: 'Your channel identities', error: profileQuery.isError },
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
        </div>

        <footer className="trk-settings-footer">
          <span>{count === undefined ? page.title : `${count} records`}</span>
          <span>Trunkline</span>
        </footer>
      </div>
    </div>
  )
}
