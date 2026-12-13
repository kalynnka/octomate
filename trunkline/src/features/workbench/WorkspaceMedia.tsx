import { lazy, useEffect, useState } from 'react'
import { MediaReader } from '@/features/chat/FilePreview'

const ImagePreview = lazy(() => import('@/features/chat/ImagePreview'))
const PdfReader = lazy(() => import('@/features/chat/PdfReader'))

export default function WorkspaceMedia({ name, blob }: { name: string; blob: Blob }) {
  const [url, setUrl] = useState('')
  const [zoom, setZoom] = useState(false)
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    const next = URL.createObjectURL(blob)
    setUrl(next)
    return () => URL.revokeObjectURL(next)
  }, [blob])
  if (!url) return null
  if (blob.type === 'application/pdf') return <PdfReader url={url} />
  if (!blob.type.startsWith('image/')) return <MediaReader video={blob.type.startsWith('video/')} url={url} />
  if (failed) return <p role="alert" className="trk-workbench-empty">Could not display this image. Download it to open in another app.</p>
  return <>
    <button type="button" className="trk-workbench-image" aria-label={`Zoom ${name}`} onClick={() => setZoom(true)}>
      <img src={url} alt={name} onError={() => setFailed(true)} />
    </button>
    {zoom && <ImagePreview name={name} mediaType={blob.type} url={url} onClose={() => setZoom(false)} />}
  </>
}
