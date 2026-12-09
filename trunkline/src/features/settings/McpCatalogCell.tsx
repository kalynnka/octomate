import { mutationOptions, useIsMutating, useMutation, useMutationState, useQuery } from '@tanstack/react-query'
import { Button } from '@/components/Button'
import { TextSwap } from '@/components/TextSwap'
import { refusalText } from '@/lib/api/auth'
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
    select: mutation => ({ status: mutation.state.status, error: mutation.state.error, submittedAt: mutation.state.submittedAt }),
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
    ? refusalText(refresh.error) ?? 'Refresh request failed.' : null
  const catalog = catalogQuery.data
  const failed = catalog?.status === 'failure' || catalog?.status === 'partial_failure'
  const text = !mcp.enabled ? 'Disabled' : !connected ? 'Unlinked' : busy ? 'Refreshing'
    : catalogQuery.isError ? 'Unknown' : !catalog ? 'Loading…'
      : catalog.status === 'success' && !catalog.available ? 'Stale' : statusText[catalog.status]
  const failureDetails = [...new Set(catalog?.profiles.flatMap(profile =>
    profile.last_refresh?.status === 'failure' ? [profile.last_refresh.error] : [],
  ))].join('\n')
  const detail = error ?? (catalogQuery.isError ? 'Could not read saved status.'
    : failed ? catalog?.available ? 'Saved tools kept' : 'Tools may be unavailable' : '')

  return (
    <div className="trk-mcp-catalog" data-busy={busy || undefined}
      data-state={!mcp.enabled || !connected ? 'unavailable' : busy ? 'refreshing'
        : error || catalogQuery.isError || failed ? 'failure' : catalog?.available ? 'ready' : 'unavailable'}>
      <span className="trk-mcp-catalog-status" role="status" title={failureDetails || undefined}>
        <i aria-hidden="true" />
        <TextSwap>{text}</TextSwap>
      </span>
      <span className="lt-scanbar" aria-hidden="true" />
      {!busy && detail && <span className="trk-mcp-catalog-detail" role="alert" title={failureDetails || undefined}>{detail}</span>}
    </div>
  )
}

function catalogRefreshOptions(id: string) {
  return mutationOptions({
    mutationKey: ['mcp-catalog', id],
    mutationFn: async () => {
      await queryClient.cancelQueries({ queryKey: ['mcp-catalog', id] })
      const result = await refreshMcpCatalog(id)
      queryClient.setQueryData(['mcp-catalog', id], result)
      return result
    },
  })
}

export function McpCatalogLoadAll({ mcps }: { mcps: ApiMcp[] }) {
  const pending = useIsMutating({ mutationKey: ['mcp-catalog'] })
  const refresh = useMutation({
    mutationFn: () => Promise.allSettled(mcps.map(mcp =>
      queryClient.getMutationCache().build(queryClient, catalogRefreshOptions(mcp.id)).execute(),
    )),
  })
  return (
    <Button disabled={!mcps.length || pending > 0 || refresh.isPending} onClick={() => refresh.mutate()}
      style={{ boxSizing: 'border-box', width: 58, height: 18, padding: '2px 7px',
        fontSize: 7.5, letterSpacing: '.12em', lineHeight: 1, whiteSpace: 'nowrap', justifyContent: 'center', flexShrink: 0 }}>
      <TextSwap>{refresh.isPending ? 'Loading…' : 'Load all'}</TextSwap>
    </Button>
  )
}

export function McpCatalogRefresh({ mcp, connected }: { mcp: ApiMcp; connected: boolean }) {
  const refresh = useMutation(catalogRefreshOptions(mcp.id))
  const busy = useIsMutating({ mutationKey: ['mcp-catalog', mcp.id], exact: true }) > 0
  const label = `${busy ? 'Refreshing' : 'Refresh'} ${mcp.name} catalog`
  return (
    <Button disabled={busy || !mcp.enabled || !connected} title={label} onClick={() => refresh.mutate()}>
      <svg className={busy ? 'lt-spin' : undefined} width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" role="img" aria-label={label}>
        <path d="M20 7a9 9 0 0 0-15-2L2 8m0-6v6h6M4 17a9 9 0 0 0 15 2l3-3m0 6v-6h-6" />
      </svg>
    </Button>
  )
}
