import type { CSSProperties } from 'react'

export function Skeleton({ label, lines = 1, style }: { label: string; lines?: number; style?: CSSProperties }) {
  return <span role="status" aria-label={label} className="trk-skeleton" style={style}>
    {Array.from({ length: lines }, (_, index) => <span key={index} className="lt-skeleton" />)}
  </span>
}
