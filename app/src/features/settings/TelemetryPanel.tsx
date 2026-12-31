import { useEffect, useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { Button } from '@/components/Button'
import { Skeleton } from '@/components/Skeleton'
import { label, mono } from '@/components/text'
import { Refusal } from '@/features/auth/parts'
import { refusalText } from '@/lib/api/auth'
import {
  fetchTelemetrySettings,
  saveTelemetrySettings,
  type ApiTelemetrySettings,
  type TelemetryMode,
} from '@/lib/api/client'
import { queryClient } from '@/lib/queryClient'

const modes: { value: TelemetryMode; name: string; note: string }[] = [
  { value: 'off', name: 'Off', note: 'No trace export' },
  { value: 'logfire', name: 'Logfire', note: 'Pydantic Logfire' },
  { value: 'otlp', name: 'OpenTelemetry', note: 'Custom OTLP/HTTP' },
]

export function TelemetryPanel() {
  const query = useQuery({
    queryKey: ['desktop-telemetry'],
    queryFn: fetchTelemetrySettings,
    retry: false,
  })
  const [mode, setMode] = useState<TelemetryMode>('off')
  const [serviceName, setServiceName] = useState('octomate')
  const [environment, setEnvironment] = useState('development')
  const [baseUrl, setBaseUrl] = useState('')
  const [otlpEndpoint, setOtlpEndpoint] = useState('')
  const [logfireToken, setLogfireToken] = useState('')
  const [clearLogfireToken, setClearLogfireToken] = useState(false)
  const [otlpHeaders, setOtlpHeaders] = useState('')
  const [clearOtlpHeaders, setClearOtlpHeaders] = useState(false)
  const [pydanticAi, setPydanticAi] = useState(false)
  const [httpx, setHttpx] = useState(false)
  const [sqlalchemy, setSqlalchemy] = useState(false)

  const syncForm = (data: ApiTelemetrySettings) => {
    setMode(data.mode)
    setServiceName(data.service_name)
    setEnvironment(data.environment)
    setBaseUrl(data.base_url ?? '')
    setOtlpEndpoint(data.otlp_endpoint ?? '')
    setLogfireToken('')
    setClearLogfireToken(false)
    setOtlpHeaders('')
    setClearOtlpHeaders(false)
    setPydanticAi(data.instrument.pydantic_ai)
    setHttpx(data.instrument.httpx)
    setSqlalchemy(data.instrument.sqlalchemy)
  }

  useEffect(() => {
    if (query.data) syncForm(query.data)
  }, [query.data])

  const save = useMutation({
    mutationFn: () =>
      saveTelemetrySettings({
        mode,
        service_name: serviceName.trim() || 'octomate',
        environment: environment.trim() || 'development',
        base_url: mode === 'logfire' && baseUrl.trim() ? baseUrl.trim() : null,
        otlp_endpoint: mode === 'otlp' && otlpEndpoint.trim() ? otlpEndpoint.trim() : null,
        logfire_token: mode === 'logfire' && logfireToken.trim() ? logfireToken.trim() : null,
        clear_logfire_token: mode === 'logfire' && clearLogfireToken,
        otlp_headers: mode === 'otlp' && otlpHeaders.trim() ? otlpHeaders.trim() : null,
        clear_otlp_headers: mode === 'otlp' && clearOtlpHeaders,
        instrument: {
          pydantic_ai: pydanticAi,
          httpx,
          sqlalchemy,
        },
      }),
    onSuccess: (updated) => {
      queryClient.setQueryData(['desktop-telemetry'], updated)
      syncForm(updated)
    },
  })

  if (query.isPending) {
    return (
      <div className="trk-settings-scroll">
        <Skeleton label="Loading telemetry settings" style={{ width: 220, height: 14, marginBottom: 12 }} />
        <Skeleton label="Loading telemetry fields" style={{ width: '100%', height: 96 }} />
      </div>
    )
  }

  if (query.isError) {
    return (
      <div className="trk-settings-scroll">
        <Refusal>{refusalText(query.error) ?? 'Could not load app telemetry settings.'}</Refusal>
      </div>
    )
  }

  const current = query.data
  const dirty = mode !== current.mode || serviceName !== current.service_name || environment !== current.environment
    || (mode === 'logfire' && (baseUrl.trim() !== (current.base_url ?? '') || !!logfireToken.trim() || clearLogfireToken))
    || (mode === 'otlp' && (otlpEndpoint.trim() !== (current.otlp_endpoint ?? '') || !!otlpHeaders.trim() || clearOtlpHeaders))
    || pydanticAi !== current.instrument.pydantic_ai || httpx !== current.instrument.httpx
    || sqlalchemy !== current.instrument.sqlalchemy
  const expanded = mode !== 'off' || current.mode !== 'off'
  const canSave = expanded && dirty && !save.isPending

  return (
    <form
      className="trk-settings-scroll trk-telemetry-form"
      onSubmit={(event) => {
        event.preventDefault()
        if (canSave) save.mutate()
      }}
    >
      <fieldset className="trk-setting">
        <legend style={label(11)}>Exporter</legend>
        <p className="trk-settings-note">
          Send traces from the app to Pydantic Logfire or your own OpenTelemetry collector.
          Secrets are stored locally in your Octomate <code>.env</code> file.
        </p>
        <div className="trk-setting-options">
          {modes.map((option) => (
            <label
              key={option.value}
              className="trk-setting-option"
              data-selected={mode === option.value}
            >
              <input
                type="radio"
                name="telemetry-mode"
                value={option.value}
                checked={mode === option.value}
                disabled={save.isPending}
                onChange={() => {
                  save.reset()
                  if (option.value === 'off') syncForm(current)
                  setMode(option.value)
                }}
              />
              <span style={mono(12, 700)}>{option.name}</span>
              <span style={{ ...mono(10), color: 'var(--fg-2)' }}>{option.note}</span>
            </label>
          ))}
        </div>
      </fieldset>

      {mode === 'logfire' && (
        <fieldset className="trk-setting trk-telemetry-fields">
          <legend style={label(11)}>Logfire</legend>
          <label className="trk-telemetry-field">
            <span>Write token</span>
            <div className="trk-telemetry-secret">
              <input
                type="password"
                autoComplete="off"
                placeholder={
                  current.has_logfire_token && !clearLogfireToken
                    ? 'Configured — leave blank to keep'
                    : 'pylf_v1_...'
                }
                value={logfireToken}
                onChange={(event) => {
                  setLogfireToken(event.target.value)
                  setClearLogfireToken(false)
                }}
              />
              {current.has_logfire_token && !clearLogfireToken && (
                <Button
                  variant="ghost"
                  onClick={() => {
                    setLogfireToken('')
                    setClearLogfireToken(true)
                  }}
                >
                  Clear
                </Button>
              )}
            </div>
          </label>
          <label className="trk-telemetry-field">
            <span>Base URL (optional)</span>
            <input
              type="url"
              placeholder="https://logfire-us.pydantic.dev (or EU / proxy URL)"
              value={baseUrl}
              onChange={(event) => setBaseUrl(event.target.value)}
            />
          </label>
        </fieldset>
      )}

      {mode === 'otlp' && (
        <fieldset className="trk-setting trk-telemetry-fields">
          <legend style={label(11)}>OpenTelemetry (OTLP/HTTP)</legend>
          <label className="trk-telemetry-field">
            <span>Trace endpoint URL</span>
            <input
              type="url"
              required
              placeholder="http://127.0.0.1:4318/v1/traces"
              value={otlpEndpoint}
              onChange={(event) => setOtlpEndpoint(event.target.value)}
            />
          </label>
          <label className="trk-telemetry-field">
            <span>Headers (optional)</span>
            <div className="trk-telemetry-secret">
              <input
                type="password"
                autoComplete="off"
                placeholder={
                  current.has_otlp_headers && !clearOtlpHeaders
                    ? 'Configured — leave blank to keep'
                    : 'Authorization=Bearer ...'
                }
                value={otlpHeaders}
                onChange={(event) => {
                  setOtlpHeaders(event.target.value)
                  setClearOtlpHeaders(false)
                }}
              />
              {current.has_otlp_headers && !clearOtlpHeaders && (
                <Button
                  variant="ghost"
                  onClick={() => {
                    setOtlpHeaders('')
                    setClearOtlpHeaders(true)
                  }}
                >
                  Clear
                </Button>
              )}
            </div>
          </label>
        </fieldset>
      )}

      {mode !== 'off' && (
        <>
          <fieldset className="trk-setting trk-telemetry-fields">
            <legend style={label(11)}>Service identity</legend>
            <div className="trk-telemetry-row">
              <label className="trk-telemetry-field">
                <span>Service name</span>
                <input
                  type="text"
                  required
                  value={serviceName}
                  onChange={(event) => setServiceName(event.target.value)}
                />
              </label>
              <label className="trk-telemetry-field">
                <span>Environment</span>
                <input
                  type="text"
                  required
                  value={environment}
                  onChange={(event) => setEnvironment(event.target.value)}
                />
              </label>
            </div>
          </fieldset>

          <fieldset className="trk-setting">
            <legend style={label(11)}>Library instrumentation</legend>
            <p className="trk-settings-note">
              Octomate’s own spans always emit when tracing is enabled. Opt in below for verbose per-library spans.
            </p>
            <div className="trk-telemetry-checks">
              <label>
                <input type="checkbox" checked={pydanticAi} onChange={(e) => setPydanticAi(e.target.checked)} />
                <span>Pydantic AI model calls &amp; token usage</span>
              </label>
              <label>
                <input type="checkbox" checked={httpx} onChange={(e) => setHttpx(e.target.checked)} />
                <span>Outbound HTTPX requests</span>
              </label>
              <label>
                <input type="checkbox" checked={sqlalchemy} onChange={(e) => setSqlalchemy(e.target.checked)} />
                <span>SQLAlchemy SQL statements</span>
              </label>
            </div>
          </fieldset>
        </>
      )}
      {mode === 'off' && expanded && (
        <p className="trk-settings-note">Save and restart the app to stop exporting traces.</p>
      )}
      {expanded && <div className="trk-agent-actions">
        <Button variant="ghost" style={{ color: 'var(--fg-2)' }} disabled={!canSave} onClick={() => {
          syncForm(current)
          save.reset()
        }}>Cancel</Button>
        <Button type="submit" variant={canSave ? 'accent' : 'outline'} disabled={!canSave}>
          {save.isPending ? 'Saving…' : 'Save'}
        </Button>
      </div>}
      {save.isSuccess && !dirty && (
        <p role="status" className="trk-telemetry-saved">
          Saved to local config. Restart the app to apply tracing changes.
        </p>
      )}
      {save.error && (
        <div role="alert">
          <Refusal>{refusalText(save.error) ?? 'Could not save telemetry settings.'}</Refusal>
        </div>
      )}
    </form>
  )
}
