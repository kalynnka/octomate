import { useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { Icon } from '@/components/Icon'
import type { CommentNote } from '@/lib/api/comments'
import { useConsole } from '@/state/console'
import { useWorkbench } from '@/state/workbench'
import { FileIcon } from '../FileIcon'
import { commentLabel, commentLocation, commentTab } from './feedback'

export function CommentNotes({ notes, draft = false }: { notes: CommentNote[]; draft?: boolean }) {
  const client = useQueryClient()
  const threadId = useConsole(s => s.selThreadId)
  const [missing, setMissing] = useState<CommentNote>()
  const jump = (note: CommentNote) => {
    const { detail, live } = useConsole.getState()
    const workbench = useWorkbench.getState()
    const tab = commentTab(threadId, note, [...detail?.ledger ?? [], ...live])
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
    {notes.map((note, i) => {
      const name = note.path.slice(note.path.lastIndexOf('/') + 1)
      const label = commentLabel(note)
      return <div key={i}>
        <div className="trk-review-note-head">
          <button type="button" title={note.comment ? note.path + '\n' + note.comment : note.path}
            aria-label={label} aria-description={note.comment || undefined} onClick={() => jump(note)}>
            <FileIcon name={name} /><span>{name}</span>{commentLocation(note.range)}
          </button>
          {draft && <button type="button" aria-label={'Remove ' + label} onClick={() => useWorkbench.getState().updateReview(threadId, [note])}>
            <Icon name="close" size={11} />
          </button>}
        </div>
        {missing === note && <div role="status">Original edit unavailable in loaded history.</div>}
      </div>
    })}
  </div>
}
