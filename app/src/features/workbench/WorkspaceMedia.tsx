import { lazy, useEffect, useState } from 'react'
import type { AttachmentSource } from '@/state/workbench'

const ImagePreview = lazy(() => import('@/features/chat/ImagePreview'))
const PdfReader = lazy(() => import('@/features/chat/PdfReader'))

export default function WorkspaceMedia({ name, blob }: { name: string; blob: Blob }) {
  const [url, setUrl] = useState('')
  useEffect(() => {
    const next = URL.createObjectURL(blob)
    setUrl(next)
    return () => URL.revokeObjectURL(next)
  }, [blob])
  return url ? <Media name={name} mediaType={blob.type} url={url} /> : null
}

function MediaReader({ url, video }: { url: string; video: boolean }) {
  const [failed, setFailed] = useState(false)
  return <div className="trk-media-reader">
    {video ? <video src={url} controls playsInline onError={() => setFailed(true)} />
      : <audio src={url} controls onError={() => setFailed(true)} />}
    {failed && <p role="alert">This browser cannot play this file. Download it to open in your media player.</p>}
  </div>
}

export function Media({ name, mediaType, url }: AttachmentSource) {
  const [zoom, setZoom] = useState(false)
  const [failed, setFailed] = useState(false)
  if (mediaType === 'application/pdf') return <PdfReader url={url} />
  if (!mediaType.startsWith('image/')) return <MediaReader video={mediaType.startsWith('video/')} url={url} />
  if (failed) return <p role="alert" className="trk-workbench-empty">Could not display this image. Download it to open in another app.</p>
  return <>
    <button type="button" className="trk-workbench-image" aria-label={`Zoom ${name}`} onClick={() => setZoom(true)}>
      <img src={url} alt={name} onError={() => setFailed(true)} />
    </button>
    {zoom && <ImagePreview name={name} mediaType={mediaType} url={url} onClose={() => setZoom(false)} />}
  </>
}
