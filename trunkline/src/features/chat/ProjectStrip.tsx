import { useConsole } from '@/state/console'
import { Icon } from '@/components/Icon'
import { TextSwap } from '@/components/TextSwap'
import { ellipsis, label, mono } from '@/components/text'

/**
 * Where this thread's work lives: the project it is filed under when one claims
 * its directory, and the directory itself either way. A native session that no
 * project holds still has somewhere to open, so the strip renders on the
 * directory rather than on the filing.
 */
export function ProjectStrip() {
  const project = useConsole((s) => s.detail?.project)
  const projects = useConsole((s) => s.detail?.reads?.projects)
  const vscode = useConsole((s) => s.detail?.vscode)
  const vsLaunch = useConsole((s) => s.vsLaunch)
  const { vsOpen } = useConsole((s) => s.actions)
  const dir = vscode?.dir ?? project?.path
  if (!dir) return null
  return (
    <div
      id="trk-projstrip"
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
          color: project ? 'var(--color-accent)' : 'var(--fg-3)',
          lineHeight: 1,
        }}
      >
        ⌗
      </span>
      <TextSwap
        title={project ? `Projects: ${projects?.map(selected => selected.name).join(', ') ?? project.name} — primary: ${project.name}` : 'no project claims this directory — the session ran here all the same'}
        style={{ ...(project ? { ...mono(9, 700), letterSpacing: '.08em', color: 'var(--fg-1)' } : { ...label(8, '.12em'), color: 'var(--fg-3)' }), whiteSpace: 'nowrap', flexShrink: 0 }}
      >{project ? `${project.name}${projects && projects.length > 1 ? ` +${projects.length - 1}` : ''}` : 'no project'}</TextSwap>
      {project?.worktree && (
        <span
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
          <Icon name="gitBranch" size={10} />
          worktree
        </span>
      )}
      <TextSwap style={{ ...mono(8.5), color: 'var(--fg-3)', ...ellipsis, minWidth: 0, flexShrink: 1 }}>{dir}</TextSwap>
      {project?.cwd && (
        <span
          title="where the last run ran — inside this tree, below its root"
          style={{ ...mono(8.5), color: 'var(--fg-2)', whiteSpace: 'nowrap', flexShrink: 0 }}
        >
          <TextSwap>{`↳ ${project.cwd}`}</TextSwap>
        </span>
      )}
      {/* Unset git state is unknown, not absent: no endpoint reports it yet, and
          "no git" would be a claim about the tree nothing here has checked. */}
      {project?.git !== undefined && (
        <>
          <span style={{ width: 1, height: 14, background: 'var(--trk-vline)', flexShrink: 0 }} />
          {project.git ? (
            <span title="git state of the shared tree" style={{ display: 'inline-flex', alignItems: 'center', gap: 5, flexShrink: 0 }}>
              <Icon name="gitBranch" size={11} style={{ color: 'var(--fg-2)' }} />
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
      {vsLaunch && (
        <span style={{ ...label(8, '.1em'), color: 'var(--info-strong)', whiteSpace: 'nowrap', flexShrink: 0, animation: 'trkPulse 1s infinite' }}>
          ⌁ vscode:// — handing over
        </span>
      )}
      {vscode && (
        <span
          onClick={vsOpen}
          title={
            vscode.session
              ? `Open ${dir} in VS Code and reopen this session in its extension`
              : `Open ${dir} in VS Code`
          }
          className="hov-info-fill"
          style={{
            display: 'inline-flex',
            alignItems: 'center',
            gap: 6,
            ...label(8, '.12em'),
            color: 'var(--info-strong)',
            border: '1px solid var(--info)',
            padding: '0 8px',
            height: 20,
            boxSizing: 'border-box',
            cursor: 'pointer',
            flexShrink: 0,
          }}
        >
          <Icon name="code" size={11} strokeWidth={2.4} />
          VS Code
        </span>
      )}
    </div>
  )
}
