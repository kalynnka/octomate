import { Fragment, useMemo } from 'react'
import MarkdownIt from 'markdown-it'

const markdown = new MarkdownIt()

/** Keep the textarea's character positions and line metrics while drawing Markdown. */
export function DraftMarkdown({ text }: { text: string }) {
  const blocks = useMemo(() => {
    const lines = new Map<number, string>()
    const quotes = new Set<number>()
    for (const token of markdown.parse(text, {})) {
      if (token.type === 'blockquote_open' && token.map) {
        for (let line = token.map[0]; line < token.map[1]; line++) quotes.add(line)
      }
      if (token.map && (token.type === 'heading_open' || token.type === 'list_item_open')) {
        lines.set(token.map[0], token.type)
      }
    }
    return { lines, quotes }
  }, [text])
  return text.split('\n').map((line, index) => {
    const quote = blocks.quotes.has(index) ? line.match(/^(?: {0,3}>[ \t]?)+/)?.[0] : undefined
    const content = line.slice(quote?.length ?? 0)
    const heading = blocks.lines.get(index) === 'heading_open'
    const prefix = heading ? content.match(/^ {0,3}#{1,6}(?:[ \t]+|$)/)?.[0] : undefined
    const bullet = blocks.lines.get(index) === 'list_item_open' ? content.match(/^(\s*)[-+*](?=\s)/) : null
    return (
      <Fragment key={index}>
        {index > 0 && '\n'}
        <span className={blocks.quotes.has(index) ? 'trk-draft-quote' : undefined} style={heading ? { fontWeight: 700, color: 'var(--color-accent)' } : undefined}>
          {quote?.split(/(>)/).map((part, i) => part === '>' ? <span key={i} className="trk-draft-quote-marker">{part}</span> : part)}
          {prefix ? <><span style={{ opacity: 0.3 }}>{prefix}</span>{content.slice(prefix.length)}</>
            : bullet ? <>{bullet[1]}<span style={{ color: 'var(--color-accent)' }}>•</span>{content.slice(bullet[0].length)}</>
              : content}
        </span>
      </Fragment>
    )
  })
}
