import { useId, useLayoutEffect, useRef, useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { Button } from '@/components/Button'
import { Icon } from '@/components/Icon'
import { Table, type TableColumn } from '@/components/Table'
import { refusalText } from '@/lib/api/auth'
import { saveAgentPreferences } from '@/lib/api/client'
import type { ApiAgentChoice, ApiAgentInfo, ApiAgentOptions, ApiProviderInfo, ApiUserPreferences } from '@/lib/api/events'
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
  oauth: 'OAuth',
  subscription: 'Subscription',
}

function providerSource(provider: ApiProviderInfo) {
  if (provider.type === 'host') return 'Host'
  return provider.source === 'personal' ? 'Personal' : 'Config'
}

function authentication(provider: ApiProviderInfo) {
  if (provider.auth_type) return providerAuth[provider.auth_type]
  return provider.type === 'host' ? null : 'Provider-managed'
}

const providerColumns: TableColumn<ApiProviderInfo>[] = [
  {
    key: 'name', label: 'Provider', width: '21%', mono: true,
    render: provider => {
      const name = provider.display_name ?? provider.name
      return <strong title={provider.description ? `${name} — ${provider.description}` : name}>{name}</strong>
    },
  },
  {
    key: 'source', label: 'Source', width: '11%', mono: true,
    render: providerSource,
  },
  {
    key: 'api_format', label: 'API format', width: '21%', mono: true,
    render: provider => <span title={provider.type}>{provider.api_format ? apiFormats[provider.api_format] : '—'}</span>,
  },
  {
    key: 'auth_type', label: 'Authentication', width: '16%', mono: true,
    render: provider => authentication(provider) ?? '—',
  },
  {
    key: 'base_url', label: 'Base URL', mono: true,
    render: provider => provider.base_url
      ? <span title={provider.base_url}>{provider.base_url}</span> : provider.type === 'host' ? '—' : 'SDK default',
  },
]

function DefaultValue({ value, kind }: { value: string; kind: string }) {
  return <mark aria-label={`${value} (default ${kind})`}>{value}</mark>
}

type HabitatMode = ApiAgentChoice['habitat']['mode']
const habitatModes: [HabitatMode, string][] = [
  ['native', 'Host'],
  ['workspace', 'Workspace'],
  ['hosted', 'Hosted'],
]

