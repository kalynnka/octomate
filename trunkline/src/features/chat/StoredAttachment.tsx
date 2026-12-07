import { useQuery } from '@tanstack/react-query'
import { fileQuery } from '@/lib/api/client'
import { AttachmentCard } from './AttachmentCard'

export function StoredAttachment({ id }: { id: string }) {
  const { data, isError } = useQuery(fileQuery(id))
  if (!data) return <span role={isError ? 'alert' : 'status'}>{isError ? 'Attachment unavailable' : 'Loading attachment…'}</span>
  const url = `/api/files/${encodeURIComponent(id)}/content`
  return <AttachmentCard name={data.name} mediaType={data.media_type} url={url} fileId={id}
    note={data.media_type.startsWith('image/') ? undefined : `${new Intl.NumberFormat().format(data.size)} bytes`} />
}
