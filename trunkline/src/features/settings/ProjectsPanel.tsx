import { useEffect, useState } from 'react'
import { BracketTabs } from '@/components/BracketTabs'
import { Button } from '@/components/Button'
import { Icon } from '@/components/Icon'
import { Table } from '@/components/Table'
import type { TableColumn } from '@/components/Table'
import { ellipsis, mono } from '@/components/text'
import { Refusal } from '@/features/auth/parts'
import { ProjectCreateDialog, ProjectEditDialog } from '@/features/chat/ProjectCreateDialog'
import { refusalText } from '@/lib/api/auth'
import { deleteProject, updateProject } from '@/lib/api/client'
import type { ApiProjectInfo } from '@/lib/api/events'
import { useManagedProjects, type ProjectFilter } from '@/lib/api/hooks'
import { queryClient } from '@/lib/queryClient'
import { useConsole } from '@/state/console'

function ProjectAvailability({
  project,
  onChanged,
  onDeleted,
}: {
  project: ApiProjectInfo
  onChanged: (updated: ApiProjectInfo) => void
  onDeleted: (project: ApiProjectInfo) => void
}) {
  const [arming, setArming] = useState<'archive' | 'delete' | null>(null)
  const [busy, setBusy] = useState<'archive' | 'restore' | 'delete' | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (!arming || busy) return
    const timer = window.setTimeout(() => setArming(null), 3000)
    return () => window.clearTimeout(timer)
  }, [arming, busy])

  const toggle = async () => {
    if (busy) return
    setError(null)
    if (project.enabled && arming !== 'archive') {
      setArming('archive')
      return
    }
    setBusy(project.enabled ? 'archive' : 'restore')
    try {
      const updated = await updateProject(project.id, { enabled: !project.enabled })
      if (!updated.enabled) {
        const state = useConsole.getState()
        if (state.ntOn && !state.ntStarted && state.ntProjects.some(selected => selected.id === updated.id)) {
          state.actions.setNtProjects(state.ntProjects.filter(selected => selected.id !== updated.id))
        }
      }
      void queryClient.invalidateQueries({ queryKey: ['projects'] })
      void queryClient.invalidateQueries({ queryKey: ['managed-projects'] })
      onChanged(updated)
    } catch (caught) {
      setError(refusalText(caught) ?? `Could not ${project.enabled ? 'archive' : 'restore'} this project.`)
    } finally {
      setBusy(null)
      setArming(null)
    }
  }

  const remove = async () => {
    if (busy || project.enabled) return
    setError(null)
    if (arming !== 'delete') {
      setArming('delete')
      return
    }
    setBusy('delete')
    try {
      await deleteProject(project.id)
      void queryClient.invalidateQueries({ queryKey: ['projects'] })
      void queryClient.invalidateQueries({ queryKey: ['managed-projects'] })
      onDeleted(project)
    } catch (caught) {
      setError(refusalText(caught) ?? 'Could not delete this project.')
    } finally {
      setBusy(null)
      setArming(null)
    }
  }

  return (
    <div className="trk-project-availability">
      <div className="trk-project-row-actions">
        {project.enabled ? (
          <Button
            disabled={busy !== null}
            title={arming === 'archive' ? `Click again to archive ${project.name}` : `Archive ${project.name}`}
            style={{
              color: arming === 'archive' ? 'var(--trk-on-fill)' : 'color-mix(in srgb, var(--color-red) 60%, var(--fg-1))',
              borderColor: 'var(--color-red)',
              background: arming === 'archive' ? 'var(--color-red)' : 'color-mix(in srgb, var(--color-red) 10%, transparent)',
            }}
            onClick={() => void toggle()}
          >
            {busy === 'archive' ? 'Archiving…' : arming === 'archive' ? 'Confirm archive' : 'Archive'}
          </Button>
        ) : (
          <>
            <Button
              disabled={busy !== null}
              title={`Restore ${project.name}`}
              style={{
                color: 'color-mix(in srgb, var(--color-teal) 60%, var(--fg-1))',
                borderColor: 'var(--color-teal)',
                background: 'color-mix(in srgb, var(--color-teal) 10%, transparent)',
              }}
              onClick={() => void toggle()}
            >
              {busy === 'restore' ? 'Restoring…' : 'Restore'}
            </Button>
            <Button
              disabled={busy !== null}
              title={arming === 'delete' ? `Click again to permanently delete ${project.name}` : `Permanently delete ${project.name}`}
              style={{
                color: arming === 'delete' ? 'var(--trk-on-fill)' : 'color-mix(in srgb, var(--color-red) 60%, var(--fg-1))',
                borderColor: 'var(--color-red)',
                background: arming === 'delete' ? 'var(--color-red)' : 'color-mix(in srgb, var(--color-red) 10%, transparent)',
              }}
              onClick={() => void remove()}
            >
              {busy === 'delete' ? 'Deleting…' : arming === 'delete' ? 'Confirm delete' : 'Delete'}
            </Button>
          </>
        )}
      </div>
      {error && <div role="alert"><Refusal>{error}</Refusal></div>}
    </div>
  )
}

