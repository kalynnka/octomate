import { documentSymbols } from './symbols'

self.onmessage = ({ data }: MessageEvent<{ name: string; rows: string[] }>) => {
  self.postMessage(documentSymbols(data.name, data.rows))
}
