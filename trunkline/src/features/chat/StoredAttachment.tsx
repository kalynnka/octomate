import { useQuery } from '@tanstack/react-query'
import { fileQuery } from '@/lib/api/client'
import { Icon } from '@/components/Icon'

export function StoredAttachment({ id }: { id: string }) {
  const { data, isError } = useQuery(fileQuery(id))
  if (!data) return <span role={isError ? 'alert' : 'status'}>{isError ? 'Attachment unavailable' : 'Loading attachment…'}</span>
  const url = `/api/files/${encodeURIComponent(id)}/content`
  return <a className="trk-stored-attachment" href={url} download={data.name}>
    {data.media_type.startsWith('image/')
      ? <img src={url} alt={data.name} loading="lazy" />
      : <Icon name="paperclip" size={16} />}
    <span>{data.name}<small>{new Intl.NumberFormat().format(data.size)} bytes</small></span>
  </a>
}
