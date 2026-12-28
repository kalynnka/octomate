/**
 * Ledger cards — one renderer per LedgerItem kind, markup ported from the
 * design comp. Chat rows carry id "pm-{uid}" (session rules use their own
 * uid) so the timeline can jump to them.
 */
import { Fragment, lazy, memo, Suspense, useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties, type ReactNode } from 'react'
import { flushSync } from 'react-dom'
import { answerText, botLabel } from '@/lib/api/fold'
import type { AgentBlock, AskAnswer, LedgerItem, MessageReply, QueueChip, ToolDetail } from '@/lib/api/types'
import { useAuth } from '@/state/auth'
import { useConsole } from '@/state/console'
import { useNearViewport } from '@/lib/useNearViewport'
import { useNestedSessions } from '@/lib/api/hooks'
import { TextSwap } from '@/components/TextSwap'
import { Brackets } from '@/components/Brackets'
import { Icon } from '@/components/Icon'
import { Disclose, Fold } from '@/components/Fold'
import { Markdown } from '@/components/Markdown'
import { CopyButton } from '@/components/CopyButton'
import { FileReference } from '@/components/FileReference'
import { toolHeader, type TraceGroup } from './trace'
import { traceHeader } from './useChatRows'
import { messageText, messageQuote, type ChatMessage } from './ledger'
import { pathOf } from '@/state/url'
import { ArtifactSkeleton } from '@/features/artifacts/ArtifactSkeleton'
import { CommentNotes } from '@/features/workbench/changes/CommentNotes'
import { mediaTypes } from '@/features/workbench/contents'
import { AttachmentCard } from './AttachmentCard'
import { MessageReferences } from './MessageReferences'
import { StoredAttachment, UnavailableAttachment } from './StoredAttachment'
import { cardKind, display, ellipsis, fieldLabel, label, metaLine, microMeta, microSection, mono, sectionLabel, serif, statusNote } from '@/components/text'

const ArtifactViewer = lazy(() => import('@/features/artifacts/ArtifactViewer').then(module => ({ default: module.ArtifactViewer })))

const ghost3: CSSProperties = { color: 'var(--fg-3)' }

/** Render `code` spans inside prose strings. */
function InlineCode({ text, size = 12.5 }: { text: string; size?: number }) {
  const parts = text.split('`')
  return (
    <>
      {parts.map((p, i) =>
        i % 2 === 1 ? (
          <span
            key={i}
            style={{
              ...mono(size),
              background: 'color-mix(in srgb, var(--color-ink) 5%, transparent)',
              padding: '1px 5px',
            }}
          >
            {p}
          </span>
        ) : (
          <Fragment key={i}>{p}</Fragment>
        ),
      )}
    </>
  )
}

function CapsLabel({ children, style }: { children: ReactNode; style?: CSSProperties }) {
  return <span style={{ ...metaLine, color: 'var(--fg-3)', ...style }}>{typeof children === 'string' || typeof children === 'number' ? <TextSwap>{children}</TextSwap> : children}</span>
}

export function AgentLabel({ label, iconUrl, subagent = false }: { label: string; iconUrl?: string | null; subagent?: boolean }) {
  const [failed, setFailed] = useState<string>()
  const icon = iconUrl && failed !== iconUrl
  return <span className="trk-agent-label" data-agent-label="" style={{ ...metaLine, textTransform: 'none' }}>
    {subagent ? <><Icon name="gitBranch" size={11} />{label}</> : icon ? <><span className="trk-agent-icon" role="img" aria-label={label} title={label} style={{ maskImage: `url(${JSON.stringify(iconUrl)})` }}>
      <img src={iconUrl} alt="" aria-hidden="true" crossOrigin="anonymous" referrerPolicy="no-referrer" onError={() => setFailed(iconUrl)} />
    </span>{label.replace(/\([^()]*\)$/, '')}</> : label}
  </span>
}

function UserChips({ chips, width }: { chips: QueueChip[]; width: string }) {
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 4, width }}>
      {chips.map((c) => (
        <div
          key={c.qid}
          style={{
            display: 'flex',
            alignItems: 'flex-start',
            gap: 8,
            padding: '5px 10px',
            background: 'var(--card-bg)',
            border: '1px solid var(--line-divider)',
            boxShadow: `inset 2px 0 0 ${c.kind === 'cmt' ? 'var(--color-accent)' : 'var(--info)'}`,
          }}
        >
          <span
            style={{
              ...mono(8, 700),
              letterSpacing: '.06em',
              color: c.kind === 'cmt' ? 'var(--color-accent)' : 'var(--info-strong)',
              whiteSpace: 'nowrap',
              paddingTop: 2,
              flexShrink: 0,
            }}
          >
            {c.label}
          </span>
          {c.kind === 'quote' ? (
            <span style={{ flex: 1, minWidth: 0, ...mono(9), lineHeight: 1.55, ...ghost3, ...ellipsis }}>
              {c.body}
            </span>
          ) : (
            <span style={{ flex: 1, minWidth: 0, ...serif(11.5), fontStyle: 'italic', lineHeight: 1.5, color: 'var(--fg-2)' }}>
              {c.body}
            </span>
          )}
        </div>
      ))}
    </div>
  )
}

export function ReplyPreview({ reply }: { reply: MessageReply }) {
  return (
    <blockquote aria-label="Reply to" style={{ margin: '0 0 10px', padding: '4px 10px', borderLeft: '2px solid var(--fg-3)', color: 'var(--fg-2)', ...serif(12), lineHeight: 1.5, whiteSpace: 'normal' }}>
      {reply.who && <div style={{ ...mono(10, 700), marginBottom: 4 }}>{reply.who}</div>}
      <div className="trk-reply-text"><Markdown text={reply.text} /></div>
    </blockquote>
  )
}

function MessageActions({ item }: { item: ChatMessage }) {
  const [near, observe] = useNearViewport('#trk-chatlog')
  const [focused, setFocused] = useState(false)
  const path = useConsole(pathOf)
  const canQuote = useConsole(s => !!s.detail?.sendKey && !s.ntOn && !s.gatewayMode)
  const [menu, setMenu] = useState(false)
  const menuPanel = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    if (!menu) return
    const popup = menuPanel.current!
    const bounds = trigger.current!.getBoundingClientRect()
    popup.showPopover()
    const width = popup.getBoundingClientRect().width
    popup.style.left = `calc(${Math.max(8, Math.min(bounds.left, innerWidth - width - 8))}px / var(--trk-zoom, 1))`
    popup.style.top = `calc(${bounds.bottom + 4}px / var(--trk-zoom, 1))`
    const close = (event: Event) => {
      if (event.type === 'scroll') {
        const current = trigger.current!.getBoundingClientRect()
        if (current.top === bounds.top && current.left === bounds.left) return
      }
      setMenu(false)
    }
    window.addEventListener('scroll', close, true)
    window.addEventListener('resize', close)
    return () => {
      window.removeEventListener('scroll', close, true)
      window.removeEventListener('resize', close)
    }
  }, [menu])
  const trigger = useRef<HTMLButtonElement>(null)
  if (!near && !focused && !menu) return <div ref={observe} className="trk-message-actions" />
  const link = path && item.messageId && path.startsWith('/threads/') && path !== '/threads/new'
    ? new URL(`${path}?message=${encodeURIComponent(item.messageId)}`, window.location.origin).href : null
  return <div ref={observe} className="trk-message-actions" onFocus={() => setFocused(true)} onBlur={event => {
    if (!event.currentTarget.contains(event.relatedTarget)) { setFocused(false); setMenu(false) }
  }} onKeyDown={event => {
    if (menu && event.key === 'Escape') { setMenu(false); trigger.current?.focus() }
  }}>
    <CopyButton text={messageText(item, true)} label="Copy message" className="trk-message-copy" />
    {link && <CopyButton text={link} label="Copy message link" icon="link" className="trk-message-copy" />}
    {link && canQuote && <button type="button" className="trk-copy-button trk-message-copy" ref={trigger}
      title="More message actions" aria-label="More message actions" aria-expanded={menu} onClick={() => setMenu(!menu)}><Icon name="moreHorizontal" size={12} /></button>}
    {menu && <div popover="manual" ref={menuPanel} role="group" aria-label="Message actions" className="lt-menu trk-message-menu" data-open="">
      <button type="button" className="hov-wash trk-quote-action" onClick={() => {
        useConsole.setState({ quote: messageQuote(item) })
        setMenu(false)
        document.querySelector<HTMLTextAreaElement>('.trk-composer-input')?.focus()
      }}>Quote message</button>
    </div>}
  </div>
}

function UserRow({ item, children }: { item: Extract<LedgerItem, { kind: 'user' }>; children?: ReactNode }) {
  const userId = useAuth((s) => s.user?.id)
  const group = useConsole((s) => s.detail?.kind === 'group')
  const incoming = group && (!userId || item.userId !== userId)
  return (
    <div id={`pm-${item.uid}`} className="lt-entry lt-message-entry trk-user-message" data-outgoing={!incoming || undefined}
      style={{ display: 'flex', flexDirection: 'column', alignItems: incoming ? 'flex-start' : 'flex-end', gap: 6 }}>
      <CapsLabel>{item.who} · {item.t}</CapsLabel>
      {item.chips && item.chips.length > 0 && <UserChips chips={item.chips} width="min(440px,72%)" />}
      <MessageReferences annotations={item.annotations} workspace={item.workspace} position="before" />
      <div
        className="trk-user-bubble"
        hidden={!!item.annotations?.references.length && !item.text && !item.annotations.quotes?.length && !item.attachmentIds?.length && !item.reviews?.length && !item.reply}
        style={{
          background: 'var(--card-bg)',
          border: '1px solid var(--line-divider)',
          borderRadius: 16,
          borderBottomLeftRadius: incoming ? 5 : 16,
          borderBottomRightRadius: incoming ? 16 : 5,
          boxShadow: 'var(--shadow-soft)',
          padding: '10px 15px',
          ...serif(13.5),
          color: 'var(--fg-1)',
          maxWidth: '72%',
        }}
      >
        {item.reply && <ReplyPreview reply={item.reply} />}
        {item.attachmentIds?.length ? <div className="trk-message-attachments">{item.attachmentIds.map(id => <StoredAttachment key={id} id={id} />)}</div> : null}
        {item.annotations?.quotes?.length ? <ol className="trk-user-annotations">
          {item.annotations.quotes.map((quote, index) => <li key={quote.id ?? index}>
            <Markdown text={`> ${quote.text.replace(/\r\n?|\n/g, '\n> ')}`} />
            {quote.annotation && <Markdown text={quote.annotation} />}
          </li>)}
        </ol> : null}
        {item.reviews && <CommentNotes notes={item.reviews} />}
        {item.text && <Markdown text={item.text} />}
      </div>
      <MessageReferences annotations={item.annotations} workspace={item.workspace} position="after" />
      {children}
      <MessageActions item={item} />
    </div>
  )
}

