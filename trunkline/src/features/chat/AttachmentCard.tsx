import { lazy, Suspense, useEffect, useRef, useState } from 'react'
import type { Attachment } from '@assistant-ui/react'
import { useWorkbench, type AttachmentSource } from '@/state/workbench'
import { Icon } from '@/components/Icon'

const HtmlFilePreview = lazy(() => import('@/features/artifacts/HtmlFilePreview').then(module => ({ default: module.HtmlFilePreview })))

export function AttachmentLoading({ label = 'Loading preview' }: { label?: string }) {
  return <span className="trk-attachment-loading" role="status" aria-label={label}>
    <span className="lt-dots" aria-hidden="true"><i /><i /><i /></span>
  </span>
}

export function AttachmentCard({ name, mediaType, url, fileId, note, failed, loading, onRemove }: AttachmentSource & {
  note?: string
  failed?: boolean
  loading?: boolean
  onRemove?: () => void
}) {
  const [thumbnailFailed, setThumbnailFailed] = useState(false)
  const [loadedUrl, setLoadedUrl] = useState('')
  const thumbnail = useRef<HTMLSpanElement>(null)
  const [visible, setVisible] = useState(false)
  const html = mediaType === 'text/html' || mediaType === 'application/xhtml+xml' || /\.x?html?$/i.test(name)
  useEffect(() => {
    if (!html || !url) return
    const observer = new IntersectionObserver(([entry]) => setVisible(entry.isIntersecting))
    observer.observe(thumbnail.current!)
    return () => observer.disconnect()
  }, [html, url])
  const image = mediaType.startsWith('image/')
  const video = mediaType.startsWith('video/')
  return <div className="trk-attachment" data-draft={onRemove ? '' : undefined} data-image={image ? '' : undefined}>
    <button type="button" className="trk-attachment-open" aria-label={`Preview ${name}`} title={name} disabled={!url} onClick={() =>
      useWorkbench.getState().open({ kind: 'attachment', id: 'attachment:' + url, name, mediaType, url, fileId })}>
      <span ref={thumbnail} className="trk-attachment-thumb" data-html={html ? '' : undefined}>
        {url && image && !thumbnailFailed ? <img src={url} alt={name} loading="lazy" onLoad={() => setLoadedUrl(url)} onError={() => setThumbnailFailed(true)} />
          : url && video && !thumbnailFailed ? <video src={url} muted playsInline preload="metadata" aria-label={name} onLoadedData={() => setLoadedUrl(url)} onError={() => setThumbnailFailed(true)} />
            : <Icon name="file" size={24} />}
        {video && <span className="trk-attachment-play" aria-hidden="true">▶</span>}
        {!loading && url && (html ? visible : (image || video) && !thumbnailFailed && loadedUrl !== url) && <AttachmentLoading />}
      </span>
      {(!image || note) && <span className="trk-attachment-caption">{!image && <span className="trk-attachment-name">{name}</span>}
        {note && <small role={onRemove ? failed ? 'alert' : 'status' : undefined}>{note}</small>}
      </span>}
    </button>
    {html && url && visible && <span className="trk-attachment-html" inert aria-hidden="true">
      <Suspense fallback={null}><HtmlFilePreview name={name} url={url} thumbnail /></Suspense>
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
    loading={status.type === 'running'} failed={status.type === 'incomplete'} note={status.type === 'incomplete' ? status.message : status.type === 'running' || attachment.contentType?.startsWith('image/') ? undefined : 'Ready'} />
}
