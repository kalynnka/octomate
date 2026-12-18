import MarkdownIt from 'markdown-it'
import { tex } from '@mdit/plugin-tex'
import type { Mounted } from 'pele'
import { memo, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type RefObject } from 'react'
import { createPortal } from 'react-dom'
import { CopyButton } from './CopyButton'
import { FileReference } from './FileReference'

// html stays off (the default): agent output is prose, not trusted markup —
// any raw HTML in it renders as text. linkify turns bare URLs into links.
const md = new MarkdownIt({
  linkify: true,
  breaks: true,
})
const validateLink = md.validateLink
md.validateLink = href => /^file:/i.test(href) || validateLink(href)

function fileReferenceMarkup(path: string, label: string, image = false) {
  const text = md.utils.escapeHtml(label)
  return `<span class="trk-markdown-file" data-path="${md.utils.escapeHtml(path)}" data-label="${text}"${image ? ' data-image' : ''}>${text}</span>`
}

const renderImage = md.renderer.rules.image!
md.renderer.rules.image = (tokens, idx, options, env, self) => {
  const source = String(tokens[idx].attrGet('src') ?? '')
  if (/^file:/i.test(source)) return fileReferenceMarkup(source, `![${tokens[idx].content}](${source})`, true)
  return renderImage(tokens, idx, options, env, self)
}
md.use(tex, {
  delimiters: 'all',
  render: (source, display) => `<span class="trk-math" data-source="${md.utils.escapeHtml(source)}" data-display="${display}">${md.utils.escapeHtml(source)}</span>`,
})

for (const rule of ['fence', 'code_block']) {
  const render = md.renderer.rules[rule]!
  md.renderer.rules[rule] = (tokens, idx, options, env, self) => {
    const token = tokens[idx]
    const html = render(tokens, idx, options, env, self)
    const language = token.info.trim().split(/\s+/)[0]
    if (language === 'mermaid') {
      return `<div class="trk-mermaid" data-source="${md.utils.escapeHtml(token.content)}">${html}</div>\n`
    }
    const name = md.utils.escapeHtml(language || 'Plain text')
    const count = token.content.replace(/\n$/, '').split('\n').length
    const numbers = Array.from({ length: count }, (_, index) => index + 1).join('\n')
    return `<div class="trk-code-block" data-language="${md.utils.escapeHtml(language)}"><div class="trk-code-header"><span>${name}</span><span>${count} ${count === 1 ? 'line' : 'lines'}</span><span class="trk-code-controls"></span></div><div class="trk-code-fold lt-fold"><div><div class="trk-code-scroll" role="region" aria-label="${name} code" tabindex="0"><span class="trk-code-gutter" aria-hidden="true">${numbers}</span>${html}</div></div></div></div>\n`
  }
}

// Local paths cannot be opened by the browser; web links still leave the console.
const renderLink =
  md.renderer.rules.link_open ??
  ((tokens, idx, options, _env, self) => self.renderToken(tokens, idx, options))
