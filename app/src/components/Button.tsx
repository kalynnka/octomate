import type { CSSProperties, ReactNode } from 'react'
import { TextSwap } from './TextSwap'

const variantClass: Record<string, string> = {
  outline: 'hov-panel',
  solid: 'hov-accent-fill',
  accent: 'trk-accent-button',
  ghost: 'hov-wash',
}

const variantStyle: Record<string, CSSProperties> = {
  outline: { background: 'transparent', color: 'var(--fg-1)', borderColor: 'var(--color-ink)' },
  solid: { background: 'var(--panel)', color: 'var(--on-panel)', borderColor: 'var(--color-ink)' },
  accent: {
    background: 'linear-gradient(transparent, rgb(0 0 0 / .06)), var(--trk-action-fill, var(--color-accent))',
    color: '#fff',
    borderColor: 'var(--color-accent)',
    boxShadow: 'inset 0 1px rgb(255 255 255 / .16), 0 1px 2px rgb(0 0 0 / .12)',
  },
  ghost: { background: 'transparent', color: 'var(--fg-1)', borderColor: 'transparent' },
}

/** Lonetrail Button — mono label chip with 150ms color-swap hover. */
export function Button({
  variant = 'outline',
  type = 'button',
  disabled,
  onClick,
  title,
  style,
  children,
}: {
  variant?: 'outline' | 'solid' | 'accent' | 'ghost'
  /** submit inside a form, so ↵ in any of its fields sends it */
  type?: 'button' | 'submit'
  disabled?: boolean
  onClick?: () => void
  title?: string
  style?: CSSProperties
  children: ReactNode
}) {
  return (
    <button
      type={type}
      disabled={disabled}
      onClick={onClick}
      title={title}
      className={disabled ? undefined : variantClass[variant]}
      style={{
        display: 'inline-flex',
        alignItems: 'center',
        gap: 8,
        fontFamily: 'var(--font-mono)',
        fontSize: 11,
        fontWeight: 700,
        textTransform: 'uppercase',
        letterSpacing: '0.2em',
        padding: '9px 18px',
        border: '1px solid',
        borderRadius: 'var(--radius-soft-sm)',
        cursor: disabled ? 'default' : 'pointer',
        opacity: disabled ? 0.55 : 1,
        transition: 'background var(--motion-fast) linear, color var(--motion-fast) linear, border-color var(--motion-fast) linear',
        ...variantStyle[variant],
        ...style,
      }}
    >
      {typeof children === 'string' || typeof children === 'number' ? <TextSwap>{children}</TextSwap> : children}
    </button>
  )
}
