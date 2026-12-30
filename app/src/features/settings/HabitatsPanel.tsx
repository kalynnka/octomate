import { useEffect, useRef, useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { releaseHabitat, useHabitats, watchHabitats, type HabitatStatus } from '@/state/habitats'
import { Button } from '@/components/Button'
import { Skeleton } from '@/components/Skeleton'
import { mono } from '@/components/text'
import { isDesktopApp } from '@/lib/desktop'
import { closeDialog } from '@/lib/dialog'
import { useDialogDrag } from '@/lib/useDialogDrag'

const INSTALL_GUIDES: Record<'srt' | 'sbx', { title: string; summary: string; steps: string[]; command: string }> = {
  srt: {
    title: 'Install SRT habitat',
    summary: 'Confines workspace shell commands with macOS sandboxing while keeping agent harnesses fast on your Mac.',
    steps: [
      'Install @anthropic-ai/sandbox-runtime with npm so `srt` is on your PATH.',
      'Ensure VSCodium REH (1.143.17232+) is installed (for example under ~/.local/share/octomate/reh/).',
      'Run the check below and add an `srt` entry under `habitats:` in your Octomate config.',
    ],
    command: 'npm install -g @anthropic-ai/sandbox-runtime && octomate habitat setup srt --reh-dir ~/.local/share/octomate/reh/1.143.17232',
  },
  sbx: {
    title: 'Install SBX habitat',
    summary: 'Runs each agent inside a dedicated, persistent isolated VM with its own filesystem and network policy.',
    steps: [
      'Install the `sbx` CLI and sign in with Docker.',
      'Disable SSH agent forwarding so host identities stay isolated from sandboxes.',
      'Run `octomate habitat setup sbx` and add an `sbx` entry under `habitats:` in your Octomate config.',
    ],
    command: 'sbx settings set ssh.agentForwardingEnabled false && sbx daemon restart && octomate habitat setup sbx',
  },
}

function habitatStatusText(habitat: HabitatStatus, desktop: boolean): string {
  if (habitat.configured === false) {
    return desktop ? 'Not installed' : 'Disabled'
  }
  if (habitat.type === 'native') return 'Native execution'
  const subject = habitat.type === 'srt' ? 'Workspace' : 'Environment'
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

function InstallHabitatDialog({ type, onClose }: { type: 'srt' | 'sbx'; onClose: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null)
  const drag = useDialogDrag(dialog)
  const [copied, setCopied] = useState(false)
  const guide = INSTALL_GUIDES[type]
  const close = () => void closeDialog(dialog.current, onClose)

  useEffect(() => {
    const element = dialog.current!
    element.showModal()
    return () => element.close()
  }, [])

  const copyCommand = async () => {
    try {
      await navigator.clipboard.writeText(guide.command)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1800)
    } catch {
      setCopied(false)
    }
  }

  return (
    <dialog ref={dialog} className="trk-dialog" aria-labelledby="install-habitat-title"
      onCancel={event => { event.preventDefault(); close() }}>
      <div className="trk-dialog-layout" {...drag}>
        <aside className="trk-dialog-panel">
          <span className="trk-dialog-index" aria-hidden="true">{type.toUpperCase()}</span>
          <h2 id="install-habitat-title">{guide.title}</h2>
          <p>{guide.summary}</p>
        </aside>
        <div className="trk-dialog-main">
          <header className="trk-dialog-header">
            <span>Habitats</span>
            <button type="button" className="trk-dialog-close hov-wash" aria-label="Close" onClick={close}>×</button>
          </header>
          <div className="trk-habitat-install-body">
            <ol>
              {guide.steps.map(step => <li key={step}>{step}</li>)}
            </ol>
            <pre className="trk-habitat-install-cmd"><code>{guide.command}</code></pre>
          </div>
          <div className="trk-dialog-actions">
            <Button variant="ghost" onClick={() => void copyCommand()}>{copied ? 'Copied' : 'Copy command'}</Button>
            <Button onClick={close}>Done</Button>
          </div>
        </div>
      </div>
    </dialog>
  )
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
  const sandbox = habitat.type === 'sbx'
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
  const [installing, setInstalling] = useState<'srt' | 'sbx' | null>(null)
  const desktop = isDesktopApp()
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
        {habitats.map(habitat => {
          const configured = habitat.configured !== false
          const title = habitat.name === 'srt' ? 'SRT' : habitat.name === 'sbx' ? 'SBX'
            : habitat.name.charAt(0).toUpperCase() + habitat.name.slice(1)
          return (
            <article
              key={habitat.name}
              className="trk-habitat"
              data-phase={configured ? habitat.event?.phase : undefined}
              data-configured={configured ? 'true' : 'false'}
              aria-label={`Habitat ${habitat.name}`}
            >
              <header>
                <strong>{title}</strong>
                <span className="trk-habitat-meta">
                  {!desktop && (
                    <span className="trk-habitat-badge" data-enabled={configured ? 'true' : 'false'}>
                      {configured ? 'Enabled' : 'Disabled'}
                    </span>
                  )}
                  <span style={mono(10)}>{habitat.type}</span>
                </span>
              </header>
              <div className="trk-habitat-phase">{habitatStatusText(habitat, desktop)}</div>
              {configured && habitat.event?.event_kind === 'habitat_failed' && (
                <p className="trk-habitat-error">{habitat.event.message}</p>
              )}
              <p>{habitat.type === 'native' ? 'Runs directly on the host.' : habitat.type === 'srt'
                ? 'Workspace operations are isolated. Harness services may run on the host.'
                : 'Harness processes run in your hosted environment.'}</p>
              {configured && habitat.event?.thread_id && (
                <a href={`/threads/${encodeURIComponent(habitat.event.thread_id)}`}>View triggering thread</a>
              )}
              {configured && habitat.type !== 'native' && <ReleaseHabitat habitat={habitat} />}
              {!configured && desktop && (habitat.type === 'srt' || habitat.type === 'sbx') && (
                <div style={{ marginTop: 12 }}>
                  <Button style={{ padding: '6px 10px', fontSize: 9 }} onClick={() => setInstalling(habitat.type as 'srt' | 'sbx')}>
                    Install
                  </Button>
                </div>
              )}
            </article>
          )
        })}
      </div>
      {installing && <InstallHabitatDialog type={installing} onClose={() => setInstalling(null)} />}
      {connection === 'live' && habitats.length === 0 && <p>No habitats configured.</p>}
    </section>
  )
}