md.renderer.rules.link_open = (tokens, idx, options, env, self) => {
  const href = String(tokens[idx].attrGet('href') ?? '')
  const path = href.replace(/:\d+(?::\d+)?(?:[-–]\d+)?$/, '')
  const local = /^(?:file:|sandbox:|[a-z]:[\\/])/i.test(path)
    || (!/^(?:[a-z][a-z\d+.-]*:|\/\/|#)/i.test(path) && /[/.\\]/.test(path))
  if (local) {
    const end = tokens.findIndex((token, index) => index > idx && token.type === 'link_close')
    const label = tokens.slice(idx + 1, end).map(token => token.content).join('')
    for (let index = idx + 1; index <= end; index++) tokens[index].type = 'file_reference_label'
    return fileReferenceMarkup(href, label)
  }
  tokens[idx].attrSet('target', '_blank')
  tokens[idx].attrSet('rel', 'noreferrer')
  return renderLink(tokens, idx, options, env, self)
}
md.renderer.rules.file_reference_label = () => ''

function MarkdownControls({ root, html }: { root: RefObject<HTMLDivElement | null>; html: string }) {
  const id = useId()
  const [collapsed, setCollapsed] = useState<Record<number, boolean>>({})
  const [codeTargets, setCodeTargets] = useState<{ node: HTMLElement; body: HTMLElement; text: string }[]>([])
  const [fileTargets, setFileTargets] = useState<HTMLElement[]>([])
  useLayoutEffect(() => {
    setCodeTargets(Array.from(root.current!.querySelectorAll<HTMLElement>('.trk-code-controls'), node => ({
      node,
      body: node.closest('.trk-code-block')!.querySelector<HTMLElement>('.trk-code-scroll')!,
      text: node.closest('.trk-code-block')!.querySelector('code')!.textContent!,
    })))
    const files = Array.from(root.current!.querySelectorAll<HTMLElement>('.trk-markdown-file'))
    for (const node of files) node.replaceChildren()
    setFileTargets(files)
  }, [root, html])
  useLayoutEffect(() => {
    codeTargets.forEach(({ body }, index) => {
      body.id = `${id}-code-${index}`
      const fold = body.closest<HTMLElement>('.trk-code-fold')!
      fold.toggleAttribute('data-folded', Boolean(collapsed[index]))
      fold.inert = Boolean(collapsed[index])
      fold.setAttribute('aria-hidden', String(Boolean(collapsed[index])))
    })
  }, [codeTargets, collapsed, id])
  return <>
    {codeTargets.map(({ node, text }, index) => createPortal(<>
      <button type="button" className="trk-code-toggle"
        aria-label={collapsed[index] ? 'Expand code' : 'Collapse code'}
        title={collapsed[index] ? 'Expand code' : 'Collapse code'}
        aria-expanded={!collapsed[index]} aria-controls={`${id}-code-${index}`}
        onClick={() => setCollapsed(state => ({ ...state, [index]: !state[index] }))}>
        <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <path d="m5 9 7 7 7-7" />
        </svg>
      </button>
      <CopyButton text={text} label="Copy code" />
    </>, node, `code-${index}`))}
    {fileTargets.map((node, index) => <FileReference key={`${node.dataset.path}:${index}`} path={node.dataset.path!} label={node.dataset.label!} target={node}
      unavailableReason={node.hasAttribute('data-image') ? 'For security, Trunkline skips images linked from the local filesystem.' : undefined} />)}
  </>
}

/** Agent prose rendered as markdown — element rhythm comes from `.trk-md`
 * in console.css; the font voice inherits from the ledger card. */
export const Markdown = memo(function Markdown({ text, cursor = false }: { text: string; cursor?: boolean }) {
  const root = useRef<HTMLDivElement>(null)
  const html = useMemo(() => {
    const tokens = md.parse(text, {})
    if (cursor) {
      const caret = new MarkdownIt.Token('html_inline', '', 0)
      caret.content = '<span aria-hidden="true" class="lt-caret trk-print-caret"></span>'
      const last = tokens.findLast((token) => token.nesting !== -1 && !token.hidden)
      if (last?.type === 'inline') {
        last.children?.push(caret)
      } else if (last?.type === 'fence' || last?.type === 'code_block') {
        const rendered = md.renderer.render([last], md.options, {})
        last.type = 'html_block'
        last.content = rendered.replace(/<\/code><\/pre>/, `${caret.content}</code></pre>`)
      } else {
        tokens.push(caret)
      }
    }
    return md.renderer.render(tokens, md.options, {})
  }, [text, cursor])

  useEffect(() => {
    const blocks = root.current?.querySelectorAll<HTMLElement>('.trk-code-block[data-language]:not([data-language=""])')
    if (!blocks?.length) return
    let active = true
    void import('./highlight').then(({ highlightCode }) => {
      if (active) blocks.forEach(highlightCode)
    })
    return () => { active = false }
  }, [text, cursor])

  useEffect(() => {
    const nodes = root.current?.querySelectorAll<HTMLElement>('.trk-math')
    if (!nodes?.length) return
    let active = true
    void import('./math').then(({ renderMath }) => {
      if (active) nodes.forEach(renderMath)
    })
    return () => { active = false }
  }, [text, cursor])

  useEffect(() => {
    if (cursor) return
    const diagrams = root.current?.querySelectorAll<HTMLElement>('.trk-mermaid')
    if (!diagrams?.length) return
    let active = true
    const mounted: Mounted[] = []
    const library = import('pele/lazy')
    const render = async (node: HTMLElement) => {
      const source = node.dataset.source!
      try {
        const { mountAsync } = await library
        if (!active) return
        const diagram = await mountAsync(node, source, { links: false, images: false, zoom: true })
        if (!active) {
          diagram.destroy()
          return
        }
        if (diagram.error !== undefined) {
          diagram.destroy()
          throw diagram.error
        }
        mounted.push(diagram)
      } catch (error) {
        if (!active) return
        node.innerHTML = `<pre><code>${md.utils.escapeHtml(source)}</code></pre><p role="status">Unable to render this Mermaid diagram.</p>`
        node.querySelector('p')!.title = error instanceof Error ? error.message : String(error)
      }
    }
    diagrams.forEach(node => { void render(node) })
    return () => {
      active = false
      mounted.forEach(diagram => diagram.destroy())
    }
  }, [text, cursor])

  return <>
    <div ref={root} className="trk-md" dangerouslySetInnerHTML={{ __html: html }} />
    {(html.includes('class="trk-code-controls"') || html.includes('class="trk-markdown-file"')) &&
      <MarkdownControls root={root} html={html} />}
  </>
})
