import type { SettingsSection } from '@/state/console'

export const settingsHints: Record<Exclude<SettingsSection, ''>, string> = {
  dashboard: 'overview',
  habitats: 'execution',
  agents: 'models',
  mcp: 'tools',
  skills: 'instructions',
  profile: 'accounts',
  keys: 'access',
  appearance: 'this browser',
}
