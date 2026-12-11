import { useEffect, useId, useRef, useState } from 'react'
import { useConsole } from '@/state/console'
import { useWorkbench } from '@/state/workbench'
import { useNestedSessions, useThreadOperations, useThreadSummary } from '@/lib/api/hooks'
import { Icon } from '@/components/Icon'
import { TextSwap } from '@/components/TextSwap'
import { ellipsis, label, mono } from '@/components/text'
import { ProjectStrip } from './ProjectStrip'

const operations = {
  teleport: { label: 'Teleport', description: 'Carry this chat to another destination with the same agent and history.' },
  summon: { label: 'Summon', description: 'Let another agent take over from a prepared brief.' },
}
type Operation = keyof typeof operations
const operationOrder: Operation[] = ['teleport', 'summon']

export function ChatHeader() {
  const conversationId = useConsole(s => s.selConversationId)
  const selThreadId = useConsole((s) => s.selThreadId)
  const selChannel = useConsole((s) => s.selChannel)
  const detail = useConsole((s) => s.detail)
  const [shown, setShown] = useState(detail)
  if (detail !== null && detail !== shown) setShown(detail)
  const workspace = detail ?? shown
  const vscode = workspace?.vscode
  const vsLaunch = useConsole(s => s.vsLaunch)
  const ntOn = useConsole((s) => s.ntOn)
  const ntTitle = useConsole((s) => s.ntTitle)
  const pending = useConsole((s) => s.gatewayPending)
  const running = useConsole((s) => s.running)
  const traceOn = useConsole((s) => (s.traceOn ?? true) && !s.mgmtSec && !s.pvOpen)
  const sidebar = useWorkbench(s => s.sidebar)
  const theme = useConsole((s) => s.theme)
  const sysDark = useConsole((s) => s.sysDark)
  const gatewayMode = useConsole((s) => s.gatewayMode)
  const { toggleTheme, toggleTrace, setGatewayMode, vsOpen } = useConsole((s) => s.actions)
  const eligibility = useThreadOperations(selThreadId, Boolean(selThreadId && detail && !ntOn && !running && !pending && !conversationId))
  // The op the composer is expanded for, when it was opened on this thread.
  const expanded = !ntOn && gatewayMode?.threadId === selThreadId ? gatewayMode.action : null
  const expand = (action: Operation) => {
    void eligibility.refetch()
    setGatewayMode({ threadId: selThreadId, action })
  }
  const thread = useThreadSummary(selThreadId)
  const threadKey = detail?.key ?? (thread?.key || thread?.tag) ?? '—'
  const [choice, setChoice] = useState<Operation | null>(null)
  const [copied, setCopied] = useState<{ id: string; version: number } | null>(null)
  const selectedId = conversationId ?? selThreadId
  const copyLabel = conversationId ? 'Copy conversation ID' : 'Copy thread ID'
  const showingCopied = !ntOn && copied?.id === selectedId
  useEffect(() => {
    if (!copied) return
    const timer = window.setTimeout(() => setCopied(null), 1400)
    return () => window.clearTimeout(timer)
  }, [copied])
  const [menu, setMenu] = useState<{ threadId: string; kind: 'operations' } | null>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  const menuId = useId()
  const openMenu = menu?.threadId === selThreadId ? menu.kind : null
  const busyReason = pending ? `Wait for ${pending.action} to finish.` : running ? 'Wait for the current run to finish.' : undefined
  const threadReason = conversationId ? 'Open the parent thread to use thread operations.' : ntOn || !detail ? 'Open an existing thread first.' : undefined
  const loadingReason = eligibility.isError ? eligibility.error.message : !eligibility.data ? 'Checking available destinations…' : undefined
  const unavailable: Record<Operation, string | undefined> = {
    // The relay's reason is the whole answer: an empty suggestion list leaves
    // an in-place Summon, or a destination found by browsing, still open.
    teleport: threadReason ?? loadingReason ?? eligibility.data?.teleport.reason ?? undefined,
    summon: threadReason ?? loadingReason ?? eligibility.data?.summon.reason ?? undefined,
  }
  const operation = expanded ?? (choice && !unavailable[choice]
    ? choice
    : operationOrder.find((value) => !unavailable[value]) ?? 'teleport')
  const selected = operations[operation]
  const disabledReason = busyReason ?? unavailable[operation]
  const isDark = theme === 'dark' || (theme === 'auto' && sysDark)
  const selectedConversation = detail?.reads?.conversations.find(conversation => conversation.id === conversationId)
  const { data: nested } = useNestedSessions(selThreadId, Boolean(selectedConversation?.subagent_id && !selectedConversation.name), false, true)
  const sessionTitle = selectedConversation?.parent_conversation_id === null
    ? detail?.sessions.find(session => session.conversationId === conversationId)?.route
    : nested.find(session => session.id === conversationId)?.title
  const title = ntOn
    ? ntTitle || 'untitled — new thread'
    : (conversationId ? selectedConversation?.name || sessionTitle || 'Subagent' : thread?.title) ?? ''

  const iconBtn = (onClick: () => void, title2: string, active: boolean, children: React.ReactNode, expanded?: boolean) => (
    <button
      type="button"
      onClick={onClick}
      title={title2}
      aria-label={title2}
      aria-controls={expanded === undefined ? undefined : 'trk-trace-panel'}
      aria-expanded={expanded}
      className="hov-ink-wash trk-head-icon"
      style={{
        width: 'var(--trk-btn, 22px)',
        height: 'var(--trk-btn, 22px)',
        boxSizing: 'border-box',
        flexShrink: 0,
        display: 'inline-flex',
        alignItems: 'center',
        justifyContent: 'center',
        cursor: 'pointer',
        color: active ? 'var(--color-accent)' : 'var(--fg-2)',
        border: '1px solid var(--line-divider)',
      }}
    >
      {children}
    </button>
  )

  return (
    <div
      id="trk-chathead"
      className="trk-header-roll"
      style={{
        display: 'flex',
        alignItems: 'center',
        gap: 8,
        padding: 'var(--trk-head-pad, 0 16px)',
        height: 'var(--trk-head-h, 44px)',
        boxSizing: 'border-box',
        borderBottom: '1px solid var(--line-divider)',
        flexShrink: 0,
        position: 'relative',
        zIndex: 80,
      }}
    >
      {conversationId && <button type="button" className="hov-ink-wash trk-head-icon trk-head-back" aria-label="Back to parent thread"
        onClick={() => void useConsole.getState().actions.selectThread(selChannel, selThreadId)}>
        <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <path d="M19 12H5m7-7-7 7 7 7" />
        </svg>
      </button>}
      <div className="trk-head-context">
        <span className="trk-head-title">
          <TextSwap style={{ ...label(10, '.14em'), color: 'var(--fg-1)', minWidth: 0, maxWidth: '100%', ...ellipsis }}>{title}</TextSwap>
          <button
            type="button"
            disabled={ntOn || !detail}
            className="trk-head-key"
            aria-label={copyLabel}
            title={showingCopied ? 'Copied' : `${copyLabel}: ${selectedId}`}
            onClick={async () => {
              await navigator.clipboard.writeText(selectedId)
              setCopied((previous) => ({ id: selectedId, version: (previous?.version ?? 0) + 1 }))
            }}
            style={{ ...mono(8.5, 700), color: 'var(--color-accent)', flexShrink: 0, border: 0, padding: 0, background: 'transparent', position: 'relative', minWidth: 0, maxWidth: '45%', overflow: 'hidden', cursor: ntOn || !detail ? 'default' : 'pointer' }}
          >
            <TextSwap style={{ visibility: showingCopied ? 'hidden' : undefined }}>{threadKey}</TextSwap>
            {showingCopied && <span key={copied.version} role="status" className="trk-copy-confirm">✓ Copied</span>}
          </button>
        </span>
        {!ntOn && <ProjectStrip detail={workspace} loading={detail === null} />}
      </div>
      {!ntOn && <button
        type="button"
        className="trk-head-vscode hov-info-fill"
        aria-label={vsLaunch ? 'Opening in VS Code' : 'Open in VS Code'}
        disabled={!detail?.vscode || vsLaunch}
        onClick={vsOpen}
        title={vscode
          ? `Open ${vscode.dir} in VS Code${vscode.session ? ' and reopen this session in its extension' : ''}`
          : 'No folder is available to open in VS Code'}
      >
        <Icon name="code" size={12} />
        <span>{vsLaunch ? 'Opening…' : 'VS Code'}</span>
      </button>}
      <span
        onKeyDown={(event) => {
          if (event.key === 'Escape' && openMenu) {
            event.stopPropagation()
            setMenu(null)
            trigger.current?.focus()
          }
        }}
        onBlur={(event) => {
          if (!event.currentTarget.contains(event.relatedTarget)) setMenu(null)
        }}
        style={{ position: 'relative', display: 'inline-flex', flexShrink: 0 }}
      >
        {openMenu && (
          <span onClick={() => setMenu(null)} style={{ position: 'fixed', inset: 0, zIndex: 59 }} />
        )}
        <button
          type="button"
          aria-label={pending?.threadId === selThreadId ? pending.action === 'teleport' ? 'Teleporting' : 'Summoning' : selected.label}
          aria-disabled={Boolean(disabledReason)}
          aria-description={disabledReason}
          aria-pressed={expanded === operation}
          title={disabledReason ?? (expanded === operation ? 'Back to chat' : undefined)}
          onClick={() => {
            if (disabledReason) return
            setMenu(null)
            if (expanded === operation) setGatewayMode(null)
            else expand(operation)
          }}
          className={disabledReason ? undefined : 'hov-teal-ghost'}
          style={{
            display: 'inline-flex', alignItems: 'center', gap: 6,
            flexShrink: 0, justifyContent: 'center', whiteSpace: 'nowrap',
            ...label(8.5, '.1em'), color: 'var(--trk-on-fill)',
            background: 'var(--color-teal)', border: '1px solid var(--color-teal)',
            padding: '0 9px', height: 'var(--trk-btn, 22px)', boxSizing: 'border-box',
            cursor: disabledReason ? 'not-allowed' : 'pointer',
            position: 'relative', zIndex: 60,
          }}
        >
          <span className="trk-operation-label">
            <Icon name={operation === 'teleport' ? 'arrowRightLeft' : 'wandSparkles'} size={12} style={{ flexShrink: 0 }} />
            <span aria-label={pending?.threadId === selThreadId ? pending.action === 'teleport' ? 'Teleporting' : 'Summoning' : undefined}>
              <TextSwap>{pending?.threadId === selThreadId ? pending.action === 'teleport' ? 'Moving' : 'Summon' : selected.label}</TextSwap>
              {pending?.threadId === selThreadId && <span className="lt-fork-dots" aria-hidden="true"><span>.</span><span>.</span><span>.</span></span>}
            </span>
          </span>
        </button>
        <button
          ref={trigger}
          type="button"
          disabled={Boolean(pending)}
          aria-label="Choose thread operation"
          aria-expanded={openMenu === 'operations'}
          aria-controls={openMenu === 'operations' ? menuId : undefined}
          onClick={() => {
            if (!running && !ntOn && detail) void eligibility.refetch()
            setMenu(openMenu === 'operations' ? null : { threadId: selThreadId, kind: 'operations' })
          }}
          className="hov-teal-ghost trk-head-operation-toggle"
          style={{
            ...label(8, '.1em'), color: 'var(--trk-on-fill)',
            background: 'var(--color-teal)', border: '1px solid var(--color-teal)',
            width: 20, marginLeft: 2, flexShrink: 0, padding: 0,
            height: 'var(--trk-btn, 22px)', boxSizing: 'border-box', cursor: 'pointer',
            position: 'relative', zIndex: 60,
          }}
        >
          <svg width="8" height="8" viewBox="0 0 12 12" fill="currentColor" aria-hidden="true"><path d="m2 4 4 5 4-5Z" /></svg>
        </button>
        {openMenu === 'operations' && (
          <div
            id={menuId}
            role="group"
            aria-label="Thread operations"
            className="lt-menu trk-gateway-menu"
            data-open=""
            style={{
              position: 'absolute', right: 0, top: 'calc(100% + 6px)',
              width: 340, maxWidth: 'calc(100vw - 32px)',
              background: 'var(--surface-raised)', border: '1px solid var(--line-divider)',
              boxShadow: 'var(--shadow-card)', zIndex: 60,
            }}
          >
            {operationOrder.map((value) => (
              <button
                key={value}
                type="button"
                aria-pressed={operation === value}
                aria-disabled={Boolean(unavailable[value])}
                title={unavailable[value]}
                onClick={() => {
                  if (unavailable[value]) return
                  setChoice(value)
                  setMenu(null)
                  // Picking an op goes straight to the composer it fills.
                  if (!busyReason) return expand(value)
                  trigger.current?.focus()
                }}
                className={unavailable[value] ? undefined : 'hov-wash'}
                style={{
                  display: 'flex', gap: 12, width: '100%',
                  padding: '12px 16px', textAlign: 'left', cursor: unavailable[value] ? 'not-allowed' : 'pointer',
                  background: operation === value ? 'color-mix(in srgb, var(--color-teal) 8%, transparent)' : 'transparent',
                  border: 0, borderBottom: '1px solid var(--line-divider)', borderRadius: 0,
                }}
              >
                <span style={{ display: 'flex', flexDirection: 'column', gap: 5, flex: 1, minWidth: 0 }}>
                  <span style={{ ...label(10, '.16em'), color: operation === value ? 'var(--color-teal)' : unavailable[value] ? 'var(--fg-3)' : 'var(--fg-1)' }}>
                    {operations[value].label}
                  </span>
                  <span style={{ ...mono(9.5), color: unavailable[value] ? 'var(--fg-3)' : 'var(--fg-2)', lineHeight: 1.6, textWrap: 'pretty' }}>
                    {operations[value].description}
                  </span>
                  {unavailable[value] && <span style={{ ...mono(8.5), color: 'var(--fg-3)', lineHeight: 1.6 }}>▸ {unavailable[value]}</span>}
                </span>
                <span aria-hidden="true" style={{ width: 14, flexShrink: 0, ...mono(12, 700), color: 'var(--color-teal)', paddingTop: 12 }}>
                  {operation === value ? '✓' : ''}
                </span>
              </button>
            ))}
          </div>
        )}
      </span>
      {iconBtn(toggleTheme, isDark ? 'Switch to light' : 'Switch to dark', false, (
        <Icon name={isDark ? 'moon' : 'sun'} size={13} />
      ))}
      {iconBtn(toggleTrace, sidebar === 'workspace' ? 'Workspace panel' : 'Timeline panel', traceOn, <Icon name="panelRight" size={13} />, traceOn)}
    </div>
  )
}
