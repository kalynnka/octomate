import { useEffect, type RefObject } from 'react'

interface DialogBounds { width: number; height: number; x: number; y: number }

function isDialogBounds(value: unknown): value is DialogBounds {
  return typeof value === 'object' && value !== null
    && 'width' in value && typeof value.width === 'number' && Number.isFinite(value.width) && value.width > 0
    && 'height' in value && typeof value.height === 'number' && Number.isFinite(value.height) && value.height > 0
    && 'x' in value && typeof value.x === 'number' && Number.isFinite(value.x)
    && 'y' in value && typeof value.y === 'number' && Number.isFinite(value.y)
}

export function useSkillDialogLayout(dialog: RefObject<HTMLDialogElement | null>, userId: string | undefined) {
  useEffect(() => {
    const element = dialog.current!
    const key = `trk-skill-dialog:v1:${userId}`
    element.showModal()
    const fit = (bounds: DialogBounds) => {
      const zoom = Number(getComputedStyle(document.documentElement).zoom)
      const width = Math.min(bounds.width, innerWidth - 16)
      const height = Math.min(bounds.height, innerHeight - 16)
      const x = Math.max(8, Math.min(bounds.x, innerWidth - width - 8))
      const y = Math.max(8, Math.min(bounds.y, innerHeight - height - 8))
      Object.assign(element.style, { width: `${width / zoom}px`, height: `${height / zoom}px`, margin: '0', inset: `${y / zoom}px auto auto ${x / zoom}px` })
    }
    try {
      const saved: unknown = JSON.parse(localStorage.getItem(key) ?? 'null')
      if (isDialogBounds(saved)) fit(saved)
    } catch { /* Unavailable or invalid browser preferences do not prevent opening a skill. */ }

    let pending: DialogBounds | undefined
    let timer: number | undefined
    const save = () => {
      if (!pending || !userId) return
      try { localStorage.setItem(key, JSON.stringify(pending)) } catch { /* Browser storage can be disabled. */ }
      pending = undefined
    }
    const observer = new MutationObserver(() => {
      const { width, height, x, y } = element.getBoundingClientRect()
      pending = { width, height, x, y }
      window.clearTimeout(timer)
      timer = window.setTimeout(save, 150)
    })
    // Native resizing and header dragging both update the dialog's inline style.
    observer.observe(element, { attributes: true, attributeFilter: ['style'] })
    const resize = () => {
      observer.disconnect()
      fit(element.getBoundingClientRect())
      observer.observe(element, { attributes: true, attributeFilter: ['style'] })
    }
    window.addEventListener('resize', resize)
    return () => {
      observer.disconnect()
      window.removeEventListener('resize', resize)
      window.clearTimeout(timer)
      save()
      element.close()
    }
  }, [dialog, userId])
}
