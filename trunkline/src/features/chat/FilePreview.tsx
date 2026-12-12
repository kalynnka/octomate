import { lazy, Suspense, useEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { BracketTabs } from '@/components/BracketTabs'
import { fetchArtifactConfig } from '@/features/artifacts/api'
import { Icon } from '@/components/Icon'
import type { AttachmentSource } from './AttachmentCard'

const HtmlFilePreview = lazy(() => import('@/features/artifacts/HtmlFilePreview').then(module => ({ default: module.HtmlFilePreview })))
const PdfReader = lazy(() => import('./PdfReader'))

function TextReader({ url }: { url: string }) {
  const { data, isError } = useQuery({ queryKey: ['attachment-text', url], queryFn: async ({ signal }) => {
    const response = await fetch(url, { signal })
    if (!response.ok) throw new Error('Could not load file')
    return response.text()
  } })
  if (data === undefined) return <p role={isError ? 'alert' : 'status'}>{isError ? 'Could not load this file. You can download it instead.' : 'Loading file…'}</p>
  return <pre className="trk-file-text" tabIndex={0}>{data}</pre>
}

export function MediaReader({ url, video }: { url: string; video: boolean }) {
  const [failed, setFailed] = useState(false)
  return <div className="trk-media-reader">
    {video ? <video src={url} controls playsInline onError={() => setFailed(true)} />
      : <audio src={url} controls onError={() => setFailed(true)} />}
    {failed && <p role="alert">This browser cannot play this file. Download it to open in your media player.</p>}
  </div>
}

export default function FilePreview({ name, mediaType, url, fileId, onClose }: AttachmentSource & { onClose: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [source, setSource] = useState(false)
  useEffect(() => {
    const element = dialog.current!
    element.showModal()
    return () => element.close()
  }, [])
  const html = mediaType === 'text/html' || mediaType === 'application/xhtml+xml' || /\.x?html?$/i.test(name)
  const config = useQuery({ queryKey: ['artifact-config'], queryFn: fetchArtifactConfig, staleTime: Infinity, retry: false, enabled: html && Boolean(fileId) })
  const pdf = mediaType === 'application/pdf' || /\.pdf$/i.test(name)
  const video = mediaType.startsWith('video/')
  const audio = mediaType.startsWith('audio/')
  const text = mediaType.startsWith('text/') || /(?:json|xml|javascript|yaml)/i.test(mediaType)
    || /\.(?:txt|md|markdown|csv|tsv|json|jsonl|yaml|yml|toml|xml|html|css|js|jsx|ts|tsx|py|sh|log|sql|rs|go|java|c|cpp|h)$/i.test(name)
  return <dialog ref={dialog} className="trk-dialog trk-file-preview" aria-label={`Preview ${name}`} onClose={event => { if (!event.currentTarget.open) onClose() }}
    onClick={event => { if (event.target === event.currentTarget) dialog.current?.close() }}>
    <header className="trk-file-preview-header">
      <strong title={name}>{name}</strong>
      {html && fileId && config.data && <a href={`${config.data.path}/files/${encodeURIComponent(fileId)}`} target="_blank" rel="noopener noreferrer" onClick={() => dialog.current?.close()}><span aria-hidden="true"><Icon name="externalLink" /></span>Open in new tab</a>}
      <a href={url} download={name}><span aria-hidden="true"><Icon name="download" /></span>Download</a>
      <button type="button" className="trk-dialog-close" aria-label="Close preview" onClick={() => dialog.current?.close()}><Icon name="close" size={18} /></button>
    </header>
    {html && <nav className="trk-html-controls" aria-label="HTML view">
      <BracketTabs tabs={[{ id: 'preview', label: 'Preview' }, { id: 'source', label: 'Source' }]} current={source ? 'source' : 'preview'} onPick={value => setSource(value === 'source')} />
    </nav>}
    <div className="trk-file-preview-body">
      {html ? <Suspense fallback={<p role="status">Loading HTML viewer…</p>}><HtmlFilePreview name={name} url={url} source={source} /></Suspense>
        : pdf ? <Suspense fallback={<p role="status">Loading PDF reader…</p>}><PdfReader url={url} /></Suspense>
        : video || audio ? <MediaReader video={video} url={url} />
          : text ? <TextReader url={url} /> : <p>Preview is not available for this file type. Download it to open in another app.</p>}
    </div>
  </dialog>
}