function AgentSettings({ agent, open, options, saved, providers, agentProvider, changes, onChange }: {
  agent: ApiAgentInfo
  open: boolean
  options: ApiAgentOptions
  saved: Partial<ApiAgentChoice>
  providers?: ApiProviderInfo[]
  agentProvider: string
  changes: Partial<ApiAgentChoice>
  onChange: (changes: Partial<ApiAgentChoice>) => void
}) {
  const { id } = agent
  const save = useMutation({
    scope: { id: 'profile-preferences' },
    mutationFn: () => saveAgentPreferences(id, changes),
    onSuccess: () => onChange({}),
  })
  const draft = { ...saved, ...changes }
  const provider = draft.provider ?? options.default.provider
  const available = new Set(options.choices.map(choice => choice.provider))
  const providerMissing = !available.has(provider)
  const modelProviders = options.model_providers ?? []
  const byModel = modelProviders.length > 0
  const providerNames = byModel
    ? modelProviders
    : [options.default.provider, ...Array.from(available).filter(name => name !== options.default.provider)]
  const selectedCard = useRef<HTMLLabelElement>(null)
  useLayoutEffect(() => {
    const card = selectedCard.current
    const list = card?.parentElement
    if (!open || !card || !list) return
    if (card.offsetTop < list.scrollTop) list.scrollTop = card.offsetTop
    else if (card.offsetTop + card.offsetHeight > list.scrollTop + list.clientHeight) {
      list.scrollTop = card.offsetTop + card.offsetHeight - list.clientHeight
    }
  }, [open, provider, providers])

  const habitat = draft.habitat ?? options.default.habitat
  const habitats = new Map<string, Map<HabitatMode, boolean>>()
  const enabledModes = new Set<HabitatMode>()
  for (const { habitat: { name, mode }, provider: candidate } of options.choices) {
    if (candidate === provider) enabledModes.add(mode)
    const modes = habitats.get(name) ?? new Map<HabitatMode, boolean>()
    modes.set(mode, modes.get(mode) || candidate === provider)
    habitats.set(name, modes)
  }
  const habitatMissing = !habitats.get(habitat.name)?.get(habitat.mode)
  const dirty = Object.keys(changes).length > 0
  const staleModel = draft.model !== undefined && !agent.routes.some(route => route.model === draft.model)
  const staleMode = draft.permission_mode !== undefined && !agent.permission_modes.some(mode => mode.value === draft.permission_mode)
  const staleEfforts = Object.entries(draft.efforts ?? {}).filter(([model, effort]) =>
    !agent.routes.some(route => route.model === model && route.meta.efforts.includes(effort)))
  const staleDefaults = staleModel || staleMode || staleEfforts.length > 0
  const blocked = providerMissing || habitatMissing || staleDefaults
  const canSave = dirty && !blocked && !save.isPending
  const hintId = useId()
  let hint = dirty ? 'Explicit conversation choices take priority.' : 'Blue dots mark server defaults. Select a value again to reset it.'
  if (!habitats.size) hint = 'No habitats available. Contact the operator.'
  else if (providerMissing) hint = `Provider “${provider}” unavailable. Choose another.`
  else if (habitatMissing) hint = unavailableReason(habitat.name, habitat.mode)
  else if (staleModel) hint = `Model “${draft.model}” unavailable. Choose another or reset.`
  else if (staleMode) hint = `Permission “${draft.permission_mode}” unavailable. Choose another or reset.`
  else if (staleEfforts.length) hint = `Thinking level “${staleEfforts[0][1]}” unavailable for ${staleEfforts[0][0]}.`
  else if (save.error) hint = refusalText(save.error) ?? 'Could not save settings. Try again.'
  else if (save.isPending) hint = 'Saving…'
  else if (save.isSuccess) hint = 'Agent settings saved.'

  const hintText = useRef<HTMLSpanElement>(null)
  const [clipped, setClipped] = useState(false)
  useLayoutEffect(() => {
    const text = hintText.current
    if (!open || !text) return
    const observer = new ResizeObserver(() => setClipped(text.scrollHeight > text.clientHeight))
    observer.observe(text)
    return () => observer.disconnect()
  }, [open, hint])

  function unavailableReason(name: string, mode: HabitatMode) {
    const label = name === 'native' && mode === 'native' ? name : `${name} · ${mode}`
    if (!habitats.get(name)?.has(mode)) return `${label} unavailable. Choose another habitat.`
    if (provider && mode === 'hosted' && enabledModes.size && !enabledModes.has('hosted')) {
      const alternatives = habitatModes.filter(([key]) => enabledModes.has(key))
        .map(([, title]) => title)
      return `Hosted uses its own login. Use ${alternatives.join(' or ')}.`
    }
    return `${label} does not support ${provider ?? 'the agent default'}.`
  }

  function change(next: Partial<ApiAgentChoice>) {
    save.reset()
    if (next.provider === saved.provider) delete next.provider
    if (next.model === saved.model) delete next.model
    if (next.permission_mode === saved.permission_mode) delete next.permission_mode
    if ('efforts' in next) {
      const entries = Object.entries(next.efforts ?? {})
      if (!entries.length) next.efforts = undefined
      if (entries.length === Object.keys(saved.efforts ?? {}).length
        && entries.every(([model, effort]) => saved.efforts?.[model] === effort)) delete next.efforts
    }
    const fallback = options.default.habitat
    if (next.habitat?.name === fallback.name && next.habitat.mode === fallback.mode) next.habitat = undefined
    if (next.habitat?.name === saved.habitat?.name && next.habitat?.mode === saved.habitat?.mode) delete next.habitat
    onChange(next)
  }

  return (
    <>
      <div className="trk-agent-settings">
        <div className="trk-agent-provider">
          <h3>Provider <span>[ {providerNames.length} ]</span></h3>
          {byModel && <div>The selected model determines the provider.</div>}
          <div className="trk-provider-cards" role={byModel ? 'group' : 'radiogroup'} aria-label="Provider" aria-invalid={providerMissing}>
            {providerNames.map((name, index) => {
              const isDefault = byModel ? index === 0 : name === options.default.provider
              const hosted = !name && habitat.mode === 'hosted'
              const title = name ?? agentProvider
              const info = providers?.find(item => name ? item.name === name
                : item.type === 'host' && item.agent_id === id)
              const format = info?.api_format ? apiFormats[info.api_format] : info?.type === 'host' ? 'Host' : undefined
              const details = (
                <>
                  <span className="trk-provider-format">
                    {hosted ? 'Hosted' : format ?? (name ? 'Provider' : 'Agent')}
                  </span>
                  <strong>{isDefault ? <DefaultValue value={title} kind="provider" /> : title}</strong>
                  {info && !hosted && <span>{info.base_url ?? (info.type === 'host' ? info.description : 'SDK default')}</span>}
                  <span>{hosted ? habitat.name : info
                    ? [providerSource(info), authentication(info)].filter(Boolean).join(' · ')
                    : name ? 'Provider details unavailable' : 'Agent credentials'}</span>
                </>
              )
              if (byModel) return <div key={name}>{details}</div>
              return (
                <label key={name ?? ''} ref={provider === name ? selectedCard : null}>
                  <input type="radio" name={`provider-${id}`} aria-label={isDefault ? `${title} (default provider)` : title}
                    checked={provider === name} disabled={save.isPending}
                    onChange={() => change({ ...changes, provider: isDefault ? undefined : name })} />
                  {details}
                </label>
              )
            })}
          </div>
          {byModel && providerMissing && (
            <Button variant="outline" onClick={() => change({ ...changes, provider: undefined })}>
              Use model providers
            </Button>
          )}
        </div>
        <fieldset className="trk-setting" disabled={save.isPending}>
          <legend>Habitat</legend>
          <div className="trk-setting-options">
            {Array.from(habitats, ([name, modes]) => (
              <div className="trk-setting-option" key={name} role="group" aria-label={name}
                data-selected={name === habitat.name && !habitatMissing}>
                <strong>{name}</strong>
                {habitatModes.map(([mode, label]) => modes.has(mode) && (
                  <label key={mode} title={modes.get(mode) ? undefined : unavailableReason(name, mode)}>
                    <input type="radio" name={`habitat-${id}`} aria-label={`${name} ${label}`}
                      disabled={!modes.get(mode)} checked={name === habitat.name && mode === habitat.mode}
                      onChange={() => change({ ...changes, habitat: { name, mode } })} />
                    {name === options.default.habitat.name && mode === options.default.habitat.mode
                      ? <DefaultValue value={label} kind="habitat mode" />
                      : label}
                  </label>
                ))}
              </div>
            ))}
          </div>
        </fieldset>
      </div>
      <AgentDetail agent={agent} draft={draft} disabled={save.isPending}
        onChange={patch => change({ ...changes, ...patch })} />
      <div className="trk-agent-actions">
        <div className="trk-agent-hint">
          <span ref={hintText} role={blocked || save.error ? 'alert' : 'status'}>{hint}</span>
          {clipped && <>
            <button type="button" popoverTarget={hintId} aria-label="Show full message" title="Show full message">
              <Icon name="expand" />
            </button>
            <div id={hintId} popover="auto">{hint}</div>
          </>}
        </div>
        {staleDefaults && (
          <Button variant="outline" onClick={() => {
            const next = { ...changes }
            if (staleModel) next.model = undefined
            if (staleMode) next.permission_mode = undefined
            if (staleEfforts.length) {
              next.efforts = { ...draft.efforts }
              for (const [model] of staleEfforts) delete next.efforts[model]
            }
            change(next)
          }}>Reset unavailable</Button>
        )}
        <Button variant="ghost" disabled={!dirty || save.isPending} onClick={() => change({})}>Cancel</Button>
        <Button variant={canSave ? 'accent' : 'outline'} disabled={!canSave} onClick={() => save.mutate()}
          style={blocked ? { color: 'var(--color-red)', borderColor: 'currentColor', opacity: 1 } : undefined}>
          {blocked ? 'Blocked' : 'Save'}
        </Button>
      </div>
    </>
  )
}

