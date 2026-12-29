const { app, BrowserWindow, dialog, session } = require('electron')
const { join } = require('node:path')
const { launchLocal } = require('./local.cjs')

const remoteUrl = process.env.OCTOMATE_DESKTOP_URL
let startUrl
const webPreferences = { sandbox: true, contextIsolation: true, nodeIntegration: false }

function isWebPage(url) {
  if (!url || url.username || url.password) return false
  return url.protocol === 'https:' ||
    (url.protocol === 'http:' && ['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname))
}

app.enableSandbox()
if (process.platform === 'darwin' && !app.isPackaged) {
  app.once('ready', () => app.dock.setIcon(join(__dirname, 'Octomate.png')))
}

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

async function openWorkbench(setup) {
  const window = new BrowserWindow({
    width: 1440, height: 900,
    webPreferences: setup ? { ...webPreferences, preload: join(__dirname, 'username.cjs') } : webPreferences,
  })
  setup?.(window)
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

async function start() {
  let setup
  if (remoteUrl === undefined) {
    try {
      const service = await launchLocal(app.commandLine.getSwitchValue('username'))
      if (!service) return app.quit()
      startUrl = service.origin
      setup = service.setup
      webPreferences.session = service.local
      app.on('second-instance', () => {
        if (!mainWindow) return openWorkbench()
        if (mainWindow.isMinimized()) mainWindow.restore()
        mainWindow.show()
        mainWindow.focus()
      })
    } catch {
      dialog.showErrorBox('Could not start local Octomate', 'Check logs/server.log in your Octomate data folder.')
      app.quit()
      return
    }
  } else {
    await app.whenReady()
    if (app.commandLine.hasSwitch('local')) {
      dialog.showErrorBox('Conflicting launch options', 'Use --local or OCTOMATE_DESKTOP_URL.')
      return app.quit()
    }
    startUrl = URL.parse(remoteUrl)
  }
  if (!isWebPage(startUrl)) {
    dialog.showErrorBox('Invalid OCTOMATE_DESKTOP_URL', 'Use HTTPS or a loopback HTTP address without credentials.')
    app.quit()
    return
  }

  const activeSession = webPreferences.session ?? session.defaultSession
  activeSession.setPermissionCheckHandler((_, permission, origin, details) =>
    details.isMainFrame && URL.parse(origin)?.origin === startUrl.origin && permission === 'clipboard-sanitized-write')
  activeSession.setPermissionRequestHandler((_, permission, respond, details) => {
    const trusted = details.isMainFrame && URL.parse(details.requestingUrl)?.origin === startUrl.origin
    respond(trusted && (permission === 'clipboard-sanitized-write' ||
      (permission === 'openExternal' && URL.parse(details.externalURL)?.protocol === 'vscode:')))
  })

  app.on('activate', () => {
    if (!mainWindow) openWorkbench()
  })
  return openWorkbench(setup)
}

start()

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit()
})
