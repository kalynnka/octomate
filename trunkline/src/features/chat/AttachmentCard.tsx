import { lazy, Suspense, useEffect, useRef, useState } from 'react'
import type { Attachment } from '@assistant-ui/react'
import { useWorkbench, type AttachmentSource } from '@/state/workbench'
import { Icon } from '@/components/Icon'
import { FileIcon } from '@/features/workbench/FileIcon'

const HtmlFilePreview = lazy(() => import('@/features/artifacts/HtmlFilePreview').then(module => ({ default: module.HtmlFilePreview })))
const MediaPreview = lazy(() => import('./ImagePreview'))

export function AttachmentLoading({ label = 'Loading preview' }: { label?: string }) {
  return <span className="trk-attachment-loading" role="status" aria-label={label}>
    <span className="lt-dots" aria-hidden="true"><i /><i /><i /></span>
  </span>
}

export function AttachmentCard({ name, mediaType, url, fileId, thumbnailUrl, error, loading, onRemove }: AttachmentSource & {
  thumbnailUrl?: string
  error?: string
  loading?: boolean
  onRemove?: () => void
}) {
  const [failedUrl, setFailedUrl] = useState('')
  const [loadedUrl, setLoadedUrl] = useState('')
  const thumbnail = useRef<HTMLSpanElement>(null)
  const [visible, setVisible] = useState(false)
  const [viewerOpen, setViewerOpen] = useState(false)
  const draftUrl = url.startsWith('blob:') ? url : undefined
  const image = mediaType.startsWith('image/')
  const video = mediaType.startsWith('video/')
  const html = draftUrl && (mediaType === 'text/html' || mediaType === 'application/xhtml+xml' || /\.x?html?$/i.test(name))
  const preview = thumbnailUrl ?? (image || video ? draftUrl : undefined)
  useEffect(() => {
    if (!html && !preview) return
    const observer = new IntersectionObserver(([entry]) => {
      setVisible(entry.isIntersecting)
      if (entry.isIntersecting && !html) observer.disconnect()
    })
    observer.observe(thumbnail.current!)
    return () => observer.disconnect()
  }, [html, preview])
  const showPreview = visible && preview && preview !== failedUrl
  return <div className="trk-attachment" data-image={image ? '' : undefined}>
    <button type="button" className="trk-attachment-open" aria-label={`Preview ${name}`} title={name} disabled={!url} onClick={() => {
      if (image || video) setViewerOpen(true)
      else useWorkbench.getState().open({ kind: 'attachment', id: 'attachment:' + url, name, mediaType, url, fileId })
    }}>
      <span ref={thumbnail} className="trk-attachment-thumb">
        {showPreview && (thumbnailUrl || image) ? <img src={preview} alt={name} loading="lazy" onLoad={() => setLoadedUrl(preview)} onError={() => setFailedUrl(preview)} />
          : showPreview && video ? <video src={preview} muted playsInline preload="metadata" aria-label={name} onLoadedData={() => setLoadedUrl(preview)} onError={() => setFailedUrl(preview)} />
            : <FileIcon name={name} />}
        {video && showPreview && <span className="trk-attachment-play" aria-hidden="true">▶</span>}
        {!loading && (html ? visible : showPreview && loadedUrl !== preview) && <AttachmentLoading />}
      </span>
      {error ? <span role="alert">{error}</span> : <span className="trk-attachment-name">{name}</span>}
    </button>
    {viewerOpen && <Suspense fallback={null}>
      <MediaPreview popup name={name} mediaType={mediaType} url={url} onClose={() => setViewerOpen(false)} />
    </Suspense>}
    {html && visible && <span className="trk-attachment-html" inert aria-hidden="true">
      <Suspense fallback={null}><HtmlFilePreview name={name} url={draftUrl} thumbnail /></Suspense>
    </span>}
    {loading && <AttachmentLoading label={`Uploading ${name}`} />}
    {onRemove && <button type="button" className="trk-copy-button trk-attachment-remove" aria-label={`Remove ${name}`} onClick={onRemove}><Icon name="close" size={14} /></button>}
  </div>
}

export function DraftAttachment({ attachment, onRemove }: { attachment: Attachment; onRemove: () => void }) {
  const file = 'file' in attachment ? attachment.file : undefined
  const [url, setUrl] = useState('')
  useEffect(() => {
    if (!file) return
    const preview = URL.createObjectURL(file)
    setUrl(preview)
    return () => {
      useWorkbench.getState().close('attachment:' + preview)
      URL.revokeObjectURL(preview)
    }
  }, [file])
  const stored = attachment.content?.find(part => part.type === 'file' && part.sourceType === 'id')
  const status = attachment.status
  return <AttachmentCard name={attachment.name} mediaType={attachment.contentType ?? ''} url={url} fileId={stored?.type === 'file' ? stored.data : undefined} onRemove={onRemove}
    loading={status.type === 'running'} error={status.type === 'incomplete' ? status.message : undefined} />
}
