import { useEffect, useRef, useState, type SubmitEvent } from 'react'
import { Button } from '@/components/Button'
import { Field, Refusal } from '@/features/auth/parts'
import { refusalText } from '@/lib/api/auth'
import { installSkill, uploadSkill } from '@/lib/api/skills'
import type { ApiSkillPack } from '@/lib/api/skills'
import { closeDialog } from '@/lib/dialog'
import { queryClient } from '@/lib/queryClient'
import { useDialogDrag } from '@/lib/useDialogDrag'

export function SkillInstallDialog({ onClose, onInstalled }: {
  onClose: () => void
  onInstalled: (pack: ApiSkillPack) => void
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const drag = useDialogDrag(dialog)
  const [source, setSource] = useState<'vercel' | 'github' | 'upload'>('vercel')
  const [url, setUrl] = useState('')
  const [command, setCommand] = useState('')
  const [packageFile, setPackageFile] = useState<File | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const close = () => void closeDialog(dialog.current, onClose)

  useEffect(() => {
    const element = dialog.current!
    element.showModal()
    return () => element.close()
  }, [])

  async function submit(event: SubmitEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy || (source === 'upload' && !packageFile)) return
    setBusy(true)
    setError(null)
    try {
      const pack = source === 'upload' && packageFile ? await uploadSkill(packageFile) : await installSkill(
        source === 'vercel'
          ? { source, command: command.trim() }
          : { source: 'github', url: url.trim() },
      )
      queryClient.setQueryData<ApiSkillPack[]>(['skill-packs'], current => [...(current ?? []), pack])
      void queryClient.invalidateQueries({ queryKey: ['skill-packs'] })
      await closeDialog(dialog.current, () => onInstalled(pack))
    } catch (failure) {
      setError(refusalText(failure) ?? 'Could not install the skill. Try again.')
      setBusy(false)
    }
  }

  return (
    <dialog ref={dialog} className="trk-dialog trk-skill-install" aria-labelledby="skill-install-title" aria-describedby="skill-install-scope"
      onCancel={event => { event.preventDefault(); if (!busy) close() }}>
      <div className="trk-dialog-layout" {...drag}>
        <aside className="trk-dialog-panel">
          <span className="trk-dialog-index" aria-hidden="true">06</span>
          <h2 id="skill-install-title">Install skill</h2>
          <p id="skill-install-scope">Install a standard SKILL.md package. Its instructions and files stay private to your account.</p>
          <dl className="trk-dialog-summary">
            <div><dt>Source</dt><dd>{source === 'vercel' ? 'Vercel Skills' : source === 'github' ? 'GitHub repo' : 'ZIP upload'}</dd></div>
          </dl>
          <div className="trk-dialog-caption">
            <span>Package</span>
            <p>{source === 'vercel' ? 'Skills from a public GitHub repository' : source === 'github' ? url || 'A public GitHub skill repository or directory' : packageFile?.name || 'One skill folder as a ZIP'}</p>
          </div>
        </aside>
        <div className="trk-dialog-main">
          <header className="trk-dialog-header">
            <span>Package details</span>
            <button type="button" className="trk-dialog-close hov-wash" aria-label="Close skill installation" disabled={busy} onClick={close}>×</button>
          </header>
          <form onSubmit={submit} aria-busy={busy}>
            <fieldset className="trk-dialog-fields" disabled={busy}>
              <Field name="Install from">
                <select className="trk-input" aria-label="Install from" autoFocus value={source} onChange={event => {
                  const value = event.target.value
                  if (value === 'vercel' || value === 'github' || value === 'upload') setSource(value)
                  setPackageFile(null)
                  setError(null)
                }}>
                  <option value="vercel">Vercel Skills</option>
                  <option value="github">GitHub repo</option>
                  <option value="upload">ZIP upload</option>
                </select>
              </Field>
              {source === 'vercel' ? <Field key="vercel" name="Install command">
                <input className="trk-input" type="text" required value={command} autoCapitalize="none" spellCheck={false}
                  placeholder="npx skills add vercel-labs/agent-skills --skill web-design-guidelines" onChange={event => setCommand(event.target.value)} />
              </Field> : source === 'github' ? <Field key="github" name="GitHub skill URL">
                <input className="trk-input" type="url" required value={url} autoCapitalize="none" spellCheck={false}
                  placeholder="https://github.com/owner/repo/tree/main/skills/review" onChange={event => setUrl(event.target.value)} />
              </Field> : <Field key="upload" name="Skill ZIP">
                <input className="trk-input" type="file" accept=".zip,application/zip" required
                  onChange={event => setPackageFile(event.target.files?.[0] ?? null)} />
              </Field>}
              <p className="trk-dialog-hint">{source === 'vercel'
                ? 'Accepts npx skills add commands only. Omit --skill to install the repository as a pack. Add --skill <name> to install one skill.'
                : source === 'github'
                ? 'Choose a public repository of skills or a directory containing SKILL.md.'
                : 'Upload one skill folder or its contents as a ZIP, including SKILL.md.'}</p>
            </fieldset>
            {error && <div role="alert"><Refusal>{error}</Refusal></div>}
            <div className="trk-dialog-actions">
              <Button variant="ghost" disabled={busy} onClick={close}>Cancel</Button>
              <Button type="submit" variant="accent" disabled={busy || (source === 'vercel' ? !command.trim() : source === 'github' ? !url.trim() : !packageFile)}>
                {busy ? 'Installing…' : 'Install skill'}
              </Button>
            </div>
          </form>
        </div>
      </div>
      {busy && <div className="lt-scanbar" role="progressbar" aria-label="Installing skill" />}
    </dialog>
  )
}
