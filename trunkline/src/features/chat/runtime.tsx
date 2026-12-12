/**
 * assistant-ui runtime for the console chat. The ledger is the source of
 * truth: chat turns feed the external-store runtime (composer state,
 * running/canSend), while the ledger DOM itself is rendered by ChatLog. A
 * real backend swaps `onNew` for the POST /api/chat data-stream without
 * touching the UI.
 */
import { useLayoutEffect, useMemo } from 'react'
import {
  useExternalStoreRuntime,
  type AppendMessage,
  type ThreadMessageLike,
} from '@assistant-ui/react'
import { useConsole } from '@/state/console'
import { threadTabId, useWorkbench } from '@/state/workbench'
import type { LedgerItem } from '@/lib/api/types'
import { attachmentAdapter } from './attachments'

const toMessage = (item: LedgerItem): ThreadMessageLike => {
  switch (item.kind) {
    case 'user':
      return { id: item.uid, role: 'user', content: item.text }
    case 'agent':
      return {
        id: item.uid,
        role: 'assistant',
        content: item.blocks
          .map((b) => (b.type === 'p' ? b.text : b.type === 'ul' ? b.items.join('\n') : ''))
          .join('\n'),
      }
    case 'stream':
      return {
        id: item.uid,
        role: 'assistant',
        content: item.text,
        status: item.streaming ? { type: 'running' } : { type: 'complete', reason: 'stop' },
      }
    default:
      return { id: item.uid, role: 'system', content: ' ' }
  }
}

const isTurn = (item: LedgerItem) =>
  item.kind === 'user' || item.kind === 'agent' || item.kind === 'stream'

export function useTrunklineRuntime() {
  const threadId = useConsole(s => s.selThreadId)
  const conversationId = useConsole(s => s.selConversationId)
  const detail = useConsole((s) => s.detail)
  const live = useConsole((s) => s.live)
  const running = useConsole((s) => s.running)
  const { sendDirective } = useConsole((s) => s.actions)
  const attachments = useMemo(attachmentAdapter, [])

  const messages = useMemo(
    () => [...(detail?.ledger ?? []), ...live].filter(isTurn),
    [detail, live],
  )

  const runtime = useExternalStoreRuntime<LedgerItem>({
    messages,
    isRunning: running,
    adapters: { attachments },
    convertMessage: toMessage,
    async onNew(message: AppendMessage) {
      const text = [...message.content, ...(message.attachments ?? []).flatMap(attachment => attachment.content)]
        .filter((p): p is { type: 'text'; text: string } => p.type === 'text')
        .map((p) => p.text)
        .join('\n\n')
      const fileIds = (message.attachments ?? [])
        .filter(attachment => attachment.type === 'stored-file')
        .flatMap(attachment => attachment.content.flatMap(part => part.type === 'file' && typeof part.data === 'string' ? [part.data] : []))
      sendDirective(text, fileIds)
    },
  })
  const draftId = threadTabId(threadId, conversationId)
  useLayoutEffect(() => {
    const composer = runtime.thread.composer
    void composer.reset()
    composer.setText(useWorkbench.getState().drafts[draftId] ?? '')
    return () => {
      const workbench = useWorkbench.getState()
      if (useConsole.getState().selThreadId && (draftId === 'THR-NEW' || workbench.tabs.some(tab => tab.id === draftId))) {
        workbench.saveDraft(draftId, composer.getState().text)
      }
    }
  }, [draftId, runtime])
  return runtime
}