function DiffBlock({ uid, index, diff }: { uid: string; index: number; diff: Extract<AgentBlock, { type: 'diff' }>['diff'] }) {
  const key = `diff-${uid}-${index}`
  const open = useConsole((s) => s.open[key] ?? true)
  const { toggleCardOpen } = useConsole((s) => s.actions)
  const toneStyle: Record<string, CSSProperties> = {
    ctx: { color: 'var(--fg-3)' },
    del: { color: 'var(--color-red)', background: 'rgb(163 51 50 / .08)' },
    add: { color: 'var(--color-sage)', background: 'rgb(122 138 91 / .12)' },
  }
  return (
    <div style={{ border: '1px solid var(--line-divider)', margin: '0 0 10px' }}>
      <div
        onClick={() => toggleCardOpen(key, true)}
        style={{
          display: 'flex',
          alignItems: 'center',
          gap: 8,
          padding: '6px 13px',
          background: 'var(--trk-wash-strong)',
          cursor: 'pointer',
        }}
      >
        <Disclose open={open} style={{ ...mono(10), ...ghost3, width: 11 }} />
        <span style={{ ...fieldLabel, color: 'var(--fg-2)' }}>diff</span>
        <span style={{ ...mono(8, 700), letterSpacing: '.14em', ...ghost3 }}>{diff.file}</span>
        <span style={{ flex: 1 }} />
        <span style={{ ...mono(8, 700), letterSpacing: '.1em', color: 'var(--color-sage)' }}>+{diff.adds}</span>
        <span style={{ ...mono(8, 700), letterSpacing: '.1em', color: 'var(--color-red)' }}>−{diff.dels}</span>
      </div>
      <Fold open={open}>
        <pre
          style={{
            margin: 0,
            padding: '12px 14px',
            borderTop: '1px solid var(--line-divider)',
            background: 'var(--trk-wash)',
            ...mono(11.5),
            lineHeight: 1.6,
            whiteSpace: 'pre-wrap',
            color: 'var(--fg-1)',
          }}
        >
          {diff.lines.map((l, i) => (
            <span key={i} style={{ display: 'block', ...toneStyle[l.tone] }}>
              {l.text}
            </span>
          ))}
        </pre>
      </Fold>
    </div>
  )
}

function AgentRow({ item, cardMax, showAgentLabel, children }: { item: Extract<LedgerItem, { kind: 'agent' }>; cardMax: string; showAgentLabel: boolean; children?: ReactNode }) {
  return (
    <div id={`pm-${item.uid}`} className="lt-entry lt-message-entry trk-agent-message" style={{ maxWidth: children ? '100%' : cardMax }}>
      {showAgentLabel && <AgentLabel label={item.label} subagent={!!item.subagentId} />}
      <div style={{ minWidth: 0, ...serif(14.5), lineHeight: 1.75, color: 'var(--fg-1)', textWrap: 'pretty' }}>
        {item.reply && <ReplyPreview reply={item.reply} />}
        {item.blocks.map((b, i) => {
          if (b.type === 'workspace-file')
            return <span key={i} className="trk-message-attachments">
              <FileReference path={b.path} chip />
            </span>
          if (b.type === 'unavailable-file')
            return <div key={i} className="trk-message-attachments"><UnavailableAttachment name={b.name} /></div>
          if (b.type === 'stored-file')
            return <div key={i} className="trk-message-attachments"><StoredAttachment id={b.fileId} /></div>
          if (b.type === 'live-file') {
            const messageId = b.messageId ?? item.messageId
            if (!messageId) return null
            const extension = b.name.split('.').at(-1)?.toLowerCase() ?? ''
            const mediaType = Object.hasOwn(mediaTypes, extension) ? mediaTypes[extension] : 'application/octet-stream'
            return <div key={i} className="trk-message-attachments">
              <AttachmentCard name={b.name} mediaType={mediaType}
                url={`/api/files/messages/${encodeURIComponent(messageId)}/${b.index}/content`} />
            </div>
          }
          if (b.type === 'p')
            return (
              <div key={i} style={{ margin: i === item.blocks.length - 1 ? 0 : '0 0 10px' }}>
                <MessageReferences annotations={b.annotations} workspace={item.workspace} position="before" />
                <Markdown text={b.text} />
                <MessageReferences annotations={b.annotations} workspace={item.workspace} position="after" />
              </div>
            )
          if (b.type === 'ul')
            return (
              <ul key={i} style={{ margin: '0 0 10px', paddingLeft: 20, color: 'var(--fg-2)' }}>
                {b.items.map((li, j) => (
                  <li key={j} style={{ marginBottom: j === b.items.length - 1 ? 0 : 4 }}>
                    <InlineCode text={li} size={12} />
                  </li>
                ))}
              </ul>
            )
          return <DiffBlock key={i} uid={item.uid} index={i} diff={b.diff} />
        })}
      </div>
      {children}
      <MessageActions item={item} />
    </div>
  )
}

function CodeRow({ item, cardMax }: { item: Extract<LedgerItem, { kind: 'code' }>; cardMax: string }) {
  const open = useConsole((s) => s.open[item.uid] ?? false)
  const { toggleCardOpen } = useConsole((s) => s.actions)
  return (
    <div id={`pm-${item.uid}`} style={{ maxWidth: cardMax, border: '1px solid var(--line-divider)' }}>
      <div
        onClick={() => toggleCardOpen(item.uid)}
        style={{
          display: 'flex',
          alignItems: 'center',
          gap: 8,
          padding: '6px 13px',
          background: 'var(--trk-wash-strong)',
          cursor: 'pointer',
        }}
      >
        <Disclose open={open} style={{ ...mono(10), ...ghost3, width: 11 }} />
        <span style={{ ...fieldLabel, color: 'var(--fg-2)' }}>{item.lang}</span>
        <span style={{ flex: 1 }} />
        <span style={{ ...fieldLabel, color: 'var(--fg-3)' }}>{item.lines.length} ln</span>
      </div>
      <Fold open={open}>
        <pre
          style={{
            margin: 0,
            padding: '12px 14px',
            borderTop: '1px solid var(--line-divider)',
            background: 'var(--trk-wash)',
            ...mono(11.5),
            lineHeight: 1.6,
            whiteSpace: 'pre-wrap',
            color: 'var(--fg-1)',
          }}
        >
          {item.lines.map((l, i) => (
            <span key={i} style={{ display: 'block' }}>
              {l}
            </span>
          ))}
        </pre>
      </Fold>
    </div>
  )
}

