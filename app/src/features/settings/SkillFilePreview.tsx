import { Markdown } from '@/components/Markdown'

const languages: Record<string, string> = { jsx: 'javascript', tsx: 'typescript', mermaid: 'text' }

export function SkillFilePreview({ path, text }: { path: string; text: string }) {
  let markdown = text
  if (path === 'SKILL.md') {
    // The manifest presents the metadata separately from the instructions.
    markdown = text.replace(/^---[ \t]*\r?\n[\s\S]*?\r?\n---[ \t]*(?:\r?\n|$)/, '')
  } else if (!/\.(md|markdown)$/i.test(path)) {
    const extension = /\.([a-z0-9]+)$/i.exec(path)?.[1].toLowerCase() ?? ''
    const language = languages[extension] ?? extension
    // A longer fence keeps backticks inside source files literal.
    const fence = '`'.repeat((text.match(/`+/g) ?? []).reduce((length, run) => Math.max(length, run.length + 1), 3))
    markdown = `${fence}${language}\n${text}${text.endsWith('\n') ? '' : '\n'}${fence}`
  }
  return <div className="trk-skill-preview trk-skill-markdown"><Markdown text={markdown} /></div>
}
