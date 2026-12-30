const { readFile } = require('node:fs/promises')
const { join } = require('node:path')
const { app, BrowserWindow, dialog, ipcMain, Menu, session, shell } = require('electron')
const { launchLocal, themeBackground } = require('./local.cjs')

const remoteUrl = process.env.OCTOMATE_DESKTOP_URL
let startUrl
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
let subscribeImportProgress = null
let unsubscribeImportProgress = null

ipcMain.on('theme-change', (event, isDark) => {
  if (!mainWindow || mainWindow.isDestroyed()) return
  if (event.sender !== mainWindow.webContents) return
  mainWindow.setBackgroundColor(isDark ? '#2B2925' : '#EDE6D6')
})

function sendGuideCommand(action) {
  if (!mainWindow || mainWindow.isDestroyed()) return
  if (new URL(mainWindow.webContents.getURL()).origin !== startUrl?.origin) return
  mainWindow.show()
  mainWindow.focus()
  mainWindow.webContents.send('tour', { action })
}

function installConfigControls(service) {
  webPreferences.additionalArguments = ['--octomate-local']
  ipcMain.handle('desktop-config', async (event, action) => {
    const frame = event.senderFrame
    if (!mainWindow || event.sender !== mainWindow.webContents ||
        frame !== event.sender.mainFrame || frame.origin !== startUrl.origin) {
      throw new Error('Expected the local Octomate workbench')
    }
    if (action === 'open') {
      const error = await shell.openPath(service.configHome)
      if (error) dialog.showErrorBox('Could not open the config folder', error)
    } else if (action === 'restart') {
      const { response } = await dialog.showMessageBox(mainWindow, {
        type: 'question',
        message: 'Restart the app?',
        detail: 'This restarts the local service and interrupts active runs and imports. Save your work first.',
        buttons: ['Cancel', 'Restart app'],
        defaultId: 0, cancelId: 0,
      })
      if (response === 1) service.restart()
    }
  })
}

function installMenu() {
  if (process.platform !== 'darwin') return
  const template = [
    { role: 'appMenu' },
    { role: 'fileMenu' },
    { role: 'editMenu' },
    { role: 'viewMenu' },
    { role: 'windowMenu' },
    {
      role: 'help',
      submenu: [
        { label: 'Feature Guides', accelerator: 'CmdOrCtrl+Shift+/', click: () => sendGuideCommand('guides') },
        { label: 'Replay Quick Tour', click: () => sendGuideCommand('tour') },
      ],
    },
  ]
  Menu.setApplicationMenu(Menu.buildFromTemplate(template))
}

async function openWorkbench(tour) {
  const window = new BrowserWindow({
    width: 1440, height: 900,
    backgroundColor: themeBackground(),
    titleBarStyle: process.platform === 'darwin' ? 'hidden' : 'default',
    trafficLightPosition: process.platform === 'darwin' ? { x: 12, y: 8 } : undefined,
    webPreferences: { ...webPreferences, preload: join(__dirname, 'tour.cjs') },
  })
  mainWindow = window
  window.on('closed', () => {
    unsubscribeImportProgress?.()
    unsubscribeImportProgress = null
    mainWindow = null
    if (app.commandLine.hasSwitch('playground')) app.quit()
  })
  try {
    await window.loadURL(startUrl.href)
    if (new URL(window.webContents.getURL()).origin === startUrl.origin) {
      await window.webContents.insertCSS(await readFile(join(__dirname, 'tour.css'), 'utf8'))
      window.webContents.send('tour', {
        autoTour: Boolean(tour),
        importing: Boolean(tour?.importing),
      })
      unsubscribeImportProgress?.()
      unsubscribeImportProgress = subscribeImportProgress?.(progress => {
        if (!window.isDestroyed()) {
          window.webContents.send('import-progress', progress)
        }
      }) ?? null
    }
  } catch (error) {
    if (window.isDestroyed()) return
    dialog.showErrorBox('Could not open Octomate', `${startUrl.origin}\n${error.code}`)
    window.close()
  }
}

async function start() {
  let tour
  if (remoteUrl === undefined) {
    try {
      const service = await launchLocal(app.commandLine.getSwitchValue('username'))
      if (!service) return app.quit()
      startUrl = service.origin
      tour = service.tour
      subscribeImportProgress = service.onImportProgress
      webPreferences.session = service.local
      if (!app.commandLine.hasSwitch('playground')) installConfigControls(service)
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

  installMenu()
  app.on('activate', () => {
    if (!mainWindow) openWorkbench()
  })
  return openWorkbench(tour)
}

start()

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit()
})