export function TraceGroupRow({ group, cardMax }: { group: TraceGroup; cardMax: string }) {
  const { key, summary, hasTools, live } = traceHeader(group)
  const open = useConsole(s => s.open[key] ?? group.active)
  // Keep jump targets cheap until the first expansion. After that, preserve
  // the mounted cards through closing animations and subsequent reopens.
  const [visited, setVisited] = useState(open)
  if (open && !visited) setVisited(true)
  const { toggleCardOpen } = useConsole(s => s.actions)
  const viewport = useRef<HTMLDivElement>(null)
  const list = useRef<HTMLDivElement>(null)
  const follow = useRef(true)
  const pinned = useRef({ top: 0, maximum: 0 })
  const [rowCount, setRowCount] = useState(8)
  const [dragHeight, setDragHeight] = useState<number | null>(null)
  const rowHeights = useRef<number[]>([])
  const [rowsHeight, setRowsHeight] = useState<number | null>(null)
  const [revealed, setRevealed] = useState<HTMLElement | null>(null)
  const [revealHeight, setRevealHeight] = useState<number | null>(null)
  const revealedOpen = useConsole(s => revealed !== null && s.open[revealed.id.slice(3)] !== false)
  const drag = useRef<{ pointer: number; y: number; move(y: number): void; finish(): void; cancel(): void } | null>(null)
  useEffect(() => () => drag.current?.cancel(), [])
  useLayoutEffect(() => {
    if (!open) return
    const items = list.current!
    const rows = Array.from(items.querySelectorAll<HTMLElement>(':scope > *'))
    const measure = () => {
      if (!rows.length) return
      const last = rows[rows.length - 1]
      const bottom = last.offsetTop + last.offsetHeight
      rowHeights.current = rows.map((row, index) =>
        bottom - row.offsetTop + (index === 0 ? parseFloat(getComputedStyle(row).marginTop) : 0)).reverse()
      setRowsHeight(rowHeights.current[Math.min(rowCount, rows.length) - 1])
    }
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(items)
    rows.forEach(row => observer.observe(row))
    return () => observer.disconnect()
  }, [open, group.items.length, rowCount])
  useLayoutEffect(() => {
    if (!follow.current || !viewport.current) return
    viewport.current.scrollTop = viewport.current.scrollHeight
    pinned.current = { top: viewport.current.scrollTop, maximum: viewport.current.scrollHeight - viewport.current.clientHeight }
  }, [rowsHeight])
  useLayoutEffect(() => {
    if (!open) drag.current?.cancel()
    if (!open || !revealedOpen) {
      setRevealed(null)
      setRevealHeight(null)
      return
    }
    if (!revealed) return
    const resize = () => {
      const zoom = Number(getComputedStyle(document.documentElement).zoom) || 1
      setRevealHeight(Math.ceil(revealed.getBoundingClientRect().height / zoom))
    }
    resize()
    const observer = new ResizeObserver(resize)
    observer.observe(revealed)
    return () => observer.disconnect()
  }, [open, revealed, revealedOpen])
  useLayoutEffect(() => {
    if (!open) return
    follow.current = true
    const pane = viewport.current!
    const track = () => {
      if (follow.current) pane.scrollTop = pane.scrollHeight
      pinned.current = { top: pane.scrollTop, maximum: pane.scrollHeight - pane.clientHeight }
    }
    const reveal = (event: Event) => {
      if (!(event instanceof CustomEvent) || !(event.detail instanceof HTMLElement)) return
      follow.current = false
      setRevealed(event.detail)
    }
    pane.addEventListener('trace-reveal', reveal)
    track()
    const observer = new ResizeObserver(track)
    observer.observe(list.current!)
    observer.observe(pane)
    return () => {
      observer.disconnect()
      pane.removeEventListener('trace-reveal', reveal)
    }
  }, [open])
  const content = group.items.map(item => visited
    ? <LedgerRow key={item.uid} item={item} cardMax="100%" />
    : <span key={item.uid} id={`pm-${item.uid}`} hidden />)
  const style = { '--trk-trace-max': cardMax,
    '--trk-trace-rows-height': (dragHeight ?? rowsHeight) === null ? undefined : `${dragHeight ?? rowsHeight}px`,
    '--trk-trace-reveal-height': revealHeight === null ? undefined : `${revealHeight}px` } as CSSProperties
  return (
    <details className="trk-trace-group" data-trace-key={key} style={style} open={open}>
      <summary className="trk-trace-summary hov-wash" title={summary} onClick={event => {
        event.preventDefault()
        toggleCardOpen(key, open)
      }}>
        <span className="trk-trace-hover-brackets" aria-hidden="true"><Brackets size={6} /></span>
        <Icon name={hasTools ? 'wrench' : 'sparkle'} />
        <span className="trk-trace-title trk-trace-label" data-running={live ? '' : undefined}>{summary}</span>
        <Disclose />
      </summary>
      <div className="trk-trace-body">
        <div className="trk-trace-viewport trk-quiet-scroll" ref={viewport} onScroll={event => {
          const pane = event.currentTarget
          // Layout can clamp a previous pin before the resize observer follows again.
          const maximum = pane.scrollHeight - pane.clientHeight
          if (follow.current && (Math.abs(pane.scrollTop - pinned.current.top) < 1 || Math.abs(maximum - pinned.current.maximum) > 1)) return
          follow.current = Math.min(maximum, pinned.current.maximum) - pane.scrollTop < 2
        }}>
          <div className="trk-trace-items" ref={list}>{content}</div>
        </div>
        <button type="button" className="trk-trace-resize" data-resizing={dragHeight !== null ? '' : undefined} aria-label="Resize activity group"
          title="Drag to resize · release to snap to rows · ↑↓ one row · double-click for 8 rows"
          onPointerDown={event => {
            if (!event.isPrimary || event.button !== 0) return
            const pane = viewport.current!
            const log = document.getElementById('trk-chatlog')!
            const zoom = Number(getComputedStyle(document.documentElement).zoom) || 1
            let pointerY = event.clientY
            let requestedHeight = pane.clientHeight
            let frame = 0
            let last = performance.now()
            const current = { pointer: event.pointerId, y: event.clientY, move(y: number): void {
              current.y = y
              cancelAnimationFrame(frame)
              resize(performance.now())
            }, finish() {
              const heights = rowHeights.current
              const nearest = heights.reduce((best, value, index) =>
                Math.abs(value - requestedHeight) < Math.abs(heights[best] - requestedHeight) ? index : best, 0)
              follow.current = true
              flushSync(() => { setRowCount(nearest + 1); setDragHeight(null) })
              pane.scrollTop = pane.scrollHeight
              pinned.current = { top: pane.scrollTop, maximum: pane.scrollHeight - pane.clientHeight }
              const overflow = pane.getBoundingClientRect().bottom - log.getBoundingClientRect().bottom + 8
              if (overflow > 0) log.scrollTop += overflow / zoom
              current.cancel()
            }, cancel() {
              cancelAnimationFrame(frame)
              drag.current = null
              setDragHeight(null)
              requestAnimationFrame(() => requestAnimationFrame(() => {
                if (drag.current || log.getAttribute('data-resizing-trace') !== key) return
                log.dispatchEvent(new Event('ledger-jump'))
                log.removeAttribute('data-resizing-trace')
              }))
            } }
            drag.current = current
            log.setAttribute('data-resizing-trace', key)
            log.dispatchEvent(new Event('ledger-jump'))
            follow.current = true
            flushSync(() => { setRevealed(null); setDragHeight(requestedHeight) })
            const resize = (now: number) => {
              if (drag.current !== current) return
              const bounds = log.getBoundingClientRect()
              const heights = rowHeights.current
              const step = Math.min(24, Math.max(0, current.y - bounds.bottom) / zoom * .3) * Math.min(now - last, 32) / (1000 / 60)
              requestedHeight = Math.max(heights[0], Math.min(heights[heights.length - 1],
                requestedHeight + (current.y - pointerY) / zoom + step))
              pointerY = current.y
              follow.current = true
              flushSync(() => setDragHeight(requestedHeight))
              if (drag.current !== current) return
              pane.scrollTop = pane.scrollHeight
              pinned.current = { top: pane.scrollTop, maximum: pane.scrollHeight - pane.clientHeight }
              // Even writing the same scrollTop can move WebKit a pixel per frame at fractional zoom.
              const overflow = pane.getBoundingClientRect().bottom - bounds.bottom + 8
              if (overflow > 0) log.scrollTop += overflow / zoom
              last = now
              frame = requestAnimationFrame(resize)
            }
            frame = requestAnimationFrame(resize)
            event.preventDefault()
            event.currentTarget.setPointerCapture(event.pointerId)
          }}
          onPointerMove={event => {
            if (drag.current?.pointer === event.pointerId) drag.current.move(event.clientY)
          }}
          onLostPointerCapture={() => drag.current?.finish()}
          onDoubleClick={() => { follow.current = true; setRevealed(null); setRowCount(8) }}
          onKeyDown={event => {
            if (event.key !== 'ArrowUp' && event.key !== 'ArrowDown') return
            event.preventDefault()
            follow.current = true
            setRevealed(null)
            setRowCount(Math.max(1, Math.min(group.items.length, rowCount + (event.key === 'ArrowDown' ? 1 : -1))))
          }} />
      </div>
    </details>
  )
}

function ThinkRow({ item, cardMax }: { item: Extract<LedgerItem, { kind: 'think' }>; cardMax: string }) {
  // Native transcripts can record a reasoning block without readable text.
  const recorded = item.text.trim().length > 0
  const autoOpen = item.thinking && recorded
  const open = useConsole((s) => s.open[item.uid] ?? autoOpen)
  const { toggleCardOpen } = useConsole((s) => s.actions)
  const badge = !recorded && !item.thinking ? 'Unavailable' : item.format === 'summary' ? 'Summary' : null
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    if (!item.thinking || item.startedAt === undefined) return
    const timer = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [item.thinking, item.startedAt])
  const duration = item.thinking && item.startedAt !== undefined
    ? `${Math.max(0, Math.round((now - item.startedAt) / 1000))}s`
    : item.dur || '—'
  return (
    <div
      id={`pm-${item.uid}`}
      className="trk-trace-row"
      data-expanded={open ? '' : undefined}
      style={{ '--trk-trace-max': cardMax } as CSSProperties}
    >
      {open && <Brackets />}
      <button type="button" className="trk-thinking-toggle hov-wash" aria-expanded={open} onClick={() => toggleCardOpen(item.uid, autoOpen)}>
        {!open && <span className="trk-trace-hover-brackets" aria-hidden="true"><Brackets size={6} /></span>}
        <Icon name="sparkle" style={{ color: 'var(--fg-2)' }} />
        <span className="trk-trace-label" data-running={item.thinking ? '' : undefined} style={{ font: 'var(--meta)' }}>Thinking{badge && <> <span className="trk-thinking-format" title={badge === 'Summary' ? 'A summary of reasoning provided by the harness' : 'No readable reasoning text or summary was supplied'}><TextSwap>{`(${badge.toLowerCase()})`}</TextSwap></span></>}</span>
        <Disclose open={open} />
        <span style={{ flex: 1 }} />
        <span className="trk-tool-status" style={{ color: 'var(--fg-3)' }} title={duration === '—' ? 'Thinking duration was not recorded' : item.thinking ? 'Thinking in progress' : 'Observed reasoning stream duration'}><span aria-hidden="true" style={{ width: 5, height: 5, borderRadius: 'var(--radius-dot)', background: 'currentColor' }} /><TextSwap>{duration}</TextSwap></span>
      </button>
      <Fold open={open}>
        <div inert={!open} style={{ borderTop: '1px solid var(--line-divider)', padding: '6px 10px' }}>
          <div className="trk-thinking-content" data-summary={item.format === 'summary' ? '' : undefined} style={{ ...serif(12), lineHeight: 1.5, color: recorded ? 'var(--fg-2)' : 'var(--fg-1)' }}>
            {recorded ? <Markdown text={item.text} cursor={item.thinking} /> : <p style={{ margin: 0, fontStyle: 'italic' }}>
              This transcript records a reasoning block but contains no readable reasoning text or summary.
            </p>}
          </div>
        </div>
      </Fold>
    </div>
  )
}

