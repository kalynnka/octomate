import archive from '@iconify-icons/vscode-icons/file-type-zip'
import audio from '@iconify-icons/vscode-icons/file-type-audio'
import config from '@iconify-icons/vscode-icons/file-type-config'
import css from '@iconify-icons/vscode-icons/file-type-css'
import database from '@iconify-icons/vscode-icons/file-type-db'
import docker from '@iconify-icons/vscode-icons/file-type-docker'
import git from '@iconify-icons/vscode-icons/file-type-git'
import html from '@iconify-icons/vscode-icons/file-type-html'
import image from '@iconify-icons/vscode-icons/file-type-image'
import javascript from '@iconify-icons/vscode-icons/file-type-js-official'
import json from '@iconify-icons/vscode-icons/file-type-json'
import lock from '@iconify-icons/vscode-icons/file-type-key'
import markdown from '@iconify-icons/vscode-icons/file-type-markdown'
import npm from '@iconify-icons/vscode-icons/file-type-npm'
import pdf from '@iconify-icons/vscode-icons/file-type-pdf'
import python from '@iconify-icons/vscode-icons/file-type-python'
import jsx from '@iconify-icons/vscode-icons/file-type-reactjs'
import react from '@iconify-icons/vscode-icons/file-type-reactts'
import shell from '@iconify-icons/vscode-icons/file-type-shell'
import typescript from '@iconify-icons/vscode-icons/file-type-typescript-official'
import video from '@iconify-icons/vscode-icons/file-type-video'
import { Icon } from '@/components/Icon'
import { mediaTypes } from './contents'

const glyphs = {
  archive, audio, config, css, database, docker, git, html, image, javascript, json, jsx,
  lock, markdown, package: npm, pdf, python, react, shell, typescript, video,
}

const patterns: [RegExp, keyof typeof glyphs][] = [
  [/(\.lock|^package-lock\.json|^npm-shrinkwrap\.json|^pnpm-lock\.yaml|^bun\.lockb)$/, 'lock'],
  [/^\.git(ignore|attributes|modules)$/, 'git'],
  [/(\.(sh|zsh|bash|fish|ps1|cmd|bat)|^makefile)$/, 'shell'],
  [/^package\.json$/, 'package'],
  [/^(dockerfile(\..*)?|compose\.ya?ml|docker-compose\.ya?ml)$/, 'docker'],
  [/\.py[iw]?$/, 'python'], [/\.tsx$/, 'react'], [/\.jsx$/, 'jsx'],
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
  const kind = type === 'image' || type === 'audio' || type === 'video' ? type : patterns.find(([pattern]) => pattern.test(file))?.[1]
  if (!kind) return <Icon name={/^(rs|go|java|c|cpp|h|rb|php|swift|kt|cs)$/.test(ext) ? 'code' : 'file'} size={14} />
  const icon = glyphs[kind]
  return <svg width="14" height="14" viewBox={`0 0 ${icon.width} ${icon.height}`} aria-hidden="true"
    data-file-icon={kind} dangerouslySetInnerHTML={{ __html: icon.body }} />
}
