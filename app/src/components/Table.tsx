import { useState } from 'react'
import type { HTMLAttributes, ReactNode } from 'react'
import { Fold } from './Fold'
import { label, mono } from './text'

/** One column of a dossier table.
 *
 *  The design system's own Table reads each cell as `row[column.key]`, because
 *  the design tool hands it untyped dicts. Here the rows are typed, so a column
 *  renders its own cell and the type checker sees every one; `key` is left to be
 *  what React needs and nothing more. */
export interface TableColumn<Row> {
  key: string
  label: string
  title?: string
  /** Accessible name for a blank or symbolic column header. */
  ariaLabel?: string
  /** Render the cell in the console's data voice — codes, endpoints, counts. */
  mono?: boolean
  width?: number | string
  render: (row: Row) => ReactNode
}

function Row<R>({
  row,
  rowProps,
  columns,
  pad,
  entering,
  exiting,
  onSettled,
  onClick,
  renderDetail,
}: {
  row: R
  rowProps?: HTMLAttributes<HTMLTableRowElement>
  columns: TableColumn<R>[]
  pad: string
  entering: boolean
  exiting: boolean
  onSettled: () => void
  onClick?: (row: R) => void
  renderDetail?: (row: R) => { open: boolean; content: ReactNode }
}) {
  const [hover, setHover] = useState(false)
  const detail = renderDetail?.(row)
  const summary = (
    <tr
      {...rowProps}
      className="trk-table-row"
      data-entering={entering ? '' : undefined}
      data-exiting={exiting ? '' : undefined}
      data-clickable={onClick ? '' : undefined}
      tabIndex={onClick ? 0 : undefined}
      inert={exiting}
      aria-hidden={exiting || undefined}
      aria-expanded={detail?.open}
      onAnimationEnd={(event) => {
        if (event.target === event.currentTarget) onSettled()
      }}
      onMouseEnter={() => setHover(true)}
      onMouseLeave={() => setHover(false)}
      onClick={onClick ? event => {
        if (event.target instanceof Element && event.target.closest('button, a, input, select, textarea')) return
        onClick(row)
      } : undefined}
      onKeyDown={onClick ? event => {
        if (event.target !== event.currentTarget || (event.key !== 'Enter' && event.key !== ' ')) return
        event.preventDefault()
        onClick(row)
      } : undefined}
      style={{
        background: hover ? 'var(--card-bg-hover)' : 'transparent',
        transition: 'background .15s',
      }}
    >
      {columns.map((column) => (
        <td
          key={column.key}
          style={{
            padding: pad,
            borderBottom: '1px solid var(--line-divider)',
            textAlign: 'left',
            ...(column.mono
              ? { ...mono(12, 500), color: 'var(--fg-2)' }
              : { fontFamily: 'var(--font-sans)', fontSize: 13.5, color: 'var(--fg-1)' }),
          }}
        >
          {column.render(row)}
        </td>
      ))}
    </tr>
  )
  return (
    <>
      {summary}
      {detail && (
        <tr inert={!detail.open || exiting} aria-hidden={!detail.open || exiting || undefined}>
          <td colSpan={columns.length} style={{ padding: 0 }}>
            <Fold open={detail.open}>{detail.content}</Fold>
          </td>
        </tr>
      )}
    </>
  )
}

/** Lonetrail data table — caps-mono header over a 2px ink rule, hairline rows.
 *
 *  Wide tables scroll in their own box rather than stretching the page: the
 *  control pages sit in a column whose width the rails decide. */
export function Table<R>({
  columns,
  rows,
  dense = false,
  className,
  empty,
  loading = false,
  rowKey,
  rowProps,
  onRowClick,
  renderDetail,
}: {
  columns: TableColumn<R>[]
  rows: R[]
  dense?: boolean
  className?: string
  /** Shown in place of the body when there is nothing to list. */
  empty?: string
  /** Keeps headers and existing rows visible while data is being fetched. */
  loading?: boolean
  rowKey: (row: R) => string
  rowProps?: (row: R) => HTMLAttributes<HTMLTableRowElement> | undefined
  onRowClick?: (row: R) => void
  /** Keep the detail mounted so the fold animates in both directions. */
  renderDetail?: (row: R) => { open: boolean; content: ReactNode }
}) {
  const pad = dense ? '7px 8px' : '11px 14px'
  const [display, setDisplay] = useState(() => ({
    source: rows,
    entries: rows.map(row => ({ key: rowKey(row), row, entering: false, exiting: false })),
  }))
  if (display.source !== rows) {
    const previous = new Map(display.entries.map(entry => [entry.key, entry]))
    const keys = new Set(rows.map(rowKey))
    const entries = rows.map(row => {
      const key = rowKey(row)
      const prior = previous.get(key)
      return { key, row, entering: prior ? prior.entering || prior.exiting : true, exiting: false }
    })
    display.entries.forEach((entry, index) => {
      if (!keys.has(entry.key)) entries.splice(index, 0, { ...entry, entering: false, exiting: true })
    })
    setDisplay({ source: rows, entries })
  }
  return (
    <div className={`trk-table-scroll ${className ?? ''}`} tabIndex={0}>
      <table aria-busy={loading} style={{ borderCollapse: 'separate', borderSpacing: 0, width: '100%' }}>
        <thead style={{ position: 'sticky', top: 0, zIndex: 1 }}>
          <tr>
            {columns.map((column) => (
              <th
                key={column.key}
                scope="col"
                title={column.title}
                aria-label={column.ariaLabel}
                style={{
                  background: 'var(--card-bg-hover)',
                  ...label(10, '.15em'),
                  color: 'var(--fg-2)',
                  textAlign: 'left',
                  padding: pad,
                  width: column.width,
                  whiteSpace: 'nowrap',
                }}
              >
                {column.label}
              </th>
            ))}
          </tr>
          <tr>
            <td colSpan={columns.length} style={{ padding: 0 }}>
              <div
                className={loading ? 'lt-scanbar' : undefined}
                role={loading ? 'progressbar' : undefined}
                aria-label={loading ? 'Loading table' : undefined}
                style={{ height: 2, background: 'var(--trk-bracket)' }}
              />
            </td>
          </tr>
        </thead>
        <tbody>
          {display.entries.map((entry) => (
            <Row key={entry.key} row={entry.row} columns={columns} pad={pad}
              entering={entry.entering} exiting={entry.exiting}
              rowProps={rowProps?.(entry.row)} onClick={onRowClick} renderDetail={renderDetail}
              onSettled={() => setDisplay(current => ({
                ...current,
                entries: current.entries.flatMap(item => item.key !== entry.key ? [item]
                  : item.exiting ? [] : [{ ...item, entering: false }]),
              }))}
            />
          ))}
          {!loading && display.entries.length === 0 && (
            <tr>
              <td
                colSpan={columns.length}
                style={{
                  padding: '18px 14px',
                  textAlign: 'center',
                  ...label(8, '.18em'),
                  color: 'var(--fg-3)',
                  borderBottom: '1px solid var(--line-divider)',
                }}
              >
                {empty ?? '// nothing indexed'}
              </td>
            </tr>
          )}
        </tbody>
      </table>
    </div>
  )
}
