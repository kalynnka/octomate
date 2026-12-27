import { useEffect, useState } from 'react'
import { Button } from '@/components/Button'
import { Refusal } from '@/features/auth/parts'
import { refusalText } from '@/lib/api/auth'
import { deleteSkill, deleteSkillPack, type ApiSkill, type ApiSkillPack } from '@/lib/api/skills'
import { queryClient } from '@/lib/queryClient'

export function SkillRemoval({ skill, onRemoved, compact = false }: { skill: ApiSkill | ApiSkillPack; onRemoved: () => void; compact?: boolean }) {
  const [arming, setArming] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const name = 'skills' in skill ? skill.name : skill.manifest.frontmatter.name
  const scope = 'skills' in skill ? `${name} and all ${skill.skills.length} skills` : name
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
      if ('skills' in skill) await deleteSkillPack(skill.id)
      else await deleteSkill(skill.id)
      onRemoved()
      queryClient.setQueryData<ApiSkillPack[]>(['skill-packs'], current => current?.flatMap(pack => {
        if ('skills' in skill) return pack.id === skill.id ? [] : [pack]
        if (pack.id !== skill.pack_id) return [pack]
        const skills = pack.skills.filter(item => item.id !== skill.id)
        return skills.length ? [{ ...pack, skills }] : []
      }))
      for (const member of 'skills' in skill ? skill.skills : [skill]) {
        queryClient.removeQueries({ queryKey: ['skill-file', member.id] })
      }
      void queryClient.invalidateQueries({ queryKey: ['skill-packs'] })
    } catch (caught) {
      setError(refusalText(caught) ?? `The ${'skills' in skill ? 'pack' : 'skill'} could not be deleted.`)
    } finally {
      setBusy(false)
      setArming(false)
    }
  }
  const label = arming ? 'Confirm delete' : `Delete ${name}`
  return <div className="trk-skill-removal">
    <Button disabled={busy} variant={arming ? 'confirm' : 'danger'}
      ariaLabel={compact && !busy ? label : undefined}
      title={arming ? `Click again to delete ${scope}` : `Delete ${scope}`}
      onClick={() => void remove()}>{busy ? 'Deleting…' : arming ? (compact ? 'Confirm' : label) : 'Delete'}</Button>
    {error && <div role="alert"><Refusal>{error}</Refusal></div>}
  </div>
}
