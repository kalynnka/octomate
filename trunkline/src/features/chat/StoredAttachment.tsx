import { useQuery } from '@tanstack/react-query'
import { fileQuery } from '@/lib/api/client'
import { AttachmentCard, AttachmentLoading } from './AttachmentCard'

export function StoredAttachment({ id }: { id: string }) {
  const { data, isError } = useQuery(fileQuery(id))
  if (!data) return isError ? <span role="alert">Attachment unavailable</span>
    : <span className="trk-attachment"><span className="trk-attachment-thumb"><AttachmentLoading label="Loading attachment" /></span></span>
  const url = `/api/files/${encodeURIComponent(id)}/content`
  return <AttachmentCard name={data.name} mediaType={data.media_type} url={url} fileId={id}
    note={data.media_type.startsWith('image/') ? undefined : `${new Intl.NumberFormat().format(data.size)} bytes`} />
}