function AgentDetail({ agent, draft = {}, disabled, onChange }: {
  agent: ApiAgentInfo
  draft?: Partial<ApiAgentChoice>
  disabled?: boolean
  onChange?: (patch: Partial<ApiAgentChoice>) => void
}) {
  function choice(
    kind: string, value: string, fallback: string | null, override: string | undefined,
    select: (value: string | undefined) => void, label = value,
  ) {
    const content = value === fallback ? <DefaultValue value={label} kind={kind} /> : label
    if (!onChange) return content
    const selected = value === (override ?? fallback)
    return (
      <button className="trk-agent-choice" type="button" disabled={disabled} aria-pressed={selected}
        onClick={() => select(value === fallback || selected ? undefined : value)}>
        {content}
      </button>
    )
  }

  return (
    <div className="trk-agent-capabilities">
      <h3>Models &amp; effort <span>[ {agent.routes.length} ]</span></h3>
      {agent.routes.length > 0 && (
        <dl>
          {agent.routes.map(({ model, meta }) => (
            <div key={model}>
              <dt>
                {choice('model', model, agent.default_model, draft.model, value => onChange?.({ model: value }))}
              </dt>
              <dd role="group" aria-label={`Thinking level for ${model}`}>
                {meta.efforts.length === 0 && 'No effort control'}
                {meta.efforts.map((effort, index) => (
                  <span key={effort}>
                    {index > 0 && ' · '}
                    {choice('thinking level', effort, meta.default_effort, draft.efforts?.[model], value => {
                      const efforts = { ...draft.efforts }
                      if (value) efforts[model] = value
                      else delete efforts[model]
                      onChange?.({ efforts })
                    })}
                  </span>
                ))}
              </dd>
            </div>
          ))}
        </dl>
      )}
      <h3>Permissions</h3>
      <ul>
        {agent.permission_modes.length === 0 && <li>No permission modes reported</li>}
        {agent.permission_modes.map(mode => (
          <li key={mode.value} title={[mode.value, mode.description].filter(Boolean).join(' — ')}>
            {choice('permission mode', mode.value, agent.default_permission_mode, draft.permission_mode,
              value => onChange?.({ permission_mode: value }), mode.name)}
          </li>
        ))}
      </ul>
    </div>
  )
}

