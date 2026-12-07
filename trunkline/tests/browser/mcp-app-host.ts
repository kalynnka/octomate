import { AppBridge, PostMessageTransport } from '@modelcontextprotocol/ext-apps/app-bridge'
import type { CallToolRequest, ReadResourceRequest } from '@modelcontextprotocol/client'

export interface AppDocument { id: string; namespace: string; html: string }

declare global {
  interface Window {
    mountApps: (documents: AppDocument[], sandbox: string) => Promise<void>
    bridges: AppBridge[]
    calls: CallToolRequest['params'][]
    reads: ReadResourceRequest['params'][]
  }
}

window.bridges = []
window.calls = []
window.reads = []
window.mountApps = async (documents, sandbox) => {
  for (const document of documents) {
    const frame = window.document.createElement('iframe')
    frame.title = document.namespace
    frame.id = document.namespace
    frame.sandbox.value = sandbox
    window.document.body.append(frame)
    if (!frame.contentWindow) throw new Error('Missing app window')
    const bridge = new AppBridge(null, { name: 'Test host', version: '1' }, {
      serverTools: {}, serverResources: {},
    }, { hostContext: { theme: 'light' } })
    bridge.oncalltool = async params => {
      window.calls.push(params)
      if (params._meta?.['octomate/installationId'] !== document.id) throw new Error('Wrong installation')
      if (params.name !== `personal_${document.namespace}_submit`) throw new Error('Wrong tool name')
      return { content: [{ type: 'text', text: `${document.namespace}: submitted` }] }
    }
    bridge.onreadresource = async params => {
      window.reads.push(params)
      if (params._meta?.['octomate/installationId'] !== document.id) throw new Error('Wrong resource installation')
      return { contents: [{ uri: params.uri, mimeType: 'text/plain', text: `${document.namespace}: saved` }] }
    }
    bridge.onsizechange = ({ height }) => { if (height !== undefined) frame.style.height = `${height}px` }
    await bridge.connect(new PostMessageTransport(frame.contentWindow, frame.contentWindow))
    window.bridges.push(bridge)
    frame.srcdoc = `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-src 'none'">${document.html}`
  }
}
