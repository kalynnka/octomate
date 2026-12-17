import { useEffect, useRef, useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { releaseHabitat, useHabitats, watchHabitats, type HabitatStatus } from '@/state/habitats'
import { Button } from '@/components/Button'
import { Skeleton } from '@/components/Skeleton'
import { mono } from '@/components/text'
import { closeDialog } from '@/lib/dialog'
import { useDialogDrag } from '@/lib/useDialogDrag'

function habitatStatusText(habitat: HabitatStatus): string {
  if (habitat.project_scoped && !habitat.project_name) return 'Project option'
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

function DeleteSandboxDialog({ name, busy, onClose }: {
  name: string
  busy: boolean
  onClose: (confirmed: boolean) => void
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const drag = useDialogDrag(dialog)
  const close = (confirmed: boolean) => void closeDialog(dialog.current, () => onClose(confirmed))
  useEffect(() => {
    const element = dialog.current!
    element.showModal()
    return () => element.close()
  }, [])

  return (
    <dialog ref={dialog} className="trk-dialog" aria-labelledby="delete-sandbox-title" aria-describedby="delete-sandbox-effect"
      onCancel={event => { event.preventDefault(); close(false) }}>
      <div className="trk-dialog-layout" {...drag}>
        <aside className="trk-dialog-panel">
          <span className="trk-dialog-index" aria-hidden="true">03</span>
          <h2 id="delete-sandbox-title">Delete sandbox?</h2>
          <p>The next run will create a new sandbox.</p>
        </aside>
        <div className="trk-dialog-main">
          <header className="trk-dialog-header">
            <span>Habitats</span>
            <button type="button" className="trk-dialog-close hov-wash" aria-label="Close" onClick={() => close(false)}>×</button>
          </header>
          <div id="delete-sandbox-effect">
            <p>This permanently deletes files and secrets stored only in <strong>“{name}”</strong>.</p>
            <p>Mounted projects and agent profiles are kept.</p>
          </div>
          <div className="trk-dialog-actions">
            <Button variant="ghost" onClick={() => close(false)}>Cancel</Button>
            <Button disabled={busy} style={{ background: 'var(--color-red)', borderColor: 'var(--color-red)', color: 'var(--trk-on-fill)' }}
              onClick={() => close(true)}>Delete</Button>
          </div>
        </div>
      </div>
    </dialog>
  )
}

function ReleaseHabitat({ habitat }: { habitat: HabitatStatus }) {
  const [confirming, setConfirming] = useState(false)
  const release = useMutation({ mutationFn: () => releaseHabitat(habitat.name) })
  const sandbox = habitat.type === 'hosted'
  const phase = habitat.event?.phase
  if (!sandbox && (!phase || phase === 'unknown' || phase === 'stopped')) return null
  const busy = release.isPending || phase === 'preparing' || phase === 'starting' || phase === 'stopping'
  const removed = sandbox && phase === 'stopped' && release.data?.sequence === habitat.event?.sequence
  return (
    <div style={{ marginTop: 12 }}>
      {removed ? <p role="status">Sandbox deleted. The next run will create a new one.</p> :
        <Button disabled={busy} style={{ padding: '6px 10px', fontSize: 9 }}
          onClick={() => sandbox ? setConfirming(true) : release.mutate()}>
          {sandbox ? 'Delete' : 'Release workspace'}
        </Button>}
      {confirming && <DeleteSandboxDialog name={habitat.name} busy={busy} onClose={confirmed => {
        setConfirming(false)
        if (confirmed) release.mutate()
      }} />}
      {release.error && <p role="alert" className="trk-habitat-error">{release.error.message}</p>}
    </div>
  )
}

export function HabitatsPanel() {
  const { habitats, connection, reconnect } = useHabitats()
  const loading = connection === 'connecting' && habitats.length === 0
  useEffect(() => watchHabitats(), [])
  return (
    <section className="trk-habitats" aria-label="Your habitats">
      <p>Agents using the same name share your environment. Habitat readiness is separate from agent activity.</p>
      {connection === 'disconnected' && <div role="status" className="trk-habitat-connection">
        <span>Habitat updates disconnected. Last observed states are shown.</span>
        <Button onClick={reconnect}>Reconnect habitats</Button>
      </div>}
      {connection === 'connecting' && habitats.length > 0 &&
        <Skeleton label="Connecting to habitat updates" style={{ width: 160, marginBlock: 12 }} />}
      <div className="trk-habitat-grid" aria-live="polite">
        <div className="trk-habitat-grid" role="status" aria-label="Connecting to habitat updates" aria-hidden={!loading}>
          {[0, 1, 2].map(index => <div key={index} className="trk-habitat" aria-hidden="true">
            <header><span className="lt-skeleton" /><span className="lt-skeleton" /></header>
            <div className="trk-habitat-phase"><span className="lt-skeleton" /></div>
            <p><span className="lt-skeleton" /><span className="lt-skeleton" /></p>
            <span className="lt-skeleton" />
          </div>)}
        </div>
        {habitats.map(habitat => <article key={habitat.name} className="trk-habitat" data-phase={habitat.event?.phase} aria-label={`Habitat ${habitat.name}`}>
          <header><strong>{habitat.project_name ? `${habitat.project_name} · ${habitat.name.split('@')[0]}` : habitat.name}</strong><span style={mono(10)}>{habitat.provider}{habitat.device_access ? ' · Device access' : ''}</span></header>
          <div className="trk-habitat-phase">{habitatStatusText(habitat)}</div>
          {habitat.event?.event_kind === 'habitat_failed' && <p className="trk-habitat-error">{habitat.event.message}</p>}
          <p>{habitat.project_scoped
            ? 'Each project has its own workspace. Releasing it stops its background processes.'
            : habitat.type === 'native' ? 'Runs directly on the host.' : habitat.type === 'workspace'
            ? 'Workspace operations are isolated. Harness services may run on the host.'
            : 'Harness processes run in your hosted environment.'}</p>
          {habitat.event?.thread_id && <a href={`/threads/${encodeURIComponent(habitat.event.thread_id)}`}>View triggering thread</a>}
          {habitat.type !== 'native' && <ReleaseHabitat habitat={habitat} />}
        </article>)}
      </div>
      {connection === 'live' && habitats.length === 0 && <p>No habitats configured.</p>}
    </section>
  )
}
