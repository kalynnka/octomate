import { useEffect, useRef, useState, type SubmitEvent } from 'react'
import { Button } from '@/components/Button'
import { Icon } from '@/components/Icon'
import { Field, Refusal } from '@/features/auth/parts'
import { ApiError, refusalText } from '@/lib/api/auth'
import { createProject, updateProject } from '@/lib/api/client'
import type { ApiProjectInfo, ProjectUpdateBody } from '@/lib/api/events'
import { closeDialog } from '@/lib/dialog'
import { queryClient } from '@/lib/queryClient'
import { useDialogDrag } from '@/lib/useDialogDrag'

function ProjectMetadataDialog({
  project,
  initialName = '',
  onClose,
  onSaved,
}: {
  project?: ApiProjectInfo
  initialName?: string
  onClose: () => void
  onSaved: (saved: ApiProjectInfo) => void
}) {
  const editing = project !== undefined
  const dialog = useRef<HTMLDialogElement>(null)
  const drag = useDialogDrag(dialog)
  const [name, setName] = useState(project?.name ?? initialName)
  const [description, setDescription] = useState(project?.description ?? '')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [nameInvalid, setNameInvalid] = useState(false)
  const close = () => void closeDialog(dialog.current, onClose)

  useEffect(() => {
    const element = dialog.current!
    element.showModal()
    return () => element.close()
  }, [])

  const trimmedName = name.trim()
  const trimmedDescription = description.trim()
  const unchanged = editing
    && trimmedName === project.name
    && (trimmedDescription || null) === (project.description ?? null)

  const submit = async (event: SubmitEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (busy || !trimmedName || unchanged) return
    setBusy(true)
    setError(null)
    setNameInvalid(false)
    try {
      let saved: ApiProjectInfo
      if (editing) {
        const patch: ProjectUpdateBody = {}
        if (trimmedName !== project.name) patch.name = trimmedName
        const nextDescription = trimmedDescription || null
        if (nextDescription !== (project.description ?? null)) patch.description = nextDescription
        saved = await updateProject(project.id, patch)
      } else {
        saved = await createProject({
          name: trimmedName,
          ...(trimmedDescription ? { description: trimmedDescription } : {}),
        })
      }
      void queryClient.invalidateQueries({ queryKey: ['projects'] })
      void queryClient.invalidateQueries({ queryKey: ['managed-projects'] })
      await closeDialog(dialog.current, () => onSaved(saved))
    } catch (caught) {
      setNameInvalid(caught instanceof ApiError && (caught.status === 409 || caught.status === 422))
      setError(refusalText(caught) ?? (editing ? 'Could not update the project. Try again.' : 'Could not create the project. Try again.'))
      setBusy(false)
    }
  }

  return (
    <dialog
      ref={dialog}
      className="trk-dialog"
      aria-labelledby="project-dialog-title"
      aria-describedby="project-dialog-scope"
      onCancel={(event) => {
        event.preventDefault()
        if (!busy) close()
      }}
    >
      <div className="trk-dialog-layout" {...drag}>
        <aside className="trk-dialog-panel">
          <span className="trk-dialog-index" aria-hidden="true">PR</span>
          <span className="trk-dialog-eyebrow">{editing ? 'Project metadata' : 'New workspace'}</span>
          <h2 id="project-dialog-title">{editing ? 'Edit project' : 'Create project'}</h2>
          <p id="project-dialog-scope">
            {editing
              ? 'Update this project’s name or description without moving its persistent volume or files.'
              : 'Allocates an empty persistent volume owned by your account. Files and Git state stay with the project across threads.'}
          </p>
          <dl className="trk-dialog-summary">
            <div><dt>Name</dt><dd>{trimmedName || '—'}</dd></div>
            <div><dt>Storage</dt><dd>{editing ? (project.enabled ? 'Active volume' : 'Archived volume') : 'Persistent volume'}</dd></div>
          </dl>
          <div className="trk-dialog-caption">
            <span>Description</span>
            <p>{trimmedDescription || 'Optional context for choosing this project'}</p>
          </div>
        </aside>
        <div className="trk-dialog-main">
          <header className="trk-dialog-header">
            <span>Project details</span>
            <button
              type="button"
              className="trk-dialog-close hov-wash"
              aria-label={editing ? 'Close project editor' : 'Close project creation'}
              disabled={busy}
              onClick={close}
            >
              ×
            </button>
          </header>
          <form onSubmit={submit} aria-busy={busy}>
            <fieldset className="trk-dialog-fields" disabled={busy}>
              <Field name="Project name">
                <div className="trk-input-group" data-invalid={nameInvalid || undefined}>
                  <span className="trk-input-prefix" aria-hidden="true">
                    <Icon name="folder" size={14} />
                  </span>
                  <input
                    className="trk-input"
                    name="name"
                    required
                    autoFocus
                    maxLength={120}
                    aria-invalid={nameInvalid || undefined}
                    value={name}
                    placeholder="Project name"
                    onChange={(event) => {
                      setName(event.target.value)
                      if (nameInvalid) setNameInvalid(false)
                    }}
                  />
                </div>
              </Field>
              <Field name="Description" hint="optional">
                <textarea
                  className="trk-input trk-textarea"
                  name="description"
                  rows={3}
                  value={description}
                  placeholder="What this project is for — shown in the picker and to agents"
                  onChange={(event) => setDescription(event.target.value)}
                />
              </Field>
              <p className="trk-dialog-hint">
                {editing
                  ? 'Clear the description to remove it. Existing thread bindings and files are preserved.'
                  : 'Starts as an empty volume. Clone a repository or add files from a thread inside your habitat.'}
              </p>
            </fieldset>
            {error && <div role="alert"><Refusal>{error}</Refusal></div>}
            <div className="trk-dialog-actions">
              <Button variant="ghost" disabled={busy} onClick={close}>Cancel</Button>
              <Button type="submit" variant="accent" disabled={busy || !trimmedName || unchanged}>
                {busy ? (editing ? 'Saving…' : 'Creating…') : (editing ? 'Save changes' : 'Create project')}
              </Button>
            </div>
          </form>
        </div>
      </div>
    </dialog>
  )
}

export function ProjectCreateDialog({
  initialName = '',
  onClose,
  onCreated,
}: {
  initialName?: string
  onClose: () => void
  onCreated: (project: ApiProjectInfo) => void
}) {
  return <ProjectMetadataDialog initialName={initialName} onClose={onClose} onSaved={onCreated} />
}

export function ProjectEditDialog({
  project,
  onClose,
  onUpdated,
}: {
  project: ApiProjectInfo
  onClose: () => void
  onUpdated: (project: ApiProjectInfo) => void
}) {
  return <ProjectMetadataDialog project={project} onClose={onClose} onSaved={onUpdated} />
}
