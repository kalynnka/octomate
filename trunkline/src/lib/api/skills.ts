import { apiFetch, refuse } from './auth'

export type SkillMetadataValue = string | number | boolean | null | SkillMetadataValue[] | { [key: string]: SkillMetadataValue }

export interface ApiSkill {
  id: string
  pack_id: string
  created_at: string
  manifest: {
    frontmatter: Record<string, SkillMetadataValue> & { name: string; description: string; license?: string; compatibility?: string }
    files: Record<string, { size: number; digest: string }>
  }
}

export type SkillInstallSource =
  | { source: 'github'; url: string }
  | { source: 'vercel'; command: string }

export interface ApiSkillPack {
  id: string
  name: string
  description: string | null
  source: SkillInstallSource | { source: 'upload' | 'prepared' } | null
  created_at: string
  skills: ApiSkill[]
}

export async function fetchSkillPacks(): Promise<ApiSkillPack[]> {
  const response = await apiFetch('/api/skills/packs')
  if (!response.ok) return refuse(response)
  return response.json()
}

export async function installSkill(source: SkillInstallSource): Promise<ApiSkillPack> {
  const response = await apiFetch('/api/skills', { method: 'POST', json: source })
  if (!response.ok) return refuse(response)
  return response.json()
}

export async function uploadSkill(packageFile: File): Promise<ApiSkillPack> {
  const body = new FormData()
  body.append('package', packageFile)
  const response = await apiFetch('/api/skills/upload', { method: 'POST', form: body })
  if (!response.ok) return refuse(response)
  return response.json()
}

export async function deleteSkill(id: string): Promise<void> {
  const response = await apiFetch(`/api/skills/${encodeURIComponent(id)}`, { method: 'DELETE' })
  if (!response.ok) return refuse(response)
}

export async function deleteSkillPack(id: string): Promise<void> {
  const response = await apiFetch(`/api/skills/packs/${encodeURIComponent(id)}`, { method: 'DELETE' })
  if (!response.ok) return refuse(response)
}

export function skillFileUrl(id: string, path: string): string {
  return `/api/skills/${encodeURIComponent(id)}/files/${path.split('/').map(encodeURIComponent).join('/')}`
}

export async function readSkillFile(id: string, path: string): Promise<string | null> {
  const response = await apiFetch(skillFileUrl(id, path))
  if (!response.ok) return refuse(response)
  const bytes = await response.arrayBuffer()
  try {
    const text = new TextDecoder('utf-8', { fatal: true }).decode(bytes)
    return text.includes('\0') ? null : text
  } catch {
    return null
  }
}
