import { TextSwap } from '@/components/TextSwap'
import { mono } from '@/components/text'
import { useHealth } from '@/lib/api/hooks'
import { useClock } from '@/lib/useClock'
import type { StatusChip } from '@/lib/api/types'
import { useAuth } from '@/state/auth'

function Dot({ tone }: { tone: NonNullable<StatusChip['dot']> }) {
  return <i style={{ width: 5, height: 5, borderRadius: 9999, background: `var(--color-${tone})` }} />
}

function LocalTime() {
  const now = useClock()
  const utc = -now.getTimezoneOffset() / 60
  return <span className="trk-sbar-time">
    <span title="Local timezone">UTC{utc >= 0 ? '+' : ''}{utc}</span>
    <time title="Local time">{now.toLocaleTimeString('en-GB', { hour12: false })}</time>
  </span>
}

export function StatusBar() {
  const user = useAuth((s) => s.user)
  const { data: health, fetchStatus } = useHealth()

  const connection: StatusChip = !user
    ? { t: 'Checking session…', dot: 'gold', tip: 'Checking your sign-in' }
    : fetchStatus === 'paused' || health?.reachable === false
      ? { t: 'API offline', dot: 'red', tip: 'The API is unreachable' }
      : !health
        ? { t: 'API checking…', dot: 'gold', tip: 'Checking API connectivity' }
        : health.ok
          ? { t: 'API connected', dot: 'teal', tip: 'The API health check passed' }
          : { t: 'API degraded', dot: 'gold', tip: 'The API responded but failed its health check' }

  return (
    <div className="trk-sbar"
      style={{
        height: 24,
        flexShrink: 0,
        background: 'var(--panel)',
        color: 'var(--on-panel)',
        boxSizing: 'border-box',
        borderTop: '1px solid var(--info)',
        borderBottom: '2px solid var(--color-accent)',
        display: 'flex',
        alignItems: 'stretch',
        ...mono(9, 500),
        overflow: 'hidden',
      }}
    >
      <span
        style={{
          display: 'inline-flex',
          alignItems: 'center',
          gap: 5,
          padding: '0 var(--sbar-pad, 10px)',
          flexShrink: 0,
          background: 'var(--color-accent)',
          color: 'var(--trk-on-fill)',
          fontWeight: 700,
          letterSpacing: '.14em',
          textTransform: 'uppercase',
        }}
      >
        ⌗ Octomate
      </span>
      <span title={connection.tip} className="trk-sbar-api">
        {connection.dot && <Dot tone={connection.dot} />}
        <span role="status">{connection.t}</span>
      </span>
      <LocalTime />
      {user && <span className="trk-sbar-meta" title={user.name}>
        <Dot tone="teal" /><TextSwap>{`@${user.username}`}</TextSwap>
      </span>}
    </div>
  )
}
