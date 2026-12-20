import { useState } from 'react';
import { CopyButton } from '@trunkline/components/CopyButton';

export interface PromptFoldProps {
  expandLabel: string;
  collapseLabel: string;
  copyLabel: string;
  prompt: string;
}

/**
 * Collapsible prompt banner with an inline Trunkline `CopyButton` so readers
 * can copy the full prompt in one click without expanding it first.
 */
export function PromptFold({
  expandLabel,
  collapseLabel,
  copyLabel,
  prompt,
}: PromptFoldProps) {
  const [open, setOpen] = useState(false);

  return (
    <div className="lt-prompt-fold not-content" data-open={open ? '' : undefined}>
      <div className="lt-prompt-bar">
        <button
          type="button"
          className="lt-prompt-toggle"
          aria-expanded={open}
          onClick={() => setOpen((prev) => !prev)}
        >
          <svg
            className="lt-prompt-caret"
            width="13"
            height="13"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="2.2"
            strokeLinecap="round"
            strokeLinejoin="round"
            aria-hidden="true"
          >
            <path d="m9 18 6-6-6-6" />
          </svg>
          <span className="lt-prompt-title">{open ? collapseLabel : expandLabel}</span>
        </button>
        <CopyButton text={prompt} label={copyLabel} className="lt-prompt-copy">
          <span>{copyLabel}</span>
        </CopyButton>
      </div>
      {open && (
        <pre className="lt-prompt-body">
          <code>{prompt}</code>
        </pre>
      )}
    </div>
  );
}
