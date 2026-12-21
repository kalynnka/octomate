const { app, BrowserWindow, dialog, session } = require('electron')

const startUrl = URL.parse(process.env.OCTOMATE_DESKTOP_URL ?? 'http://127.0.0.1:8000')
const webPreferences = { sandbox: true, contextIsolation: true, nodeIntegration: false }

function isWebPage(url) {
  if (!url || url.username || url.password) return false
  return url.protocol === 'https:' ||
    (url.protocol === 'http:' && ['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname))
}

app.enableSandbox()
app.on('web-contents-created', (_, contents) => {
  // Trunkline opens a blank tab during the click, then supplies the authorization URL.
  contents.setWindowOpenHandler(({ url }) => {
    if (url !== 'about:blank' && !isWebPage(URL.parse(url))) return { action: 'deny' }
    return { action: 'allow', overrideBrowserWindowOptions: { webPreferences } }
  })

  function restrictNavigation(event) {
    if (!event.isMainFrame || event.url === 'about:blank') return
    const target = URL.parse(event.url)
    if (!isWebPage(target) && target?.protocol !== 'vscode:') event.preventDefault()
  }
  contents.on('will-navigate', restrictNavigation)
  contents.on('will-redirect', restrictNavigation)

  contents.on('before-input-event', (event, input) => {
    if (input.type !== 'keyDown' || !input.meta || input.alt || input.control || input.shift) return
    const history = contents.navigationHistory
    if (input.key === '[' && history.canGoBack()) {
      event.preventDefault()
      history.goBack()
    }
    if (input.key === ']' && history.canGoForward()) {
      event.preventDefault()
      history.goForward()
    }
  })
})

let mainWindow

async function openWorkbench() {
  const window = new BrowserWindow({ width: 1440, height: 900, webPreferences })
  mainWindow = window
  window.on('closed', () => { mainWindow = null })
  try {
    await window.loadURL(startUrl.href)
  } catch (error) {
    if (window.isDestroyed()) return
    dialog.showErrorBox('Could not open Octomate', `${startUrl.origin}\n${error.code}`)
    window.close()
  }
}

app.whenReady().then(() => {
  if (!isWebPage(startUrl)) {
    dialog.showErrorBox('Invalid OCTOMATE_DESKTOP_URL', 'Use HTTPS or a loopback HTTP address without credentials.')
    app.quit()
    return
  }

  session.defaultSession.setPermissionCheckHandler((_, permission, origin, details) =>
    details.isMainFrame && URL.parse(origin)?.origin === startUrl.origin && permission === 'clipboard-sanitized-write')
  session.defaultSession.setPermissionRequestHandler((_, permission, respond, details) => {
    const trusted = details.isMainFrame && URL.parse(details.requestingUrl)?.origin === startUrl.origin
    respond(trusted && (permission === 'clipboard-sanitized-write' ||
      (permission === 'openExternal' && URL.parse(details.externalURL)?.protocol === 'vscode:')))
  })

  app.on('activate', () => {
    if (!mainWindow) openWorkbench()
  })
  return openWorkbench()
})

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit()
})