function PlanRow({ item, cardMax, i }: { item: Extract<LedgerItem, { kind: 'plan' }>; cardMax: string; i?: number }) {
  const open = useConsole((s) => s.open[item.uid] ?? true)
  const { toggleCardOpen } = useConsole((s) => s.actions)
  const activeIdx = item.steps.findIndex((s) => s.status === 'active')
  const counter = `${String(activeIdx + 1).padStart(2, '0')} / ${String(item.steps.length).padStart(2, '0')}`
  return (
    <div
      id={`pm-${item.uid}`}
      className="lt-entry"
      style={{ '--i': i ?? 0, maxWidth: cardMax, border: '1px solid var(--line-divider)', background: 'var(--card-bg)' } as CSSProperties}
    >
      <div onClick={() => toggleCardOpen(item.uid, true)} style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '10px 13px', cursor: 'pointer' }}>
        <Disclose open={open} style={{ ...mono(11), ...ghost3, width: 12 }} />
        <Icon name="listChecks" style={{ color: 'var(--fg-1)' }} />
        <span style={{ ...cardKind, color: 'var(--fg-1)' }}>Plan</span>
        <span style={{ flex: 1 }} />
        <TextSwap style={{ ...metaLine, color: 'var(--fg-3)' }}>{counter}</TextSwap>
      </div>
      <Fold open={open}>
        <div style={{ borderTop: '1px solid var(--line-divider)', padding: '8px 13px' }}>
          {item.steps.map((s, idx) => (
            <div
              key={s.n}
              style={{
                display: 'flex',
                alignItems: 'center',
                gap: 12,
                padding: '8px 2px',
                borderBottom: idx === item.steps.length - 1 ? 'none' : '1px solid var(--line-color)',
              }}
            >
              <span style={{ width: 18, display: 'flex', justifyContent: 'center' }}>
                {s.status === 'done' && <Icon name="check" size={15} style={{ color: 'var(--color-sage)' }} />}
                {s.status === 'active' && (
                  <span style={{ width: 7, height: 7, borderRadius: 9999, background: 'var(--color-accent)', animation: 'trkPulse 1.2s infinite' }} />
                )}
                {s.status === 'idle' && <Icon name="circleDot" size={13} style={{ color: 'var(--fg-3)' }} />}
              </span>
              <span style={{ ...mono(9, 700), letterSpacing: '.1em', color: s.status === 'idle' ? 'var(--fg-3)' : 'var(--fg-2)' }}>{s.n}</span>
              <span
                style={{
                  ...serif(14),
                  flex: 1,
                  color: s.status === 'done' ? 'var(--fg-3)' : 'var(--fg-1)',
                  ...(s.status === 'done'
                    ? { textDecorationLine: 'line-through', textDecorationColor: 'var(--fg-2)', textDecorationThickness: '2px' }
                    : {}),
                }}
              >
                {s.text}
              </span>
              <span
                style={{
                  ...statusNote,
                  color:
                    s.status === 'done' ? 'var(--color-sage)' : s.status === 'active' ? 'var(--color-accent)' : 'var(--fg-3)',
                }}
              >
                ● {s.status === 'done' ? 'Done' : s.status === 'active' ? 'Active' : 'Idle'}
              </span>
            </div>
          ))}
        </div>
      </Fold>
    </div>
  )
}

function ToolPayload({ text, active }: { text: string; active: boolean }) {
  const root = useRef<HTMLPreElement>(null)
  const payload = useMemo(() => {
    try {
      const value: unknown = JSON.parse(text)
      if (value !== null && typeof value === 'object') return { text: JSON.stringify(value, null, 2), language: 'json' }
    } catch { /* Tool text may be plain output or an incomplete JSON fragment. */ }
    const diff = /^(?:diff --git |--- [^\n]*\r?\n\+\+\+ )/.test(text)
    return { text, language: diff ? 'diff' : undefined }
  }, [text])
  useEffect(() => {
    if (!active || !payload.language) return
    let cancelled = false
    const block = root.current!
    void import('@/components/highlight').then(({ highlightCode }) => {
      if (!cancelled) highlightCode(block)
    })
    return () => { cancelled = true }
  }, [active, payload])
  return <pre ref={root} className="trk-md trk-tool-payload" data-language={payload.language} tabIndex={payload.language === 'diff' ? 0 : undefined} role={payload.language === 'diff' ? 'region' : undefined} aria-label={payload.language === 'diff' ? 'Tool diff' : undefined}><code>{payload.text}</code></pre>
}

function ToolDetailView({ detail, open }: { detail: ToolDetail; open: boolean }) {
  const heading = (t: string) => <span style={{ ...statusNote, color: 'var(--fg-3)' }}>{t}</span>
  if (detail.type === 'plain') {
    return (
      <>
        <div style={{ borderTop: '1px solid var(--line-divider)', padding: '10px 14px' }}>
          {heading('Arguments')}
          <ToolPayload text={detail.args} active={open} />
        </div>
        {detail.res && (
          <div style={{ borderTop: '1px solid var(--line-divider)', padding: '10px 14px', color: 'var(--fg-2)' }}>
            {heading('Result')}
            <ToolPayload text={detail.res} active={open} />
          </div>
        )}
      </>
    )
  }
  if (detail.type === 'kv') {
    return (
      <div style={{ borderTop: '1px solid var(--line-divider)', padding: '10px 14px 11px' }}>
        {heading(detail.heading)}
        <div
          style={{
            display: 'grid',
            gridTemplateColumns: 'max-content 1fr',
            gap: '3px 16px',
            marginTop: 7,
            padding: '8px 11px',
            background: 'var(--surface-sunken)',
            border: '1px solid var(--line-color)',
          }}
        >
          {detail.rows.map(([k, v]) => (
            <Fragment key={k}>
              <span style={{ ...sectionLabel, color: 'var(--fg-3)', paddingTop: 3 }}>{k}</span>
              <span style={{ ...mono(11.5), color: 'var(--fg-1)' }}>{v}</span>
            </Fragment>
          ))}
        </div>
      </div>
    )
  }
  if (detail.type === 'checks') {
    return (
      <>
        <div style={{ borderTop: '1px solid var(--line-divider)', padding: '10px 14px 11px' }}>
          {heading('Arguments')}
          <div
            style={{
              display: 'grid',
              gridTemplateColumns: 'max-content 1fr',
              gap: '3px 16px',
              marginTop: 7,
              padding: '8px 11px',
              background: 'var(--surface-sunken)',
              border: '1px solid var(--line-color)',
            }}
          >
            <span style={{ ...sectionLabel, color: 'var(--fg-3)', paddingTop: 3 }}>repo</span>
            <span style={{ ...mono(11.5), color: 'var(--fg-1)' }}>"maple/staging"</span>
            <span style={{ ...sectionLabel, color: 'var(--fg-3)', paddingTop: 3 }}>ref</span>
            <span style={{ ...mono(11.5), color: 'var(--fg-1)' }}>"deploy/482"</span>
          </div>
        </div>
        <div style={{ padding: '0 14px 12px' }}>
          <div style={{ display: 'flex', justifyContent: 'space-between' }}>
            {heading('Result')}
            {heading(detail.summary)}
          </div>
          <div style={{ marginTop: 7, border: '1px solid var(--line-color)' }}>
            {detail.rows.map((r, i) => (
              <div
                key={r.n}
                style={{
                  display: 'flex',
                  alignItems: 'baseline',
                  gap: 10,
                  padding: '5px 10px',
                  borderBottom: i === detail.rows.length - 1 ? 'none' : '1px solid var(--line-color)',
                }}
              >
                <span style={{ ...mono(8), ...ghost3 }}>{r.n}</span>
                <span style={{ flex: 1, ...mono(11), color: 'var(--fg-1)' }}>
                  {r.name}
                  {r.note && <span style={ghost3}> {r.note}</span>}
                </span>
                <span style={{ ...mono(8, 700), letterSpacing: '.14em', color: r.verdict === 'PASS' ? 'var(--color-sage)' : 'var(--color-red)' }}>
                  {r.verdict}
                </span>
                <span style={{ ...mono(10), ...ghost3 }}>{r.dur}</span>
              </div>
            ))}
          </div>
        </div>
      </>
    )
  }
  if (detail.type === 'log') {
    return (
      <div style={{ borderTop: '1px solid var(--line-divider)', padding: '10px 14px' }}>
        <div style={{ display: 'flex', justifyContent: 'space-between' }}>
          {heading(detail.heading)}
          {heading(detail.note)}
        </div>
        <pre
          style={{
            margin: '6px 0 0',
            padding: '8px 11px',
            background: 'var(--surface-sunken)',
            border: '1px solid var(--line-color)',
            ...mono(11),
            lineHeight: 1.65,
            color: 'var(--fg-2)',
            whiteSpace: 'pre-wrap',
          }}
        >
          {detail.pre.map((seg, i) => (
            <span
              key={i}
              style={{
                display: 'block',
                ...(seg.tone === 'error' ? { color: 'var(--color-red)', background: 'rgb(163 51 50 / .08)' } : {}),
              }}
            >
              {seg.tone === 'error' ? seg.text : <InlineCode text={seg.text} size={11} />}
            </span>
          ))}
        </pre>
        {detail.spill && (
          <div style={{ marginTop: 9, padding: '8px 10px', border: '1px solid var(--color-gold)', display: 'flex', alignItems: 'center', gap: 10 }}>
            <span style={{ ...sectionLabel, color: 'var(--color-gold)' }}>{detail.spill.label}</span>
            <span style={{ ...mono(10.5), color: 'var(--fg-2)' }}>{detail.spill.text}</span>
          </div>
        )}
      </div>
    )
  }
  // summon
  return (
    <div style={{ borderTop: '1px solid var(--line-divider)', padding: '10px 14px 12px' }}>
      <div
        style={{
          display: 'grid',
          gridTemplateColumns: 'max-content 1fr',
          gap: '4px 16px',
          padding: '9px 11px',
          background: 'color-mix(in srgb, var(--color-terra) 6%, transparent)',
          border: '1px solid color-mix(in srgb, var(--color-terra) 35%, transparent)',
        }}
      >
        {detail.rows.map(([k, v]) => (
          <Fragment key={k}>
            <span style={{ ...sectionLabel, color: 'var(--color-terra)', paddingTop: 3 }}>{k}</span>
            <span style={{ ...mono(11.5), color: 'var(--fg-1)' }}>{v}</span>
          </Fragment>
        ))}
      </div>
    </div>
  )
}

