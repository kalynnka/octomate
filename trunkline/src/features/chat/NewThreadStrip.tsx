import { useEffect, useRef, useState } from 'react'
import { useProjects } from '@/lib/api/hooks'
import { useConsole } from '@/state/console'
import { ellipsis, label, mono } from '@/components/text'
import { TextSwap } from '@/components/TextSwap'
import { navigateGatewayMenu } from './gateway'

/**
 * The strip above a new trunkline thread: where its work will live.
 *
 * A console thread has no directory of its own to be filed from — nothing ran
 * anywhere yet — so unlike `ProjectStrip`, which reports what a thread already
 * is, this one asks. The pick rides the first directive and freezes with the
 * row; no project is a real answer, and leaves the thread a chat.
 *
 * Once that directive has gone (`ntStarted`) the strip stops asking and reports,
 * because the row is written and nothing later carries a project. A dropdown that
 * still opened would be a control that silently does nothing.
 */
export function NewThreadStrip() {
  const trigger = useRef<HTMLButtonElement>(null)
  const searchInput = useRef<HTMLInputElement>(null)
  const [search, setSearch] = useState('')
  const [query, setQuery] = useState('')
  const ntProjects = useConsole((s) => s.ntProjects)
  const ntStarted = useConsole((s) => s.ntStarted)
  const ntMenu = useConsole((s) => s.ntMenu)
  const { closeNtMenu, setNtMenu, setNtProjects } = useConsole((s) => s.actions)
  const { data, fetchNextPage, hasNextPage, isFetchingNextPage, isPending, isError } = useProjects(query)
  const projects = data?.pages.flatMap(page => page.items)
  const chosen = ntProjects[0]
  const selectionLabel = chosen ? `${chosen.name}${ntProjects.length > 1 ? ` +${ntProjects.length - 1}` : ''}` : 'no project'
  const searching = search.trim() !== query || isPending
  const open = ntMenu === 'proj' && !ntStarted
  useEffect(() => {
    if (open) searchInput.current?.focus()
  }, [open])
  useEffect(() => {
    const timer = setTimeout(() => setQuery(search.trim()), 200)
    return () => clearTimeout(timer)
  }, [search])
  return (
    <div
      id="trk-ntstrip"
      className="lt-fade-in"
      style={{
        display: 'flex',
        alignItems: 'center',
        gap: 9,
        padding: '0 16px',
        height: 30,
        boxSizing: 'border-box',
        borderBottom: '1px solid var(--line-divider)',
        flexShrink: 0,
        background: 'var(--trk-wash)',
        position: 'relative',
        zIndex: 70,
      }}
    >
      <span
        style={{
          ...mono(11, 700),
          color: chosen ? 'var(--color-accent)' : 'var(--fg-3)',
          lineHeight: 1,
        }}
      >
        ⌗
      </span>
      <span onKeyDown={(event) => {
        if (event.key !== 'Escape' || !open) return
        event.stopPropagation()
        closeNtMenu()
        trigger.current?.focus()
      }} style={{ position: 'relative', display: 'inline-flex', flexShrink: 0 }}>
        {open && (
          <span onClick={() => setNtMenu('proj')} style={{ position: 'fixed', inset: 0, zIndex: 75 }} />
        )}
        <button
          ref={trigger}
          type="button"
          disabled={ntStarted}
          aria-label="Project"
          aria-expanded={open}
          onClick={ntStarted ? undefined : () => setNtMenu('proj')}
          title={
            ntStarted
              ? `Projects: ${ntProjects.map(project => project.name).join(', ')} — fixed with the first directive`
              : 'Choose projects; the primary project is the working directory'
          }
          className={ntStarted ? undefined : 'hov-border'}
          style={{
            ...label(8, '.06em'),
            background: 'var(--surface-raised)',
            border: `1px solid ${open ? 'var(--color-accent)' : 'var(--line-divider)'}`,
            borderRadius: 2,
            width: 100,
            height: 20,
            flexShrink: 0,
            boxSizing: 'border-box',
            padding: '0 7px',
            display: 'inline-flex',
            alignItems: 'center',
            gap: 5,
            cursor: ntStarted ? 'default' : 'pointer',
            whiteSpace: 'nowrap',
            zIndex: 76,
          }}
        >
          <span style={{ ...ellipsis, minWidth: 0, flex: 1, textAlign: 'left', color: chosen ? 'var(--color-accent)' : 'var(--fg-2)' }}>
            <TextSwap style={ellipsis}>{selectionLabel}</TextSwap>
          </span>
          {!ntStarted && (
            <span style={{ fontSize: 7, flexShrink: 0, color: 'var(--fg-3)', lineHeight: 1, marginTop: 1 }}>▾</span>
          )}
        </button>
        {chosen && !ntStarted && (
          <button
            type="button"
            aria-label="Dismiss project"
            title="Clear project selection"
            onClick={() => {
              setNtProjects([])
              closeNtMenu()
              trigger.current?.focus()
            }}
            className="hov-border"
            style={{
              ...mono(12),
              marginLeft: 4,
              width: 20,
              height: 20,
              padding: 0,
              background: 'var(--surface-raised)',
              color: 'var(--fg-2)',
              border: '1px solid var(--line-divider)',
              borderRadius: 2,
              cursor: 'pointer',
              zIndex: 76,
            }}
          >
            ×
          </button>
        )}
        {open && (
          <span
            onKeyDown={navigateGatewayMenu}
            role="group"
            aria-label="Project choices"
            className="lt-menu"
            data-open=""
            style={{
              position: 'absolute',
              top: 'calc(100% + 6px)',
              left: 0,
              width: 'min(302px, calc(100vw - 44px))',
              zIndex: 80,
              background: 'var(--surface-raised)',
              border: '1px solid var(--line-color)',
              boxShadow: 'var(--shadow-soft)',
              display: 'flex',
              flexDirection: 'column',
              maxHeight: 'min(310px, calc(100dvh - 140px))',
              overflow: 'hidden',
            }}
          >
            <input
              ref={searchInput}
              type="search"
              aria-label="Search projects"
              placeholder="Search projects…"
              value={search}
              onChange={(event) => {
                setSearch(event.target.value)
              }}
              style={{
                ...mono(10),
                margin: 8,
                padding: '6px 8px',
                minWidth: 0,
                flexShrink: 0,
                border: '1px solid var(--line-color)',
                borderRadius: 2,
                background: 'var(--surface-raised)',
                color: 'var(--fg-1)',
              }}
            />
            {ntProjects.length > 0 && (
              <span role="group" aria-label="Selected projects" style={{ display: 'flex', flexDirection: 'column', maxHeight: 100, overflowY: 'auto', flexShrink: 0, borderBottom: '1px solid var(--line-color)' }}>
                {ntProjects.map((project, index) => (
                  <span key={project.id} style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '4px 12px', ...mono(9) }}>
                    <span style={{ ...ellipsis, flex: 1, minWidth: 0, color: 'var(--color-accent)' }}>{project.name}</span>
                    {index === 0 ? <span style={{ color: 'var(--fg-3)' }}>primary</span> : (
                      <button type="button" data-gateway-option aria-label={`Make ${project.name} primary`}
                        onClick={() => setNtProjects([project, ...ntProjects.filter(selected => selected.id !== project.id)])}
                        className="hov-wash" style={{ ...mono(8), background: 'transparent', border: 0, color: 'var(--fg-2)', cursor: 'pointer' }}>Make primary</button>
                    )}
                    <button type="button" data-gateway-option aria-label={`Remove ${project.name}`}
                      onClick={() => setNtProjects(ntProjects.filter(selected => selected.id !== project.id))}
                      className="hov-wash" style={{ ...mono(12), background: 'transparent', border: 0, color: 'var(--fg-2)', cursor: 'pointer' }}>×</button>
                  </span>
                ))}
              </span>
            )}
            <span
              key={query}
              role="group"
              aria-label="Project results"
              aria-busy={searching}
              style={{ display: 'flex', flexDirection: 'column', minHeight: 0, overflowY: 'auto', overscrollBehavior: 'contain' }}
            >
              {!searching && (projects ?? []).map((project) => (
                <ProjectOption
                  key={project.id}
                  name={project.name}
                  root={project.description ?? project.root}
                  on={ntProjects.some(selected => selected.id === project.id)}
                  onPick={() => setNtProjects(ntProjects.some(selected => selected.id === project.id)
                    ? ntProjects.filter(selected => selected.id !== project.id)
                    : [...ntProjects, project])}
                />
              ))}
              {searching && <span role="status" style={{ ...mono(10), padding: '8px 12px' }}>Searching…</span>}
              {!searching && !isError && !projects?.length && (
                <span role="status" style={{ ...mono(10), padding: '8px 12px' }}>No matching projects.</span>
              )}
              {isError && <span role="alert" style={{ ...mono(10), padding: '8px 12px' }}>Could not load projects.</span>}
              {!searching && hasNextPage && (
                <button
                  type="button"
                  data-gateway-option
                  disabled={isFetchingNextPage}
                  onClick={() => void fetchNextPage()}
                  className="hov-wash"
                  style={{ ...mono(10), padding: '8px 12px', border: 0, flexShrink: 0, background: 'transparent', color: 'var(--fg-2)' }}
                >
                  {isFetchingNextPage ? 'Loading…' : 'Load more projects'}
                </button>
              )}
            </span>
          </span>
        )}
      </span>
      <span style={{ ...mono(8.5), color: 'var(--fg-3)', ...ellipsis, minWidth: 0, flexShrink: 1 }}>
        <TextSwap>{chosen ? chosen.root : 'nothing is registered until a project claims it'}</TextSwap>
      </span>
      <span style={{ flex: 1, minWidth: 8 }} />
      <span style={{ ...mono(8), color: 'var(--fg-3)', whiteSpace: 'nowrap', flexShrink: 0 }}>
        <TextSwap>{ntStarted ? 'filed — projects fixed' : 'filed with the first directive'}</TextSwap>
      </span>
    </div>
  )
}

function ProjectOption({
  name,
  root,
  on,
  onPick,
}: {
  name: string
  root: string
  on: boolean
  onPick: () => void
}) {
  return (
    <button
      type="button"
      data-gateway-option
      aria-pressed={on}
      onClick={(e) => {
        e.stopPropagation()
        onPick()
      }}
      className="hov-wash"
      style={{
        display: 'flex',
        flexDirection: 'column',
        gap: 3,
        padding: '8px 12px',
        cursor: 'pointer',
        background: on ? 'color-mix(in srgb, var(--color-accent) 7%, transparent)' : 'transparent',
        border: 0,
        textAlign: 'left',
        flexShrink: 0,
        borderBottom: '1px solid var(--line-color)',
      }}
    >
      <span style={{ ...mono(10, 700), color: on ? 'var(--color-accent)' : 'var(--fg-1)' }}>{name}</span>
      <span style={{ ...mono(8), color: 'var(--fg-3)', lineHeight: 1.55, ...ellipsis }}>{root}</span>
    </button>
  )
}
