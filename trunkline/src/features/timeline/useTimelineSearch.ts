import { useEffect, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { skipToken, useInfiniteQuery } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { searchTimeline } from '@/lib/api/client'
import type { ApiMessageSearchHit } from '@/lib/api/events'
import { holdingBack } from '@/lib/api/live'
import { goLedgerTarget, useConsole } from '@/state/console'
import { messageText, type ChatMessage } from '@/features/chat/ledger'

export function useTimelineSearch(query: string) {
  const reads = useConsole(s => s.detail?.reads)
  const threadId = reads?.thread.id
  const conversationId = reads?.conversationId
  const back = reads && holdingBack(reads)
  const before = back && (back === 'model' ? reads.modelMessages : reads.unbound)[0]?.id
  const [term, setTerm] = useState('')
  const [opening, setOpening] = useState<string>()
  const [error, setError] = useState('')
  const request = useRef<symbol | null>(null)

  useEffect(() => {
    setError('')
    setOpening(undefined)
    const timer = window.setTimeout(() => setTerm(query), 250)
    return () => {
      clearTimeout(timer)
      request.current = null
      if (useConsole.getState().searchContext) useConsole.setState({ searchContext: undefined })
    }
  }, [query])

  const search = useInfiniteQuery({
    queryKey: ['timeline-search', threadId, conversationId, before, query],
    queryFn: threadId && before && query && term === query
      ? ({ pageParam, signal }) => searchTimeline(threadId, conversationId, query, before, pageParam, signal) : skipToken,
    initialPageParam: '0',
    getNextPageParam: page => page.has_more ? page.next_cursor : undefined,
    retry: false,
    refetchOnWindowFocus: false,
  })

  async function open(hit: ApiMessageSearchHit) {
    if (!reads) return
    const current = Symbol()
    request.current = current
    setOpening(hit.id)
    setError('')
    try {
      const rows = await api.searchContext(reads, hit)
      if (current !== request.current) return
      const messages = rows.filter((item): item is ChatMessage =>
        item.kind === 'user' || item.kind === 'agent' || item.kind === 'stream')
      const target = messages.find(item => item.uid === hit.id ||
        (item.uid.startsWith(hit.id + '.') && messageText(item).toLowerCase().includes(query.toLowerCase())))
      if (!target) throw new Error('This message is no longer available.')
      flushSync(() => useConsole.setState({ searchContext: messages }))
      await goLedgerTarget(target.uid)
    } catch (cause) {
      if (current === request.current) setError(cause instanceof Error ? cause.message : 'Could not open message.')
    } finally {
      if (current === request.current) setOpening(undefined)
    }
  }

  return {
    hits: search.data?.pages.flatMap(page => page.items) ?? [],
    total: search.data?.pages[0].total ?? 0,
    searching: !!before && search.isPending,
    error: error || search.error?.message,
    more: search.hasNextPage,
    paging: search.isFetchingNextPage,
    loadMore: search.fetchNextPage,
    opening,
    open,
  }
}
