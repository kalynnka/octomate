import type { LedgerItem } from '@/lib/api/types'

export type LocalNotice = Extract<LedgerItem, { kind: 'notice' }> & {
  /** Number of preceding message rows, including history not currently visible. */
  position: number
}

/** Merge the saved and live rows, keeping local notices at their arrival positions. */
export function chatRows(ledger: LedgerItem[], live: LedgerItem[], notices: LocalNotice[] = []): LedgerItem[] {
  const saved = new Set(ledger.map(item => item.uid))
  const rows = [...ledger, ...live.filter(item => !saved.has(item.uid))].filter(item => item.kind !== 'dots')
  for (const [index, notice] of notices.entries()) rows.splice(notice.position + index, 0, notice)
  return rows
}

export type ChatMessage = Extract<LedgerItem, { kind: 'user' | 'agent' | 'stream' }>

export function messageText(item: ChatMessage, raw = false): string {
  if (item.kind !== 'agent') return raw ? item.annotations?.raw ?? item.text : item.text
  return item.blocks.map(block => block.type === 'p' ? (raw ? block.annotations?.raw ?? block.text : block.text)
    : block.type === 'stored-file' ? 'Attachment'
    : block.type === 'workspace-file' ? block.path
    : block.type === 'unavailable-file' ? block.name || 'Attachment'
    : block.type === 'live-file' ? block.name
    : block.type === 'ul' ? block.items.map(line => `- ${line}`).join('\n')
    : `\`\`\`diff\n${block.diff.lines.map(line => line.text).join('\n')}\n\`\`\``).join('\n\n')
}

export function messageQuote(item: ChatMessage) {
  return item.messageId ? { id: item.messageId, text: messageText(item), who: item.kind === 'user' ? item.who : item.label } : null
}
