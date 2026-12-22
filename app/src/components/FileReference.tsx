import { useContext, useEffect, useId, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { useConsole } from '@/state/console'
import { useWorkbench } from '@/state/workbench'
import { WorkspaceClient, WorkspaceError } from '@/lib/api/workspace'
import { Icon } from './Icon'
import { FileReferenceLocation } from './fileReferenceContext'

let opening: AbortController | undefined
let closeTooltip: (() => void) | undefined

export function FileReference({ path, label = path, chip = false, target, children, unavailableReason }: { path: string; label?: string; chip?: boolean; target?: HTMLElement; children?: ReactNode; unavailableReason?: string }) {
  const location = useContext(FileReferenceLocation)
  const selectedThread = useConsole(s => s.selThreadId)
  const [failed, setFailed] = useState(false)
  const unavailable = !!unavailableReason || failed
  const [open, setOpen] = useState(false)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)
  const request = useRef<AbortController>(undefined)
  useEffect(() => () => request.current?.abort(), [])
  const trigger = useRef<HTMLAnchorElement>(null)
  const href = !unavailableReason && path.startsWith('/') ? `file://${encodeURI(path)}` : undefined
  const openFile = async () => {
    if (unavailableReason) { setOpen(true); return }
    const threadId = location?.threadId ?? selectedThread
    if (!threadId) { setFailed(true); setOpen(true); return }
    const suffix = path.match(/(?::(\d+)(?::\d+)?(?:[-–]\d+)?|#L(\d+)(?:C\d+)?(?:-L?\d+(?:C\d+)?)?)$/)
    const line = suffix ? Number(suffix[1] ?? suffix[2]) : undefined
    const address = suffix ? path.slice(0, -suffix[0].length) : path
    let filename = address
    try {
      if (/^file:/i.test(address)) {
        const url = new URL(address)
        if (url.hostname && url.hostname !== 'localhost') throw new Error('Remote file URL')
        filename = decodeURIComponent(url.pathname)
      } else filename = decodeURIComponent(address.replace(/^sandbox:/i, ''))
    } catch { setFailed(true); setOpen(true); return }
    opening?.abort()
    const controller = new AbortController()
    opening = controller
    request.current = controller
    setLoading(true)
    useWorkbench.getState().setSidebar('workspace')
    if (filename.endsWith('/') && useConsole.getState().traceOn === false) useConsole.getState().actions.toggleTrace()
    try {
      const client = await WorkspaceClient.connect(threadId, controller.signal)
      try {
        const base = location ? { scheme: 'vscode-remote' as const, authority: 'octomate' as const, path: location.directory } : null
        const resource = await client.resolvePath(filename, base, controller.signal)
        const info = await client.stat(resource, controller.signal)
        if (info.type & 2) {
          useWorkbench.getState().revealFolder(threadId, resource.path.replace(/\/$/, ''))
        } else {
          useWorkbench.getState().open({ kind: 'file', id: `${threadId}:${resource.path}`, threadId,
            path: resource.path, name: resource.path.split('/').at(-1)!,
            line: line && Number.isSafeInteger(line) ? line : undefined })
        }
        if (info.type & 2 && !(useConsole.getState().traceOn ?? true)) useConsole.getState().actions.toggleTrace()
        setFailed(false)
        setOpen(false)
      } finally { client.close() }
    } catch (error) {
      if (controller.signal.aborted) return
      const missing = error instanceof WorkspaceError && error.code === 'EntryNotFound'
      setError(error instanceof Error && !missing ? error.message : '')
      setFailed(true)
      setOpen(true)
    } finally { if (request.current === controller) setLoading(false) }
  }
  const tooltip = useRef<HTMLSpanElement>(null)
  const tooltipId = useId()
  // The card is the fallback for a file that could not be opened; until then the reference is just a link.
  const shown = open && unavailable
  // The card outlives the pointer's trip from the reference into it, so its path can be selected or copied there.
  const closing = useRef<number>(undefined)
  const stay = () => window.clearTimeout(closing.current)
  const leave = () => {
    stay()
    closing.current = window.setTimeout(() => { if (document.activeElement !== trigger.current) setOpen(false) }, 200)
  }
  useEffect(() => stay, [])
  useLayoutEffect(() => {
    if (!shown) return
    closeTooltip?.()
    const close = () => setOpen(false)
    closeTooltip = close
    const button = trigger.current!
    const popup = tooltip.current!
    const bounds = button.getBoundingClientRect()
    const size = popup.getBoundingClientRect()
    const left = Math.max(8, Math.min(bounds.left, innerWidth - size.width - 8))
    const top = bounds.top >= size.height + 8 ? bounds.top - size.height - 6 : bounds.bottom + 6
    popup.style.left = `calc(${left}px / var(--trk-zoom, 1))`
    popup.style.top = `calc(${top}px / var(--trk-zoom, 1))`
    const dismiss = (event: KeyboardEvent) => { if (event.key === 'Escape') close() }
    window.addEventListener('keydown', dismiss)
    window.addEventListener('scroll', close, true)
    window.addEventListener('resize', close)
    return () => {
      if (closeTooltip === close) closeTooltip = undefined
      window.removeEventListener('keydown', dismiss)
      window.removeEventListener('scroll', close, true)
      window.removeEventListener('resize', close)
    }
  }, [shown, target])
  const control = <>
    <a
      ref={trigger}
      href={href}
      role={href ? undefined : 'button'}
      tabIndex={href ? undefined : 0}
      className={`trk-file-reference ${chip ? 'trk-reference-chip' : 'trk-reference-link'}`}
      aria-label={`${unavailable ? 'Unavailable file' : 'Open file'}: ${path}`}
      aria-describedby={shown ? tooltipId : undefined}
      aria-disabled={unavailable || undefined}
      aria-busy={loading || undefined}
      data-unavailable={unavailable ? '' : undefined}
      onMouseEnter={() => { stay(); setOpen(true) }}
      onMouseLeave={leave}
      onFocus={() => setOpen(true)}
      onBlur={() => { if (!tooltip.current?.matches(':hover')) setOpen(false) }}
      onKeyDown={event => {
        // Without an address it is a button, which the keyboard presses itself.
        if (!href && (event.key === 'Enter' || event.key === ' ')) {
          event.preventDefault()
          void openFile()
        }
      }}
      onClick={event => {
        event.preventDefault()
        void openFile()
      }}
    >
      {chip && !unavailable && <Icon name="file" size={12} />}
      {failed ? <code>{label}</code> : <span className="trk-reference-name">{label}</span>}
    </a>
    {shown && createPortal(<span ref={tooltip} id={tooltipId} role="tooltip" className="trk-reference-tooltip" onMouseEnter={stay} onMouseLeave={leave}>
      <strong>{path}</strong>
      <span>{unavailableReason || error || 'This file can’t be opened here yet. Ask the agent to show its contents or check the path.'}</span>
      {children}
    </span>, document.body)}
  </>
  return target ? createPortal(control, target) : control
}
