import { label } from './text'

/** The comp's tab row: the selected label sits inside square brackets, and the
 *  unselected ones hold the brackets' space so nothing shifts as you switch. */
export function BracketTabs<Id extends string>({
  tabs,
  current,
  onPick,
  action,
  compact = false,
}: {
  tabs: { id: Id; label: string }[]
  current: Id
  onPick: (id: Id) => void
  action?: { label: string; title: string; disabled: boolean; onClick: () => void }
  compact?: boolean
}) {
  const items = action ? [...tabs, action] : tabs
  return (
    <div className="trk-bracket-tabs" style={{ display: 'flex', flexDirection: 'column' }}>
      <div style={{ display: 'flex' }}>
        {items.map((tab) => {
          const on = 'id' in tab ? tab.id === current : undefined
          return (
            <button
              key={'id' in tab ? tab.id : tab.label}
              type="button"
              aria-pressed={on}
              title={'title' in tab ? tab.title : undefined}
              disabled={'disabled' in tab && tab.disabled}
              onClick={'id' in tab ? () => onPick(tab.id) : tab.onClick}
              style={{
                flex: 1,
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                gap: compact ? 2 : 4,
                cursor: 'disabled' in tab && tab.disabled ? 'default' : 'pointer',
                ...(compact ? { padding: 0, minHeight: 30, ...label(9, '.03em') } : { paddingBottom: 10, ...label(10, '.16em') }),
                border: 0,
                background: 'transparent',
              }}
            >
              <span aria-hidden="true" style={{ opacity: on ? 1 : 0 }}>[</span>
              {tab.label}
              <span aria-hidden="true" style={{ opacity: on ? 1 : 0 }}>]</span>
            </button>
          )
        })}
      </div>
      <i aria-hidden="true" style={{ display: 'block', position: 'relative', height: 1, background: 'var(--color-border)' }}>
        <span
          className="trk-tab-indicator"
          style={{
            width: `${100 / items.length}%`,
            transform: `translateX(${tabs.findIndex((tab) => tab.id === current) * 100}%)`,
          }}
        />
      </i>
    </div>
  )
}
