declare global {
  interface Window {
    octomateDesktop?: {
      isDesktop: boolean
      platform: string
    }
  }
}

export function isDesktopApp(): boolean {
  return typeof window !== 'undefined' && Boolean(window.octomateDesktop?.isDesktop)
}