function ToolRow({ item, cardMax }: { item: Extract<LedgerItem, { kind: 'tool' }>; cardMax: string }) {
  const open = useConsole((s) => s.open[item.uid] ?? item.defaultOpen ?? false)
  const { toggleCardOpen } = useConsole((s) => s.actions)
  const { title: brief, icon, status, color } = toolHeader(item)
  return (
    <div
      id={`pm-${item.uid}`}
      className="trk-trace-row"
      data-expanded={open ? '' : undefined}
      data-failed={status === 'failed' ? '' : undefined}
      style={{ '--trk-trace-max': cardMax } as CSSProperties}
    >
      {open && <Brackets />}
      <button
        type="button"
        className="trk-tool-toggle hov-wash"
        aria-expanded={open}
        onClick={() => toggleCardOpen(item.uid, item.defaultOpen ?? false)}
      >
        {!open && <span className="trk-trace-hover-brackets" aria-hidden="true"><Brackets size={6} /></span>}
        <Icon name={icon} />
        {!item.action && <span style={{ font: 'var(--meta)' }}>Tool</span>}
        <span className="trk-tool-name" title={item.action ? `${item.name}\n${brief}` : item.name} style={mono(11)}><span className="trk-trace-label" data-running={status === 'run' ? '' : undefined}>{brief}</span></span>
        <Disclose open={open} />
        <span style={{ flex: 1 }} />
        {item.badge && item.badge.label !== 'failed' && (
          <span className="trk-badge"
            style={{
              ...sectionLabel,
              color: item.badge.tone === 'gold' ? 'var(--color-gold)' : 'var(--color-terra)',
              border: `1px solid ${item.badge.tone === 'gold' ? 'var(--color-gold)' : 'var(--color-terra)'}`,
              padding: '2px 6px',
            }}
          >
            {item.badge.label}
          </span>
        )}
        {item.dur && <TextSwap style={{ ...mono(8), ...ghost3 }}>{item.dur}</TextSwap>}
        <span className="trk-tool-status" style={{ color }}>
          <span style={{ width: 5, height: 5, borderRadius: 'var(--radius-dot)', background: color }} />
          <TextSwap>{status}</TextSwap>
        </span>
      </button>
      <Fold open={open}>
        <div inert={!open}>
          <ToolDetailView detail={item.detail} open={open} />
        </div>
      </Fold>
    </div>
  )
}

function FileRow({ item, cardMax }: { item: Extract<LedgerItem, { kind: 'file' }> ; cardMax: string }) {
  const pvOpen = useConsole((s) => s.pvOpen)
  const activeFile = useConsole((s) => s.activeFile)
  const hasDocs = useConsole((s) => !!(s.docs ?? s.detail?.docs))
  const { openFile } = useConsole((s) => s.actions)
  const isOpen = pvOpen && activeFile === item.name
  return (
    <div
      id={`pm-${item.uid}`}
      onClick={() => hasDocs && openFile(item.name)}
      className="lt-fade-in hov-shadow"
      style={{
        maxWidth: cardMax,
        position: 'relative',
        background: 'var(--card-bg)',
        border: `1px solid ${isOpen ? 'var(--color-accent)' : 'var(--line-divider)'}`,
        cursor: hasDocs ? 'pointer' : 'default',
      }}
    >
      <Brackets />
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '10px 14px' }}>
        <Icon name="file" size={15} style={{ color: 'var(--color-accent)', flexShrink: 0 }} />
        <span style={{ ...mono(11.5, 700), color: 'var(--color-accent)', ...ellipsis, minWidth: 0 }}>{item.name}</span>
        <span className="trk-badge" style={{ ...mono(7, 700), letterSpacing: '.1em', color: 'var(--fg-2)', border: '1px solid var(--line-divider)', padding: '1px 5px', flexShrink: 0 }}>
          {item.rev}
        </span>
        <span style={{ flex: 1 }} />
        {isOpen ? (
          <span style={{ ...microMeta, color: 'var(--color-accent)', flexShrink: 0 }}>● open</span>
        ) : (
          <span style={{ ...mono(9, 700), color: 'var(--color-accent)', flexShrink: 0 }}>open →</span>
        )}
      </div>
      <div style={{ padding: '0 14px 9px', ...mono(8.5), ...ghost3 }}>{item.note}</div>
    </div>
  )
}

/** A compact task row linking to the child conversation. */
function SubRow({ item, cardMax }: { item: Extract<LedgerItem, { kind: 'sub' }>; cardMax: string }) {
  const threadId = useConsole(s => s.selThreadId)
  const channel = useConsole(s => s.selChannel)
  const { selectThread } = useConsole(s => s.actions)
  const status = item.status ?? 'completed'
  const sessions = useNestedSessions(threadId, Boolean(threadId))
  const child = sessions.data?.find(session => session.invocationId === item.invocationId || session.callId === item.invocationId)
  const [opening, setOpening] = useState(false)
  const [error, setError] = useState<string>()
  const title = item.brief || child?.title || `${item.route} task`
  const color = { running: 'var(--color-teal)', completed: 'var(--color-sage)', failed: 'var(--color-red)', cancelled: 'var(--fg-3)' }[status]
  const openThread = async () => {
    setOpening(true)
    setError(undefined)
    try {
      const target = child ?? (await sessions.refetch()).data?.find(session => session.subagent_id === item.invocationId)
      if (!target) throw new Error('This subagent’s thread is not available yet.')
      await selectThread(channel, threadId, 'down', target.id)
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : String(failure))
    } finally {
      setOpening(false)
    }
  }
  return (
    <article id={`pm-${item.uid}`} className="trk-trace-row trk-subagent-card"
      style={{ '--trk-trace-max': cardMax, '--trk-subagent-status': color } as CSSProperties}>
      <button type="button" className="trk-tool-toggle trk-subagent-toggle hov-wash" aria-label={`Open thread: ${title}`}
        title={opening ? 'Opening conversation…' : 'Open subagent conversation'} disabled={opening} aria-busy={opening}
        onClick={() => void openThread()}>
        <span className="trk-trace-hover-brackets" aria-hidden="true"><Brackets size={6} /></span>
        <Icon name="gitBranch" size={13} />
        <span className="trk-subagent-title" title={title}>{title}</span>
        <span className="trk-subagent-meta">
          <span className="trk-subagent-agent" title={item.route}>{item.route}</span>
          <span className="trk-subagent-id">{item.id}</span>
          <span className="trk-subagent-status"><i aria-hidden="true" /><TextSwap>{status}</TextSwap></span>
        </span>
      </button>
      {error && <p className="trk-subagent-error" role="alert">{error}</p>}
    </article>
  )
}

function RequestRow({ item, cardMax, i, preview, children }: {
  item: Extract<LedgerItem, { kind: 'approval' | 'ask' }>
  cardMax: string
  i?: number
  preview?: string
  children: ReactNode
}) {
  const [expanded, setExpanded] = useState(false)
  const operator = useAuth((s) => s.user?.username ?? 'operator')
  const row = useRef<HTMLDivElement>(null)
  const pendingHeight = useRef(0)
  const settled = item.kind === 'approval' ? item.state !== 'waiting' : item.state === 'answered'

  useLayoutEffect(() => {
    const el = row.current!
    if (!settled) {
      const observer = new ResizeObserver(() => { pendingHeight.current = el.offsetHeight })
      observer.observe(el)
      return () => observer.disconnect()
    }
    const from = pendingHeight.current
    pendingHeight.current = 0
    if (!from || matchMedia('(prefers-reduced-motion: reduce)').matches) return
    const style = getComputedStyle(el)
    const timing = { duration: parseFloat(style.getPropertyValue('--motion-base')), easing: style.getPropertyValue('--ease-out').trim() }
    el.animate([{ minHeight: `${from}px` }, { minHeight: `${el.offsetHeight}px` }], timing)
    el.querySelector('button')!.animate([{ opacity: 0, transform: 'translateY(4px)' }, { opacity: 1, transform: 'none' }], timing)
  }, [settled])

  const name = item.kind === 'approval' ? item.tool : expanded ? item.title : item.questions[0].body
  const native = item.kind === 'ask' && item.nativeAgent
  return (
    <div ref={row} id={`pm-${item.uid}`} className={`trk-trace-row trk-request${settled ? '' : ' lt-entry'}`}
      data-state={item.state} data-expanded={settled && expanded ? '' : undefined}
      style={{ '--i': i ?? 0, '--trk-trace-max': cardMax } as CSSProperties}>
      {!settled ? children : <>
        {expanded && <Brackets />}
        <button type="button" className="trk-tool-toggle hov-wash" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
          {!expanded && <span className="trk-trace-hover-brackets" aria-hidden="true"><Brackets size={6} /></span>}
          <Icon name={item.state === 'closed' ? 'circleDot' : item.state === 'dismissed' ? 'close' : 'check'} />
          <span className="trk-tool-name" title={name}>{name}</span>
          <Disclose open={expanded} />
          <span className="trk-request-preview">{!expanded && preview}</span>
          {!expanded && item.kind === 'ask' && item.questions.length > 1 && <span>+{item.questions.length - 1}</span>}
          <span className="trk-request-meta">
            <strong>{item.state === 'closed' ? 'Request closed' : item.state}</strong>
            {item.state !== 'closed' && <span className="trk-request-by">{native ? `in ${native}` : `by ${operator}`}</span>}
            {item.resolvedT && <time>{item.resolvedT}</time>}
          </span>
        </button>
        <Fold open={expanded}>
          <div className="trk-request-details" inert={!expanded}>{children}</div>
        </Fold>
      </>}
    </div>
  )
}

