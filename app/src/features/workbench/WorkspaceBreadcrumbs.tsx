import { Fragment, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Icon } from '@/components/Icon'
import { useWorkbench } from '@/state/workbench'
import type { FileTab } from './contents'
import { FileIcon } from './FileIcon'
import { WorkspaceExplorer } from './WorkspaceExplorer'
import { SymbolMark, SymbolOutline } from './SymbolOutline'
import type { DocumentSymbol } from './symbols'

const noSymbols: DocumentSymbol[] = []

export function WorkspaceBreadcrumbs({ file, path, source }: {
  file: FileTab; path: string
  source?: { rows: string[]; line: number; partial: boolean; jump: (line: number) => void }
}) {
  const [popup, setPopup] = useState<{ index: number; trigger: HTMLButtonElement; left: number } | null>(null)
  const trail = useRef<HTMLDivElement>(null)
  const parts = path.split('/')
  const names = parts.slice(2)
  const directory = popup ? parts.slice(0, popup.index + 2).join('/') : ''
  const rows = source?.rows
  const active = useWorkbench(s => {
    const right = s.split ? s.shownFile.right : null
    return (right && (s.activeFile === right || !s.shownFile.left) ? right : s.shownFile.left) === file.id
  })
  const [outline, setOutline] = useState<{ rows: string[]; symbols: DocumentSymbol[] }>()
  const symbols = outline && outline.rows === rows ? outline.symbols : noSymbols
  useEffect(() => {
    if (!rows?.length || !/\.(?:[cm]?[jt]s|[jt]sx|pyi?|jsonc?)$/i.test(file.name)) return
    const worker = new Worker(new URL('./symbols.worker.ts', import.meta.url), { type: 'module' })
    worker.onmessage = (event: MessageEvent<DocumentSymbol[]>) => {
      setOutline({ rows, symbols: event.data })
      worker.terminate()
    }
    worker.postMessage({ name: file.name, rows })
    return () => worker.terminate()
  }, [file.name, rows])
  const [picked, setPicked] = useState<DocumentSymbol>()
  const goToLine = source?.jump
  const jump = useCallback((symbol: DocumentSymbol) => {
    setPicked(symbol)
    goToLine?.(symbol.line)
  }, [goToLine])
  const scope: DocumentSymbol[] = []
  if (source) {
    for (const symbol of symbols) {
      if (symbol.line > source.line) break
      if (symbol.end >= source.line) {
        scope.length = symbol.depth
        scope.push(symbol)
        if (symbol === picked && symbol.line === source.line) break
      }
    }
  }
  const current = scope.at(-1)
  const through = source?.partial ? rows?.length : undefined
  useLayoutEffect(() => {
    if (!active || !symbols.length) return
    useWorkbench.setState({ outline: { fileId: file.id, symbols, current, through, jump } })
    return () => useWorkbench.setState({ outline: null })
  }, [active, file.id, symbols, current, through, jump])
  useLayoutEffect(() => {
    const element = trail.current!
    element.scrollLeft = element.scrollWidth
  }, [path, current, outline])

  const toggle = (index: number, trigger: HTMLButtonElement) => {
    setPopup(popup?.index === index ? null : { index, trigger, left: trigger.offsetLeft - trail.current!.scrollLeft })
  }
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
            onClick={event => toggle(index, event.currentTarget)}>
            {last && <FileIcon name={name} />}<span>{name}</span>
          </button>
        </Fragment>
      })}
      {source && symbols.length > 0 && (scope.length ? scope : [undefined]).map((symbol, depth) => <Fragment key={depth}>
        <span aria-hidden="true">›</span>
        <button type="button" aria-haspopup="listbox" aria-expanded={popup?.index === names.length + depth}
          aria-label={symbol ? `Document outline: ${symbol.kind} ${symbol.name}` : 'Document outline'}
          onClick={event => toggle(names.length + depth, event.currentTarget)}>
          {symbol ? <><SymbolMark kind={symbol.kind} /><span>{symbol.name}</span></> : <Icon name="code" />}
        </button>
      </Fragment>)}
    </div>
    {popup && <div className="trk-breadcrumb-picker" style={{ left: `clamp(0px, ${popup.left}px, 100% - 240px)` }}>
      {popup.index >= names.length ? source && <SymbolOutline key={popup.index} symbols={symbols} selected={scope[popup.index - names.length]}
        through={through}
        jump={symbol => { setPopup(null); jump(symbol) }} /> : <WorkspaceExplorer key={directory} threadId={file.threadId} picker={{
        directory: { scheme: 'vscode-remote', authority: 'octomate', path: directory, name: parts[popup.index + 1] },
        selected: directory + '/' + names[popup.index],
        pick: row => {
          dismiss()
          const target = row.resource.path
          if (target === path && !file.diff) return
          useWorkbench.getState().open({ kind: 'file', id: file.threadId + ':' + target, threadId: file.threadId,
            path: target, name: row.name, pane: file.pane })
        },
      }} />}
    </div>}
  </nav>
}
