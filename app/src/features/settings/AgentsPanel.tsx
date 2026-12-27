import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { BracketTabs } from '@/components/BracketTabs'
import { Button } from '@/components/Button'
import { Icon } from '@/components/Icon'
import { Table, type TableColumn } from '@/components/Table'
import { effortLabel } from '@/components/text'
import { refusalText } from '@/lib/api/auth'
import { useRoutes } from '@/lib/api/hooks'
import { agentOrder, saveAgentPreferences } from '@/lib/api/client'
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
      const label = provider.display_name ?? provider.name
      const name = provider.type === 'host' ? `${label}(host)` : label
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

function catalogFor(options: ApiAgentOptions, provider = options.default.provider) {
  return options.catalogs.find(catalog => catalog.choices.some(choice => choice.provider === provider))
}

function ResetButton({ agent, disabled, onReset }: { agent?: string; disabled: boolean; onReset: () => void }) {
  const [armed, setArmed] = useState(false)
  useEffect(() => {
    if (!armed) return
    const timer = window.setTimeout(() => setArmed(false), 3000)
    return () => window.clearTimeout(timer)
  }, [armed])

  const target = agent ?? 'all agents and their order'
  return (
    <button type="button" className="trk-agent-reset" data-armed={armed} disabled={disabled}
      title={`${armed ? 'Click again to reset' : 'Reset'} ${target} to server defaults`}
      onBlur={() => setArmed(false)} onClick={() => {
        setArmed(!armed)
        if (armed) onReset()
      }}>
      {armed ? 'Confirm' : agent ? 'Reset' : 'Reset all'}
    </button>
  )
}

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
    mutationFn: (changes: Partial<ApiAgentChoice> | null) => saveAgentPreferences({ id, changes }),
    onSuccess: () => onChange({}),
  })
  const draft = { ...saved, ...changes }
  const provider = draft.provider ?? options.default.provider
  const currentCatalog = catalogFor(options, provider)
  const savedCatalog = catalogFor(options, saved.provider)
  const choices = options.catalogs.flatMap(catalog => catalog.choices)
  const available = new Set(choices.map(choice => choice.provider))
  const providerMissing = !currentCatalog
  const modelProviders = options.model_providers ?? []
  const byModel = modelProviders.length > 0
  const providerNames = byModel
    ? modelProviders
    : [options.default.provider, ...Array.from(available)
        .filter(name => name !== options.default.provider)
        .sort((a, b) => (a ?? '').localeCompare(b ?? '', undefined, { numeric: true }))]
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
  const habitats = new Map<string, Map<HabitatMode, string | null>>()
  for (const { habitat: { name, mode }, provider: candidate } of choices) {
    const modes = habitats.get(name) ?? new Map<HabitatMode, string | null>()
    if (candidate === provider) modes.set(mode, null)
    else if (!modes.has(mode)) modes.set(mode, 'Choose a compatible provider.')
    habitats.set(name, modes)
  }
  const unavailable = currentCatalog?.unavailable ?? options.catalogs.flatMap(catalog => catalog.unavailable)
  for (const { habitat: { name, mode }, provider: candidate, reason } of unavailable) {
    if (candidate !== undefined && candidate !== provider) continue
    const modes = habitats.get(name) ?? new Map<HabitatMode, string | null>()
    modes.set(mode, reason)
    habitats.set(name, modes)
  }
  const reason = habitats.get(habitat.name)?.get(habitat.mode)
  const habitatMissing = reason !== null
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
  if (savedCatalog && currentCatalog !== savedCatalog && (saved.model || saved.efforts)) {
    hint = 'Saving replaces the previous provider’s model and thinking preferences.'
  }
  if (!habitats.size) hint = 'No habitats available. Contact the operator.'
  else if (providerMissing) hint = `Provider “${provider}” unavailable. Choose another.`
  else if (habitatMissing) hint = reason ?? `Habitat “${habitat.name}” no longer offers ${habitat.mode} mode. Choose another.`
  else if (staleModel) hint = `Model “${draft.model}” unavailable. Choose another or reset.`
  else if (staleMode) hint = `Permission “${draft.permission_mode}” unavailable. Choose another or reset.`
  else if (staleEfforts.length) hint = `Thinking level “${staleEfforts[0][1]}” unavailable for ${staleEfforts[0][0]}.`
  if (save.error) hint = refusalText(save.error) ?? 'Could not save settings. Try again.'
  else if (save.isPending) hint = 'Saving…'
  else if (save.isSuccess) hint = save.variables === null ? 'Agent reset to server defaults.' : 'Agent settings saved.'

  const hintText = useRef<HTMLSpanElement>(null)
  const [clipped, setClipped] = useState(false)
  useLayoutEffect(() => {
    const text = hintText.current
    if (!open || !text) return
    const observer = new ResizeObserver(() => setClipped(text.scrollHeight > text.clientHeight))
    observer.observe(text)
    return () => observer.disconnect()
  }, [open, hint])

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

  function selectProvider(name?: string) {
    const next = { ...changes, provider: name === options.default.provider ? undefined : name }
    const catalog = catalogFor(options, name)
    if (currentCatalog && catalog !== currentCatalog) {
      next.model = catalog === savedCatalog ? saved.model : undefined
      next.efforts = catalog === savedCatalog ? saved.efforts : undefined
    }
    change(next)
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
                    onChange={() => selectProvider(name)} />
                  {details}
                </label>
              )
            })}
          </div>
          {byModel && providerMissing && (
            <Button variant="outline" onClick={() => selectProvider()}>
              Use model providers
            </Button>
          )}
        </div>
        <fieldset className="trk-setting" disabled={save.isPending}>
          <legend>Habitat</legend>
          <div className="trk-agent-habitats">
            {Array.from(habitats).sort(([a, left], [b, right]) =>
              Number(right.has('native')) - Number(left.has('native')) || a.localeCompare(b)
            ).map(([name, modes]) => (
              <div className="trk-agent-habitat" key={name} role="group" aria-label={name}
                data-selected={name === habitat.name && !habitatMissing}>
                <strong>{name}</strong>
                {habitatModes.map(([mode, label]) => {
                  const reason = modes.get(mode)
                  if (reason === undefined) return null
                  return (
                    <label key={mode} data-mode={mode} title={reason ?? undefined}>
                      <input type="radio" name={`habitat-${id}`} aria-label={`${name} ${label}`}
                        aria-description={reason ?? undefined} disabled={reason !== null}
                        checked={name === habitat.name && mode === habitat.mode}
                        onChange={() => change({ ...changes, habitat: { name, mode } })} />
                      <span>
                        {name === options.default.habitat.name && mode === options.default.habitat.mode
                          ? <DefaultValue value={label} kind="habitat mode" />
                          : label}
                      </span>
                    </label>
                  )
                })}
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
        <ResetButton agent={channelMeta(id).label} disabled={save.isPending || (!dirty && !Object.keys(saved).length)}
          onReset={() => save.mutate(null)} />
        <Button variant="ghost" disabled={!dirty || save.isPending} onClick={() => change({})}>Cancel</Button>
        <Button variant={canSave ? 'accent' : 'outline'} disabled={!canSave} onClick={() => save.mutate(changes)}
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
    kind: string, value: string | null, fallback: string | null, override: string | undefined,
    select: (value: string | undefined) => void, label = value ?? 'Auto',
  ) {
    const content = value === fallback ? <DefaultValue value={label} kind={kind} /> : label
    if (!onChange) return content
    const selected = value === (override ?? fallback)
    return (
      <button className="trk-agent-choice" type="button" disabled={disabled} aria-pressed={selected}
        onClick={() => select(value === null || value === fallback || selected ? undefined : value)}>
        {content}
      </button>
    )
  }

  return (
    <div className="trk-agent-capabilities">
      <h3>Models &amp; effort <span>[ {agent.routes.length} ]</span></h3>
      {agent.routes.length > 0 && (
        <dl style={{ maxHeight: agent.routes.length * 36 }}>
          {agent.routes.map(({ model, meta }) => (
            <div key={model}>
              <dt>
                {choice('model', model, agent.default_model, draft.model, value => onChange?.({ model: value }))}
              </dt>
              <dd role="group" aria-label={`Thinking level for ${model}`}>
                {meta.efforts.length === 0 && 'No effort control'}
                {(meta.efforts.length && meta.default_effort === null ? [null, ...meta.efforts] : meta.efforts).map((effort, index) => (
                  <span key={effort}>
                    {index > 0 && (onChange ? '·' : ' · ')}
                    {choice('thinking level', effort, meta.default_effort, draft.efforts?.[model], value => {
                      const efforts = { ...draft.efforts }
                      if (value) efforts[model] = value
                      else delete efforts[model]
                      onChange?.({ efforts })
                    }, effort === null ? undefined : effortLabel(effort))}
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

export function AgentsPanel({ view, onView, agents, providers, options, preferences, notice, loading, error }: {
  view: 'agents' | 'providers'
  onView: (view: 'agents' | 'providers') => void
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
  const { data: routes } = useRoutes()
  const serverOrder = [...new Set(routes?.routes.map(route => route.agent))]
  const entry = serverOrder[0]
  const order = agentOrder(serverOrder, preferences)
  const preferred = preferences?.agent
  const missing = preferred && routes && !order.includes(preferred)
  const drag = useRef<string | null>(null)
  const reorder = useMutation({
    scope: { id: 'profile-preferences' },
    mutationFn: (ids: string[]) => saveAgentPreferences({
      agent: ids[0] === entry ? null : ids[0],
      order: ids.every((id, i) => id === serverOrder[i]) ? undefined : ids,
    }),
  })
  const reset = useMutation({
    scope: { id: 'profile-preferences' },
    mutationFn: () => saveAgentPreferences('reset'),
    onSuccess: () => {
      setDrafts({})
      reorder.reset()
    },
  })
  const hasOverrides = preferred || preferences?.agent_order?.length || Object.keys(preferences?.agents ?? {}).length || Object.keys(drafts).length
  function move(id: string, target: number) {
    const from = order.indexOf(id)
    if (from < 0 || target < 0 || from === target || target >= order.length) return
    const next = [...order]
    next.splice(from, 1)
    next.splice(target, 0, id)
    reorder.mutate(next)
  }
  const toolbar = (
    <div className="trk-agent-toolbar">
      <BracketTabs tabs={[{ id: 'agents', label: 'Agents' }, { id: 'providers', label: 'Providers' }]}
        current={view} onPick={onView} />
      {view === 'agents' && <>
        <span className="trk-agent-legend">
          The <b>first agent</b> is your default for new chats. <b>Blue</b> marks a different server default.
          <i className="trk-agent-unsaved" /> Unsaved changes
        </span>
        <ResetButton disabled={!preferences || !hasOverrides || reset.isPending || reorder.isPending}
          onReset={() => reset.mutate()} />
      </>}
    </div>
  )
  if (view === 'providers') {
    return (
      <>
        {toolbar}
        <Table key="providers" className="trk-quiet-scroll trk-agent-table trk-provider-list" dense
          columns={providerColumns} rows={providers ?? []} rowKey={provider => provider.name}
          loading={loading} empty={error ? 'Could not load providers.' : 'No providers configured.'} />
      </>
    )
  }

  const positions = new Map(order.map((id, i) => [id, i]))
  const rows = (agents ?? []).map(info => {
    const { id } = info
    const saved = preferences?.agents?.[id]
    const config = preferences && options?.[id]
    const agentProvider = config?.agent_provider ? `${config.agent_provider}(host)` : 'Not detected'
    const draft = { ...saved, ...drafts[id] }
    const provider = draft.provider ?? config?.default.provider
    const catalog = config && catalogFor(config, provider)
    const agent = catalog ? { ...info, routes: catalog.routes, default_model: catalog.default_model } : info
    const habitat = draft.habitat ?? config?.default.habitat
    const unavailable = config && !catalog?.choices.some(choice => choice.provider === provider
      && choice.habitat.name === habitat?.name && choice.habitat.mode === habitat?.mode)
    const position = positions.get(id) ?? order.length
    return { agent, id, position, saved, config, provider, agentProvider, habitat, unavailable, model: draft.model ?? agent.default_model }
  }).sort((a, b) => a.position - b.position)
  const columns: TableColumn<typeof rows[number]>[] = [
    {
      key: 'id', label: 'Agent', width: '18%', mono: true,
      title: 'Drag an agent to the top to make it the default for new chats.',
      render: ({ id, agent, unavailable, position }) => {
        const current = position === 0 && order.length > 0 && !missing
        const activity = agent.driven_sessions
          ? `Driving ${agent.driven_sessions}`
          : agent.native_sessions ? `Reading ${agent.native_sessions}` : undefined
        return (
          <strong className="trk-agent-name" data-default={current ? 'current' : id === entry ? 'server' : undefined}
            title={current ? 'Default for new chats' : id === entry ? 'Server default' : undefined}>
            <span title={activity}>{channelMeta(id).label}</span>
            {drafts[id] ? <i className="trk-agent-unsaved" role="img" aria-label="Unsaved changes" title="Unsaved changes" /> : unavailable && <small>Unavailable</small>}
          </strong>
        )
      },
    },
    {
      key: 'provider', label: 'Provider', width: '20%', mono: true,
      render: ({ config, provider, agentProvider, model }) => {
        if (!config) return '—'
        const names = config.model_providers
        if (!provider && names?.length) {
          const active = names.find(name => model?.startsWith(`${name}:`)) ?? names[0]
          return names.length === 1 ? active : <>{active} <small className="trk-provider-count">+{names.length - 1}</small></>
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
      {toolbar}
      {reset.error && <p className="trk-agent-notice" role="alert">
        {refusalText(reset.error) ?? 'Could not reset agent settings. Try again.'}
      </p>}
      {notice && (
        <p className="trk-agent-notice" role="status" aria-label="System notice">
          <strong>Agent settings are read-only.</strong> {notice}
        </p>
      )}
      {missing && <p className="trk-agent-notice" role="alert">
        Your default agent “{preferred}” is unavailable. Choose another agent or{' '}
        <button type="button" disabled={reorder.isPending || reset.isPending} onClick={() => reorder.mutate(serverOrder)}>use the server default</button>.
      </p>}
      {reorder.error && <p className="trk-agent-notice" role="alert">
        {refusalText(reorder.error) ?? 'Could not save the agent order.'}
      </p>}
      <Table key="agents" className="trk-quiet-scroll trk-agent-table trk-agent-list" dense
        columns={columns} rows={rows} rowKey={row => row.id}
        loading={loading} empty={error ? 'Could not load agents.' : 'No agents are registered.'}
        rowProps={({ id, position, config }) => {
          if (!config || order.length < 2 || position >= order.length || reorder.isPending || reset.isPending) return
          return {
            draggable: true,
            title: 'Click to edit · Drag or press Alt + ↑ / ↓ to reorder',
            'aria-keyshortcuts': 'Alt+ArrowUp Alt+ArrowDown',
            onKeyDownCapture: event => {
              if (!event.altKey || (event.key !== 'ArrowUp' && event.key !== 'ArrowDown')) return
              event.preventDefault()
              move(id, position + (event.key === 'ArrowUp' ? -1 : 1))
            },
            onDragStart: event => {
              drag.current = id
              event.dataTransfer.effectAllowed = 'move'
              event.dataTransfer.setData('application/x-octomate-agent', id)
            },
            onDragOver: event => {
              if (!drag.current || drag.current === id) return
              event.preventDefault()
              event.dataTransfer.dropEffect = 'move'
              event.currentTarget.dataset.drop = order.indexOf(drag.current) < position ? 'after' : 'before'
            },
            onDragLeave: event => {
              if (event.relatedTarget instanceof Node && event.currentTarget.contains(event.relatedTarget)) return
              delete event.currentTarget.dataset.drop
            },
            onDrop: event => {
              if (!drag.current) return
              event.preventDefault()
              delete event.currentTarget.dataset.drop
              move(drag.current, position)
              drag.current = null
            },
            onDragEnd: () => { drag.current = null },
          }
        }}
        onRowClick={({ id }) => setExpanded(current => current === id ? undefined : id)}
        renderDetail={({ id, agent, config, saved, agentProvider }) => ({
          open: expanded === id,
          content: (
            <section className="trk-agent-detail" inert={reset.isPending} aria-label={channelMeta(id).label}>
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
