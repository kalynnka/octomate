declare global {
  interface Window {
    octomateDesktop?: {
      isDesktop: boolean
      platform: string
      config?: {
        openFolder(): Promise<void>
        restart(): Promise<void>
      }
    }
  }
}

export function isDesktopApp(): boolean {
  return typeof window !== 'undefined' && Boolean(window.octomateDesktop?.isDesktop)
}