export function AgentsPanel({ view, agents, providers, options, preferences, notice, loading, error }: {
  view: 'agents' | 'providers'
  agents?: ApiAgentInfo[]
  providers?: ApiProviderInfo[]
  options?: Record<string, ApiAgentOptions>
  preferences?: ApiUserPreferences
  notice?: string
  loading: boolean
  error: boolean
}) {
  const [expanded, setExpanded] = useState<string>()
  const [drafts, setDrafts] = useState<Record<string, Partial<ApiAgentChoice>>>({})
  if (view === 'providers') {
    return (
      <Table key="providers" className="trk-quiet-scroll trk-agent-table trk-provider-list" dense
        columns={providerColumns} rows={providers ?? []} rowKey={provider => provider.name}
        loading={loading} empty={error ? 'Could not load providers.' : 'No providers configured.'} />
    )
  }

  const rows = (agents ?? []).map(agent => {
    const { id } = agent
    const saved = preferences?.agents?.[id]
    const config = preferences && options?.[id]
    const agentProvider = config?.agent_provider ?? 'Not detected'
    const draft = { ...saved, ...drafts[id] }
    const provider = draft.provider ?? config?.default.provider
    const habitat = draft.habitat ?? config?.default.habitat
    const unavailable = config && !config.choices.some(choice => choice.provider === provider
      && choice.habitat.name === habitat?.name && choice.habitat.mode === habitat?.mode)
    return { agent, id, saved, config, provider, agentProvider, habitat, unavailable, model: draft.model ?? agent.default_model }
  })
  const columns: TableColumn<typeof rows[number]>[] = [
    {
      key: 'id', label: 'Agent', width: '18%', mono: true,
      render: ({ id, agent, unavailable }) => {
        const activity = agent.driven_sessions
          ? { label: `Driving ${agent.driven_sessions}`, color: 'var(--color-accent)' }
          : agent.native_sessions
            ? { label: `Reading ${agent.native_sessions}`, color: 'var(--color-teal)' }
            : null
        return (
          <strong className="trk-agent-name">
            <span>{channelMeta(id).label}</span>
            {activity && <i title={activity.label} style={{ background: activity.color }} />}
            {drafts[id] ? <i className="trk-agent-unsaved" role="img" aria-label="Unsaved changes" title="Unsaved changes" /> : unavailable && <small>Unavailable</small>}
          </strong>
        )
      },
    },
    {
      key: 'provider', label: 'Provider', width: '20%', mono: true,
      render: ({ config, provider, agentProvider }) => {
        if (!config) return '—'
        const names = config.model_providers
        if (!provider && names?.length) {
          return names.length === 1 ? names[0] : <>{names[0]} <small className="trk-provider-count">+{names.length - 1}</small></>
        }
        const name = provider ?? agentProvider
        return provider === config.default.provider ? <DefaultValue value={name} kind="provider" /> : name
      },
    },
    {
      key: 'habitat', label: 'Habitat', width: '12%', mono: true,
      render: ({ habitat, config }) => {
        if (!habitat) return '—'
        const fallback = config?.default.habitat
        return habitat.name === fallback?.name && habitat.mode === fallback.mode
          ? <DefaultValue value={habitat.name} kind="habitat" />
          : habitat.name
      },
    },
    {
      key: 'mode', label: 'Mode', width: '13%', mono: true,
      render: ({ habitat }) => habitatModes.find(([mode]) => mode === habitat?.mode)?.[1] ?? '—',
    },
    {
      key: 'default_model', label: 'Default model', mono: true,
      render: ({ model }) => model || '—',
    },
    {
      key: 'models', label: 'Models', width: '10%', mono: true,
      render: ({ agent }) => agent.routes.length,
    },
  ]

  return (
    <>
      {notice && (
        <p className="trk-agent-notice" role="status" aria-label="System notice">
          <strong>Agent settings are read-only.</strong> {notice}
        </p>
      )}
      <Table key="agents" className="trk-quiet-scroll trk-agent-table trk-agent-list" dense
        columns={columns} rows={rows} rowKey={row => row.id}
        loading={loading} empty={error ? 'Could not load agents.' : 'No agents are registered.'}
        onRowClick={({ id }) => setExpanded(current => current === id ? undefined : id)}
        renderDetail={({ id, agent, config, saved, agentProvider }) => ({
          open: expanded === id,
          content: (
            <section className="trk-agent-detail" aria-label={channelMeta(id).label}>
              {config ? <AgentSettings agent={agent} open={expanded === id} options={config} saved={saved ?? {}}
                providers={providers} agentProvider={agentProvider}
                changes={drafts[id] ?? {}} onChange={changes => setDrafts(previous => {
                  const next = { ...previous }
                  if (Object.keys(changes).length) next[id] = changes
                  else delete next[id]
                  return next
                })} /> : <AgentDetail agent={agent} />}
            </section>
          ),
        })} />
    </>
  )
}
