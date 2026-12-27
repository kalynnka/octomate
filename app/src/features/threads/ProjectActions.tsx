import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { Button } from '@/components/Button'
import { Icon } from '@/components/Icon'
import { refusalText } from '@/lib/api/auth'
import { archiveProjectThreads, fetchThreadPage } from '@/lib/api/client'
import type { ApiProjectInfo } from '@/lib/api/events'
import { closeDialog } from '@/lib/dialog'
import { queryClient } from '@/lib/queryClient'
import { useAuth } from '@/state/auth'
import { useConsole } from '@/state/console'
import { refreshArchivedThreads, setProjectEnabled } from '@/state/threads'
import { useWorkbench } from '@/state/workbench'

type Confirmation = 'archive' | 'remove'

async function showProject(project: ApiProjectInfo) {
  const ownerId = useAuth.getState().user?.id
  if (!ownerId) throw new Error('Sign in to browse project files.')
  const { detail, selThreadId, actions } = useConsole.getState()
  const current = detail?.reads
  let target = selThreadId
  if (current?.thread.owner_id !== ownerId || !current.thread.active_agent_tentacle_id || current.thread.kind === 'native_thread'
    || !current.projects.some(item => item.id === project.id)) {
    const { items: [thread] } = await fetchThreadPage({ projectId: project.id, ownerId })
    if (useConsole.getState().selThreadId !== selThreadId || useAuth.getState().user?.id !== ownerId) return
    if (!thread) throw new Error('Start a chat with an agent in this project to browse its files.')
    target = thread.id
    queryClient.setQueryData(['opened-thread', target], thread)
    if (target !== selThreadId) await actions.selectThread(thread.channel_tentacle_id, target)
  }
  if (useConsole.getState().selThreadId !== target) return
  if (matchMedia('(max-width: 599px), (max-height: 519px) and (max-width: 999px)').matches) actions.closeOverlays()
  useConsole.setState({ mgmtSec: '', mgmtOpen: false, pvOpen: false, traceOn: true })
  useWorkbench.getState().revealFolder(target, `/${project.volume_id}`)
}

