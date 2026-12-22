import { Icon } from '@/components/Icon'
import { mediaTypes } from './contents'

const glyphs = {
  python: <g stroke="none"><path d="M12 2C9.2 2 9.4 3.2 9.4 3.2V5h4.8v.6H7.2S4 5.2 4 9.5s2.8 4.1 2.8 4.1H8.4v-2s-.1-2.8 2.8-2.8h4.7s2.7 0 2.7-2.6V3.9S19 2 12 2zm-1.6 1.5a.8.8 0 1 1 0 1.6.8.8 0 0 1 0-1.6z" fill="var(--color-teal)"></path><path d="M12 22c2.8 0 2.6-1.2 2.6-1.2V19H9.8v-.6h7s3.2.4 3.2-3.9-2.8-4.1-2.8-4.1h-1.6v2s.1 2.8-2.8 2.8H8.1s-2.7 0-2.7 2.6v2.3S5 22 12 22zm1.6-1.5a.8.8 0 1 1 0-1.6.8.8 0 0 1 0-1.6z" fill="var(--color-gold)"></path></g>,
  react: <g stroke="var(--color-teal)">
    {[0, 60, 120].map(angle => <ellipse key={angle} cx="12" cy="12" rx="11" ry="4.2" transform={`rotate(${angle} 12 12)`} />)}
    <circle cx="12" cy="12" r="1.5" fill="var(--color-teal)" />
  </g>,
  typescript: <><rect x="1" y="1" width="22" height="22" rx="3" fill="#3178c6" stroke="none" /><path stroke="white" d="M5 10h7m-3.5 0v9m11-8c-3-3-7 1-3 3s1 7-3 4" /></>,
  javascript: <><rect x="1" y="1" width="22" height="22" rx="3" fill="#efd050" stroke="none" /><path stroke="#312c22" d="M10 10v6q0 5-5 2m14-7c-3-3-7 1-3 3s1 7-3 4" /></>,
  json: <path stroke="var(--color-gold)" strokeWidth="3" d="M9 3C2 3 10 12 3 12c7 0-1 9 6 9M15 3c7 0-1 9 6 9-7 0 1 9-6 9" />,
  markdown: <g stroke="var(--info-strong)"><rect x="1" y="5" width="22" height="14" rx="2" /><path d="M5 15V9l3 4 3-4v6m6-6v6m-2-2 2 2 2-2" /></g>,
  html: <path stroke="var(--color-accent)" strokeWidth="2.6" d="m7 6-5 6 5 6m10-12 5 6-5 6M14 3l-4 18" />,
  css: <path stroke="var(--info-strong)" strokeWidth="2.8" d="M4 8h17M3 16h17M10 3 7 21M17 3l-3 18" />,
  lock: <g stroke="var(--color-gold)"><rect x="4" y="10" width="16" height="11" rx="2" fill="currentColor" fillOpacity=".1" /><path d="M7 10V7a5 5 0 0 1 10 0v3m-5 4v3" /></g>,
  package: <path stroke="var(--color-red)" d="M3 6h18v12h-6V9h-3v9H3z" strokeWidth="2.4" />,
  docker: <path fill="var(--color-teal)" stroke="none" d="M2 9h3v3H2zm4 0h3v3H6zm4 0h3v3h-3zm4 0h3v3h-3zM6 5h3v3H6zm4 0h3v3h-3zm0-4h3v3h-3zm9 7q2 1 2 3l3 .5q-1 2-4 2C17 23 2 24 1 13h16q2 0 2-1-1-2 0-4" />,
  config: <path stroke="var(--color-gold)" d="M3 5h6m4 0h8M3 12h11m4 0h3M3 19h4m4 0h10M9 3v4m9 3v4m-7 3v4" />,
  image: <g stroke="var(--color-sage)"><rect x="2" y="3" width="20" height="18" rx="2" /><circle cx="8" cy="9" r="2" /><path d="m3 19 6-5 3 2 5-6 5 6" /></g>,
  video: <g stroke="var(--color-teal)"><rect x="2" y="4" width="20" height="16" rx="3" /><path d="m10 9 5 3-5 3z" fill="var(--color-teal)" /></g>,
  audio: <g stroke="var(--color-brick)"><path d="M9 17V5l11-2v12M9 9l11-2" /><ellipse cx="6" cy="18" rx="3" ry="2.5" /><ellipse cx="17" cy="16" rx="3" ry="2.5" /></g>,
  pdf: <g stroke="var(--color-red)"><path d="M5 2h10l5 5v15H5zM14 2v6h6" /><path d="M7 18q6-10 5-10-1 8 5 8-6-3-10 2" /></g>,
  archive: <g stroke="var(--color-ochre)"><path d="M3 4h18v5H3zM5 9v12h14V9M10 13h4" /></g>,
  database: <g stroke="var(--info-strong)"><ellipse cx="12" cy="6" rx="8" ry="3" /><path d="M4 6v12a8 3 0 0 0 16 0V6M4 12a8 3 0 0 0 16 0" /></g>,
}

const patterns: [RegExp, keyof typeof glyphs][] = [
  [/(\.lock|^package-lock\.json|^npm-shrinkwrap\.json|^pnpm-lock\.yaml|^bun\.lockb)$/, 'lock'],
  [/^package\.json$/, 'package'],
  [/^(dockerfile(\..*)?|compose\.ya?ml|docker-compose\.ya?ml)$/, 'docker'],
  [/\.py[iw]?$/, 'python'], [/\.[jt]sx$/, 'react'],
  [/\.[cm]?ts$/, 'typescript'], [/\.[cm]?js$/, 'javascript'],
  [/\.(mdx?|markdown)$/, 'markdown'], [/\.json[cl5]?$/, 'json'],
  [/\.(css|scss|sass|less)$/, 'css'], [/\.(x?html?|xml|vue|svelte)$/, 'html'],
  [/\.(ya?ml|toml|ini|cfg|conf|properties)$|^\.env(\.|$)/, 'config'],
  [/\.(zip|tar|gz|tgz|xz|bz2|rar|7z)$/, 'archive'], [/\.(sql|db|sqlite3?)$/, 'database'],
  [/\.pdf$/, 'pdf'], [/\.svg$/, 'image'],
]

export function FileIcon({ name }: { name: string }) {
  const file = name.toLowerCase()
  const ext = file.includes('.') ? file.slice(file.lastIndexOf('.') + 1) : ''
  const type = Object.hasOwn(mediaTypes, ext) ? mediaTypes[ext].split('/')[0] : ''
  if (/^\.git(ignore|attributes|modules)$/.test(file)) return <Icon name="git" size={14} style={{ color: 'color-mix(in srgb, var(--color-accent) 65%, var(--fg-3))' }} />
  if (/^(sh|zsh|bash|fish|ps1|cmd|bat)$/.test(ext) || file === 'makefile') return <Icon name="terminal" size={14} style={{ color: 'var(--color-sage)' }} />
  const kind = type === 'image' || type === 'audio' || type === 'video' ? type : patterns.find(([pattern]) => pattern.test(file))?.[1]
  if (!kind) return <Icon name={/^(rs|go|java|c|cpp|h|rb|php|swift|kt|cs)$/.test(ext) ? 'code' : 'file'} size={14} />
  return <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"
    strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" data-file-icon={kind}>{glyphs[kind]}</svg>
}
