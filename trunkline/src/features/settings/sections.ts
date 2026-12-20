import type { SettingsSection } from '@/state/console'

export type ActiveSettingsSection = Exclude<SettingsSection, ''>

export interface SettingsSectionDef {
  id: ActiveSettingsSection
  label: string
}

export interface SettingsCategory {
  id: string
  label: string
  sections: SettingsSectionDef[]
}

export const settingsCategories: SettingsCategory[] = [
  {
    id: 'overview',
    label: 'Overview',
    sections: [
      { id: 'dashboard', label: 'Dashboard' },
    ],
  },
  {
    id: 'workspace',
    label: 'Workspace',
    sections: [
      { id: 'projects', label: 'Projects' },
      { id: 'habitats', label: 'Habitats' },
    ],
  },
  {
    id: 'capabilities',
    label: 'Capabilities',
    sections: [
      { id: 'agents', label: 'Agents' },
      { id: 'mcp', label: 'MCP Servers' },
      { id: 'skills', label: 'Skills' },
    ],
  },
  {
    id: 'account',
    label: 'Account',
    sections: [
      { id: 'profile', label: 'Profiles' },
      { id: 'keys', label: 'API Keys' },
    ],
  },
  {
    id: 'preferences',
    label: 'Preferences',
    sections: [
      { id: 'appearance', label: 'Appearance' },
      { id: 'composer', label: 'Composer' },
    ],
  },
]

export const settingsOrder: ActiveSettingsSection[] = settingsCategories.flatMap((category) =>
  category.sections.map((section) => section.id),
)

export const settingsHints: Record<ActiveSettingsSection, string> = {
  dashboard: 'overview',
  projects: 'workspaces',
  habitats: 'execution',
  agents: 'models',
  mcp: 'tools',
  skills: 'instructions',
  profile: 'accounts',
  keys: 'access',
  appearance: 'this browser',
  composer: 'follow-ups',
}
