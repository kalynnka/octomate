import type { SettingsSection } from '@/state/console'

export type ActiveSettingsSection = Exclude<SettingsSection, ''>

export interface SettingsSectionDef {
  id: ActiveSettingsSection | 'guide'
  label: string
  desktopOnly?: boolean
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
    id: 'environment',
    label: 'Environment',
    sections: [
      { id: 'projects', label: 'Projects' },
      { id: 'habitats', label: 'Habitats' },
    ],
  },
  {
    id: 'tentacles',
    label: 'Tentacles',
    sections: [
      { id: 'agents', label: 'Agents' },
      { id: 'channels', label: 'Channels' },
    ],
  },
  {
    id: 'capabilities',
    label: 'Capabilities',
    sections: [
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
      { id: 'config', label: 'Config', desktopOnly: true },
    ],
  },
  {
    id: 'observability',
    label: 'Observability',
    sections: [
      { id: 'telemetry', label: 'Telemetry', desktopOnly: true },
    ],
  },
  {
    id: 'help',
    label: 'Help',
    sections: [
      { id: 'guide', label: 'Guide', desktopOnly: true },
    ],
  },
]

export const settingsOrder = settingsCategories.flatMap((category) =>
  category.sections.map((section) => section.id),
)

export const settingsHints: Record<ActiveSettingsSection, string> = {
  dashboard: 'overview',
  projects: 'workspaces',
  habitats: 'isolation',
  agents: 'behavior',
  channels: 'messaging',
  mcp: 'tools',
  skills: 'instructions',
  profile: 'identities',
  keys: 'access',
  appearance: 'this browser',
  composer: 'follow-ups',
  telemetry: 'tracing',
  config: 'local files',
}
