import { lazy, Suspense, useSyncExternalStore } from 'react'
import { useQuery } from '@tanstack/react-query'
import { statusNote } from '@/components/text'
import { ConsoleShell } from '@/features/shell/ConsoleShell'
import { PROJECT_WORKSPACE_PREFIX } from '@/lib/api/workspace'
import { useAuth } from '@/state/auth'
import { ArtifactSkeleton } from './ArtifactSkeleton'
import { fetchArtifactConfig } from './api'

const HtmlFileRoute = lazy(() => import('./HtmlFilePreview').then(module => ({ default: module.HtmlFileRoute })))
const WorkspaceHtmlRoute = lazy(() => import('./HtmlFilePreview').then(module => ({ default: module.WorkspaceHtmlRoute })))
const ArtifactViewer = lazy(() => import('./ArtifactViewer').then(module => ({ default: module.ArtifactViewer })))

const subscribe = (changed: () => void) => {
  window.addEventListener('popstate', changed)
  return () => window.removeEventListener('popstate', changed)
}

export function ViewerRoute() {
  const signedIn = useAuth(s => s.status === 'signed-in')
  const path = useSyncExternalStore(subscribe, () => window.location.pathname)
  const consolePath = path === '/' || /^\/threads(?:\/[^/]+(?:\/conversations\/[^/]+)?)?\/?$/.test(path)
    || /^\/(?:settings|control)(?:\/[^/]+)?\/?$/.test(path)
  const workspace = /^\/(threads|projects)\/([^/]+)\/workspace\/preview$/.exec(path)
  const fileId = /^\/attachments\/([^/]+)$/.exec(path)?.[1] ?? ''
  const config = useQuery({
    queryKey: ['artifact-config'], queryFn: fetchArtifactConfig, staleTime: Infinity, retry: false,
    enabled: signedIn && !consolePath && !workspace && !fileId,
  })
  if (consolePath || (!signedIn && path.startsWith('/auth/'))) return <ConsoleShell signedIn={signedIn} />
  if (workspace || fileId) {
    const loading = <ArtifactSkeleton label="Loading HTML" />
    return <main className="trk-html-page">
      {!signedIn ? loading : <Suspense fallback={loading}>
        {workspace ? <WorkspaceHtmlRoute threadId={workspace[1] === 'projects' ? `${PROJECT_WORKSPACE_PREFIX}${workspace[2]}` : workspace[2]} path={new URLSearchParams(window.location.hash.slice(1)).get('path') ?? ''} />
          : <HtmlFileRoute key={fileId} fileId={fileId} />}
      </Suspense>}
    </main>
  }
  if (config.error) return <p role="alert" style={{ ...statusNote, color: 'var(--color-terra)' }}>{config.error.message}</p>
  if (signedIn && config.data && !path.startsWith(`${config.data.path}/`)) return <ConsoleShell signedIn />
  const id = signedIn && config.data ? path.slice(config.data.path.length + 1) : null
  return <main className="trk-artifact-page">
    <a href="/">← Octomate</a>
    {id === null ? <ArtifactSkeleton /> : <Suspense fallback={<ArtifactSkeleton />}><ArtifactViewer key={id} artifactId={id} /></Suspense>}
  </main>
}
