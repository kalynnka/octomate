import { useEffect, useRef, useState } from 'react'
import { useProjects } from '@/lib/api/hooks'
import { useConsole } from '@/state/console'
import { Icon } from '@/components/Icon'
import { ellipsis, label, mono } from '@/components/text'
import { TextSwap } from '@/components/TextSwap'
import { navigateGatewayMenu } from './gateway'
import { ProjectCreateDialog } from './ProjectCreateDialog'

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
  const [creating, setCreating] = useState(false)
  const ntProjects = useConsole((s) => s.ntProjects)
  const ntWorktree = useConsole((s) => s.ntWorktree)
  const ntStarted = useConsole((s) => s.ntStarted)
  const ntMenu = useConsole((s) => s.ntMenu)
  const { closeNtMenu, setNtMenu, setNtProjects, setNtWorktree } = useConsole((s) => s.actions)
  const { data, fetchNextPage, hasNextPage, isFetchingNextPage, isPending, isError } = useProjects(query)
  const projects = data?.pages.flatMap(page => page.items)
  const chosen = ntProjects[0]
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
        event.preventDefault()
        event.stopPropagation()
        closeNtMenu()
        trigger.current?.focus()
      }} style={{ position: 'relative', display: 'inline-flex', alignItems: 'center', flexShrink: 0 }}>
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
              : 'Choose projects; the first selected project is primary'
          }
          className={ntStarted ? undefined : 'hov-border'}
          style={{
            ...label(8, '.06em'),
            background: 'var(--surface-raised)',
            border: `1px solid ${open ? 'var(--color-accent)' : 'var(--line-divider)'}`,
            borderRadius: 2,
            width: 132,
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
          <Icon name="folder" size={11} style={{ flexShrink: 0, color: chosen ? 'var(--color-accent)' : 'var(--fg-3)' }} />
          <TextSwap style={{ ...ellipsis, minWidth: 0, flex: 1, textAlign: 'left', color: chosen ? 'var(--color-accent)' : 'var(--fg-2)' }}>
            {chosen?.name ?? 'no project'}
          </TextSwap>
          {ntProjects.length > 1 && (
            <TextSwap style={{ flexShrink: 0, color: 'var(--color-accent)' }}>{` +${ntProjects.length - 1}`}</TextSwap>
          )}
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
        {chosen && (!ntStarted || ntWorktree) && (
          <button
            type="button"
            disabled={ntStarted}
            aria-label="Git worktree"
            aria-pressed={ntWorktree}
            onClick={ntStarted ? undefined : () => setNtWorktree(!ntWorktree)}
            title={
              ntStarted
                ? 'Persistent Git worktree enabled for this thread'
                : ntProjects.length > 1
                  ? 'Prepare persistent Git worktree checkouts for each selected project (fixed with the first directive)'
                  : 'Prepare a persistent Git worktree checkout for the primary project (fixed with the first directive)'
            }
            className={ntStarted ? undefined : 'hov-border'}
            style={{
              ...label(8, '.08em'),
              marginLeft: 6,
              height: 20,
              boxSizing: 'border-box',
              padding: '0 7px',
              display: 'inline-flex',
              alignItems: 'center',
              gap: 5,
              borderRadius: 2,
              border: `1px solid ${ntWorktree ? 'var(--color-accent)' : 'var(--line-divider)'}`,
              background: ntWorktree ? 'color-mix(in srgb, var(--color-accent) 12%, var(--surface-raised))' : 'var(--surface-raised)',
              color: ntWorktree ? 'var(--color-accent)' : 'var(--fg-2)',
              cursor: ntStarted ? 'default' : 'pointer',
              whiteSpace: 'nowrap',
              flexShrink: 0,
              zIndex: 76,
            }}
          >
            <Icon name="gitBranch" size={11} style={{ flexShrink: 0 }} />
            <span>worktree</span>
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
              width: 'min(312px, calc(100vw - 44px))',
              zIndex: 80,
              background: 'var(--surface-raised)',
              border: '1px solid var(--line-color)',
              boxShadow: 'var(--shadow-card)',
              display: 'flex',
              flexDirection: 'column',
              overflow: 'hidden',
            }}
          >
            <span className="trk-project-search">
              <Icon name="search" size={12} style={{ flexShrink: 0 }} />
              <input
                ref={searchInput}
                type="search"
                aria-label="Search projects"
                placeholder="Search projects…"
                value={search}
                onChange={(event) => {
                  setSearch(event.target.value)
                }}
              />
            </span>
            {ntProjects.length > 0 && (
              <span role="group" aria-label="Selected projects" className="trk-quiet-scroll trk-project-list" style={{ maxHeight: 92, flexShrink: 0, borderBottom: '1px solid var(--line-divider)' }}>
                {ntProjects.map((project, index) => (
                  <ProjectOption
                    key={project.id}
                    name={project.name}
                    subtitle={project.description ?? project.root ?? ''}
                    on
                    primary={index === 0}
                    onPick={() => {
                      setNtProjects(ntProjects.filter(selected => selected.id !== project.id))
                      searchInput.current?.focus()
                    }}
                  />
                ))}
              </span>
            )}
            <span
              key={query}
              role="group"
              aria-label="Project results"
              aria-busy={searching}
              className="trk-quiet-scroll trk-project-list"
              style={{ maxHeight: 'min(230px, calc(100dvh - 240px))', minHeight: 0 }}
            >
              {!searching && (projects ?? []).filter(project => !ntProjects.some(selected => selected.id === project.id)).map((project) => (
                <ProjectOption
                  key={project.id}
                  name={project.name}
                  subtitle={project.description ?? project.root ?? ''}
                  on={false}
                  onPick={() => {
                    setNtProjects([...ntProjects, project])
                    searchInput.current?.focus()
                  }}
                />
              ))}
              {searching && <span role="status" style={{ ...mono(10), color: 'var(--fg-3)', padding: '8px 12px' }}>Searching…</span>}
              {!searching && !isError && !projects?.length && (
                <span role="status" style={{ ...mono(10), color: 'var(--fg-3)', padding: '8px 12px' }}>No matching projects.</span>
              )}
              {isError && <span role="alert" style={{ ...mono(10), color: 'var(--color-red)', padding: '8px 12px' }}>Could not load projects.</span>}
              {!searching && hasNextPage && (
                <button
                  type="button"
                  data-gateway-option
                  disabled={isFetchingNextPage}
                  onClick={() => void fetchNextPage()}
                  className="trk-project-more hov-wash"
                  style={{ ...mono(10), padding: '8px 12px', flexShrink: 0, background: 'transparent', color: 'var(--fg-2)', cursor: 'pointer', textAlign: 'left' }}
                >
                  {isFetchingNextPage ? 'Loading…' : 'Load more projects'}
                </button>
              )}
            </span>
            <button
              type="button"
              data-gateway-option
              className="trk-project-action hov-wash"
              onClick={() => {
                closeNtMenu()
                setCreating(true)
              }}
            >
              <Icon name="folderPlus" size={13} style={{ flexShrink: 0, color: 'var(--color-accent)' }} />
              <span>New Project</span>
            </button>
            {ntProjects.length > 0 && (
              <button
                type="button"
                data-gateway-option
                data-muted="true"
                className="trk-project-action hov-wash"
                onClick={() => {
                  setNtProjects([])
                  closeNtMenu()
                  trigger.current?.focus()
                }}
              >
                <Icon name="folderOff" size={13} style={{ flexShrink: 0 }} />
                <span>No Project</span>
              </button>
            )}
          </span>
        )}
      </span>
      <span style={{ ...mono(8.5), color: 'var(--fg-3)', ...ellipsis, minWidth: 0, flexShrink: 1 }}>
        <TextSwap>{chosen ? (chosen.root || chosen.description || 'persistent volume') : 'nothing is registered until a project claims it'}</TextSwap>
      </span>
      <span style={{ flex: 1, minWidth: 8 }} />
      <span style={{ ...mono(8), color: 'var(--fg-3)', ...ellipsis, minWidth: 0, flexShrink: 1 }}>
        <TextSwap>{ntStarted ? 'filed — projects fixed' : 'filed with the first directive'}</TextSwap>
      </span>
      {creating && (
        <ProjectCreateDialog
          initialName={!searching && projects?.length === 0 ? search.trim() : ''}
          onClose={() => {
            setCreating(false)
            trigger.current?.focus()
          }}
          onCreated={(project) => {
            setCreating(false)
            setNtProjects(ntProjects.some(selected => selected.id === project.id) ? ntProjects : [...ntProjects, project])
            setSearch('')
            setQuery('')
            trigger.current?.focus()
          }}
        />
      )}
    </div>
  )
}

