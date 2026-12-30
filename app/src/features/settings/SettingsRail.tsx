import { useConsole } from '@/state/console'
import { isDesktopApp } from '@/lib/desktop'
import { useRailDrag } from '@/lib/useRailDrag'
import { ellipsis, label, microSection, mono } from '@/components/text'
import { settingsCategories, settingsHints, settingsOrder } from './sections'

/** Management rail — the Settings sections index beside the sidebar. */
export function SettingsRail() {
  const mgmtOpen = useConsole((s) => s.mgmtOpen)
  const mgmtSec = useConsole((s) => s.mgmtSec)
  const railDrag = useConsole((s) => s.railDrag)
  const mgmtW = useConsole((s) => s.widths.mgmt)
  const { toggleSettings, setSettingsSection } = useConsole((s) => s.actions)
  const dragStart = useRailDrag('mgmt', 'trk-mgmt-panel', 180, 420)

  return (
    <aside
      id="trk-mgmt-panel"
      className="trk-rail"
      data-folded={mgmtOpen ? undefined : ''}
      data-dragging={railDrag === 'mgmt' ? 'true' : undefined}
      style={{
        width: mgmtW ? `${mgmtW}px` : 'clamp(200px,21vw,272px)',
        flexShrink: 0,
        display: 'flex',
        flexDirection: 'column',
        minHeight: 0,
        position: 'relative',
        backgroundColor: 'var(--card-bg)',
        boxShadow: 'inset -1px 0 0 var(--line-divider)',
      }}
    >
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          gap: 8,
          padding: '0 14px',
          height: 'var(--trk-head-h, 44px)',
          boxSizing: 'border-box',
          borderBottom: '1px solid var(--line-divider)',
          flexShrink: 0,
        }}
      >
        <span style={{ ...label(10, '.22em'), color: 'var(--fg-1)', lineHeight: '17px' }}>
          Settings
        </span>
        <span style={{ ...label(8, '.14em'), color: 'var(--fg-3)', ...ellipsis, minWidth: 0 }}>
          serves the chat
        </span>
        <span style={{ flex: 1 }} />
        <span
          onClick={toggleSettings}
          title="Collapse"
          className="trk-action hov-border-line"
          style={{
            width: 20,
            height: 20,
            flexShrink: 0,
            display: 'inline-flex',
            alignItems: 'center',
            justifyContent: 'center',
            cursor: 'pointer',
            color: 'var(--fg-2)',
            fontFamily: 'var(--font-display)',
            fontSize: 12,
            border: '1px solid transparent',
          }}
        >
          ←
        </span>
      </div>
      <div style={{ flex: 1, overflowY: 'auto', minHeight: 0, paddingBottom: 8 }}>
        {settingsCategories.map((category, categoryIndex) => {
          const headingId = `trk-settings-cat-${category.id}`
          return (
            <div
              key={category.id}
              role="group"
              aria-labelledby={headingId}
              style={{
                marginTop: categoryIndex === 0 ? 0 : 8,
                borderTop: categoryIndex === 0 ? undefined : '1px solid var(--line-divider)',
              }}
            >
              <div
                id={headingId}
                className={categoryIndex === 0 ? 'trk-settings-overview trk-dot-grid' : undefined}
                style={{
                  ...microSection,
                  color: 'var(--fg-3)',
                  display: 'flex',
                  alignItems: 'center',
                  padding: '8px 16px',
                }}
              >
                {category.label}
              </div>
              {categoryIndex === 0 && <div className="trk-settings-stripe" />}
              {category.sections.map((section) => {
                if (section.id === 'channels') return null
                if (section.desktopOnly && !isDesktopApp()) return null
                if (section.id === 'config' && !window.octomateDesktop?.config) return null
                const on = mgmtSec === section.id
                const index = settingsOrder.indexOf(section.id) + 1
                return (
                  <button
                    key={section.id}
                    type="button"
                    aria-current={on ? 'page' : undefined}
                    onClick={() => setSettingsSection(section.id)}
                    className="hov-wash"
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      gap: 12,
                      padding: '9px 16px 9px 13px',
                      width: '100%',
                      border: 0,
                      textAlign: 'left',
                      cursor: 'pointer',
                      borderLeft: `3px solid ${on ? 'var(--color-accent)' : 'transparent'}`,
                      background: on ? 'var(--card-bg-hover)' : 'transparent',
                    }}
                  >
                    <span
                      style={{
                        ...mono(10, 700),
                        letterSpacing: '.1em',
                        color: on ? 'var(--color-accent)' : 'var(--fg-3)',
                        width: 26,
                        flexShrink: 0,
                      }}
                    >
                      {`${section.label.charAt(0)}${String(index).padStart(2, '0')}`}
                    </span>
                    <span
                      style={{
                        ...mono(12, on ? 700 : 500),
                        color: on ? 'var(--fg-1)' : 'var(--trk-settings-item-fg)',
                        flexShrink: 0,
                      }}
                    >
                      {section.label}
                    </span>
                    <span style={{ flex: 1 }} />
                    <span style={{ ...mono(8), color: 'var(--fg-3)', ...ellipsis, minWidth: 0, flexShrink: 1 }}>
                      {settingsHints[section.id]}
                    </span>
                    {on && (
                      <i
                        style={{
                          width: 6,
                          height: 6,
                          borderRadius: 9999,
                          background: 'var(--color-accent)',
                          flexShrink: 0,
                        }}
                      />
                    )}
                  </button>
                )
              })}
            </div>
          )
        })}
      </div>
      <a
        href="https://kalynnka.github.io/octomate/"
        target="_blank"
        rel="noopener noreferrer"
        title="Documentation (opens in a new tab)"
        aria-label="Documentation (opens in a new tab)"
        className="hov-wash"
        style={{
          display: 'flex',
          alignItems: 'center',
          gap: 12,
          padding: '0 16px 0 13px',
          height: 'var(--trk-footer-h)',
          width: '100%',
          boxSizing: 'border-box',
          flexShrink: 0,
          borderBottom: 0,
          borderLeft: '3px solid transparent',
          textDecoration: 'none',
        }}
      >
        <span
          style={{
            ...mono(10, 700),
            letterSpacing: '.1em',
            color: 'var(--fg-3)',
            width: 26,
            flexShrink: 0,
          }}
        >
          {`D${String(settingsOrder.length + 1).padStart(2, '0')}`}
        </span>
        <span style={{ ...mono(12, 500), color: 'var(--fg-2)', flexShrink: 0 }}>
          Docs
        </span>
        <span style={{ flex: 1 }} />
        <span style={{ ...mono(8), color: 'var(--fg-3)', ...ellipsis, minWidth: 0, flexShrink: 1 }}>
          new tab <span aria-hidden="true">↗</span>
        </span>
      </a>
      <span
        onMouseDown={dragStart}
        title="Drag to resize"
        className="hov-resize"
        style={{ position: 'absolute', top: 0, right: 0, bottom: 0, width: 6, cursor: 'col-resize', zIndex: 40 }}
      />
    </aside>
  )
}
