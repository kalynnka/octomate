import type { ControlSection } from '@/state/console'

export const controlHints: Record<Exclude<ControlSection, ''>, string> = {
  dash: 'overview',
  agents: 'models',
  mcp: 'tools',
  skills: 'instructions',
  profile: 'accounts',
  keys: 'access',
  settings: 'appearance',
}