function ApprovalRow({ item, cardMax, i }: { item: Extract<LedgerItem, { kind: 'approval' }>; cardMax: string; i?: number }) {
  const { resolveApproval } = useConsole((s) => s.actions)
  const archived = useConsole(s => s.detail?.reads?.thread.status === 'archived')
  // The thread is private to the signed-in account, so its feelers wait on —
  // and were answered by — nobody else.
  const operator = useAuth((s) => s.user?.username ?? 'operator')
  if (item.state !== 'waiting') {
    const fields = Object.entries(item.args).map(([key, value]) => ({
      key, text: typeof value === 'string' && value.trim() ? value : JSON.stringify(value, null, 2),
    }))
    const primary = fields.find(field => field.key === 'command' || field.key === 'cmd')
      ?? fields.find(field => field.key === 'path' || field.key === 'file_path') ?? fields[0]
    const title = item.title.toLowerCase() !== 'permission required' && item.title !== item.tool ? item.title : ''
    const preview = primary?.key === 'path' && primary.text === '.' ? 'Current directory' : primary?.text || title || item.desc
    return (
      <RequestRow item={item} cardMax={cardMax} preview={preview}>
        {(title || item.desc) && <div style={serif(12.5)}>
          {title && <strong>{title}</strong>}{title && item.desc && ' — '}{item.desc}
        </div>}
        {fields.length === 0 ? 'No arguments' : <dl>
          {fields.map(({ key, text }) => <Fragment key={key}>
            <dt>{key}</dt>
            <dd><code>{text}</code></dd>
          </Fragment>)}
        </dl>}
      </RequestRow>
    )
  }
  return (
    <RequestRow item={item} cardMax={cardMax} i={i}>
      <div style={{ padding: '11px 15px 11px 16px' }}>
        <div style={{ display: 'flex', alignItems: 'baseline', justifyContent: 'space-between', flexWrap: 'wrap', gap: 6 }}>
          <span style={{ ...cardKind, color: 'var(--color-gold)' }}>{item.title}</span>
          <span style={{ ...microMeta, color: 'var(--fg-3)' }}>Waiting on {operator}</span>
        </div>
        <h3 style={{ ...mono(16, 600), color: 'var(--fg-1)', margin: '6px 0', lineHeight: 1.35, display: 'flex', alignItems: 'baseline', gap: 7 }}>
          <Icon name="wrench" size={14} style={{ flexShrink: 0 }} />
          {item.tool}
        </h3>
        {item.desc && <p style={{ margin: '6px 0', ...serif(12.5), lineHeight: 1.65, color: 'var(--fg-1)' }}>{item.desc}</p>}
        <div style={{ color: 'var(--fg-2)' }}>
          <span style={{ ...label(9, '.12em'), marginRight: 8 }}>Arguments</span>
          <code style={{ ...mono(12), whiteSpace: 'pre-wrap' }}>{JSON.stringify(item.args)}</code>
        </div>
        {!archived && <div data-approval-actions={item.batchId} style={{ display: 'flex', alignItems: 'center', gap: 7, marginTop: 10, flexWrap: 'wrap' }}>
          <span
            onClick={() => resolveApproval(item.uid, 'approved')}
            className="trk-action hov-panel"
            style={{ ...label(8.5, '.12em'), color: 'var(--trk-on-fill)', background: 'var(--color-accent)', padding: '4px 10px', cursor: 'pointer' }}
          >
            Approve
          </span>
          <span
            onClick={() => resolveApproval(item.uid, 'dismissed')}
            className="trk-action hov-panel-full"
            style={{ ...label(8.5, '.12em'), color: 'var(--fg-1)', border: '1px solid var(--line-divider)', padding: '3px 9px', cursor: 'pointer' }}
          >
            Dismiss
          </span>
        </div>}
      </div>
    </RequestRow>
  )
}

// Ask bodies clamp to roughly two prose lines; anything under that renders
// whole, with no fade and no "show all".
const ASK_BODY_CLAMP = 46

