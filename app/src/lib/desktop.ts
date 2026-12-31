export type UpdateChannel = 'stable' | 'rc' | 'beta'

declare global {
  interface Window {
    octomateDesktop?: {
      isDesktop: boolean
      platform: string
      hasVSCode?(): Promise<boolean>
      showInFinder?(directory: string): Promise<void>
      toggleGuides?(): void
      config?: {
        rediscoverAgents(): Promise<void>
        updateChannel?(value?: UpdateChannel): Promise<UpdateChannel>
        openFolder(): Promise<void>
        restart(): Promise<void>
      }
    }
  }
}

export function isDesktopApp(): boolean {
  return typeof window !== 'undefined' && Boolean(window.octomateDesktop?.isDesktop)
}