export function ProjectsPanel() {
  const [filter, setFilter] = useState<ProjectFilter>('active')
  const [search, setSearch] = useState('')
  const [query, setQuery] = useState('')
  const [creating, setCreating] = useState(false)
  const [editing, setEditing] = useState<ApiProjectInfo | null>(null)
  const [notice, setNotice] = useState<string | null>(null)

  useEffect(() => {
    const timer = setTimeout(() => setQuery(search.trim()), 200)
    return () => clearTimeout(timer)
  }, [search])

  const projectsQuery = useManagedProjects(filter, query)
  const rows = projectsQuery.data?.pages.flatMap(page => page.items)

  const columns: TableColumn<ApiProjectInfo>[] = [
    {
      key: 'name',
      label: 'Project',
      mono: true,
      width: '24%',
      render: (project) => (
        <span className="trk-project-cell-name">
          <Icon name="folder" size={13} style={{ flexShrink: 0, color: project.enabled ? 'var(--color-accent)' : 'var(--fg-3)' }} />
          <strong style={{ ...ellipsis, color: 'var(--fg-1)' }} title={project.name}>{project.name}</strong>
        </span>
      ),
    },
    {
      key: 'description',
      label: 'Description',
      render: (project) => (
        <span
          className="trk-project-cell-desc"
          title={project.description ?? undefined}
          style={{ color: project.description ? 'var(--fg-2)' : 'var(--fg-3)' }}
        >
          {project.description ?? '—'}
        </span>
      ),
    },
    {
      key: 'status',
      label: 'Status',
      mono: true,
      width: '12%',
      render: (project) => (
        <span style={{
          display: 'inline-flex', alignItems: 'center', gap: 6, fontWeight: 600,
          color: project.enabled ? 'color-mix(in srgb, var(--color-teal) 50%, var(--fg-1))' : 'var(--fg-3)',
        }}>
          <i style={{ width: 6, height: 6, background: project.enabled ? 'var(--color-teal)' : 'var(--fg-3)', display: 'block', flexShrink: 0 }} />
          {project.enabled ? 'Active' : 'Archived'}
        </span>
      ),
    },
    {
      key: 'actions',
      label: '',
      ariaLabel: 'Actions',
      width: '28%',
      render: (project) => (
        <div className="trk-project-row-actions trk-project-row-actions-end">
          <Button onClick={() => { setNotice(null); setEditing(project) }}>Edit</Button>
          <ProjectAvailability
            project={project}
            onChanged={(updated) => setNotice(updated.enabled ? `Restored ${updated.name}.` : `Archived ${updated.name}. Its files and thread bindings are retained.`)}
            onDeleted={(deleted) => setNotice(`Deleted ${deleted.name}.`)}
          />
        </div>
      ),
    },
  ]

  return (
    <section aria-label="Your projects" style={{ display: 'flex', flexDirection: 'column', flex: 1, minHeight: 0 }}>
      <div className="trk-projects-controls">
        <div style={{ flex: '0 1 320px', minWidth: 220 }}>
          <BracketTabs
            tabs={[
              { id: 'active', label: 'Active' },
              { id: 'archived', label: 'Archived' },
              { id: 'all', label: 'All' },
            ]}
            current={filter}
            onPick={(next) => {
              setFilter(next)
              setNotice(null)
            }}
          />
        </div>
        <div className="trk-projects-search">
          <Icon name="search" size={12} style={{ flexShrink: 0 }} />
          <input
            type="search"
            aria-label="Search projects"
            placeholder="Search projects…"
            value={search}
            onChange={(event) => setSearch(event.target.value)}
          />
        </div>
      </div>
      <p className="trk-settings-note">
        {filter === 'archived'
          ? 'Archived projects stay hidden from new threads. Restore a project to use it again, or delete it permanently to remove its managed volume.'
          : 'Persistent volumes owned by your account. Archiving hides a project from new threads without deleting its files.'}
      </p>
      {notice && <p className="trk-settings-note" role="status">{notice}</p>}
      <button
        type="button"
        className="trk-create-button hov-accent-border-wash"
        onClick={() => {
          setNotice(null)
          setCreating(true)
        }}
      >
        + Create project
      </button>
      {rows ? (
        <>
          <Table
            key={`${filter}:${query}`}
            className="trk-quiet-scroll trk-project-table"
            columns={columns}
            rows={rows}
            rowKey={(project) => project.id}
            dense
            empty={
              query
                ? 'No matching projects.'
                : filter === 'archived'
                  ? 'No archived projects.'
                  : 'You have not created any projects yet.'
            }
          />
          {projectsQuery.hasNextPage && (
            <div style={{ paddingTop: 10, flexShrink: 0 }}>
              <Button
                variant="ghost"
                disabled={projectsQuery.isFetchingNextPage}
                onClick={() => void projectsQuery.fetchNextPage()}
                style={{ padding: '6px 10px', ...mono(9, 700) }}
              >
                {projectsQuery.isFetchingNextPage ? 'Loading…' : 'Load more projects'}
              </Button>
            </div>
          )}
        </>
      ) : projectsQuery.isError ? (
        <div role="alert"><Refusal>{refusalText(projectsQuery.error) ?? 'Could not load your projects.'}</Refusal></div>
      ) : (
        <p className="trk-settings-note" role="status">Loading projects…</p>
      )}
      {creating && (
        <ProjectCreateDialog
          initialName={rows?.length === 0 ? search.trim() : ''}
          onClose={() => setCreating(false)}
          onCreated={(created) => {
            setCreating(false)
            setFilter('active')
            setNotice(`Created ${created.name}.`)
          }}
        />
      )}
      {editing && (
        <ProjectEditDialog
          key={editing.id}
          project={editing}
          onClose={() => setEditing(null)}
          onUpdated={(updated) => {
            setEditing(null)
            const state = useConsole.getState()
            if (state.ntOn && !state.ntStarted && state.ntProjects.some(selected => selected.id === updated.id)) {
              state.actions.setNtProjects(state.ntProjects.map(selected => selected.id === updated.id ? { ...selected, ...updated } : selected))
            }
            setNotice(`Updated ${updated.name}.`)
          }}
        />
      )}
    </section>
  )
}
