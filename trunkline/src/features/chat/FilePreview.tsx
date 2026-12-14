import { lazy, Suspense, useMemo, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Icon } from '@/components/Icon'
import { Markdown } from '@/components/Markdown'
import { ellipsis } from '@/components/text'
import { FileIcon } from '@/features/workbench/FileIcon'
import { FileSkeleton, Source } from '@/features/workbench/WorkspaceFile'
import { attachmentTextQuery } from '@/lib/api/client'
import type { AttachmentSource } from '@/state/workbench'

const HtmlFilePreview = lazy(() => import('@/features/artifacts/HtmlFilePreview').then(module => ({ default: module.HtmlFilePreview })))
const Media = lazy(() => import('@/features/workbench/WorkspaceMedia').then(module => ({ default: module.Media })))

export function AttachmentTab({ file }: { file: AttachmentSource }) {
  const { name, mediaType, url, fileId } = file
  const [source, setSource] = useState(false)
  const html = mediaType === 'text/html' || mediaType === 'application/xhtml+xml' || /\.x?html?$/i.test(name)
  const markdown = mediaType === 'text/markdown' || /\.(?:md|markdown)$/i.test(name)
  const pdf = mediaType === 'application/pdf' || /\.pdf$/i.test(name)
  const media = /^(image|video|audio)\//.test(mediaType)
  const text = html || markdown || mediaType.startsWith('text/') || /(?:json|xml|javascript|yaml)/i.test(mediaType)
    || /\.(?:txt|csv|tsv|json|jsonl|yaml|yml|toml|xml|css|js|jsx|ts|tsx|py|sh|log|sql|rs|go|java|c|cpp|h)$/i.test(name)
  const root = useRef<HTMLDivElement>(null)
  const { data, error } = useQuery(attachmentTextQuery(text && !pdf && !media ? url : undefined))
  const rows = useMemo(() => data?.split(/\r?\n/) ?? [], [data])
  return <div className="trk-workbench-viewer">
    <div className="trk-workbench-breadcrumb-bar">
      <FileIcon name={name} />
      <span className="trk-workbench-breadcrumb" style={ellipsis}>{name}</span>
      {(html || markdown) && <button type="button" aria-pressed={!source} onClick={() => setSource(value => !value)}>{source ? 'Preview' : 'Source'}</button>}
      {html && fileId && <a href={`/attachments/${encodeURIComponent(fileId)}`} target="_blank" rel="noopener noreferrer" aria-label="Open HTML preview in new tab">
        <Icon name="externalLink" size={12} />
      </a>}
      <a href={url} download={name} aria-label="Download file"><Icon name="download" size={12} /></a>
    </div>
    <Suspense fallback={<FileSkeleton />}>
      {pdf || media ? <div className="trk-file-preview-body"><Media name={name} mediaType={pdf ? 'application/pdf' : mediaType} url={url} /></div>
        : !text ? <p className="trk-workbench-empty">Preview is not available for this file type. Download it to open in another app.</p>
        : error ? <p className="trk-workbench-empty" role="alert">Could not load this file. {error.message}</p>
        : data === undefined ? <FileSkeleton />
        : html && !source ? <div className="trk-file-preview-body"><HtmlFilePreview name={name} html={data} /></div>
        : markdown && !source ? <div className="trk-workbench-markdown" role="region" aria-label={name + ' preview'} tabIndex={0}><Markdown text={data} /></div>
        : <Source name={name} rows={rows} root={root} />}
    </Suspense>
    <div className="trk-workbench-file-footer"><span>Attachment</span><span>Read only</span></div>
  </div>
}
