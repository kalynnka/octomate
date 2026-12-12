import { useId, useLayoutEffect, useMemo, useRef, useState, type RefObject } from 'react'
import { Icon } from '@/components/Icon'
import { useAuth } from '@/state/auth'
import { useConsole } from '@/state/console'
import { useWorkbench } from '@/state/workbench'
import type { DocumentSymbol } from './symbols'

const marks = {
  class: '◇', interface: 'I', type: 'T', enum: 'E', function: 'ƒ', method: 'ƒ', variable: '𝑥', field: '#',
  object: '{}', array: '[]', string: 'abc', number: '123', boolean: '↔', null: '∅',
}

export function SymbolMark({ kind }: { kind: DocumentSymbol['kind'] }) {
  return <b aria-hidden="true" data-symbol={kind}>{marks[kind]}</b>
}

const rowHeight = 24
const defaultShare = 100 / 3

export function SidebarOutline({ files }: { files: RefObject<HTMLDivElement | null> }) {
  const outline = useWorkbench(s => s.outline)
  const userId = useAuth(s => s.user?.id)
  const preference = userId && `trk-outline-open:${userId}`
  const [open, setOpen] = useState(() => {
    try { return !preference || localStorage.getItem(preference) !== 'false' }
    catch { return true }
  })
  const [share, setShare] = useState(defaultShare)
  const drag = useRef<{ pointer: number; y: number; height: number; share: number } | null>(null)
  if (!outline) return null
  const toggle = () => {
    setOpen(!open)
    if (!preference) return
    try { localStorage.setItem(preference, String(!open)) } catch { /* Browser storage can be disabled. */ }
  }
  const resize = (value: number) => setShare(Math.max(15, Math.min(85, value)))
  return <section className="trk-sidebar-outline" aria-label="Outline" style={{ flex: open ? share / (100 - share) : 'none' }}>
    {open && <div className="trk-outline-resize hov-resize" role="separator" tabIndex={0} aria-label="Resize Outline"
      aria-orientation="horizontal" aria-valuemin={15} aria-valuemax={85} aria-valuenow={Math.round(share)}
      aria-valuetext={`${Math.round(share)}% of sidebar`}
      onDoubleClick={() => setShare(defaultShare)}
      onKeyDown={event => {
        if (!['ArrowUp', 'ArrowDown', 'Home', 'End'].includes(event.key)) return
        event.preventDefault()
        resize(event.key === 'Home' ? 15 : event.key === 'End' ? 85 : share + (event.key === 'ArrowUp' ? 5 : -5))
      }}
      onPointerDown={event => {
        if (!event.isPrimary || event.button !== 0) return
        const height = event.currentTarget.parentElement!.getBoundingClientRect().bottom - files.current!.getBoundingClientRect().top
        drag.current = { pointer: event.pointerId, y: event.clientY, height, share }
        event.preventDefault()
        event.currentTarget.setPointerCapture(event.pointerId)
      }}
      onPointerMove={event => {
        const start = drag.current
        if (start?.pointer === event.pointerId) resize(start.share + (start.y - event.clientY) / start.height * 100)
      }}
      onLostPointerCapture={() => { drag.current = null }} />}
    <button type="button" className="trk-outline-heading" aria-expanded={open} onClick={toggle}>
      <span className="lt-disclose" data-open={open || undefined} aria-hidden="true">›</span>Outline
      {outline.through && <small>Through line {outline.through.toLocaleString()}</small>}
    </button>
    <SymbolTree key={outline.fileId} {...outline} open={open} />
  </section>
}

