import { useCallback, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Button } from '@/components/Button'
import { Skeleton } from '@/components/Skeleton'
import { Table } from '@/components/Table'
import type { TableColumn } from '@/components/Table'
import { Refusal } from '@/features/auth/parts'
import { refusalText } from '@/lib/api/auth'
import { readSkillFile, skillFileUrl } from '@/lib/api/skills'
import type { ApiSkill, ApiSkillPack } from '@/lib/api/skills'
import { closeDialog } from '@/lib/dialog'
import { useDialogDrag } from '@/lib/useDialogDrag'
import { useAuth } from '@/state/auth'
import { SkillInstallDialog } from './SkillInstallDialog'
import { SkillFileTree } from './SkillFileTree'
import { SkillFilePreview } from './SkillFilePreview'
import { SkillManifest } from './SkillManifest'
import { SkillRemoval } from './SkillRemoval'
import { useSkillDialogLayout } from './useSkillDialogLayout'

function SkillDetails({ skill, onClose }: { skill: ApiSkill; onClose: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null)
  const drag = useDialogDrag(dialog)
  const userId = useAuth(state => state.user?.id)
  useSkillDialogLayout(dialog, userId)
  const [path, setPath] = useState('SKILL.md')
  const [view, setView] = useState<'file' | 'manifest'>('manifest')
  const contents = useQuery({
    queryKey: ['skill-file', skill.id, path],
    queryFn: () => readSkillFile(skill.id, path),
    enabled: view === 'file',
    retry: false,
  })
  const { frontmatter, files } = skill.manifest
  const close = () => void closeDialog(dialog.current, onClose)
  const preview = contents.isPending ? <Skeleton label="Loading file" lines={6} />
    : contents.isError ? <div role="alert"><Refusal>{refusalText(contents.error) ?? 'Could not load this file.'}</Refusal></div>
      : contents.data === null ? <p className="trk-dialog-hint">Binary file. Download it to inspect its contents.</p>
        : <SkillFilePreview key={path} path={path} text={contents.data} />

  return (
    <dialog ref={dialog} className="trk-dialog trk-skill-dialog" aria-labelledby="skill-details-title"
      onCancel={event => { event.preventDefault(); close() }}>
      <div className="trk-dialog-layout">
        <aside className="trk-dialog-panel">
          <h2 id="skill-details-title">{frontmatter.name}</h2>
          <p className="trk-skill-summary" title={frontmatter.description}>{frontmatter.description}</p>
          <nav className="trk-skill-navigation" aria-label="Skill files">
            <button type="button" className="trk-skill-manifest-link" aria-current={view === 'manifest' ? 'page' : undefined}
              onClick={() => setView('manifest')}>Manifest</button>
            <h3>Files <span>({Object.keys(files).length})</span></h3>
            <SkillFileTree paths={Object.keys(files)} selected={view === 'file' ? path : null} onSelect={selected => {
              setPath(selected)
              setView('file')
            }} />
          </nav>
          <SkillRemoval skill={skill} onRemoved={onClose} />
        </aside>
        <div className="trk-dialog-main">
          <header className="trk-dialog-header" {...drag}>
            <span className="trk-skill-current-file" title={view === 'manifest' ? 'Manifest' : path}>{view === 'manifest' ? 'Manifest' : path}</span>
            <button type="button" className="trk-dialog-close hov-wash" aria-label="Close skill manager" onClick={close}>×</button>
          </header>
          {view === 'manifest' ? <SkillManifest skill={skill} onSelect={selected => {
            setPath(selected)
            setView('file')
          }} /> : <>
            <div className="trk-skill-file-controls">
              <span>{files[path].size.toLocaleString()} bytes</span>
              <a href={skillFileUrl(skill.id, path)} download={path.split('/').at(-1)}>Download file</a>
            </div>
            {preview}
          </>}
        </div>
      </div>
    </dialog>
  )
}

