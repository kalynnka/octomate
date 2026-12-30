import { useState, type CSSProperties, type ReactNode } from 'react'
import { Icon } from '@/components/Icon'
import { TextSwap } from '@/components/TextSwap'
import { mono } from '@/components/text'
import { useHealth } from '@/lib/api/hooks'
import { useClock } from '@/lib/useClock'
import type { StatusChip } from '@/lib/api/types'
import { refusalText } from '@/lib/api/auth'
import { useAuth } from '@/state/auth'
import { useConsole } from '@/state/console'

function Chip({
  tip,
  onClick,
  className = 'hov-wash',
  style,
  children,
}: {
  tip: string
  onClick?: () => void
  className?: string
  style?: CSSProperties
  children: ReactNode
}) {
  return (
    <span
      title={tip}
      onClick={onClick}
      className={className}
      style={{
        display: 'inline-flex',
        alignItems: 'center',
        gap: 5,
        height: '100%',
        padding: '0 var(--sbar-pad, 9px)',
        whiteSpace: 'nowrap',
        flexShrink: 0,
        cursor: onClick ? 'pointer' : 'default',
        ...style,
      }}
    >
      {children}
    </span>
  )
}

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
  const { toggleSettings, setSettingsSection, openSettings } = useConsole((s) => s.actions)
  const onAccount = useConsole((s) => s.mgmtSec === 'profile')
  const user = useAuth((s) => s.user)
  const { signOut } = useAuth((s) => s.actions)
  const [menuOpen, setMenuOpen] = useState(false)
  const [signingOut, setSigningOut] = useState(false)
  const [signOutError, setSignOutError] = useState<string | null>(null)
  const { data: health, fetchStatus } = useHealth()

  const leave = async () => {
    setSigningOut(true)
    setSignOutError(null)
    try {
      await signOut()
    } catch (error) {
      setSignOutError(refusalText(error) ?? 'Sign-out failed. Check your connection and try again.')
      setSigningOut(false)
    }
  }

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
        onClick={user ? toggleSettings : undefined}
        title={user ? 'Toggle settings rail' : undefined}
        className="hov-bright"
        style={{
          display: 'inline-flex',
          alignItems: 'center',
          gap: 5,
          padding: '0 var(--sbar-pad, 10px)',
          flexShrink: 0,
          cursor: user ? 'pointer' : 'default',
          background: 'var(--color-accent)',
          color: 'var(--trk-on-fill)',
          fontWeight: 700,
          letterSpacing: '.14em',
          textTransform: 'uppercase',
        }}
      >
        ⌗ Octomate
      </span>
      <Chip tip={connection.tip} className="trk-sbar-api">
        {connection.dot && <Dot tone={connection.dot} />}
        <span role="status">{connection.t}</span>
      </Chip>
      <LocalTime />
      {user && <button className="trk-habitat-chip hov-wash" onClick={() => openSettings('habitats')} title="View your habitat states">
        <Icon name="layers" size={11} style={{ opacity: 0.78 }} />
        <span>habitats</span>
      </button>}
      {user && <span className="trk-sbar-meta">
        {/* The signed-in account, opening its menu: Profile, and sign out. The
            bar clips its overflow, so the menu is fixed above it rather than
            absolute within it; the click-away sits under it, as the
            composer's menus do. */}
        <span style={{ display: 'flex', minWidth: 0 }}>
          {menuOpen && <span onClick={() => setMenuOpen(false)} style={{ position: 'fixed', inset: 0, zIndex: 75 }} />}
          <Chip
            tip={`${user.name} · account`}
            onClick={() => setMenuOpen((open) => !open)}
            style={{ minWidth: 0, flexShrink: 1, color: onAccount || menuOpen ? 'var(--color-accent)' : undefined }}
          >
            <Dot tone="teal" /><TextSwap>{`@${user.username}`}</TextSwap>
            <span aria-hidden="true" style={{ fontSize: 7, lineHeight: 1 }}>▴</span>
          </Chip>
          <div
            className="lt-menu"
            data-open={menuOpen ? '' : undefined}
            style={{
              position: 'fixed',
              right: 0,
              bottom: 24,
              minWidth: 160,
              zIndex: 80,
              background: 'var(--surface-raised)',
              color: 'var(--fg-1)',
              border: '1px solid var(--color-ink)',
              boxShadow: 'var(--shadow-card)',
              letterSpacing: '.06em',
            }}
          >
            <div
              style={{
                display: 'flex',
                alignItems: 'center',
                gap: 6,
                padding: '7px 12px',
                borderBottom: '1px solid var(--line-divider)',
                color: 'var(--fg-3)',
              }}
            >
              <Icon name="user" size={11} />
              {user.name}
            </div>
            <div
              onClick={() => {
                setMenuOpen(false)
                setSettingsSection('profile')
              }}
              className="hov-wash"
              style={{
                display: 'flex',
                alignItems: 'center',
                gap: 6,
                padding: '8px 12px',
                cursor: 'pointer',
                borderBottom: '1px solid var(--line-color)',
              }}
            >
              <Icon name="idCard" size={11} style={{ opacity: 0.7 }} />
              profile
            </div>
            <div
              title={signOutError ?? 'end this session on the relay'}
              onClick={signingOut ? undefined : () => void leave()}
              className="hov-wash"
              style={{
                display: 'flex',
                alignItems: 'center',
                gap: 6,
                padding: '8px 12px',
                cursor: signingOut ? 'default' : 'pointer',
                color: signOutError ? 'var(--color-red)' : undefined,
              }}
            >
              <Icon name="logOut" size={11} style={{ opacity: 0.7 }} />
              <TextSwap>{signingOut ? 'signing out…' : signOutError ? 'sign-out failed · retry' : 'sign out'}</TextSwap>
            </div>
          </div>
        </span>
      </span>}
    </div>
  )
}
