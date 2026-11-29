import { Icon } from '@/components/Icon'
import { Disclose } from '@/components/Fold'

export function SkillFileTree({ paths, selected, onSelect, prefix = '' }: {
  paths: string[]
  selected: string | null
  onSelect: (path: string) => void
  prefix?: string
}) {
  const names = [...new Set(paths.map(path => path.slice(prefix.length).split('/')[0]))]
    .sort((a, b) => a.localeCompare(b))

  return <ul className="trk-skill-tree">
    {names.map(name => {
      const path = prefix + name
      const children = paths.filter(file => file.startsWith(`${path}/`))
      return <li key={path}>
        {children.length > 0 ? <details>
          <summary title={path}><Disclose /><span>{name}</span></summary>
          <SkillFileTree paths={children} prefix={`${path}/`} selected={selected} onSelect={onSelect} />
        </details> : <button type="button" aria-label={path} title={path}
          aria-current={selected === path ? 'page' : undefined} onClick={() => onSelect(path)}>
          <Icon name="file" size={13} /><span>{name}</span>
        </button>}
      </li>
    })}
  </ul>
}