export function SkillsPanel({ packs, loading, error, packId, onPackChange }: {
  packs: ApiSkillPack[] | undefined
  loading: boolean
  error: Error | null
  packId: string | null
  onPackChange: (id: string | null) => void
}) {
  const [installing, setInstalling] = useState(false)
  const [installedName, setInstalledName] = useState('')
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [direction, setDirection] = useState<'forward' | 'back' | null>(null)
  const touchStart = useRef<{ x: number; y: number } | null>(null)
  const wheelSwipe = useRef({ distance: 0, time: 0 })
  const pack = packs?.find(item => item.id === packId)
  const selected = packs?.flatMap(item => item.skills).find(skill => skill.id === selectedId)
  const rows = pack?.skills ?? packs?.flatMap<ApiSkill | ApiSkillPack>(item => item.skills.length === 1 ? item.skills : [item]) ?? []
  const focusLevel = useCallback((element: HTMLElement | null) => {
    if (element && direction) element.focus({ preventScroll: true })
  }, [direction])
  const inspect = (item: ApiSkill | ApiSkillPack) => {
    if ('skills' in item) {
      setDirection('forward')
      onPackChange(item.id)
    } else setSelectedId(item.id)
  }
  const back = () => {
    touchStart.current = null
    wheelSwipe.current = { distance: 0, time: 0 }
    setDirection('back')
    onPackChange(null)
  }
  const columns: TableColumn<ApiSkill | ApiSkillPack>[] = [
    { key: 'name', label: 'Name', mono: true, width: 260, render: item => {
      const name = 'skills' in item ? item.name : item.manifest.frontmatter.name
      return <span className="trk-skill-name">
        <strong title={name}>{name}</strong>
        {'skills' in item && <span className="trk-skill-pack-count">{item.skills.length} skills</span>}
      </span>
    } },
    { key: 'description', label: 'Description', render: item => 'skills' in item
      ? <span className="trk-skill-description" title={item.description ?? undefined}>{item.description || '—'}</span>
      : <span className="trk-skill-description" title={item.manifest.frontmatter.description}>{item.manifest.frontmatter.description}</span> },
    { key: 'files', label: 'Files', mono: true, width: 54, render: item => 'skills' in item
      ? item.skills.reduce((total, skill) => total + Object.keys(skill.manifest.files).length, 0)
      : Object.keys(item.manifest.files).length },
    { key: 'installed', label: 'Installed', mono: true, width: 184, render: item => <time dateTime={item.created_at}>{new Date(item.created_at).toLocaleString()}</time> },
    { key: 'manage', label: 'Inspect', ariaLabel: 'Inspect', width: 80, render: item => <div className="trk-skill-actions"><Button onClick={() => inspect(item)}>Manage</Button></div> },
    { key: 'delete', label: '', ariaLabel: 'Delete', width: 110, render: item => <SkillRemoval compact skill={item} onRemoved={() => setSelectedId(null)} /> },
  ]

  return (
    <>
      <p className="trk-settings-note">These skills belong to your account. Manage their instructions and supporting files.</p>
      {installedName && <p className="trk-settings-note" role="status">Installed {installedName}.</p>}
      <button type="button" className="trk-create-button hov-accent-border-wash" onClick={() => {
        setInstalledName('')
        setInstalling(true)
      }}>+ Install skill</button>
      {packs || !error ? <div className="trk-skill-browser">
        <section key={pack?.id ?? 'root'} className="trk-skill-level" data-direction={direction ?? undefined}
          tabIndex={-1} aria-label={pack ? `${pack.name} skills` : 'Installed skills'}
          ref={focusLevel}
          onTouchStart={event => {
            touchStart.current = null
            if (!pack || event.touches.length !== 1 || !(event.target instanceof Element)) return
            if (event.target.closest('button, a, input') || (event.target.closest('.trk-table-scroll')?.scrollLeft ?? 0) > 0) return
            touchStart.current = { x: event.touches[0].clientX, y: event.touches[0].clientY }
          }}
          onTouchMove={event => { if (event.touches.length !== 1) touchStart.current = null }}
          onTouchCancel={() => { touchStart.current = null }}
          onTouchEnd={event => {
            const start = touchStart.current
            touchStart.current = null
            if (!pack || !start || event.changedTouches.length !== 1) return
            const dx = event.changedTouches[0].clientX - start.x
            const dy = event.changedTouches[0].clientY - start.y
            if (dx >= 72 && dx > Math.abs(dy) * 2) back()
          }}
          onWheel={event => {
            if (!pack || event.ctrlKey || !(event.target instanceof Element)) return
            if (event.deltaX >= 0 || Math.abs(event.deltaX) <= Math.abs(event.deltaY) * 2 || (event.target.closest('.trk-table-scroll')?.scrollLeft ?? 0) > 0) {
              wheelSwipe.current.distance = 0
              return
            }
            const now = event.timeStamp
            if (now - wheelSwipe.current.time > 200) wheelSwipe.current.distance = 0
            wheelSwipe.current.time = now
            wheelSwipe.current.distance += -event.deltaX
            if (wheelSwipe.current.distance >= 72) back()
          }}>
          {pack && <nav className="trk-skill-breadcrumb" aria-label="Skill pack">
            <Button variant="ghost" title="Back to all skills" style={{ padding: '4px 9px', fontSize: 20, fontWeight: 400, lineHeight: 1 }} onClick={back}>
              <span role="img" aria-label="Back to all skills">←</span>
            </Button>
            <strong>{pack.name}</strong>
            <span>{pack.skills.length} skills</span>
          </nav>}
          <Table className="trk-skill-table" columns={columns} rows={rows} rowKey={item => item.id}
            loading={loading} onRowClick={inspect} dense empty="No skills installed yet." />
        </section>
      </div>
        : <div role="alert"><Refusal>{refusalText(error) ?? 'Could not load your skills.'}</Refusal></div>}
      {installing && <SkillInstallDialog onClose={() => setInstalling(false)} onInstalled={pack => {
        setInstalledName(pack.name)
        setSelectedId(pack.skills.length === 1 ? pack.skills[0].id : null)
        if (packId) setDirection('back')
        onPackChange(null)
        setInstalling(false)
      }} />}
      {selected && <SkillDetails key={selected.id} skill={selected} onClose={() => setSelectedId(null)} />}
    </>
  )
}
