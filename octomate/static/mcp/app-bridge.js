(() => {
  const config = JSON.parse(document.getElementById('octomate-app').textContent)
  const frame = document.createElement('iframe')
  frame.title = 'MCP app'
  frame.allow = 'camera *; microphone *; geolocation *; clipboard-write *; fullscreen *'
  frame.srcdoc = config.html
  const publicNames = new Set(Object.values(config.toolNames))
  const resourceNames = new Map()
  const reserved = 'ui/notifications/sandbox-'

  window.addEventListener('message', (event) => {
    let message = event.data
    if (message?.jsonrpc !== '2.0') return
    if (typeof message.method === 'string' && message.method.startsWith(reserved)) return
    if (event.source === frame.contentWindow) {
      switch (message.method) {
        case 'tools/call': {
          const name = message.params?.name
          const original = Object.hasOwn(config.toolNames, name) ? config.toolNames[name] : undefined
          const ambiguous = original && publicNames.has(name) && original !== name
          const mapped = ambiguous ? undefined : original ?? (publicNames.has(name) ? name : undefined)
          if (!mapped) {
            frame.contentWindow.postMessage({ jsonrpc: '2.0', id: message.id, error: {
              code: -32602, message: `${ambiguous ? 'Ambiguous' : 'Unknown'} tool in this MCP installation: ${name}`,
            } }, '*')
            return
          }
          message = { ...message, params: { ...message.params, name: mapped, _meta: {
            ...message.params._meta, 'octomate/installationId': config.installationId,
          } } }
          break
        }
        case 'resources/read': {
          const uri = message.params?.uri
          if (typeof uri !== 'string') break
          resourceNames.set(message.id, uri)
          const uiPrefix = `ui://${config.installationId}/`
          const upstreamUri = uri.startsWith(uiPrefix) ? `ui://${uri.slice(uiPrefix.length)}` : uri
          message = { ...message, params: { ...message.params,
            uri: config.resourcePrefix + encodeURIComponent(upstreamUri), _meta: {
              ...message.params._meta, 'octomate/installationId': config.installationId,
            },
          } }
          break
        }
        case 'ui/notifications/size-changed': {
          const { height } = message.params ?? {}
          if (typeof height === 'number' && Number.isFinite(height) && height >= 0) {
            frame.style.height = `${height}px`
          }
          break
        }
      }
      window.parent.postMessage(message, '*')
    } else if (event.source === window.parent) {
      const uri = 'method' in message ? undefined : resourceNames.get(message.id)
      if (uri !== undefined) {
        resourceNames.delete(message.id)
        if (Array.isArray(message.result?.contents)) {
          message = { ...message, result: { ...message.result, contents:
            message.result.contents.map(content => ({ ...content, uri })),
          } }
        }
      }
      frame.contentWindow.postMessage(message, '*')
    }
  })
  document.body.append(frame)
})()
