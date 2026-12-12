import { Fragment, useLayoutEffect, useRef, useState } from 'react'
import { useWorkbench } from '@/state/workbench'
import type { FileTab } from './contents'
import { FileIcon } from './FileIcon'
import { WorkspaceExplorer } from './WorkspaceExplorer'

export function WorkspaceBreadcrumbs({ file, path }: { file: FileTab; path: string }) {
  const [popup, setPopup] = useState<{ index: number; trigger: HTMLButtonElement; left: number } | null>(null)
  const trail = useRef<HTMLDivElement>(null)
  const parts = path.split('/')
  const names = parts.slice(2)
  const directory = popup ? parts.slice(0, popup.index + 2).join('/') : ''
  useLayoutEffect(() => {
    const element = trail.current!
    element.scrollLeft = element.scrollWidth
  }, [path])

  const dismiss = () => {
    popup?.trigger.focus({ preventScroll: true })
    setPopup(null)
  }
  return <nav className="trk-workbench-breadcrumb" aria-label="File path"
    onBlur={event => { if (!event.currentTarget.contains(event.relatedTarget)) setPopup(null) }}
    onKeyDown={event => {
      if (event.key === 'Escape' && popup) { event.stopPropagation(); dismiss() }
    }}>
    <div ref={trail} className="trk-breadcrumb-trail">
      {names.map((name, index) => {
        const last = index === names.length - 1
        return <Fragment key={index}>
          {index > 0 && <span aria-hidden="true">›</span>}
          <button type="button" aria-haspopup="tree" aria-expanded={popup?.index === index} aria-current={last ? 'page' : undefined}
            onClick={event => {
              const trigger = event.currentTarget
              setPopup(popup?.index === index ? null : { index, trigger, left: trigger.offsetLeft - trail.current!.scrollLeft })
            }}>
            {last && <FileIcon name={name} />}<span>{name}</span>
          </button>
        </Fragment>
      })}
    </div>
    {popup && <div className="trk-breadcrumb-picker" style={{ left: `clamp(0px, ${popup.left}px, 100% - 240px)` }}>
      <WorkspaceExplorer key={directory} threadId={file.threadId} picker={{
        directory: { scheme: 'vscode-remote', authority: 'octomate', path: directory, name: parts[popup.index + 1] },
        selected: directory + '/' + names[popup.index],
        pick: row => {
          dismiss()
          const target = row.resource.path
          if (target === path && !file.diff) return
          useWorkbench.getState().open({ kind: 'file', id: file.threadId + ':' + target, threadId: file.threadId,
            path: target, name: row.name, pane: file.pane })
        },
      }} />
    </div>}
  </nav>
}
