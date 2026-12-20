import { useState } from 'react';
import { BracketTabs } from '@trunkline/components/BracketTabs';
import { CopyButton } from '@trunkline/components/CopyButton';

export interface CommandTabItem {
  id: string;
  label: string;
  command: string;
  note?: string;
}

/**
 * Interactive command switcher built directly on Trunkline's real `BracketTabs`
 * and `CopyButton` components so docs share the exact console interaction model.
 */
export function CommandTabs({ items }: { items: CommandTabItem[] }) {
  const [current, setCurrent] = useState(items[0]?.id ?? '');
  const active = items.find((item) => item.id === current) ?? items[0];
  if (!active) return null;

  return (
    <div
      className="not-content"
      style={{
        margin: '1.15rem 0',
        border: '1px solid var(--line-divider)',
        background: 'var(--card-bg)',
        boxShadow: 'var(--shadow-soft)',
      }}
    >
      <div style={{ padding: '0.65rem 0.75rem 0', background: 'var(--trk-wash)' }}>
        <BracketTabs
          tabs={items.map((item) => ({ id: item.id, label: item.label }))}
          current={active.id}
          onPick={setCurrent}
        />
      </div>
      <div
        style={{
          position: 'relative',
          display: 'flex',
          alignItems: 'flex-start',
          gap: '0.75rem',
          padding: '0.9rem 1rem',
          background: 'var(--surface-raised)',
        }}
      >
        <pre
          style={{
            flex: 1,
            minWidth: 0,
            margin: 0,
            padding: 0,
            border: 0,
            background: 'transparent',
            overflowX: 'auto',
            fontFamily: 'var(--font-mono)',
            fontSize: 13,
            fontWeight: 400,
            lineHeight: 1.65,
            color: 'var(--color-ink)',
          }}
        >
          <code style={{ background: 'transparent', border: 0, padding: 0, font: 'inherit' }}>
            {active.command}
          </code>
        </pre>
        <CopyButton text={active.command} label={`Copy ${active.label} command`} />
      </div>
      {active.note && (
        <div
          style={{
            padding: '0.6rem 1rem',
            borderTop: '1px solid var(--line-divider)',
            fontSize: '0.82rem',
            lineHeight: 1.55,
            color: 'var(--fg-2)',
            background: 'var(--card-bg)',
          }}
        >
          {active.note}
        </div>
      )}
    </div>
  );
}