function AskRow({ item, cardMax, i }: { item: Extract<LedgerItem, { kind: 'ask' }>; cardMax: string; i?: number }) {
  const { answerAsk } = useConsole((s) => s.actions)
  const archived = useConsole(s => s.detail?.reads?.thread.status === 'archived')
  const single = item.questions.length === 1
  // A lone single-choice question answers on its first pick; anything else is submitted.
  const immediate = single && !item.questions[0].multiSelect
  // One question at a time: a batch pages through its questions.
  const [page, setPage] = useState(0)
  const q = item.questions[page]
  const bodyRef = useRef<HTMLDivElement>(null)
  const [bodyLong, setBodyLong] = useState(false)
  const [bodyMore, setBodyMore] = useState(false)
  useLayoutEffect(() => {
    const el = bodyRef.current
    if (el) setBodyLong(el.scrollHeight > ASK_BODY_CLAMP + 4)
  }, [q.body])
  const [otherOpen, setOtherOpen] = useState(false)
  const [otherText, setOtherText] = useState<string[]>(() => item.questions.map(q => typeof q.answer === 'string' ? q.answer : ''))
  const [picked, setPicked] = useState<(AskAnswer | undefined)[]>(() => item.questions.map(q => q.answer))
  const [previousQuestions, setPreviousQuestions] = useState(item.questions)
  const operator = useAuth((s) => s.user?.username ?? 'operator')
  if (previousQuestions !== item.questions) {
    setPreviousQuestions(item.questions)
    setPicked(item.questions.map(q => q.answer))
    setOtherText(item.questions.map(q => typeof q.answer === 'string' ? q.answer : ''))
    const invalid = item.questions.findIndex(q => q.error)
    if (invalid >= 0) setPage(invalid)
  }

  if (item.state === 'closed') {
    return <div className="lt-entry" style={{ maxWidth: cardMax, ...microMeta }}>Request closed · {item.title}</div>
  }

  if (archived || item.nativeCallId || item.state === 'answered') {
    const answered = item.state === 'answered'
    const first = item.questions[0].answer
    return (
      <RequestRow item={item} cardMax={cardMax} i={i} preview={first === undefined ? '' : answerText(first) || 'Skipped'}>
        <div style={answered ? undefined : { padding: '11px 16px' }}>
          {!answered && <div style={{ ...cardKind, color: 'var(--fg-1)' }}>{item.title}{item.nativeAgent && ` · ${item.nativeAgent}`}</div>}
          {item.questions.map((question, index) => (
            <div key={index} style={{ marginTop: answered && index === 0 ? 0 : 8, whiteSpace: 'pre-wrap' }}>
              <p style={{ margin: 0, ...serif(13), lineHeight: 1.7, color: 'var(--fg-1)' }}>{question.body}</p>
              {(archived || item.nativeCallId) && question.options.length > 0 && (
                <ul style={{ margin: '5px 0', paddingLeft: 20, ...serif(12.5), color: 'var(--fg-2)' }}>
                  {question.options.map((option, optionIndex) => <li key={optionIndex}>{option.label}{option.desc && ` — ${option.desc}`}</li>)}
                </ul>
              )}
              {question.answer !== undefined && <p style={{ margin: '2px 0 0', ...serif(13), color: 'var(--color-sage)' }}>
                {item.nativeCallId ? `Answer: ${answerText(question.answer) || 'Skipped'}` : `“${answerText(question.answer)}”`}
              </p>}
            </div>
          ))}
          {!answered && <div style={{ marginTop: 8, ...microMeta, color: 'var(--fg-3)' }}>{item.state === 'failed' ? `Not answered: ${item.meta}` : item.meta}</div>}
          {answered && item.via && <div style={{ marginTop: 8, ...microMeta, color: 'var(--fg-3)' }}>{item.via}</div>}
        </div>
      </RequestRow>
    )
  }

  const turn = (to: number) => {
    setPage(to)
    setOtherOpen(false)
    setBodyMore(false)
  }
  const setAnswer = (answer: AskAnswer | undefined) =>
    setPicked((current) => {
      const next = [...current]
      next[page] = answer
      return next
    })
  // A pick answers this question and moves on; the batch is sent together, once.
  const pick = (answer: string, via: string) => {
    if (immediate) {
      answerAsk(item.uid, [answer], via)
      return
    }
    setAnswer(answer)
    if (page < item.questions.length - 1) turn(page + 1)
    else setOtherOpen(false)
  }
  // A multi-select question's picks, in the order its options are listed.
  const toggle = (option: string) => {
    const current = picked[page]
    const on = Array.isArray(current) ? current : []
    const picks = q.options
      .map((o) => o.label)
      .filter((l) => (l === option ? !on.includes(l) : on.includes(l)))
    setAnswer(picks.length ? picks : undefined)
    setOtherOpen(false)
  }
  const answeredCount = item.questions.filter((_, qi) => picked[qi] !== undefined).length
  const submit = () => {
    answerAsk(item.uid, item.questions.map((_, qi) => picked[qi] ?? ''), single ? 'picked several options' : `answered ${item.questions.length} questions`)
  }
  const sendOther = () => {
    const t = (otherText[page] ?? '').trim()
    pick(t, `free-text answer · ${t.length} chars`)
  }
  const answer = picked[page]
  // A typed answer is marked on the "Other" row, as a pick is on its option.
  const typed = typeof answer === 'string' && !q.options.some((o) => o.label === answer)
  const navLink = (enabled: boolean): CSSProperties => ({
    ...label(8.5, '.12em'), color: enabled ? 'var(--fg-2)' : 'var(--fg-3)', cursor: enabled ? 'pointer' : 'default', opacity: enabled ? 1 : 0.45, whiteSpace: 'nowrap',
  })

  return (
    <RequestRow item={item} cardMax={cardMax} i={i}>
      <div style={{ paddingTop: 12 }}>
        <div style={{ padding: '0 15px 0 16px' }}>
          <div style={{ display: 'flex', alignItems: 'flex-start', gap: 10, flexWrap: 'wrap' }}>
            <div style={{ ...display(16, 600), lineHeight: 1.2, letterSpacing: '-.01em', textTransform: 'uppercase', color: 'var(--fg-1)' }}>{item.title}</div>
            <span style={{ flex: 1 }} />
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, marginTop: 2, ...sectionLabel, color: 'var(--color-gold)', whiteSpace: 'nowrap' }}>
              <i style={{ width: 6, height: 6, borderRadius: 9999, background: 'var(--color-gold)', animation: 'trkPulse 1.2s infinite' }} />
              {item.tool} · waiting · {operator}
            </span>
          </div>
        </div>
        {/* The current question, apart from the card's title when the batch has several. */}
        <div
          style={single
            ? { padding: '0 15px 0 16px' }
            : { marginTop: 10, padding: '9px 15px 0 16px', borderTop: '1px solid var(--line-divider)' }}
        >
          <div style={{ display: 'flex', alignItems: 'baseline', gap: 10, marginTop: single ? 6 : 0 }}>
            {!single && <span style={{ ...mono(8, 700), color: 'var(--fg-3)', flexShrink: 0 }}>{page + 1}/{item.questions.length}</span>}
            <div
              ref={bodyRef}
              style={{ flex: 1, minWidth: 0, position: 'relative', overflow: 'hidden', maxHeight: bodyMore || !bodyLong ? 'none' : ASK_BODY_CLAMP }}
            >
              <p style={{ margin: 0, ...serif(13), lineHeight: 1.7, color: single ? 'var(--fg-2)' : 'var(--fg-1)' }}>{q.body}</p>
              {q.error && <p role="alert" style={{ margin: '6px 0 0', color: 'var(--color-gold)' }}>{q.error}</p>}
              {bodyLong && !bodyMore && (
                <span style={{ position: 'absolute', left: 0, right: 0, bottom: 0, height: 20, background: 'linear-gradient(transparent, var(--card-bg))', pointerEvents: 'none' }} />
              )}
            </div>
          </div>
          {bodyLong && (
            <div style={{ display: 'flex', marginTop: 2 }}>
              <span style={{ flex: 1 }} />
              <span onClick={() => setBodyMore((v) => !v)} className="hov-accent" style={{ ...label(8, '.14em'), color: 'var(--fg-3)', cursor: 'pointer' }}>
                {bodyMore ? '▾ show less' : '▸ show all'}
              </span>
            </div>
          )}
        </div>
        <div style={{ marginTop: 9, borderTop: '1px solid var(--line-divider)' }}>
          {q.options.map((o, idx) => {
            const chosen = Array.isArray(answer) ? answer.includes(o.label) : answer === o.label
            return (
              <div
                key={o.label}
                aria-pressed={chosen}
                // One click: a single-select option is the answer, a multi-select one toggles.
                onClick={() => (q.multiSelect ? toggle(o.label) : pick(o.label, `picked option ${idx + 1}`))}
                className="hov-wash"
                style={{ borderBottom: '1px solid var(--line-divider)', cursor: 'pointer' }}
              >
                <div style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '8px 15px 8px 16px' }}>
                  <span className="trk-badge" style={{ ...mono(8, 700), color: chosen ? 'var(--color-accent)' : 'var(--fg-2)', border: `1px solid ${chosen ? 'var(--color-accent)' : 'var(--line-divider)'}`, padding: '1px 5px', flexShrink: 0 }}>{q.multiSelect && chosen ? '✓' : idx + 1}</span>
                  <span style={{ fontSize: 12.5, color: 'var(--fg-1)' }}>{o.label}</span>
                  <span style={{ flex: 1, minWidth: 0, ...mono(8), ...ghost3, ...ellipsis }}>{o.sum}</span>
                </div>
              </div>
            )
          })}
          <div style={{ borderBottom: '1px solid var(--line-divider)' }}>
            <div
              onClick={() => setOtherOpen((v) => !v)}
              className="hov-wash"
              style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '8px 15px 8px 16px', cursor: 'pointer' }}
            >
              <span className="trk-badge" style={{ ...mono(8, 700), color: typed ? 'var(--color-accent)' : 'var(--fg-2)', border: `1px solid ${typed ? 'var(--color-accent)' : 'var(--line-divider)'}`, padding: '1px 5px', flexShrink: 0 }}>0</span>
              {typed ? (
                <span style={{ flex: 1, minWidth: 0, fontSize: 12.5, color: 'var(--fg-1)', ...ellipsis }}>{answer}</span>
              ) : (
                <span style={{ fontSize: 12.5, fontStyle: 'italic', color: 'var(--fg-3)' }}>Other — type instructions…</span>
              )}
              <span style={{ flex: 1 }} />
              <span style={{ ...mono(10), ...ghost3, flexShrink: 0 }}>{otherOpen ? '▾' : '▸'}</span>
            </div>
            {otherOpen && (
              <div className="lt-fade-in" style={{ padding: '0 15px 10px 16px' }}>
                <textarea
                  rows={2}
                  placeholder={immediate ? 'type your instruction — it sends as the answer' : 'type your instruction — it becomes this answer'}
                  value={otherText[page] ?? ''}
                  onChange={(e) => {
                    const text = e.target.value
                    setOtherText((current) => {
                      const next = [...current]
                      next[page] = text
                      return next
                    })
                  }}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' && !e.shiftKey) {
                      e.preventDefault()
                      sendOther()
                    }
                    if (e.key === 'Escape') setOtherOpen(false)
                  }}
                  style={{
                    boxSizing: 'border-box',
                    width: '100%',
                    border: '1px solid var(--line-divider)',
                    background: 'var(--surface-sunken)',
                    padding: '8px 10px',
                    ...serif(13),
                    lineHeight: 1.6,
                    color: 'var(--fg-1)',
                    resize: 'none',
                    outline: 'none',
                  }}
                />
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 6 }}>
                  <span style={{ ...microMeta, color: 'var(--fg-3)' }}>{immediate ? '↩ send' : '↩ use'} · esc back to options</span>
                  <span style={{ flex: 1 }} />
                  <span onClick={sendOther} className="trk-action hov-panel" style={{ ...label(8.5, '.12em'), color: 'var(--trk-on-fill)', background: 'var(--color-accent)', padding: '4px 10px', cursor: 'pointer' }}>
                    {immediate ? 'Send' : 'Use'}
                  </span>
                </div>
              </div>
            )}
          </div>
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '8px 15px 10px 16px' }}>
          <span style={{ ...microMeta, color: 'var(--fg-3)', minWidth: 0, ...ellipsis }}>{item.meta}</span>
          <span style={{ flex: 1 }} />
          {!single && (
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 9, flexShrink: 0 }}>
              <span onClick={() => page > 0 && turn(page - 1)} aria-disabled={page === 0} className={page > 0 ? 'hov-accent' : undefined} style={navLink(page > 0)}>
                ‹ prev
              </span>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                {item.questions.map((_, qi) => (
                  <button
                    key={qi}
                    type="button"
                    aria-label={`Question ${qi + 1}${picked[qi] !== undefined ? ', answered' : ''}`}
                    aria-current={qi === page ? 'step' : undefined}
                    onClick={() => turn(qi)}
                    style={{
                      width: 7, height: 7, padding: 0, borderRadius: 0, cursor: 'pointer',
                      border: `1px solid ${qi === page ? 'var(--color-accent)' : 'var(--line-divider)'}`,
                      background: picked[qi] !== undefined ? 'var(--color-sage)' : 'transparent',
                    }}
                  />
                ))}
              </span>
              <span onClick={() => page < item.questions.length - 1 && turn(page + 1)} aria-disabled={page === item.questions.length - 1} className={page < item.questions.length - 1 ? 'hov-accent' : undefined} style={navLink(page < item.questions.length - 1)}>
                next ›
              </span>
            </span>
          )}
          {!immediate && (
            <span
              onClick={submit}
              className="trk-action hov-panel"
              style={{ ...label(8.5, '.12em'), color: 'var(--trk-on-fill)', background: 'var(--color-accent)', padding: '4px 10px', cursor: 'pointer', whiteSpace: 'nowrap', flexShrink: 0 }}
            >
              Submit {answeredCount}/{item.questions.length}
            </span>
          )}
        </div>
      </div>
    </RequestRow>
  )
}

