import { useIsMutating, useMutation, useMutationState, useQuery } from '@tanstack/react-query'
import { Button } from '@/components/Button'
import { Skeleton } from '@/components/Skeleton'
import { TextSwap } from '@/components/TextSwap'
import { fetchMcpCatalog, refreshMcpCatalog } from '@/lib/api/client'
import type { ApiMcp, ApiMcpCatalogSummary } from '@/lib/api/events'
import { queryClient } from '@/lib/queryClient'

const statusText: Record<ApiMcpCatalogSummary['status'], string> = {
  not_refreshed: 'Unprepared',
  incomplete: 'Incomplete',
  success: 'Ready',
  partial_failure: 'Partial',
  failure: 'Failed',
}

export function McpCatalogCell({ mcp, connected }: { mcp: ApiMcp; connected: boolean }) {
  const refresh = useMutationState({
    filters: { mutationKey: ['mcp-catalog', mcp.id], exact: true },
    select: mutation => ({ status: mutation.state.status, submittedAt: mutation.state.submittedAt }),
  }).at(-1)
  const busy = refresh?.status === 'pending'
  const catalogQuery = useQuery({
    queryKey: ['mcp-catalog', mcp.id],
    queryFn: () => fetchMcpCatalog(mcp.id),
    enabled: mcp.enabled && !busy,
    staleTime: 15_000,
    refetchInterval: 15_000,
    refetchOnWindowFocus: 'always',
    retry: false,
  })
  const error = refresh?.status === 'error' && catalogQuery.dataUpdatedAt <= refresh.submittedAt
  const catalog = catalogQuery.data
  const failed = catalog?.status === 'failure' || catalog?.status === 'partial_failure'
  const text = !mcp.enabled ? 'Disabled' : !connected ? 'Unlinked' : busy ? 'Refreshing'
    : error ? 'Failed' : catalogQuery.isError ? 'Unknown' : !catalog ? null
      : catalog.status === 'success' && !catalog.available ? 'Stale' : statusText[catalog.status]

  if (!text) return <Skeleton label="Loading catalog" />
  return (
    <div className="trk-mcp-catalog" data-busy={busy || undefined}
      data-state={!mcp.enabled || !connected ? 'unavailable' : busy ? 'refreshing'
        : error || catalogQuery.isError || failed ? 'failure' : catalog?.available ? 'ready' : 'unavailable'}>
      <span className="trk-mcp-catalog-status" role="status">
        <i aria-hidden="true" />
        <TextSwap>{text}</TextSwap>
      </span>
      <span className="lt-scanbar" aria-hidden="true" />
    </div>
  )
}

export function McpCatalogRefresh({ mcp, connected }: { mcp: ApiMcp; connected: boolean }) {
  const refresh = useMutation({
    mutationKey: ['mcp-catalog', mcp.id],
    mutationFn: async () => {
      await queryClient.cancelQueries({ queryKey: ['mcp-catalog', mcp.id] })
      const result = await refreshMcpCatalog(mcp.id)
      queryClient.setQueryData(['mcp-catalog', mcp.id], result)
      return result
    },
  })
  const busy = useIsMutating({ mutationKey: ['mcp-catalog', mcp.id], exact: true }) > 0
  const label = `${busy ? 'Refreshing' : 'Refresh'} ${mcp.name} catalog`
  return (
    <Button disabled={busy || !mcp.enabled || !connected} ariaLabel={label} title={label} onClick={() => refresh.mutate()}>
      {busy ? <svg className="lt-spin" width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
        <path d="M20 7a9 9 0 0 0-15-2L2 8m0-6v6h6M4 17a9 9 0 0 0 15 2l3-3m0 6v-6h-6" />
      </svg> : 'Refresh'}
    </Button>
  )
}
