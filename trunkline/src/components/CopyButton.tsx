import { useEffect, useState, type ReactNode } from 'react'
import { Icon, type IconName } from './Icon'
import { TextSwap } from './TextSwap'

export function CopyButton({ text, label, className = '', children, showIcon = true, hideTitle = false, icon = 'copy' }: { text: string; label: string; className?: string; children?: ReactNode; showIcon?: boolean; hideTitle?: boolean; icon?: IconName }) {
  const [pressed, setPressed] = useState(false)
  const [result, setResult] = useState<{ status: 'copied' | 'failed' } | null>(null)
  useEffect(() => {
    if (!result) return
    const timer = window.setTimeout(() => setResult(null), 1800)
    return () => window.clearTimeout(timer)
  }, [result])
  const status = result?.status
  const feedback = status === 'copied' ? 'Copied' : status === 'failed' ? 'Copy failed' : ''
  return <button
    type="button"
    className={`trk-copy-button ${className}`}
    aria-label={label}
    title={hideTitle ? undefined : feedback || label}
    data-state={status}
    data-pressed={pressed ? '' : undefined}
    onKeyDown={event => { if (event.key === ' ' || event.key === 'Enter') setPressed(true) }}
    onKeyUp={event => { if (event.key === ' ' || event.key === 'Enter') setPressed(false) }}
    onBlur={() => setPressed(false)}
    onClick={async () => {
      try {
        await navigator.clipboard.writeText(text)
        setResult({ status: 'copied' })
      } catch {
        setResult({ status: 'failed' })
      }
    }}
  >
    {children}
    {showIcon && <Icon name={status === 'copied' ? 'check' : icon} size={12} />}
    <span role="status"><TextSwap>{feedback}</TextSwap></span>
  </button>
}
