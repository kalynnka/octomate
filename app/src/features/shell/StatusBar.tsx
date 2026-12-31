import { useMutation } from '@tanstack/react-query'
import { Icon } from '@/components/Icon'
import { TextSwap } from '@/components/TextSwap'
import { mono } from '@/components/text'
import { refusalText } from '@/lib/api/auth'
import { useHealth } from '@/lib/api/hooks'
import { useClock } from '@/lib/useClock'
import type { StatusChip } from '@/lib/api/types'
import { useAuth } from '@/state/auth'
import { useConsole } from '@/state/console'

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
  const signOut = useAuth((s) => s.actions.signOut)
  const leave = useMutation({ mutationFn: signOut })
  const openSettings = useConsole((s) => s.actions.openSettings)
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
      {user && <>
        <button type="button" className="trk-nav-button trk-sbar-meta hov-wash" title={`${user.name} · Account`}
          popoverTarget="trk-account-menu" aria-haspopup="menu">
          <Dot tone="teal" /><TextSwap>{`@${user.username}`}</TextSwap>
          <span aria-hidden="true">▴</span>
        </button>
        <div id="trk-account-menu" popover="auto" role="menu" aria-label="Account" className="lt-menu" data-open=""
          onToggle={event => {
            if (event.newState === 'open') event.currentTarget.querySelector('button')?.focus()
            else if (leave.isError) leave.reset()
          }}
          onKeyDown={event => {
            event.stopPropagation()
            if (!['ArrowUp', 'ArrowDown', 'Home', 'End'].includes(event.key)) return
            event.preventDefault()
            const items = event.currentTarget.querySelectorAll<HTMLButtonElement>('button:enabled')
            const last = event.key === 'End' || (event.key !== 'Home' && event.target === items[0])
            items[last ? items.length - 1 : 0]?.focus()
          }}>
          <div><Icon name="user" size={12} />{user.name}</div>
          <button type="button" role="menuitem" className="trk-nav-button hov-wash"
            popoverTarget="trk-account-menu" popoverTargetAction="hide" onClick={() => openSettings('profile')}>
            <Icon name="idCard" size={12} />Profile
          </button>
          <button type="button" role="menuitem" className="trk-nav-button hov-wash"
            disabled={leave.isPending} onClick={() => leave.mutate()}>
            <Icon name="logOut" size={12} />{leave.isPending ? 'Signing out…' : 'Sign out'}
          </button>
          {leave.isError && <div role="alert">{refusalText(leave.error) ?? 'Sign-out failed. Try again.'}</div>}
        </div>
      </>}
    </div>
  )
}
