import { useEffect, useRef, useState } from 'react'
import { Document, Page, pdfjs } from 'react-pdf'
import 'react-pdf/dist/Page/TextLayer.css'
import 'react-pdf/dist/Page/AnnotationLayer.css'

pdfjs.GlobalWorkerOptions.workerSrc = new URL('pdfjs-dist/build/pdf.worker.min.mjs', import.meta.url).toString()

const options = {
  cMapUrl: `${import.meta.env.BASE_URL}pdfjs/cmaps/`, cMapPacked: true,
  standardFontDataUrl: `${import.meta.env.BASE_URL}pdfjs/standard_fonts/`,
  wasmUrl: `${import.meta.env.BASE_URL}pdfjs/wasm/`,
}

export default function PdfReader({ url }: { url: string }) {
  const viewport = useRef<HTMLDivElement>(null)
  const [width, setWidth] = useState(600)
  const [pages, setPages] = useState(0)
  const [protectedFile, setProtectedFile] = useState(false)
  const [page, setPage] = useState(1)
  const [scale, setScale] = useState(1)
  useEffect(() => {
    const observer = new ResizeObserver(([entry]) => { if (entry) setWidth(Math.max(1, entry.contentRect.width - 32)) })
    if (viewport.current) observer.observe(viewport.current)
    return () => observer.disconnect()
  }, [])
  if (protectedFile) return <p role="status">This PDF requires a password. Download it to open in your PDF reader.</p>
  return <div className="trk-pdf-reader">
    <nav className="trk-pdf-toolbar" aria-label="PDF controls">
      <button type="button" disabled={page <= 1} onClick={() => setPage(value => value - 1)}>Previous</button>
      <span role="status">Page {page} of {pages || '…'}</span>
      <button type="button" disabled={page >= pages} onClick={() => setPage(value => value + 1)}>Next</button>
      <button type="button" aria-label="Zoom out" disabled={scale <= 0.5} onClick={() => setScale(value => value - 0.25)}>−</button>
      <button type="button" onClick={() => setScale(1)} aria-label="Fit page width">{Math.round(scale * 100)}%</button>
      <button type="button" aria-label="Zoom in" disabled={scale >= 3} onClick={() => setScale(value => value + 0.25)}>+</button>
    </nav>
    <div className="trk-pdf-pages" ref={viewport}>
      <Document file={url} options={options} suspense={false} onLoadSuccess={({ numPages }) => setPages(numPages)}
        loading={<p role="status">Loading PDF…</p>} error={<p role="alert">Could not read this PDF. You can download it instead.</p>}
        onPassword={() => setProtectedFile(true)}>
        <Page pageNumber={page} width={width} scale={scale} loading={<p role="status">Loading page…</p>} />
      </Document>
    </div>
  </div>
}
