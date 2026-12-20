import { useClock } from '@/lib/useClock'
import type { Activity } from '@/state/activity'

function Age({ since, live }: { since: number; live: boolean }) {
  const seconds = Math.max(0, Math.floor((useClock(live ? 1000 : 60_000).getTime() - since) / 1000))
  if (seconds < 60) return live ? `${seconds}s` : 'just now'
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m`
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h`
  return `${Math.floor(seconds / 86400)}d`
}

export function ThreadActivity({ id, activity, running, native, archived, updatedAt }: {
  id: string
  activity?: Activity
  running: boolean
  native?: boolean
  archived?: boolean
  updatedAt?: string
}) {
  if (archived) return <span className="trk-thread-status">archived</span>
  if (!running && !updatedAt) return null
  const tailing = native && running && !activity?.attention
  const since = running ? activity?.startedAt : updatedAt ? Date.parse(updatedAt) : undefined
  return (
    <span className="trk-thread-status" title={activity?.text ?? updatedAt}>
      {native && 'tail · '}
      {running && <span data-thread-activity={activity ? id : undefined}>{tailing ? 'live' : activity?.text ?? 'running'}</span>}
      {since !== undefined && !tailing && <>
        {running && ' · '}<Age since={since} live={running} />
      </>}
    </span>
  )
}