function OAuthRow({ item, cardMax, i }: { item: Extract<LedgerItem, { kind: 'oauth' }>; cardMax: string; i?: number }) {
  const device = item.code !== undefined
  return (
    <div id={`pm-${item.uid}`} className="lt-entry" style={{ '--i': i ?? 0, maxWidth: cardMax } as CSSProperties}>
      <div style={{ border: '1px solid var(--line-divider)', borderLeft: '3px solid var(--color-gold)', background: 'var(--card-bg)', padding: '11px 15px 12px 16px' }}>
        <div style={{ display: 'flex', alignItems: 'flex-start', gap: 10 }}>
          <div style={{ ...display(14, 600), lineHeight: 1.2, letterSpacing: '-.01em', textTransform: 'uppercase', color: 'var(--fg-1)' }}>
            Connect {item.label}
          </div>
          <span style={{ flex: 1 }} />
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, marginTop: 1, ...microSection, color: 'var(--color-gold)', whiteSpace: 'nowrap' }}>
            <i style={{ width: 5, height: 5, borderRadius: 9999, background: 'var(--color-gold)', animation: 'trkPulse 1.2s infinite' }} />
            OAuth · waiting
          </span>
        </div>
        <p style={{ margin: '5px 0 0', ...serif(12.5), lineHeight: 1.65, color: 'var(--fg-2)' }}>
          {device
            ? 'Open the authorization page and enter this code — the run resumes once the provider confirms.'
            : 'Open the authorization page and approve — the provider finishes the connection on its own.'}
        </p>
        {device && (
          <CopyButton text={item.code ?? ''} label="Copy device code" className="trk-oauth-copy">
            <span className="trk-oauth-code">{item.code}</span>
          </CopyButton>
        )}
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginTop: 10, flexWrap: 'wrap' }}>
          <a
            href={item.uri}
            target="_blank"
            rel="noreferrer"
            className="trk-action hov-panel"
            style={{ ...label(8.5, '.12em'), color: 'var(--trk-on-fill)', background: 'var(--color-accent)', padding: '4px 10px', textDecoration: 'none' }}
          >
            Authorize ↗
          </a>
          <span style={{ ...mono(9), color: 'var(--info-strong)', wordBreak: 'break-all', minWidth: 0 }}>{item.uri}</span>
        </div>
        <div style={{ marginTop: 9, ...microMeta, color: 'var(--fg-3)' }}>
          {item.connectorId} · {device ? 'oauth device flow · come back after' : 'oauth authorization'}
        </div>
      </div>
    </div>
  )
}

function Rule({ children }: { children?: ReactNode }) {
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 12, padding: '2px 0' }}>
      <span style={{ flex: 1, borderTop: '1px solid var(--line-color)' }} />
      {children}
      <span style={{ flex: 1, borderTop: '1px solid var(--line-color)' }} />
    </div>
  )
}

function StreamRow({ item, cardMax, showAgentLabel, children }: { item: Extract<LedgerItem, { kind: 'stream' }>; cardMax: string; showAgentLabel: boolean; children?: ReactNode }) {
  const running = useConsole((s) => s.running)
  const streaming = item.streaming && running
  const target = useRef(item.text)
  const [text, setText] = useState(() => item.text.slice(0, item.restoredLength ?? 0))
  const printed = useRef(text)
  useLayoutEffect(() => { target.current = item.text }, [item.text])
  useLayoutEffect(() => {
    if (!streaming) return
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)')
    let at = performance.now()
    let frame: number
    const print = (now: number) => {
      if (printed.current !== target.current) {
        if (!target.current.startsWith(printed.current)) printed.current = ''
        const remaining = Array.from(target.current.slice(printed.current.length))
        // Each frame prints a share of what is left, so a block that lands at once is
        // typed out briskly and eases to a stop over a few hundred milliseconds.
        const count = reduced.matches ? remaining.length : Math.max(1, Math.ceil(remaining.length * Math.min((now - at) / 240, 1)))
        printed.current += remaining.slice(0, count).join('')
        setText(printed.current)
      }
      at = now
      frame = requestAnimationFrame(print)
    }
    frame = requestAnimationFrame(print)
    return () => cancelAnimationFrame(frame)
  }, [streaming])
  return (
    <div id={`pm-${item.uid}`} className="lt-entry lt-message-entry trk-agent-message" style={{ maxWidth: children ? '100%' : cardMax, ...serif(14.5), lineHeight: 1.75, color: 'var(--fg-1)' }}>
      {showAgentLabel && <AgentLabel label={item.label ?? botLabel()} />}
      <MessageReferences annotations={item.annotations} workspace={item.workspace} position="before" />
      <Markdown text={streaming ? text : item.text} cursor={streaming} />
      <MessageReferences annotations={item.annotations} workspace={item.workspace} position="after" />
      {children}
      <MessageActions item={item} />
    </div>
  )
}

function SystemRow({ info, children }: { info?: boolean; children: ReactNode }) {
  return (
    <div className="trk-system-row">
      <i style={{ width: 6, height: 6, borderRadius: 9999, background: info ? 'var(--info)' : 'var(--fg-3)', flexShrink: 0 }} />
      <CapsLabel style={{ color: info ? 'var(--info-strong)' : 'var(--fg-3)', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', minWidth: 0 }}>{children}</CapsLabel>
    </div>
  )
}

/** Dispatch a ledger item to its card. `i` staggers entry animations. */
export const LedgerRow = memo(function LedgerRow({ item, cardMax, i, showAgentLabel = true, children }: { item: LedgerItem; cardMax: string; i?: number; showAgentLabel?: boolean; children?: ReactNode }) {
  const threadId = useConsole((s) => s.selThreadId)
  switch (item.kind) {
    case 'artifact':
      return <div id={`pm-${item.uid}`} className="lt-entry trk-artifact-row">
        <Suspense fallback={<ArtifactSkeleton />}><ArtifactViewer artifactId={item.artifactId} messageId={item.uid} threadId={threadId} /></Suspense>
      </div>
    case 'divider':
      return (
        <Rule>
          <span style={{ ...statusNote, color: 'var(--fg-3)' }}>{item.label}</span>
        </Rule>
      )
    case 'system':
      return <SystemRow info={item.tone === 'info'}>{item.text}</SystemRow>
    case 'session-open':
      if (item.tone === 'summon') {
        return (
          <div id={item.uid} className={i === undefined ? 'trk-summon-enter' : undefined} style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '4px 0' }}>
            <span style={{ flex: 1, borderTop: '2px solid var(--color-terra)', opacity: 0.65 }} />
            <span style={{ ...label(9, '.16em'), color: 'var(--color-terra)' }}>{item.text}</span>
            <span style={{ flex: 1, borderTop: '2px solid var(--color-terra)', opacity: 0.65 }} />
          </div>
        )
      }
      return (
        <div id={item.uid} style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <i style={{ width: 6, height: 6, borderRadius: 9999, background: 'var(--color-accent)', flexShrink: 0 }} />
          <CapsLabel>{item.text}</CapsLabel>
          <span style={{ flex: 1, borderTop: '1px solid var(--line-color)' }} />
        </div>
      )
    case 'user':
      return <UserRow item={item}>{children}</UserRow>
    case 'agent':
      return <AgentRow item={item} cardMax={cardMax} showAgentLabel={showAgentLabel}>{children}</AgentRow>
    case 'code':
      return <CodeRow item={item} cardMax={cardMax} />
    case 'think':
      return <ThinkRow item={item} cardMax={cardMax} />
    case 'plan':
      return item.steps.length ? <PlanRow item={item} cardMax={cardMax} i={i} /> : null
    case 'tool':
      return <ToolRow item={item} cardMax={cardMax} />
    case 'file':
      return <FileRow item={item} cardMax={cardMax} />
    case 'sub':
      return <SubRow item={item} cardMax={cardMax} />
    case 'approval':
      return <ApprovalRow item={item} cardMax={cardMax} i={i} />
    case 'ask':
      return <AskRow item={item} cardMax={cardMax} i={i} />
    case 'oauth':
      return <OAuthRow item={item} cardMax={cardMax} i={i} />
    case 'dots':
      return (
        <div className="trk-activity" data-attention={item.attention ? '' : undefined} role="status" aria-atomic="true" title={item.label} style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '2px 0' }}>
          <span className="lt-dots" aria-hidden="true" style={{ flexShrink: 0 }}>
            <i />
            <i />
            <i />
          </span>
          <CapsLabel style={{ ...ellipsis, minWidth: 0, color: item.attention ? 'var(--color-gold)' : 'var(--fg-3)' }}>{item.label}</CapsLabel>
        </div>
      )
    case 'stream':
      return <StreamRow item={item} cardMax={cardMax} showAgentLabel={showAgentLabel}>{children}</StreamRow>
    case 'end':
      return (
        <div id={`pm-${item.uid}`} style={{ display: 'flex', alignItems: 'center', gap: 12, marginTop: 2 }}>
          <span style={{ flex: 1, borderTop: '1px solid var(--line-color)' }} />
          <span style={{ flex: '0 1 auto', minWidth: 0, ...ellipsis, ...label(8, '.2em'), color: 'var(--fg-3)' }}>{item.label}</span>
          <span style={{ flex: 1, borderTop: '1px solid var(--line-color)' }} />
        </div>
      )
    case 'notice':
      return (
        <>
          <div className={item.tone === 'error' ? 'lt-error-notice' : 'lt-fade-in'} style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '2px 0', color: item.tone === 'error' ? 'var(--color-red)' : item.tone === 'warning' ? 'var(--color-gold)' : 'var(--color-teal)' }}>
            <span style={{ flex: 1, borderTop: '1px dashed currentColor', opacity: 0.6 }} />
            <span style={{ ...label(9, '.14em'), whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', minWidth: 0 }}>⇄ {item.text}</span>
            <span style={{ flex: 1, borderTop: '1px dashed currentColor', opacity: 0.6 }} />
          </div>
          {item.traceId && (
            <SystemRow>
              <span className="trk-notice-trace">Trace <code>{item.traceId}</code><CopyButton text={item.traceId} label="Copy trace ID" /></span>
            </SystemRow>
          )}
        </>
      )
  }
})
