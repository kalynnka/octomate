import { useState } from 'react'
import { Table, type TableColumn } from '@/components/Table'
import type { ApiAgentInfo, ApiProviderInfo } from '@/lib/api/events'
import { channelMeta } from '@/lib/api/live'

const apiFormats: Record<NonNullable<ApiProviderInfo['api_format']>, string> = {
  'openai-responses': 'OpenAI Responses',
  responses: 'OpenAI Responses',
  'openai-chat': 'OpenAI Chat Completions',
  chat: 'OpenAI Chat Completions',
  'anthropic-messages': 'Anthropic Messages',
  'gemini-generate-content': 'Gemini GenerateContent',
  converse: 'Amazon Bedrock Converse',
}

const providerAuth = {
  api_key: 'API key',
  chatgpt: 'ChatGPT OAuth',
  codex: 'Codex OAuth',
}

const providerColumns: TableColumn<ApiProviderInfo>[] = [
  {
    key: 'name', label: 'Provider', width: '21%', mono: true,
    render: provider => <>
      <strong>{provider.name}</strong>
      {provider.description && <span className="trk-provider-description" title={provider.description}>{provider.description}</span>}
    </>,
  },
  {
    key: 'source', label: 'Source', width: '11%', mono: true,
    render: provider => provider.source === 'personal' ? 'Personal' : 'Operator',
  },
  {
    key: 'api_format', label: 'API format', width: '21%', mono: true,
    render: provider => {
      if (provider.type === 'host') return 'CLI-managed'
      return <span title={provider.type}>{provider.api_format ? apiFormats[provider.api_format] : '—'}</span>
    },
  },
  {
    key: 'auth_type', label: 'Authentication', width: '16%', mono: true,
    render: provider => {
      if (provider.type === 'host') return 'Host credentials'
      return provider.auth_type ? providerAuth[provider.auth_type] : 'Provider-managed'
    },
  },
  {
    key: 'base_url', label: 'Base URL', mono: true,
    render: provider => provider.type === 'host' ? '—' : provider.base_url ?? 'SDK default',
  },
]

function DefaultValue({ value, kind }: { value: string; kind: string }) {
  return <mark aria-label={`${value} (default ${kind})`}>{value}</mark>
}

function AgentDetail({ agent }: { agent: ApiAgentInfo }) {
  return (
    <div className="trk-agent-detail">
      {agent.routes.length > 0 && (
        <dl>
          {agent.routes.map(({ model, meta }) => (
            <div key={model}>
              <dt>
                {model === agent.default_model ? <DefaultValue value={model} kind="model" /> : model}
              </dt>
              <dd>
                {meta.efforts.length === 0 && 'No effort control'}
                {meta.efforts.map((effort, index) => (
                  <span key={effort}>
                    {index > 0 && ' · '}
                    {effort === meta.default_effort
                      ? <DefaultValue value={effort} kind="thinking level" />
                      : effort}
                  </span>
                ))}
              </dd>
            </div>
          ))}
        </dl>
      )}
      <strong>Permissions</strong>
      <ul>
        {agent.permission_modes.length === 0 && <li>No permission modes reported</li>}
        {agent.permission_modes.map(mode => (
          <li key={mode.value} title={[mode.value, mode.description].filter(Boolean).join(' — ')}>
            {mode.value === agent.default_permission_mode
              ? <DefaultValue value={mode.name} kind="permission mode" />
              : mode.name}
          </li>
        ))}
      </ul>
    </div>
  )
}

export function AgentsPanel({ view, agents, providers, loading, error }: {
  view: 'agents' | 'providers'
  agents?: ApiAgentInfo[]
  providers?: ApiProviderInfo[]
  loading: boolean
  error: boolean
}) {
  const [expanded, setExpanded] = useState<string[]>([])
  if (view === 'providers') {
    return (
      <Table key="providers" className="trk-quiet-scroll trk-agent-table trk-provider-list" dense
        columns={providerColumns} rows={providers ?? []} rowKey={provider => provider.name}
        loading={loading} empty={error ? 'Could not load providers.' : 'No providers configured.'} />
    )
  }

  const columns: TableColumn<ApiAgentInfo>[] = [
    {
      key: 'id', label: 'Agent', width: '36%', mono: true,
      render: agent => {
        const activity = agent.driven_sessions
          ? { label: `Driving ${agent.driven_sessions}`, color: 'var(--color-accent)' }
          : agent.native_sessions
            ? { label: `Reading ${agent.native_sessions}`, color: 'var(--color-teal)' }
            : null
        return (
          <strong className="trk-agent-name">
            {channelMeta(agent.id).label}
            {activity && <i title={activity.label} style={{ background: activity.color }} />}
          </strong>
        )
      },
    },
    {
      key: 'default_model', label: 'Default model', mono: true,
      render: agent => agent.default_model ?? 'Agent default',
    },
    {
      key: 'models', label: 'Models', width: '15%', mono: true,
      render: agent => agent.routes.length,
    },
  ]
  return (
    <Table key="agents" className="trk-quiet-scroll trk-agent-table trk-agent-list" dense
      columns={columns} rows={agents ?? []} rowKey={agent => agent.id}
      loading={loading} empty={error ? 'Could not load agents.' : 'No agents are registered.'}
      onRowClick={({ id }) => setExpanded(ids => ids.includes(id) ? ids.filter(item => item !== id) : [...ids, id])}
      renderDetail={agent => ({ open: expanded.includes(agent.id), content: <AgentDetail agent={agent} /> })} />
  )
}
