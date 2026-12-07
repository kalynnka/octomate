import Lightbox from 'yet-another-react-lightbox'
import Zoom from 'yet-another-react-lightbox/plugins/zoom'
import 'yet-another-react-lightbox/styles.css'
import type { AttachmentSource } from './AttachmentCard'

export default function ImagePreview({ name, url, onClose }: AttachmentSource & { onClose: () => void }) {
  return <Lightbox open close={onClose} slides={[{ src: url, alt: name }]} plugins={[Zoom]}
    className="trk-image-preview" carousel={{ finite: true }} controller={{ closeOnBackdropClick: true }}
    render={{ buttonPrev: () => null, buttonNext: () => null,
      iconError: () => <span className="trk-image-unavailable" role="alert">Preview unavailable.<br />Download this image to open it in another app.</span>,
    }}
    toolbar={{ buttons: [<a key="download" className="yarl__button trk-preview-download" href={url} download={name}>Download</a>, 'close'] }} />
}
