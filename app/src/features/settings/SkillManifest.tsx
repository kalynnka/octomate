import { CopyButton } from '@/components/CopyButton'
import { Table } from '@/components/Table'
import type { ApiSkill, SkillMetadataValue } from '@/lib/api/skills'

function ManifestValue({ value }: { value: SkillMetadataValue }) {
  if (value === null) return <span>Not set</span>
  if (typeof value === 'boolean') return <span>{value ? 'Yes' : 'No'}</span>
  if (Array.isArray(value)) return value.length > 0
    ? <ul>{value.map((item, index) => <li key={index}><ManifestValue value={item} /></li>)}</ul>
    : <span>None</span>
  if (typeof value !== 'object') return <span>{value}</span>
  return <dl className="trk-skill-metadata">
    {Object.entries(value).map(([key, item]) => <div key={key} data-field={key}>
      <dt>{key.replace(/[-_]/g, ' ')}</dt><dd><ManifestValue value={item} /></dd>
    </div>)}
  </dl>
}

export function SkillManifest({ skill, onSelect }: { skill: ApiSkill; onSelect: (path: string) => void }) {
  const files = Object.entries(skill.manifest.files).map(([path, file]) => ({ path, ...file }))
  return <section className="trk-skill-manifest" aria-label="Skill manifest">
    <h3>Package details</h3>
    <dl className="trk-skill-metadata">
      <div><dt>Installed</dt><dd><time dateTime={skill.created_at}>{new Date(skill.created_at).toLocaleString()}</time></dd></div>
    </dl>
    <ManifestValue value={skill.manifest.frontmatter} />
    <h3>Files <span>({files.length})</span></h3>
    <Table className="trk-skill-manifest-files" dense rows={files} rowKey={file => file.path} onRowClick={file => onSelect(file.path)} columns={[
      { key: 'path', label: 'Path', mono: true, width: '40%', render: file => file.path },
      { key: 'size', label: 'Bytes', mono: true, width: 90, render: file => file.size.toLocaleString() },
      { key: 'digest', label: 'Checksum', render: file => <span className="trk-skill-digest">
        <code title={file.digest}>{file.digest}</code>
        <CopyButton text={file.digest} label={`Copy checksum for ${file.path}`} />
      </span> },
    ]} />
  </section>
}
