import { useEffect, useLayoutEffect, useMemo, useRef, useState, type PointerEvent, type ReactNode } from 'react'
import { useShallow } from 'zustand/react/shallow'
import { Icon } from '@/components/Icon'
import { isCommentNote, type CommentNote, type CommentTarget, type Side } from '@/lib/api/comments'
import { useAuth } from '@/state/auth'
import { useConsole } from '@/state/console'
import { tabPane, useWorkbench } from '@/state/workbench'
import type { FileTab } from '../contents'
import { matchesComment, commentLabel, commentRange } from './feedback'

function lineLabel({ start, end, side }: NonNullable<CommentNote['range']>) {
  const label = 'L' + String(start).padStart(2, '0') + (end === start ? '' : '–L' + String(end).padStart(2, '0'))
  return side === 'file' ? label : label + ' · ' + side
}

export function useReview(file: FileTab, target: CommentTarget | undefined, line: (side: Side, n: number) => string | undefined, loading: boolean) {
  const { threadId } = file
  const username = useAuth(s => s.user?.username ?? 'operator')
  const active = useConsole(s => s.selThreadId === threadId && !s.selConversationId && !s.ntOn)
  const writable = useConsole(s => active && Boolean(s.detail?.sendKey) && s.detail?.kind !== 'native_thread' && !s.gatewayMode)
  const ledger = useConsole(s => active ? s.detail?.ledger : undefined)
  const live = useConsole(useShallow(s => active ? s.live.filter(item => item.kind === 'user') : []))
  const queued = useWorkbench(s => s.reviews[threadId])
  const sent = useMemo(() => [...ledger ?? [], ...live].flatMap(item =>
    item.kind === 'user' ? item.reviews?.map(note => ({ note, who: item.who })) ?? [] : []), [ledger, live])
  const [selected, select] = useState(file.review?.note)
  const [anchor, setAnchor] = useState<number>()
  const [error, setError] = useState('')
  const [extending, setExtending] = useState(false)
  const [drag, setDrag] = useState<{ pointer: number; side: 'old' | 'new'; from: number; to: number }>()
  const dragged = useRef(false)
  const [initialComment, setInitialComment] = useState('')
  const editor = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const note = file.review?.note
    select(note)
    setInitialComment(note && useWorkbench.getState().reviews[threadId]?.includes(note) ? note.comment : '')
    setAnchor(undefined)
    setExtending(false)
    setError('')
  }, [file.review, threadId])
  const notes = target && active ? [...(queued ?? []).map(note => ({ note, who: username })), ...sent]
    .filter(({ note }) => matchesComment(note, target, line)) : []
  const valid = selected && target && matchesComment(selected, target, line)
  const range = valid ? selected?.range : undefined
  const enabled = writable && target
  useLayoutEffect(() => {
    if (!selected || loading) return
    if (anchor !== undefined) editor.current?.querySelector('textarea')?.focus({ preventScroll: true })
    editor.current?.scrollIntoView({ block: 'nearest', inline: 'nearest' })
  }, [selected, anchor, loading, valid])

  function openEditor(note: CommentNote, from?: number, comment = queued?.includes(note) ? note.comment : '') {
    setError('')
    setExtending(false)
    setAnchor(from)
    useWorkbench.getState().pin(file.id)
    setInitialComment(comment)
    select(note)
  }

  function start(side?: Side, number?: number, extend = false, dragStart?: number) {
    if (!enabled) return
    if (extend && anchor && range && side !== range.side) {
      setError('Extend the range on the same side of the diff.')
      return
    }
    const from = dragStart ?? (extend && anchor && side === range?.side ? anchor : number)
    const selection = side && number && from ? commentRange(side, from, number, line) : undefined
    if (number && !selection) { setError('Select consecutive lines on the same side of the diff.'); return }
    const existing = !dragStart && !extend && notes.find(({ note }) => number === undefined ? !note.range : note.range && note.range.side === side && number >= note.range.start && number <= note.range.end)?.note
    const note = existing || { ...target, range: selection, comment: '' }
    if (!isCommentNote(note)) { setError('The selection does not match this review target.'); return }
    openEditor(note, from, extend && range ? editor.current?.querySelector('textarea')?.value : undefined)
  }

  function moveDrag(event: PointerEvent<HTMLButtonElement>) {
    if (!drag || drag.pointer !== event.pointerId) return
    const row = document.elementFromPoint(event.clientX, event.clientY)?.closest<HTMLElement>('[data-line]')
    if (!row || !event.currentTarget.closest('.trk-review-patch')?.contains(row)) return
    const to = Number(row.dataset[drag.side])
    if (!to || to === drag.to || !commentRange(drag.side, drag.from, to, line)) return
    setDrag({ ...drag, to })
  }

  function gutter(side: Side, n: number | undefined) {
    if (!n) return null
    const marked = notes.some(({ note: { range } }) => range?.side === side && n >= range.start && n <= range.end)
    const highlighted = drag ? drag.side === side && n >= Math.min(drag.from, drag.to) && n <= Math.max(drag.from, drag.to)
      : range?.side === side && n >= range.start && n <= range.end
    const label = (marked ? 'Review' : 'Comment on') + (side === 'file' ? '' : ' ' + side) + ' line ' + n
    return enabled ? <button type="button" className="trk-review-line" aria-label={label}
      data-marked={marked || undefined} data-selected={highlighted || undefined}
      title={label + (side === 'file' ? ' · Shift-click to extend' : ' · Drag or Shift-click to extend')}
      onPointerDown={event => {
        dragged.current = false
        if (side === 'file' || !event.isPrimary || event.button !== 0 || event.shiftKey || extending) return
        event.currentTarget.setPointerCapture(event.pointerId)
        setDrag({ pointer: event.pointerId, side, from: n, to: n })
      }}
      onPointerMove={moveDrag}
      onPointerUp={event => {
        if (drag?.pointer !== event.pointerId) return
        setDrag(undefined)
        if (drag.from === drag.to) return
        dragged.current = true
        start(drag.side, drag.to, false, drag.from)
      }}
      onLostPointerCapture={event => { if (drag?.pointer === event.pointerId) setDrag(undefined) }}
      onClick={event => {
        if (!dragged.current || !event.detail) start(side, n, event.shiftKey || extending)
      }}>{n}</button> : n
  }
  const button = enabled && <button type="button" aria-label="Comment on file" title="Comment on file" aria-pressed={notes.some(({ note }) => !note.range)} onClick={() => start()}>
    <Icon name="comment" size={13} />
  </button>
  const editing = selected && queued?.includes(selected)
  const panel = active && selected && <div key="editor" className="trk-review-editor" ref={editor}
    onKeyDown={event => { if (event.key === 'Escape') select(undefined) }}>
    <div className="trk-review-note-head">
      <strong>{range ? '● ' + lineLabel(range) : commentLabel(selected)}</strong>
      {enabled && valid && <small>{username} · {editing ? 'editing' : 'commenting'}</small>}
      <button type="button" aria-label="Close review" onClick={() => select(undefined)}><Icon name="close" size={11} /></button>
    </div>
    {!valid && !loading && <div role="status">{target ? 'Changed since review.' : 'Reviewed version unavailable.'} Original feedback preserved.</div>}
    {!valid && selected.range && <pre>{selected.range.excerpt}</pre>}
    {error && <div role="alert">{error}</div>}
    {enabled && valid ? <form onSubmit={event => {
      event.preventDefault()
      const comment = new FormData(event.currentTarget).get('comment')?.toString().trim() ?? ''
      const workbench = useWorkbench.getState()
      workbench.pin(threadId)
      workbench.updateReview(threadId, editing ? [selected] : [], { ...selected, comment })
      select(undefined)
      const thread = workbench.tabs.find(tab => tab.id === threadId)
      if (thread && !document.getElementById('trk-thread-pane')?.clientWidth) {
        workbench.open(thread)
        if (tabPane(thread) === 'left' && !document.querySelector('.trk-workbench-thread')?.clientWidth) workbench.setSplit(false)
      }
    }}>
      {selected.comment && !editing && <div className="trk-review-comment">{selected.comment}</div>}
      <textarea key={[range?.side, range?.start, range?.end, selected.comment].join(':')} name="comment"
        aria-label="Review comment" rows={2} placeholder="Add a comment or leave blank to quote" defaultValue={initialComment}
        onKeyDown={event => {
          if (event.key !== 'Enter' || event.shiftKey || event.nativeEvent.isComposing) return
          event.preventDefault()
          event.currentTarget.form?.requestSubmit()
        }} />
      <div>{range && anchor && <button type="button" aria-pressed={extending} title="Or Shift-click a line"
        onClick={() => setExtending(!extending)}>{extending ? 'Pick the last line…' : 'Extend range'}</button>}
        <button type="button" onClick={() => select(undefined)}>Cancel</button>
        <button type="submit" aria-label={editing ? 'Update note' : 'Add to composer'}>{editing ? 'Update' : 'Submit'} ↵</button>
      </div>
    </form> : <div className="trk-review-comment">{selected.comment}</div>}
  </div>

  const inline: Record<Side, Map<number, ReactNode[]>> = { file: new Map(), old: new Map(), new: new Map() }
  const opened = notes.find(({ note }) => note === selected) ?? (range && notes.find(({ note }) =>
    note.range?.side === range.side && note.range.start === range.start && note.range.end === range.end && note.comment === selected?.comment))
  for (const [index, entry] of notes.entries()) {
    const { note, who } = entry
    if (!note.range || entry === opened) continue
    const { side, end } = note.range
    const cards = inline[side].get(end) ?? []
    const attached = queued?.includes(note)
    cards.push(<div className="trk-review-attached" key={index}>
      <div className="trk-review-note-head">
        <strong>C{String(index + 1).padStart(2, '0')} · {lineLabel(note.range)}</strong>
        <small>{who} · {attached ? 'attached' : 'sent'}</small>
        {attached && enabled && <button type="button" onClick={() => openEditor(note, note.range?.start)}>Edit</button>}
        {attached && <button type="button" aria-label={'Dismiss ' + commentLabel(note)} onClick={() => useWorkbench.getState().updateReview(threadId, [note])}>
          <Icon name="close" size={11} />
        </button>}
      </div>
      {(note.comment || !attached) && <div className="trk-review-comment">{note.comment || 'Quoted code'}</div>}
    </div>)
    inline[side].set(end, cards)
  }
  if (range && panel) inline[range.side].set(range.end, [...inline[range.side].get(range.end) ?? [], panel])
  return { button, gutter, inline, panel: !range && panel, range }
}
