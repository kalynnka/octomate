import { useState } from 'react'
import Lightbox from 'yet-another-react-lightbox'
import Zoom from 'yet-another-react-lightbox/plugins/zoom'
import 'yet-another-react-lightbox/styles.css'
import { Icon } from '@/components/Icon'
import type { AttachmentSource } from '@/state/workbench'

export default function MediaPreview({ name, mediaType, url, popup, onClose }: AttachmentSource & { popup?: boolean; onClose: () => void }) {
  const video = mediaType.startsWith('video/')
  const [failed, setFailed] = useState(false)
  const [expanded, setExpanded] = useState(false)
  const expandLabel = expanded ? 'Collapse preview' : 'Expand preview'
  return <Lightbox open close={onClose} slides={[{ src: url, alt: name }]} plugins={video ? [] : [Zoom]}
    zoom={{ maxZoomPixelRatio: mediaType === 'image/svg+xml' ? 4 : 1 }} className="trk-image-preview" carousel={{ finite: true }} controller={{ closeOnBackdropClick: !popup }}
    portal={{ container: popup ? {
      className: expanded ? 'trk-media-popup trk-media-expanded' : 'trk-media-popup',
      onClick: event => { if (event.target === event.currentTarget) onClose() },
      onKeyDownCapture: event => {
        if (!expanded || event.key !== 'Escape') return
        event.stopPropagation()
        setExpanded(false)
      },
    } : undefined }}
    render={{ buttonPrev: () => null, buttonNext: () => null,
      slide: () => {
        if (!video) return
        if (failed) return <span className="trk-image-unavailable" role="alert">This browser cannot play this file.<br />Download it to open in your media player.</span>
        return <video src={url} aria-label={name} controls playsInline onError={() => setFailed(true)} />
      },
      iconError: () => <span className="trk-image-unavailable" role="alert">Preview unavailable.<br />Download this image to open it in another app.</span>,
    }}
    toolbar={{ buttons: [
      popup && <button key="expand" type="button" className="yarl__button" aria-label={expandLabel} title={expandLabel}
        aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
        <Icon name={expanded ? 'collapse' : 'expand'} size={16} />
      </button>,
      <a key="download" className="yarl__button trk-preview-download" href={url} download={name} aria-label="Download" title="Download">
        {popup ? <Icon name="download" size={16} /> : 'Download'}
      </a>,
      'close',
    ] }} />
}
