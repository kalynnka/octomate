const { execFile } = require('node:child_process')
const { readFile, stat } = require('node:fs/promises')
const { isAbsolute, join } = require('node:path')
const { promisify } = require('node:util')
const { app, BrowserWindow, dialog, ipcMain, Menu, session, shell } = require('electron')
const { launchLocal, themeBackground } = require('./local.cjs')

const remoteUrl = process.env.OCTOMATE_DESKTOP_URL
const supportsUpdates = process.platform === 'darwin' && process.arch === 'arm64' && !process.defaultApp
let startUrl
const webPreferences = { sandbox: true, contextIsolation: true, nodeIntegration: false }

function isWebPage(url) {
  if (!url || url.username || url.password) return false
  return url.protocol === 'https:' ||
    (url.protocol === 'http:' && ['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname))
}

app.enableSandbox()

app.on('web-contents-created', (_, contents) => {
  contents.setWindowOpenHandler(({ url }) => {
    if (contents === mainWindow?.webContents &&
        (url === 'https://kalynnka.github.io/octomate/en/' || url === 'https://code.visualstudio.com/Download')) {
      shell.openExternal(url).catch(error => dialog.showErrorBox('Could not open browser', error.message))
      return { action: 'deny' }
    }
    // Trunkline opens a blank tab during the click, then supplies the authorization URL.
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

ipcMain.handle('vscode-available', event => {
  if (event.sender !== mainWindow?.webContents || event.senderFrame !== event.sender.mainFrame ||
      event.senderFrame.origin !== startUrl.origin) return false
  return Boolean(app.getApplicationNameForProtocol('vscode://file/'))
})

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

const run = promisify(execFile)

async function appCommand(...args) {
  const python = join(process.resourcesPath, 'python', 'bin', 'python3')
  const bundle = join(process.resourcesPath, '..', '..')
  const { stdout } = await run(python, ['-I', '-B', '-m', 'octomate_cli.main', 'app', ...args, '--path', bundle])
  return stdout.trim()
}

function installConfigControls(service) {
  let rediscovering = false
  if (process.defaultApp && app.commandLine.hasSwitch('reload')) {
    const { watchSources } = require('./reload.cjs')
    watchSources(() => service.restart())
  }
  webPreferences.additionalArguments = ['--octomate-local']
  if (supportsUpdates) webPreferences.additionalArguments.push('--octomate-updates')
  ipcMain.handle('desktop-config', async (event, action, value) => {
    const frame = event.senderFrame
    if (!mainWindow || event.sender !== mainWindow.webContents ||
        frame !== event.sender.mainFrame || frame.origin !== startUrl.origin) {
      throw new Error('Expected the local Octomate workbench')
    }
    if (action === 'update-channel' && supportsUpdates) {
      if (value === undefined) return appCommand('channel')
      if (!['stable', 'rc', 'beta'].includes(value)) throw new Error('Invalid update channel')
      return appCommand('channel', value)
    }
    if (action === 'rediscover-agents') {
      if (rediscovering) return
      rediscovering = true
      try {
        const next = await launchLocal({ previous: service })
        if (!next) return
        service = next
        startUrl = next.origin
        subscribeImportProgress = next.onImportProgress
        if (mainWindow) await loadWorkbench(mainWindow)
      } finally {
        rediscovering = false
      }
      return
    }
    if (action === 'show-in-finder' && process.platform === 'darwin') {
      if (typeof value !== 'string' || !isAbsolute(value)) throw new Error('Expected an absolute folder path')
      const folder = await stat(value).catch(() => null)
      if (!folder?.isDirectory()) return dialog.showErrorBox('Folder unavailable', `Cannot find a local folder at ${value}`)
      shell.showItemInFolder(value)
    } else if (action === 'open') {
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

async function checkForUpdates(item) {
  item.enabled = false
  try {
    const version = await appCommand('upgrade', '--check')
    if (!version) {
      await dialog.showMessageBox({ message: 'No newer version available', detail: `You’re using Octomate ${app.getVersion()}.` })
      return
    }
    const { response } = await dialog.showMessageBox({
      message: `Octomate ${version} is available`,
      detail: 'Download the app and its bundled core to Downloads and verify the checksum. Your current session will stay open.',
      buttons: ['Download', 'Later'], cancelId: 1,
    })
    if (response !== 0) return
    const path = await appCommand('upgrade')
    if (!path) throw new Error('The update is no longer available.')
    shell.showItemInFolder(path)
    await dialog.showMessageBox({
      message: 'Download verified',
      detail: 'Finish active runs and imports, quit Octomate, then open the disk image and replace Octomate in Applications.',
    })
  } catch (error) {
    dialog.showErrorBox('Could not update Octomate', error.stderr?.trim() || error.message)
  } finally {
    item.enabled = true
  }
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
        ...(supportsUpdates
          ? [{ label: 'Check for Updates…', click: checkForUpdates }, { type: 'separator' }]
          : []),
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
  await loadWorkbench(window, tour)
}

async function loadWorkbench(window, tour) {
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
      const service = await launchLocal({ username: app.commandLine.getSwitchValue('username') })
      if (!service) return app.quit()
      startUrl = service.origin
      tour = service.tour
      subscribeImportProgress = service.onImportProgress
      webPreferences.session = service.local
      installConfigControls(service)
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
