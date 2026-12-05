import { useEffect, useState } from 'react'
import { Button } from '@/components/Button'
import { Refusal } from '@/features/auth/parts'
import { refusalText } from '@/lib/api/auth'
import { deleteSkill, type ApiSkill } from '@/lib/api/skills'
import { queryClient } from '@/lib/queryClient'

export function SkillRemoval({ skill, onRemoved, compact = false }: { skill: ApiSkill; onRemoved: () => void; compact?: boolean }) {
  const [arming, setArming] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  useEffect(() => {
    if (!arming || busy) return
    const timer = window.setTimeout(() => setArming(false), 3000)
    return () => window.clearTimeout(timer)
  }, [arming, busy])
  const remove = async () => {
    if (busy) return
    setError(null)
    if (!arming) { setArming(true); return }
    setBusy(true)
    try {
      await deleteSkill(skill.id)
      onRemoved()
      queryClient.setQueryData<ApiSkill[]>(['skills'], current => current?.filter(item => item.id !== skill.id))
      queryClient.removeQueries({ queryKey: ['skill-file', skill.id] })
      void queryClient.invalidateQueries({ queryKey: ['skills'] })
    } catch (caught) {
      setError(refusalText(caught) ?? 'The skill could not be deleted.')
    } finally {
      setBusy(false)
      setArming(false)
    }
  }
  const label = compact ? <span role="img" aria-label={`Delete ${skill.manifest.frontmatter.name}`}>−</span> : 'Delete'
  return <div className="trk-skill-removal">
    <div>
      <Button disabled={busy} title={arming ? `Click again to delete ${skill.manifest.frontmatter.name}` : `Delete ${skill.manifest.frontmatter.name}`}
        style={{
          color: arming ? 'var(--trk-on-fill)' : 'color-mix(in srgb, var(--color-red) 60%, var(--fg-1))',
          borderColor: 'var(--color-red)',
          background: arming ? 'var(--color-red)' : 'color-mix(in srgb, var(--color-red) 10%, transparent)',
        }}
        onClick={() => void remove()}>{busy ? 'Deleting…' : arming ? 'Confirm delete' : label}</Button>
    </div>
    {error && <div role="alert"><Refusal>{error}</Refusal></div>}
  </div>
}