function ProjectOption({
  name,
  subtitle,
  on,
  primary = false,
  onPick,
}: {
  name: string
  subtitle: string
  on: boolean
  primary?: boolean
  onPick: () => void
}) {
  return (
    <button
      type="button"
      data-gateway-option
      aria-pressed={on}
      aria-label={on ? `Remove ${name}` : undefined}
      onClick={(e) => {
        e.stopPropagation()
        onPick()
      }}
      className="trk-project-option hov-wash"
      style={{
        background: primary ? 'color-mix(in srgb, var(--color-accent) 18%, transparent)' : on ? 'color-mix(in srgb, var(--color-accent) 7%, transparent)' : 'transparent',
      }}
    >
      <span style={{ display: 'flex', alignItems: 'center', gap: 8, width: '100%' }}>
        <Icon name="folder" size={12} style={{ flexShrink: 0, color: on ? 'var(--color-accent)' : 'var(--fg-2)' }} />
        <span style={{ ...mono(10, 700), ...ellipsis, flex: 1, minWidth: 0, color: on ? 'var(--color-accent)' : 'var(--fg-1)' }}>{name}</span>
        {primary && <span style={{ ...mono(8), color: 'var(--color-accent)' }}>primary</span>}
        {on && <span aria-hidden="true" style={{ ...mono(12), width: 20, flexShrink: 0, textAlign: 'center', color: 'var(--fg-2)' }}>×</span>}
      </span>
      {subtitle && <span style={{ ...mono(8), color: 'var(--fg-3)', lineHeight: 1.55, paddingLeft: 20, ...ellipsis }}>{subtitle}</span>}
    </button>
  )
}
