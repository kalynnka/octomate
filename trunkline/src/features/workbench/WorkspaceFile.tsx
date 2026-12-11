import { useEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { CopyButton } from '@/components/CopyButton'
import { FileReferenceLocation } from '@/components/fileReferenceContext'
import { Markdown } from '@/components/Markdown'
import { WorkspaceClient, WorkspaceError, type WorkspaceResource } from '@/lib/api/workspace'
import { useWorkbench, type WorkbenchTab } from '@/state/workbench'
import type { FileContents } from './fileChanges'

type FileTab = Extract<WorkbenchTab, { kind: 'file' }>
const previewLimit = 1024 * 1024

function Source({ text, name, line }: { text: string; name: string; line?: number }) {
  const root = useRef<HTMLDivElement>(null)
  const initialLine = useRef(line)
  const language = name.split('.').at(-1)?.toLowerCase() ?? ''
  const count = text.split('\n').length
  useEffect(() => {
    let active = true
    const element = root.current!
    const code = element.querySelector('code')!
    code.textContent = text
    void import('@/components/highlight').then(({ highlightCode }) => { if (active) highlightCode(element) })
    return () => { active = false }
  }, [text])
  useEffect(() => {
    const element = root.current!
    const code = element.querySelector('code')!
    element.scrollTop = initialLine.current ? (initialLine.current - 1) * parseFloat(getComputedStyle(code).lineHeight) : 0
  }, [])
  return <div ref={root} className="trk-workbench-source" role="region" aria-label={`${name} source`} tabIndex={0} data-language={language}>
    <div className="trk-workbench-source-lines">
      {line && line <= count && <span className="trk-workbench-source-selection" style={{ top: (line - 1) * 19 }} aria-hidden="true" />}
      <pre className="trk-workbench-source-gutter" aria-hidden="true">{Array.from({ length: count }, (_, index) => index + 1).join('\n')}</pre>
      <pre><code>{text}</code></pre>
    </div>
  </div>
}

export function WorkspaceFile({ file }: { file: FileTab }) {
  const [source, setSource] = useState(Boolean(file.line))
  const markdown = /\.(?:md|markdown)$/i.test(file.name)
  const query = useQuery({
    queryKey: ['workspace-file', file.threadId, file.path, file.reference ?? false, file.base ?? null],
    staleTime: Infinity,
    retry: false,
    queryFn: async ({ signal }): Promise<FileContents> => {
      const client = await WorkspaceClient.connect(file.threadId, signal)
      try {
        const base = file.base ? { scheme: 'vscode-remote' as const, authority: 'octomate' as const, path: file.base } : null
        const resource: WorkspaceResource = file.reference ? await client.resolvePath(file.path, base, signal)
          : { scheme: 'vscode-remote', authority: 'octomate', path: file.path }
        const info = await client.stat(resource, signal)
        if (info.type & 2) throw new Error('This path is a folder. Open it in the workspace tree.')
        if (info.size > previewLimit) throw new WorkspaceError('EntryTooLarge', 'File exceeds preview limit')
        const chunks: Uint8Array[] = []
        let size = 0
        await client.readStream(resource, { limits: { size: previewLimit } }, chunk => {
          size += chunk.length
          if (size > previewLimit) throw new WorkspaceError('EntryTooLarge', 'File exceeds preview limit')
          chunks.push(chunk)
        }, signal)
        const bytes = new Uint8Array(size)
        let offset = 0
        for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.length }
        let text: string
        try { text = new TextDecoder('utf-8', { fatal: true }).decode(bytes) }
        catch { throw new Error('This file is not UTF-8 text. A text preview is not available.') }
        if (text.includes('\0')) throw new Error('This is a binary file. A text preview is not available.')
        if (text.split('\n').length > 10000) throw new Error('This file exceeds the 10,000-line preview limit.')
        return { resource, text, size }
      } finally { client.close() }
    },
  })
  const contents = query.data ?? null
  useEffect(() => {
    if (contents) useWorkbench.getState().resolveFile(file.id, contents.resource.path)
  }, [file.id, contents])
  const messages: Record<string, string> = { NoPermissions: 'This file is outside the authorized workspace or access was denied.',
    EntryNotFound: contents ? 'File deleted. Showing the last loaded contents.' : 'This file no longer exists.', EntryTooLarge: 'This file exceeds the 1 MiB text preview limit.',
    Unavailable: 'The workspace is unavailable. Use Refresh to retry.', Closed: 'The workspace connection closed. Use Refresh to retry.' }
  const error = query.error
  const message = error instanceof WorkspaceError ? messages[error.code] ?? error.message : error?.message
  const detail = error ? `${error instanceof WorkspaceError ? error.code : 'Error'}: ${error.message}\nFile: ${file.path}\nThread: ${file.threadId}` : ''
  const pin = () => useWorkbench.getState().pin(file.id)
  const line = contents && file.line ? Math.min(file.line, contents.text.split('\n').length) : undefined
  const path = contents?.resource.path.split('/').slice(2).join(' / ') || file.path
  return <div className="trk-workbench-viewer" aria-busy={query.isFetching}
    onCopyCapture={pin} onClickCapture={event => { if (event.target instanceof Element && event.target.closest('button, a, [role="button"]')) pin() }}>
    <div className="trk-workbench-file-head">
      <span className="trk-workbench-breadcrumb" title={file.path}>{path}</span>
      {markdown && <button type="button" aria-pressed={!source} onClick={() => setSource(value => !value)}>{source ? 'Preview' : 'Source'}</button>}
      {contents && <CopyButton text={contents.text} label="Copy file contents" />}
      {error && <CopyButton text={detail} label="Copy file error" />}
      <button type="button" aria-label="Refresh file" title="Refresh file" disabled={query.isFetching} onClick={() => void query.refetch()}>↻</button>
    </div>
    {error && <div className="trk-workbench-empty">
      <p role="alert">{message}</p>
      <details><summary>Error details</summary><pre className="trk-workbench-file-error">{detail}</pre></details>
    </div>}
    {contents ? <>
      {markdown && !source
        ? <div className="trk-workbench-markdown" role="region" aria-label={`${file.name} preview`} tabIndex={0}>
          <FileReferenceLocation value={{ threadId: file.threadId, directory: contents.resource.path.slice(0, contents.resource.path.lastIndexOf('/')) }}>
            <Markdown text={contents.text} />
          </FileReferenceLocation>
        </div>
        : <Source text={contents.text} name={file.name} line={line} />}
      <div className="trk-workbench-file-footer"><span>{contents.size.toLocaleString()} bytes · {contents.text.split('\n').length.toLocaleString()} lines</span><span>{line ? `Ln ${line} · ` : ''}UTF-8 · Read only</span></div>
    </> : query.isPending ? <div className="trk-workbench-file-skeleton" role="status" aria-label="Loading file">
      {[58, 36, 0, 72, 48, 64, 0, 42, 56, 32].map((width, index) => <div key={index} aria-hidden="true">
        <span className="lt-skeleton" />
        <span className="lt-skeleton" style={{ width: `${width}%`, marginLeft: index === 4 || index === 5 ? 24 : 12 }} />
      </div>)}
    </div> : null}
  </div>
}
