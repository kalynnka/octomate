import assert from 'node:assert/strict'
import { test } from 'node:test'
import { decodeWorkspaceFrame, encodeWorkspaceFrame, type WorkspaceRpcValue } from '../src/lib/api/workspaceProtocol.ts'

// Golden frames produced by octomate.habitat.reh.client.encode.
const frames: { header: (number | string)[]; body: WorkspaceRpcValue; hex: string }[] = [
  { header: [200], body: null, hex: '0401050332303000' },
  { header: [201, 7], body: ['你好', Uint8Array.of(0, 127, 128, 255), { size: 512, type: 65 }, true],
    hex: '0402050332303105013704040106e4bda0e5a5bd0304007f80ff05167b2273697a65223a3531322c2274797065223a36357d050474727565' },
  { header: [202, 3], body: { name: 'NoPermissions (FileSystemError)', code: 'NoPermissions', message: 'NoPermissions' },
    hex: '04020503323032050133055b7b226e616d65223a224e6f5065726d697373696f6e73202846696c6553797374656d4572726f7229222c22636f6465223a224e6f5065726d697373696f6e73222c226d657373616765223a224e6f5065726d697373696f6e73227d' },
  { header: [100, 1, 'workspace', 'roots'], body: null, hex: '040405033130300501310109776f726b73706163650105726f6f747300' },
]

for (const frame of frames) {
  test(`workspace IPC matches Python's ${frame.header.join('/')} frame`, () => {
    assert.equal(Buffer.from(encodeWorkspaceFrame(frame.header, frame.body)).toString('hex'), frame.hex)
    assert.deepEqual(decodeWorkspaceFrame(Uint8Array.from(Buffer.from(frame.hex, 'hex')).buffer), { header: frame.header, body: frame.body })
  })
}

test('binary subarrays and multi-byte lengths retain every byte', () => {
  const bytes = Uint8Array.from({ length: 65540 }, (_, i) => i % 256).subarray(3, 65539)
  assert.deepEqual(decodeWorkspaceFrame(encodeWorkspaceFrame([204, 129], bytes).buffer), { header: [204, 129], body: bytes })
})

test('Buffer and signed integer wire tags decode without JSON conversion', () => {
  assert.deepEqual(decodeWorkspaceFrame(Uint8Array.of(4, 2, 6, 201, 1, 6, 1, 2, 2, 0, 255).buffer), { header: [201, 1], body: Uint8Array.of(0, 255) })
  assert.deepEqual(decodeWorkspaceFrame(Uint8Array.of(4, 2, 6, 201, 1, 6, 1, 6, 255, 255, 255, 255, 15).buffer), { header: [201, 1], body: -1 })
})

for (const [name, bytes] of [
  ['empty', []], ['missing body', [0]], ['trailing data', [0, 0, 0]], ['truncated string', [0, 1, 3, 65]],
  ['truncated array', [0, 4, 2, 0]], ['truncated length', [0, 1, 128]], ['oversized length', [0, 1, 255, 255, 255, 255, 127]],
  ['unterminated length', [0, 1, 128, 128, 128, 128, 128]], ['unknown tag', [0, 7, 0]], ['invalid JSON', [0, 5, 1, 123]],
  ['invalid UTF-8', [0, 1, 1, 255]], ['excessive nesting', [0, ...Array.from({ length: 66 }, () => [4, 1]).flat(), 0]],
] as const) {
  test(`workspace IPC rejects ${name}`, () => assert.throws(() => decodeWorkspaceFrame(Uint8Array.from(bytes).buffer)))
}
