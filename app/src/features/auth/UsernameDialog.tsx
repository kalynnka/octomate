import { useEffect, useRef, useState, type SubmitEvent } from 'react'
import { Button } from '@/components/Button'
import { closeDialog } from '@/lib/dialog'
import { useDialogDrag } from '@/lib/useDialogDrag'
import { Field, Refusal } from './parts'

export function UsernameDialog({ initialName, choose, onReady }: {
  initialName: string
  choose: (username: string | null) => Promise<void>
  onReady: () => void
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const drag = useDialogDrag(dialog)
  const [username, setUsername] = useState(initialName)
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState(false)
  const name = username.trim()
  const tooLong = [...name].length > 100

  useEffect(() => {
    const element = dialog.current!
    element.showModal()
    element.querySelector('input')?.select()
    return () => element.close()
  }, [])

  const cancel = () => {
    if (!busy) void choose(null)
  }
  const submit = async (event: SubmitEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (busy || !name || tooLong) return
    setBusy(true)
    try {
      await choose(name)
      await closeDialog(dialog.current, onReady)
    } catch {
      setFailed(true)
      setBusy(false)
    }
  }

  return (
    <dialog ref={dialog} className="trk-dialog" aria-labelledby="username-title" onCancel={event => {
      event.preventDefault()
      cancel()
    }}>
      <div className="trk-dialog-layout" {...drag}>
        <aside className="trk-dialog-panel">
          <span className="trk-dialog-index" aria-hidden="true">01</span>
          <span className="trk-dialog-eyebrow">Local account</span>
          <h2 id="username-title">Welcome to Octomate</h2>
          <p>Your projects and conversations are saved on this Mac under your local account.</p>
        </aside>
        <div className="trk-dialog-main">
          <header className="trk-dialog-header">
            <span>Choose a username</span>
            <button type="button" className="trk-dialog-close hov-wash" aria-label="Close" disabled={busy} onClick={cancel}>×</button>
          </header>
          <form onSubmit={submit}>
            <Field name="Username" error={tooLong ? 'Use 100 characters or fewer.' : null}>
              <input className="trk-input" name="username" autoFocus autoComplete="off" spellCheck={false}
                disabled={busy} value={username} onChange={event => setUsername(event.target.value)} />
            </Field>
            <p className="trk-dialog-hint">Octomate will open this account automatically. No password is needed.</p>
            {failed && <Refusal>Could not open your account. Quit and reopen Octomate.</Refusal>}
            <footer className="trk-dialog-actions">
              <Button variant="ghost" disabled={busy} onClick={cancel}>Quit</Button>
              <Button type="submit" variant="accent" disabled={busy || !name || tooLong || failed}>
                {busy ? 'Opening…' : 'Continue →'}
              </Button>
            </footer>
          </form>
        </div>
      </div>
    </dialog>
  )
}
