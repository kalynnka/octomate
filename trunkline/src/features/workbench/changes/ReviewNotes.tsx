import { useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { Icon } from '@/components/Icon'
import { useConsole } from '@/state/console'
import { useWorkbench } from '@/state/workbench'
import { reviewLabel, reviewTab, type ReviewNote } from './feedback'

export function ReviewNotes({ notes, draft = false }: { notes: ReviewNote[]; draft?: boolean }) {
  const client = useQueryClient()
  const threadId = useConsole(s => s.selThreadId)
  const [editing, setEditing] = useState<ReviewNote>()
  const [missing, setMissing] = useState<ReviewNote>()
  const jump = (note: ReviewNote) => {
    const { detail, live } = useConsole.getState()
    const workbench = useWorkbench.getState()
    const tab = reviewTab(threadId, note, [...detail?.ledger ?? [], ...live])
    if (!tab) {
      setMissing(note)
      return
    }
    setMissing(undefined)
    if (note.source === 'file') void client.invalidateQueries({ queryKey: ['workspace-file', threadId, note.path] })
    if (note.source === 'git') void client.invalidateQueries({ queryKey: ['workspace-review', threadId, 'diff', note.git] })
    workbench.open(tab)
  }
  return <div className="trk-review-notes" aria-label={draft ? 'Queued review' : 'Sent review'}>
    {notes.map((note, i) => <div key={i}>
      <div className="trk-review-note-head">
        <button type="button" title={note.path} onClick={() => jump(note)}>{reviewLabel(note)}</button>
        {draft && <>
          <button type="button" onClick={() => setEditing(editing === note ? undefined : note)}>Edit</button>
          <button type="button" aria-label={'Remove ' + reviewLabel(note)} onClick={() => useWorkbench.getState().updateReview(threadId, [note])}><Icon name="close" size={11} /></button>
        </>}
      </div>
      {draft && editing === note ? <form onSubmit={event => {
        event.preventDefault()
        const comment = new FormData(event.currentTarget).get('comment')?.toString().trim() ?? ''
        useWorkbench.getState().updateReview(threadId, [note], { ...note, comment })
        setEditing(undefined)
      }}>
        <textarea name="comment" aria-label="Edit review comment" defaultValue={note.comment} autoFocus />
        <button type="submit">Save</button>
      </form> : note.comment && <div className="trk-review-comment">{note.comment}</div>}
      {note.range && <details><summary>Quoted code</summary><pre>{note.range.excerpt}</pre></details>}
      {missing === note && <div role="status">Original edit unavailable in loaded history.</div>}
    </div>)}
  </div>
}
