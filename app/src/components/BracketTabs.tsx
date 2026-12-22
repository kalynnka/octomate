import { label } from './text'

/** The comp's tab row: the selected label sits inside square brackets, and the
 *  unselected ones hold the brackets' space so nothing shifts as you switch. */
export function BracketTabs<Id extends string>({
  tabs,
  current,
  onPick,
  compact = false,
}: {
  tabs: { id: Id; label: string }[]
  current: Id
  onPick: (id: Id) => void
  compact?: boolean
}) {
  return (
    <div className="trk-bracket-tabs" style={{ display: 'flex', flexDirection: 'column' }}>
      <div style={{ display: 'flex' }}>
        {tabs.map((tab) => {
          const on = tab.id === current
          return (
            <button
              key={tab.id}
              type="button"
              aria-pressed={on}
              onClick={() => onPick(tab.id)}
              style={{
                flex: 1,
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                gap: compact ? 2 : 4,
                cursor: 'pointer',
                ...(compact ? { padding: 0, minHeight: 30, ...label(9, '.03em') } : { paddingBottom: 10, ...label(10, '.16em') }),
                border: 0,
                background: 'transparent',
                color: on ? 'var(--trk-settings-accent)' : 'var(--fg-3)',
              }}
            >
              <span style={{ opacity: on ? 1 : 0 }}>[</span>
              {tab.label}
              <span style={{ opacity: on ? 1 : 0 }}>]</span>
            </button>
          )
        })}
      </div>
      <i aria-hidden="true" style={{ display: 'block', position: 'relative', height: 1, background: 'var(--color-border)' }}>
        <span
          className="trk-tab-indicator"
          style={{
            width: `${100 / tabs.length}%`,
            transform: `translateX(${tabs.findIndex((tab) => tab.id === current) * 100}%)`,
          }}
        />
      </i>
    </div>
  )
}