function SymbolTree({ symbols, current, jump, open }: {
  symbols: DocumentSymbol[]; current?: DocumentSymbol; jump: (symbol: DocumentSymbol) => void; open: boolean
}) {
  const id = useId()
  const tree = useRef<HTMLDivElement>(null)
  const [top, setTop] = useState(0)
  const [height, setHeight] = useState(0)
  useLayoutEffect(() => {
    const element = tree.current!
    const observer = new ResizeObserver(() => setHeight(element.clientHeight))
    observer.observe(element)
    return () => observer.disconnect()
  }, [])
  const [cursor, setCursor] = useState<number>()
  const [folded, setFolded] = useState(new Set<number>())
  const branches = useMemo(() => new Set(symbols.flatMap((symbol, i) =>
    symbols[i + 1]?.depth > symbol.depth ? [i] : [])), [symbols])
  const rows = useMemo(() => {
    const visible: number[] = []
    let hiddenBelow = Infinity
    symbols.forEach((symbol, index) => {
      if (symbol.depth > hiddenBelow) return
      visible.push(index)
      hiddenBelow = folded.has(index) ? symbol.depth : Infinity
    })
    return visible
  }, [symbols, folded])
  const selected = current ? symbols.indexOf(current) : -1
  const focus = Math.max(0, rows.indexOf(cursor ?? selected))
  const start = Math.max(0, Math.floor(top / rowHeight) - 2)
  const visible = rows.slice(start, start + Math.ceil(height / rowHeight) + 5)
  useLayoutEffect(() => {
    if (!open) return
    const element = tree.current!
    const y = focus * rowHeight
    if (y < element.scrollTop) element.scrollTop = y
    else if (y + rowHeight > element.scrollTop + element.clientHeight) element.scrollTop = y + rowHeight - element.clientHeight
    setTop(element.scrollTop)
  }, [focus, rows, open])
  const toggle = (index: number) => {
    const next = new Set(folded)
    if (next.has(index)) next.delete(index)
    else next.add(index)
    setFolded(next)
  }
  const select = (index: number) => {
    if (window.matchMedia('(max-width: 599px), (max-height: 519px) and (max-width: 999px)').matches) useConsole.getState().actions.closeOverlays()
    jump(symbols[index])
  }
  const collapsed = rows.every(index => !branches.has(index) || folded.has(index))
  return <>
    {open && !!branches.size && <button type="button" className="trk-outline-fold" aria-label={collapsed ? 'Expand all symbols' : 'Collapse all symbols'}
      onClick={() => setFolded(collapsed ? new Set() : branches)}>
      <Icon name={collapsed ? 'expand' : 'collapse'} size={12} />
    </button>}
    <div ref={tree} role="tree" hidden={!open} tabIndex={0} aria-label="Document symbols"
      aria-activedescendant={visible.includes(rows[focus]) ? id + '-' + rows[focus] : undefined}
      onScroll={event => setTop(event.currentTarget.scrollTop)} onBlur={() => setCursor(undefined)}
      onKeyDown={event => {
        const index = rows[focus]
        const branch = branches.has(index)
        switch (event.key) {
          case 'ArrowDown': setCursor(rows[focus + 1] ?? index); break
          case 'ArrowUp': setCursor(rows[focus - 1] ?? index); break
          case 'Home': setCursor(rows[0]); break
          case 'End': setCursor(rows.at(-1)); break
          case 'ArrowRight':
            if (branch && folded.has(index)) toggle(index)
            else if (branch) setCursor(rows[focus + 1])
            break
          case 'ArrowLeft':
            if (branch && !folded.has(index)) toggle(index)
            else setCursor(rows.findLast(i => i < index && symbols[i].depth < symbols[index].depth) ?? index)
            break
          case 'Enter': case ' ': select(index); break
          default: return
        }
        event.preventDefault()
      }}>
      <div role="none" style={{ height: rows.length * rowHeight, paddingTop: start * rowHeight }}>
        {visible.map((index, offset) => {
          const symbol = symbols[index]
          const branch = branches.has(index)
          return <div key={index} id={id + '-' + index} role="treeitem" aria-level={symbol.depth + 1}
            aria-label={symbol.name} aria-description={`${symbol.kind}, line ${symbol.line}`}
            aria-expanded={branch ? !folded.has(index) : undefined} aria-selected={selected === index}
            data-focused={start + offset === focus || undefined}
            style={{ height: rowHeight, paddingLeft: 8 + Math.min(symbol.depth, 10) * 14 }}
            onClick={() => select(index)}>
            <span aria-hidden="true" className="lt-disclose" data-open={branch && !folded.has(index) || undefined}
              onClick={branch ? event => { event.stopPropagation(); setCursor(index); toggle(index) } : undefined}>{branch && '›'}</span>
            <SymbolMark kind={symbol.kind} /><span className="trk-workbench-tree-name">{symbol.name}</span>
            {symbol.detail && <small>{symbol.detail}</small>}
          </div>
        })}
      </div>
    </div>
  </>
}

export function SymbolOutline({ symbols, selected, through, jump }: {
  symbols: DocumentSymbol[]; selected?: DocumentSymbol; through?: number; jump: (symbol: DocumentSymbol) => void
}) {
  const id = useId()
  const list = useRef<HTMLDivElement>(null)
  const [filter, setFilter] = useState('')
  const [index, setIndex] = useState(selected ? symbols.indexOf(selected) : 0)
  const [top, setTop] = useState(0)
  const query = filter.trim().toLowerCase()
  const matches = query ? symbols.filter(symbol => symbol.name.toLowerCase().includes(query)) : symbols
  const active = Math.min(index, matches.length - 1)
  const start = Math.max(0, Math.floor(top / rowHeight) - 2)
  const visible = matches.slice(start, start + 16)
  useLayoutEffect(() => {
    const element = list.current!
    const y = active * rowHeight
    if (y < element.scrollTop) element.scrollTop = y
    else if (y + rowHeight > element.scrollTop + element.clientHeight) element.scrollTop = y + rowHeight - element.clientHeight
    setTop(element.scrollTop)
  }, [active, filter])

  return <div className="trk-symbol-outline">
    <label><Icon name="search" size={11} />
      <input autoFocus role="combobox" aria-label="Filter symbols" placeholder="Filter symbols…" value={filter}
        aria-expanded="true" aria-controls={id} aria-autocomplete="list"
        aria-activedescendant={active >= start && active < start + visible.length ? id + '-' + active : undefined}
        onChange={event => { setFilter(event.target.value); setIndex(0) }}
        onKeyDown={event => {
          if (event.nativeEvent.isComposing || !matches.length) return
          switch (event.key) {
            case 'ArrowDown': setIndex((active + 1) % matches.length); break
            case 'ArrowUp': setIndex((active + matches.length - 1) % matches.length); break
            case 'Enter': jump(matches[active]); break
            default: return
          }
          event.preventDefault()
        }} />
    </label>
    <div ref={list} id={id} role="listbox" aria-label="Document outline" onScroll={event => setTop(event.currentTarget.scrollTop)}>
      <div role="none" style={{ height: matches.length * rowHeight, paddingTop: start * rowHeight }}>
        {visible.map((symbol, offset) => <div key={start + offset} role="option" id={id + '-' + (start + offset)}
          aria-posinset={start + offset + 1} aria-setsize={matches.length} aria-selected={start + offset === active}
          aria-label={`${symbol.kind} ${symbol.name}, line ${symbol.line}`}
          style={{ height: rowHeight, paddingLeft: 8 + Math.min(symbol.depth, 8) * 12 }}
          onMouseDown={event => event.preventDefault()} onClick={() => jump(symbol)}>
          <SymbolMark kind={symbol.kind} /><span>{symbol.name}</span><small>{symbol.line}</small>
        </div>)}
      </div>
    </div>
    {!matches.length && <p role="status">No matching symbols</p>}
    {through && <p>Outline through line {through.toLocaleString()}</p>}
  </div>
}
