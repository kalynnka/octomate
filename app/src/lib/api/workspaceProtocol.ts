type JsonValue = null | boolean | number | string | JsonValue[] | { [key: string]: JsonValue }
export type WorkspaceRpcValue = JsonValue | Uint8Array | WorkspaceRpcValue[]

const encoder = new TextEncoder()
const decoder = new TextDecoder('utf-8', { fatal: true })

export function encodeWorkspaceValue(value: WorkspaceRpcValue): Uint8Array<ArrayBuffer> {
  if (value === null) return Uint8Array.of(0)
  const array = Array.isArray(value)
  const kind = array ? 4 : typeof value === 'string' ? 1 : value instanceof Uint8Array ? 3 : 5
  const parts = array ? value.map(encodeWorkspaceValue)
    : [value instanceof Uint8Array ? value : encoder.encode(typeof value === 'string' ? value : JSON.stringify(value))]
  let size = array ? parts.length : parts[0].length
  const prefix = [kind]
  while (size > 127) { prefix.push((size & 127) | 128); size = Math.floor(size / 128) }
  prefix.push(size)
  const output = new Uint8Array(prefix.length + parts.reduce((total, part) => total + part.length, 0))
  output.set(prefix)
  let offset = prefix.length
  for (const part of parts) { output.set(part, offset); offset += part.length }
  return output
}

export function encodeWorkspaceFrame(header: (number | string)[], body: WorkspaceRpcValue): Uint8Array<ArrayBuffer> {
  const head = encodeWorkspaceValue(header)
  const payload = encodeWorkspaceValue(body)
  const frame = new Uint8Array(head.length + payload.length)
  frame.set(head)
  frame.set(payload, head.length)
  return frame
}

/** Code-OSS IPC values, without the REH transport envelope stripped by the API. */
export function decodeWorkspaceFrame(frame: ArrayBuffer): { header: unknown; body: unknown } {
  const bytes = new Uint8Array(frame)
  let offset = 0
  function value(depth = 0): unknown {
    if (offset >= bytes.length || depth > 64) throw new Error('Invalid workspace RPC value')
    const kind = bytes[offset++]
    if (kind === 0) return null
    let size = 0
    let shift = 0
    let byte: number
    do {
      if (offset >= bytes.length || shift >= 35) throw new Error('Invalid workspace RPC length')
      byte = bytes[offset++]
      size += (byte & 127) * 2 ** shift
      shift += 7
    } while (byte & 128)
    if (size > 0xffffffff) throw new Error('Invalid workspace RPC length')
    if (kind === 6) return size | 0
    if (kind === 4) {
      if (size > bytes.length - offset) throw new Error('Truncated workspace RPC array')
      return Array.from({ length: size }, () => value(depth + 1))
    }
    const end = offset + size
    if (end > bytes.length) throw new Error('Truncated workspace RPC payload')
    const payload = bytes.subarray(offset, end)
    offset = end
    if (kind === 1) return decoder.decode(payload)
    if (kind === 2 || kind === 3) return payload
    if (kind === 5) return JSON.parse(decoder.decode(payload)) as unknown
    throw new Error(`Unsupported workspace RPC value: ${kind}`)
  }
  const header = value()
  const body = value()
  if (offset !== bytes.length) throw new Error('Trailing workspace RPC data')
  return { header, body }
}
