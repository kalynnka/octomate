import { useClock } from '@/lib/useClock'
import { useConsole } from '@/state/console'
import { useThreadActivity } from '@/state/activity'
import { channelMeta } from '@/lib/api/live'
import { mono } from '@/components/text'
import { TextSwap } from '@/components/TextSwap'
import { useThreadSummary } from '@/lib/api/hooks'

const vline = <i style={{ width: 1, height: 12, background: 'var(--trk-vline)', flexShrink: 0 }} />

/** Token counts run to nine figures; the bar has room for four. */
function count(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`
  if (n >= 1_000) return `${Math.round(n / 1_000)}k`
  return String(n)
}

function KickTime({ startedAt }: { startedAt: number }) {
  const kick = Math.max(0, Math.floor((useClock().getTime() - startedAt) / 1000))
  const pad = (value: number) => String(value).padStart(2, '0')
  return <span style={{ fontVariantNumeric: 'tabular-nums' }}>
    kick {kick < 3600 ? `${Math.floor(kick / 60)}:${pad(kick % 60)}` : `${Math.floor(kick / 3600)}:${pad(Math.floor(kick / 60) % 60)}:${pad(kick % 60)}`}
  </span>
}

export function SessionBar() {
  const detail = useConsole((s) => s.detail)
  const selChannel = useConsole((s) => s.selChannel)
  const selThreadId = useConsole((s) => s.selThreadId)
  const thread = useThreadSummary(selThreadId)
  const ntOn = useConsole((s) => s.ntOn)
  const ntStarted = useConsole((s) => s.ntStarted)
  const activity = useThreadActivity(selThreadId, ntOn ? selThreadId : selChannel === 'trunkline' ? thread?.key ?? detail?.sendKey : undefined, Boolean(selThreadId) || ntOn)
  // The channel list is the connected tentacles only, so a native channel is
  // not in it; its display name is the same table the sidebar reads.
  const routeChip = `${channelMeta(selChannel).label.toLowerCase()}/${detail?.key ?? (thread?.key || thread?.tag) ?? '—'}`
  // A thread that has not run yet is on nothing; one that has carries the
  // provider's own numbers, summed off the runs.
  const fresh = ntOn && !ntStarted
  const use = fresh ? null : detail?.usage
  const rate = use?.cacheRate == null ? '—' : `${Math.round(use.cacheRate * 100)}%`
  const usageChip = use
    ? `Σ in ${count(use.input)} · cache ${count(use.cacheRead)} (${rate}) · out ${count(use.output)}`
    : fresh
      ? 'Σ in 0 · cache 0 (—) · out 0'
      : '—'
  const ctxK = fresh ? 0 : detail?.ctxK
  const contextWindow = fresh ? null : detail?.contextWindow
  const ctxW = ctxK === undefined || !contextWindow ? '0%' : `${Math.min(100, Math.round((ctxK * 1000 / contextWindow) * 100))}%`
  const msgChip = `${detail?.msgCount ?? 0} msg`

  const chip = (title: string, children: React.ReactNode, extra?: React.CSSProperties) => (
    <span
      title={title}
      style={{
        display: 'inline-flex',
        alignItems: 'center',
        gap: 6,
        height: 18,
        boxSizing: 'border-box',
        padding: '0 7px',
        letterSpacing: '.04em',
        textTransform: 'none',
        whiteSpace: 'nowrap',
        ...extra,
      }}
    >
      {typeof children === 'string' || typeof children === 'number' ? <TextSwap>{children}</TextSwap> : children}
    </span>
  )

  return (
    <div
      style={{
        display: 'flex',
        alignItems: 'center',
        height: 'var(--trk-footer-h)',
        flexShrink: 0,
        boxSizing: 'border-box',
        margin: 0,
        padding: '0 17px',
        background: 'color-mix(in srgb, var(--color-ink) 5%, transparent)',
        ...mono(7.5, 700),
        letterSpacing: '.1em',
        textTransform: 'uppercase',
        color: 'var(--fg-2)',
      }}
    >
      <span style={{ flex: '1 1 auto', minWidth: 0, height: 18, display: 'flex', flexWrap: 'wrap', alignContent: 'flex-start', alignItems: 'center', overflow: 'hidden' }}>
        {chip('owning route', routeChip, { color: 'var(--fg-3)' })}
        {activity?.startedAt !== undefined && <>
          {vline}
          <span className="trk-kick-timer lt-fade-in" style={{ display: 'inline-flex' }}>
            {chip('how long the agent has been on this kick', (
              <>
                <i style={{ width: 5, height: 5, borderRadius: 9999, background: 'var(--color-teal)' }} />
                <KickTime startedAt={activity.startedAt} />
              </>
            ))}
          </span>
        </>}
      </span>
      <span style={{ flex: '0 0 10px' }} />
      <span style={{ flex: '0 1 auto', height: 18, display: 'flex', flexFlow: 'row-reverse wrap', alignContent: 'flex-start', alignItems: 'center', overflow: 'hidden' }}>
        {chip('total session usage — input · cache hits (rate) · output', usageChip)}
        {vline}
        {chip('context window', (
          <>
            <i
              style={{
                width: 56,
                height: 7,
                boxSizing: 'border-box',
                border: '1px solid var(--trk-vline)',
                background: 'repeating-linear-gradient(90deg, var(--trk-vline) 0 1px, transparent 1px 6px)',
                display: 'inline-flex',
                overflow: 'hidden',
              }}
            >
              <i style={{ width: ctxW, background: 'var(--color-ghost)' }} />
            </i>
            <TextSwap>{`${ctxK === undefined ? '—' : count(ctxK * 1000)}/${contextWindow ? count(contextWindow) : '—'}`}</TextSwap>
          </>
        ))}
        {vline}
        {chip('messages in this thread', msgChip)}
      </span>
    </div>
  )
}
