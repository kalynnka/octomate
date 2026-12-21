import { useEffect, useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'
import { readPreview } from '@/features/workbench/contents'
import { attachmentTextQuery, fileQuery } from '@/lib/api/client'
import { ArtifactSkeleton } from './ArtifactSkeleton'
import { ArtifactFrame } from './ArtifactViewer'
import { fetchArtifactConfig, type HtmlPreviewView } from './api'

export function HtmlFilePreview({ name, url, html, thumbnail = false }: {
  name: string; thumbnail?: boolean
} & ({ url: string; html?: never } | { html: string; url?: never })) {
  const config = useQuery({ queryKey: ['artifact-config'], queryFn: fetchArtifactConfig, staleTime: Infinity, retry: false })
  const attachment = useQuery(attachmentTextQuery(url))
  const content = html === undefined ? attachment : { data: html, isPending: false, error: null }
  const view = useMemo<HtmlPreviewView | undefined>(() => {
    if (content.data === undefined || !config.data?.sandbox_origin) return undefined
    const origin = new URL(config.data.sandbox_origin).origin
    if (thumbnail && origin === window.location.origin) return undefined
    const policy = { parent_origin: window.location.origin, content_kind: 'workspace_html', csp: {} }
    return { title: name, html: content.data, sandbox_origin: origin,
      sandbox_url: `${origin}/artifacts/sandbox?${new URLSearchParams({ policy: JSON.stringify(policy) })}` }
  }, [config.data, content.data, name, thumbnail])
  if (thumbnail && (!view || content.error)) return content.isPending || config.isPending ? null : <span data-thumbnail-unavailable />
  return <section className="trk-html-preview" aria-label="HTML viewer">
    {content.isPending ? <ArtifactSkeleton label="Loading HTML" />
      : content.error ? <p role="alert">Could not load this HTML file. {content.error.message}</p>
        : view ? <ArtifactFrame view={view} />
          : config.isPending ? <ArtifactSkeleton label="Loading viewer" />
            : <p role="alert">HTML preview is unavailable. Configure a separate artifact sandbox origin; source view and download are still available.</p>}
  </section>
}

export function WorkspaceHtmlRoute({ threadId, path }: { threadId: string; path: string }) {
  const name = path.split('/').at(-1) ?? ''
  useEffect(() => {
    const title = document.title
    document.title = name || title
    return () => { document.title = title }
  }, [name])
  const file = useQuery({
    queryKey: ['workspace-html', threadId, path], retry: false, staleTime: Infinity,
    queryFn: async ({ signal }) => {
      if (!threadId || !path.startsWith('/') || !/\.x?html?$/i.test(name)) throw new Error('Invalid workspace HTML link.')
      const contents = await readPreview({ threadId, path, name }, null, signal)
      if (contents.kind === 'unsupported') throw new Error(contents.message)
      if (contents.kind !== 'text' || contents.next) throw new Error('HTML preview requires a text file up to 1 MiB.')
      return contents.rows.join('\n')
    },
  })
  if (file.isError) return <p role="alert">{file.error.message}</p>
  if (file.isPending) return <ArtifactSkeleton label="Loading HTML" />
  return <HtmlFilePreview name={name} html={file.data} />
}

export function HtmlFileRoute({ fileId }: { fileId: string }) {
  const file = useQuery({ ...fileQuery(fileId), retry: false })
  if (!file.data) return file.isError ? <p role="alert">File unavailable or access denied.</p> : <ArtifactSkeleton label="Loading file" />
  const { name, media_type: mediaType } = file.data
  const url = `/api/files/${encodeURIComponent(fileId)}/content`
  if (mediaType !== 'text/html' && mediaType !== 'application/xhtml+xml' && !/\.x?html?$/i.test(name)) {
    return <p>HTML preview is not available for this file. <a href={url} download={name}>Download</a></p>
  }
  return <HtmlFilePreview name={name} url={url} />
}
