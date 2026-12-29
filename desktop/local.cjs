const { spawn } = require('node:child_process')
const { closeSync, mkdirSync, openSync, realpathSync } = require('node:fs')
const { homedir } = require('node:os')
const { isAbsolute, join } = require('node:path')
const { pathToFileURL } = require('node:url')
const { createInterface } = require('node:readline')
const { app, BrowserWindow, dialog, session } = require('electron')

async function launchLocal(username) {
  const root = process.env.OCTOMATE_DATA_ROOT ?? join(homedir(), '.octomate')
  if (!isAbsolute(root)) throw new Error('OCTOMATE_DATA_ROOT must be an absolute path')
  const profile = join(root, 'electron')
  const firstLaunch = mkdirSync(profile, { recursive: true, mode: 0o700 }) !== undefined
  app.setPath('userData', realpathSync(profile))
  if (!app.requestSingleInstanceLock()) return null
  await app.whenReady()

  mkdirSync(join(root, 'logs'), { recursive: true, mode: 0o700 })
  const log = openSync(join(root, 'logs', 'server.log'), 'a', 0o600)
  const python = process.defaultApp
    ? join(__dirname, '..', '.venv', 'bin', 'python')
    : join(process.resourcesPath, 'python', 'bin', 'python3')
  const args = [join(__dirname, 'host.py')]
  const env = { ...process.env, OCTOMATE_DATA_ROOT: root }
  if (!process.defaultApp) {
    args.unshift('-I', '-B')
    // Finder doesn't inherit the interactive shell's tool paths.
    env.PATH = [process.env.PATH, '/opt/homebrew/bin', '/usr/local/bin', join(homedir(), '.local', 'bin')]
      .filter(Boolean).join(':')
  }
  if (username) args.push(username)
  let child
  try {
    child = spawn(python, args, {
      cwd: root,
      env,
      stdio: ['ignore', log, log, 'pipe'],
    })
  } finally {
    closeSync(log)
  }
  app.once('will-quit', () => child.kill())
  const pipe = child.stdio[3]
  child.once('error', error => pipe.destroy(error))
  const messages = createInterface({ input: pipe })[Symbol.asyncIterator]()
  const nextReply = async () => JSON.parse((await messages.next()).value)
  let reply = firstLaunch ? null : await nextReply()
  let prompted = false
  if (!reply || reply.installing || reply.chooseUsername) {
    const page = pathToFileURL(join(__dirname, 'setup.html')).href
    const setup = new BrowserWindow({
      width: 740, height: 520, useContentSize: true, resizable: false, show: false,
      webPreferences: {
        sandbox: true, contextIsolation: true, nodeIntegration: false,
        preload: join(__dirname, 'username.cjs'),
      },
    })
    const contents = setup.webContents
    contents.on('will-navigate', event => event.preventDefault())
    const cancel = () => {
      pipe.end()
      app.quit()
    }
    setup.once('closed', cancel)
    try {
      await setup.loadURL(page)
      setup.show()
      reply ??= await nextReply()
      if (reply.installing) {
        contents.send('installing')
        reply = await nextReply()
      }
      if (reply.chooseUsername) {
        prompted = true
        const showPrompt = () => {
          if (contents.getURL() === page) contents.send('prompt-username')
        }
        contents.on('did-finish-load', showPrompt)
        contents.ipc.once('choose-username', (event, name) => {
          if (event.senderFrame !== contents.mainFrame || event.senderFrame.url !== page) return
          if (typeof name !== 'string' || !name.trim() || [...name].length > 100) return
          contents.off('did-finish-load', showPrompt)
          pipe.write(JSON.stringify(name.trim()) + '\n')
        })
        showPrompt()
        reply = await nextReply()
      }
    } catch (error) {
      if (setup.isDestroyed()) return null
      throw error
    } finally {
      setup.off('closed', cancel)
      if (!setup.isDestroyed()) setup.destroy()
    }
  }
  const { url, cookies, error } = reply
  if (error) {
    dialog.showErrorBox('Could not start local Octomate', error)
    return null
  }
  if (app.commandLine.hasSwitch('playground') && !prompted) {
    dialog.showErrorBox('Could not reset Desktop', 'The temporary service skipped onboarding. No workspace was opened.')
    return null
  }
  const origin = new URL(url)
  const local = session.fromPartition('octomate-local')

  // Cookies span ports. Keep this session away from other listeners on the host.
  local.webRequest.onBeforeRequest((details, respond) => {
    const target = new URL(details.url)
    const service = target.host === origin.host && ['http:', 'ws:'].includes(target.protocol)
    respond({ cancel: target.hostname === origin.hostname && !service })
  })

  await Promise.all(cookies.map(cookie => local.cookies.set(cookie)))
  if (child.exitCode !== null || child.signalCode !== null) throw new Error('Local service stopped')
  child.once('exit', () => app.quit())
  return { origin, local }
}

module.exports = { launchLocal }