function ProjectConfirmation({ project, action, onClose }: {
  project: ApiProjectInfo
  action: Confirmation
  onClose: () => void
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const remove = action === 'remove'
  const label = remove ? 'Remove project' : 'Archive threads'
  const close = () => void closeDialog(dialog.current, onClose)
  const mutation = useMutation({
    mutationFn: async () => {
      if (remove) {
        await setProjectEnabled(project.id, false)
      } else {
        await archiveProjectThreads(project.id)
        await refreshArchivedThreads({ projectId: project.id })
      }
    },
    onSuccess: close,
  })
  useEffect(() => {
    const element = dialog.current!
    element.showModal()
    return () => element.close()
  }, [])

  return <dialog ref={dialog} className="trk-dialog trk-project-confirm" aria-labelledby="project-confirm-title"
    aria-describedby="project-confirm-effect" onKeyDown={event => event.stopPropagation()}
    onCancel={event => { event.preventDefault(); if (!mutation.isPending) close() }}>
    <div className="trk-dialog-main">
      <h2 id="project-confirm-title">{label}?</h2>
      <p id="project-confirm-effect">
        {remove ? <>Archive <strong>{project.name}</strong> and all its threads, including pinned threads. You can restore the project or delete it permanently in Settings.</>
          : <>Move all threads in <strong>{project.name}</strong> to Archived, including pinned threads and threads outside this view. The project stays available for new work.</>}
        {' '}Your files and conversation history will be kept.
      </p>
      {mutation.isError && <p role="alert">{refusalText(mutation.error) ?? 'Could not archive the threads. Try again.'}</p>}
      <div className="trk-dialog-actions">
        <Button variant="ghost" disabled={mutation.isPending} onClick={close}>Cancel</Button>
        <Button variant="accent" disabled={mutation.isPending} onClick={() => mutation.mutate()}>
          {mutation.isPending ? 'Archiving…' : label}
        </Button>
      </div>
    </div>
  </dialog>
}

export function ProjectActions({ project, pinned }: { project: ApiProjectInfo; pinned: boolean }) {
  const trigger = useRef<HTMLButtonElement>(null)
  const menu = useRef<HTMLDivElement>(null)
  const [open, setOpen] = useState(false)
  const [confirm, setConfirm] = useState<Confirmation>()
  const reveal = useMutation({ mutationFn: () => showProject(project) })
  const { openSettings, toggleSidebarItem } = useConsole(s => s.actions)
  useLayoutEffect(() => {
    if (!open) return
    const popup = menu.current!
    const anchor = trigger.current!.getBoundingClientRect()
    popup.showPopover()
    const { width, height } = popup.getBoundingClientRect()
    const top = anchor.bottom + height + 8 <= innerHeight ? anchor.bottom + 4 : anchor.top - height - 4
    popup.style.left = `calc(${Math.max(8, Math.min(anchor.right - width, innerWidth - width - 8))}px / var(--trk-zoom))`
    popup.style.top = `calc(${Math.max(8, top)}px / var(--trk-zoom))`
    popup.querySelector('button')?.focus({ preventScroll: true })
    const dismiss = (event: Event) => {
      if (event.type === 'resize' || (event.target instanceof Element && event.target.contains(trigger.current))) setOpen(false)
    }
    window.addEventListener('resize', dismiss)
    window.addEventListener('scroll', dismiss, true)
    return () => {
      window.removeEventListener('resize', dismiss)
      window.removeEventListener('scroll', dismiss, true)
    }
  }, [open])

  return <>
    <button type="button" ref={trigger} className="trk-nav-button trk-project-actions" aria-label={`Actions for ${project.name}`}
      title="Project actions" aria-haspopup="menu" aria-expanded={open} onClick={() => setOpen(!open)}>
      <Icon name="moreHorizontal" size={11} />
    </button>
    {open && <div ref={menu} role="menu" popover="auto" aria-label="Project actions" className="lt-menu trk-project-menu" data-open=""
      onToggle={event => { if (event.newState === 'closed') setOpen(false) }}
      onClick={() => setOpen(false)}
      onKeyDown={event => {
        if (event.key === 'Escape' || event.key === 'Tab') {
          event.stopPropagation()
          setOpen(false)
          trigger.current?.focus({ preventScroll: true })
          return
        }
        if (!['ArrowUp', 'ArrowDown', 'Home', 'End'].includes(event.key)) return
        event.preventDefault()
        const items = [...event.currentTarget.querySelectorAll<HTMLButtonElement>('button:enabled')]
        const index = items.indexOf(document.activeElement as HTMLButtonElement)
        const next = event.key === 'Home' ? 0 : event.key === 'End' ? items.length - 1 : index + (event.key === 'ArrowUp' ? -1 : 1)
        items[(next + items.length) % items.length]?.focus()
      }}>
      <button type="button" role="menuitem" onClick={() => toggleSidebarItem('pinnedProjects', project.id)}>
        <Icon name="pin" size={12} />{pinned ? 'Unpin project' : 'Pin project'}
      </button>
      <button type="button" role="menuitem" onClick={() => {
        useConsole.setState({ editingProject: project })
        if (matchMedia('(max-width: 599px), (max-height: 519px) and (max-width: 999px)').matches) useConsole.getState().actions.closeOverlays()
        openSettings('projects')
      }}><Icon name="gear" size={12} />Project settings</button>
      <hr />
      <button type="button" role="menuitem" disabled={reveal.isPending} onClick={event => {
        event.stopPropagation()
        reveal.mutate(undefined, { onSuccess: () => setOpen(false) })
      }}>
        <Icon name="folder" size={12} />Show in file tree
      </button>
      {reveal.isError && <span role="alert" className="trk-archive-error">{reveal.error.message}</span>}
      <hr />
      <button type="button" role="menuitem" onClick={() => setConfirm('archive')}>
        <Icon name="archive" size={12} />Archive threads
      </button>
      <button type="button" role="menuitem" className="trk-project-remove" onClick={() => setConfirm('remove')}>
        <Icon name="close" size={12} />Remove project
      </button>
    </div>}
    {confirm && <ProjectConfirmation project={project} action={confirm} onClose={() => setConfirm(undefined)} />}
  </>
}
