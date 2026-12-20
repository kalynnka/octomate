import { useCallback, useState } from 'react'

const observers = new WeakMap<Element, IntersectionObserver>()
const listeners = new WeakMap<Element, (near: boolean) => void>()

/** Keep scroll anchors in the document and prepare their controls before they enter view. */
export function useNearViewport(pane: '#trk-chatlog' | '#trk-timeline') {
  const [near, setNear] = useState(false)
  const observe = useCallback((element: HTMLElement | null) => {
    if (!element) return
    const root = element.closest(pane)
    if (!root) {
      setNear(true)
      return
    }
    let observer = observers.get(root)
    if (!observer) {
      observer = new IntersectionObserver(entries => {
        for (const entry of entries) listeners.get(entry.target)?.(entry.isIntersecting)
      }, { root, rootMargin: '720px 0px' })
      observers.set(root, observer)
    }
    listeners.set(element, setNear)
    observer.observe(element)
    return () => {
      observer.unobserve(element)
      listeners.delete(element)
    }
  }, [pane])
  return [near, observe] as const
}
