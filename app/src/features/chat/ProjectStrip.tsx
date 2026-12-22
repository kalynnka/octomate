import { useState } from 'react'
import { useConsole } from '@/state/console'
import { Icon } from '@/components/Icon'
import { Skeleton } from '@/components/Skeleton'
import { TextSwap } from '@/components/TextSwap'
import { ellipsis, label, mono } from '@/components/text'

/**
 * Where this thread's work lives: the project it is filed under when one claims
 * its directory, and the directory itself either way. A native session that no
 * project holds still has somewhere to open, so the strip renders on the
 * directory rather than on the filing.
 */
export function ProjectStrip({ loading }: { loading: boolean }) {
  const current = useConsole(s => s.detail)
  const [shown, setShown] = useState(current)
  if (current !== null && current !== shown) setShown(current)
  const detail = current ?? shown
  const project = detail?.project
  const projects = detail?.reads?.projects
  const vscode = detail?.vscode
  const dir = detail?.cwd ?? vscode?.dir ?? project?.path
  if (!dir && loading) return <div className="trk-workbench-breadcrumb-bar trk-project-placeholder">
    <Skeleton label="Loading project" style={{ width: 100 }} />
  </div>
  if (!dir) return null
  return (
    <div id="trk-projstrip" className="trk-workbench-breadcrumb-bar trk-header-roll" aria-busy={current === null}>
      <span
        style={{
          ...mono(11, 700),
          color: project ? 'var(--color-accent)' : 'var(--fg-3)',
          lineHeight: 1,
          width: 10,
          flexShrink: 0,
          textAlign: 'center',
        }}
      >
        ⌗
      </span>
      <TextSwap
        title={project ? `Projects: ${projects?.map(selected => selected.name).join(', ') ?? project.name} — primary: ${project.name}` : 'no project claims this directory — the session ran here all the same'}
        style={{ ...(project ? { fontWeight: 700, color: 'var(--fg-1)' } : { ...label(8, '.12em'), color: 'var(--fg-3)' }), ...ellipsis, maxWidth: '50%', flexShrink: 0 }}
      >{project ? `${project.name}${projects && projects.length > 1 ? ` +${projects.length - 1}` : ''}` : 'no project'}</TextSwap>
      {project?.worktree && (
        <span className="trk-badge"
          title="Persistent Git worktree checkout"
          style={{
            display: 'inline-flex',
            alignItems: 'center',
            gap: 4,
            ...label(7.5, '.1em'),
            color: 'var(--color-accent)',
            border: '1px solid color-mix(in srgb, var(--color-accent) 45%, var(--line-divider))',
            padding: '0 6px',
            height: 18,
            boxSizing: 'border-box',
            whiteSpace: 'nowrap',
            flexShrink: 0,
          }}
        >
          <Icon name="git" size={10} />
          worktree
        </span>
      )}
      <TextSwap title={dir} style={{ ...ellipsis, minWidth: 0 }}>{dir}</TextSwap>
      {/* Unset git state is unknown, not absent: no endpoint reports it yet, and
          "no git" would be a claim about the tree nothing here has checked. */}
      {project?.git !== undefined && (
        <>
          <span style={{ width: 1, height: 14, background: 'var(--trk-vline)', flexShrink: 0 }} />
          {project.git ? (
            <span title="git state of the shared tree" style={{ display: 'inline-flex', alignItems: 'center', gap: 5, flexShrink: 0 }}>
              <Icon name="git" size={11} style={{ color: 'var(--fg-2)' }} />
              <TextSwap style={{ ...mono(8.5, 700), color: 'var(--fg-1)', whiteSpace: 'nowrap' }}>{project.branch ?? ''}</TextSwap>
              <span style={{ ...mono(8.5, 700), color: project.dirty ? 'var(--color-gold)' : 'var(--color-sage)', whiteSpace: 'nowrap' }}>
                <TextSwap>{project.stat ?? ''}</TextSwap>
              </span>
            </span>
          ) : (
            <span style={{ ...mono(8), color: 'var(--fg-3)', flexShrink: 0 }}>no git</span>
          )}
        </>
      )}
      <span style={{ flex: 1, minWidth: 8 }} />
      {project?.also && (
        <span title="threads sharing this working tree" style={{ ...mono(8), color: 'var(--fg-3)', ...ellipsis, minWidth: 0, flexShrink: 1 }}>
          <TextSwap>{project.also}</TextSwap>
        </span>
      )}
    </div>
  )
}
