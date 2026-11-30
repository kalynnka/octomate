import { useEffect } from 'react'
import { useHabitats, watchHabitats, type HabitatStatus } from '@/state/habitats'
import { Button } from '@/components/Button'
import { mono } from '@/components/text'

function habitatStatusText(habitat: HabitatStatus): string {
  if (habitat.type === 'native') return 'Native execution'
  const subject = habitat.type === 'workspace' ? 'Workspace' : 'Environment'
  return {
    unknown: 'Not observed',
    preparing: `Preparing ${subject.toLowerCase()}`,
    starting: `Starting ${subject.toLowerCase()}`,
    ready: `${subject} ready`,
    stopping: `Releasing ${subject.toLowerCase()}`,
    stopped: `${subject} released`,
    failed: `${subject} failed`,
  }[habitat.event?.phase ?? 'unknown']
}

export function HabitatsPanel() {
  const { habitats, connection, reconnect } = useHabitats()
  useEffect(() => watchHabitats(), [])
  return (
    <section className="trk-habitats" aria-label="Your habitats">
      <p>Agents using the same name share your environment. Habitat readiness is separate from agent activity.</p>
      {connection !== 'live' && <div role="status" className="trk-habitat-connection">
        <span>{connection === 'connecting' ? 'Connecting to habitat updates…' : 'Habitat updates disconnected. Last observed states are shown.'}</span>
        {connection === 'disconnected' && <Button onClick={reconnect}>Reconnect habitats</Button>}
      </div>}
      <div className="trk-habitat-grid" aria-live="polite">
        {habitats.map(habitat => <article key={habitat.name} className="trk-habitat" data-phase={habitat.event?.phase} aria-label={`Habitat ${habitat.name}`}>
          <header><strong>{habitat.name}</strong><span style={mono(10)}>{habitat.provider}</span></header>
          <div className="trk-habitat-phase">{habitatStatusText(habitat)}</div>
          {habitat.event?.event_kind === 'habitat_failed' && <p className="trk-habitat-error">{habitat.event.message}</p>}
          <p>{habitat.type === 'native' ? 'Runs directly on the host.' : habitat.type === 'workspace'
            ? 'Workspace operations are isolated. Harness services may run on the host.'
            : 'Harness processes run in your hosted environment.'}</p>
          {habitat.event?.thread_id && <a href={`/threads/${encodeURIComponent(habitat.event.thread_id)}`}>View triggering thread</a>}
        </article>)}
      </div>
      {connection === 'live' && habitats.length === 0 && <p>No habitats configured.</p>}
    </section>
  )
}
