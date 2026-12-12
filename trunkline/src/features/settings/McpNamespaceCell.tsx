import { useState, type SubmitEvent } from 'react'
import { Button } from '@/components/Button'
import { refusalText } from '@/lib/api/auth'
import { renameMcpNamespace } from '@/lib/api/client'
import type { ApiMcp } from '@/lib/api/events'
import { queryClient } from '@/lib/queryClient'

export function McpNamespaceCell({ mcp }: { mcp: ApiMcp }) {
  const [editing, setEditing] = useState(false)
  const [namespace, setNamespace] = useState(mcp.namespace)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function save(event: SubmitEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy) return
    setBusy(true)
    setError(null)
    try {
      const updated = await renameMcpNamespace(mcp.id, namespace)
      queryClient.setQueryData<ApiMcp[]>(['mcp-servers'], current => current?.map(item => item.id === mcp.id ? updated : item))
      void queryClient.invalidateQueries({ queryKey: ['profile'] })
      setEditing(false)
    } catch (caught) {
      setError(refusalText(caught) ?? 'Could not change namespace.')
    } finally {
      setBusy(false)
    }
  }

  if (!editing) return (
    <button type="button" className="trk-mcp-namespace" title={`Edit ${mcp.name} namespace`} onClick={() => {
      setNamespace(mcp.namespace)
      setError(null)
      setEditing(true)
    }}>{mcp.namespace}</button>
  )

  return (
    <form onSubmit={save} aria-busy={busy}>
      <input className="trk-input" aria-label={`${mcp.name} namespace`} autoFocus required disabled={busy}
        maxLength={129} pattern="([a-z][a-z0-9_\-]{0,63}\/)?[a-z][a-z0-9_\-]{0,63}"
        title="Use a name such as slack or work/slack. Each part starts with a lowercase letter."
        value={namespace} onChange={event => setNamespace(event.target.value)}
        autoCapitalize="none" spellCheck={false} style={{ minWidth: 110, width: '100%' }} />
      <div style={{ display: 'flex', gap: 6, marginTop: 6 }}>
        <Button type="submit" disabled={busy}>{busy ? 'Saving…' : 'Save'}</Button>
        <Button disabled={busy} onClick={() => setEditing(false)}>Cancel</Button>
      </div>
      {error && <span className="trk-mcp-catalog-detail" role="alert">{error}</span>}
    </form>
  )
}
