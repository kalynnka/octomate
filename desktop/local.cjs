const { spawn } = require('node:child_process')
const { closeSync, mkdirSync, openSync, realpathSync } = require('node:fs')
const { homedir, userInfo } = require('node:os')
const { isAbsolute, join } = require('node:path')
const { createInterface } = require('node:readline')
const { app, BrowserWindow, dialog, session } = require('electron')

async function launchLocal(username) {
  const root = process.env.OCTOMATE_DATA_ROOT ?? join(homedir(), '.octomate')
  if (!isAbsolute(root)) throw new Error('OCTOMATE_DATA_ROOT must be an absolute path')
  const profile = join(root, 'electron')
  mkdirSync(profile, { recursive: true, mode: 0o700 })
  app.setPath('userData', realpathSync(profile))
  if (!app.requestSingleInstanceLock()) return null
  await app.whenReady()

  mkdirSync(join(root, 'logs'), { recursive: true, mode: 0o700 })
  const log = openSync(join(root, 'logs', 'server.log'), 'a', 0o600)
  const python = app.isPackaged
    ? join(process.resourcesPath, 'python', 'bin', 'python3')
    : join(__dirname, '..', '.venv', 'bin', 'python')
  const args = [join(__dirname, 'host.py')]
  const env = { ...process.env, OCTOMATE_DATA_ROOT: root }
  if (app.isPackaged) {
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
  let reply = JSON.parse((await messages.next()).value)
  if (reply.installing) {
    const progress = new BrowserWindow({
      width: 390, height: 150, resizable: false, title: 'Octomate',
      webPreferences: { sandbox: true, contextIsolation: true, nodeIntegration: false },
    })
    const quit = () => app.quit()
    progress.once('closed', quit)
    try {
      await progress.loadURL('data:text/html;charset=utf-8,' + encodeURIComponent(`
        <meta name="color-scheme" content="light dark">
        <style>body { font: 14px system-ui; text-align: center; margin: 26px } progress { width: 90% }</style>
        <p>Installing dependencies for your integrations…</p><progress></progress>
      `))
      reply = JSON.parse((await messages.next()).value)
    } finally {
      progress.off('closed', quit)
      if (!progress.isDestroyed()) progress.destroy()
    }
  }
  const { url, cookies, chooseUsername, error } = reply
  if (error) {
    dialog.showErrorBox('Could not start local Octomate', error)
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

  async function installSession(cookies) {
    await Promise.all(cookies.map(cookie => local.cookies.set(cookie)))
    if (child.exitCode !== null || child.signalCode !== null) throw new Error('Local service stopped')
    child.once('exit', () => app.quit())
  }

  if (!chooseUsername) {
    await installSession(cookies)
    return { origin, local }
  }

  function setup(window) {
    const contents = window.webContents
    let pending = true
    const trusted = frame => frame === contents.mainFrame && frame.url === origin.href
    const cancel = () => {
      pipe.end()
      app.quit()
    }
    window.once('closed', cancel)
    contents.ipc.on('suggest-username', event => {
      event.returnValue = pending && trusted(event.senderFrame) ? userInfo().username : null
    })
    contents.ipc.handle('choose-username', async (event, name) => {
      if (!trusted(event.senderFrame)) throw new Error('Local setup is unavailable')
      if (name === null) return window.close()
      if (!pending || typeof name !== 'string' || !name.trim() || [...name].length > 100) throw new Error('Invalid username')
      pending = false
      pipe.write(JSON.stringify(name.trim()) + '\n')
      const handoff = JSON.parse((await messages.next()).value)
      await installSession(handoff.cookies)
      window.off('closed', cancel)
      contents.ipc.removeHandler('choose-username')
    })
  }
  return { origin, local, setup }
}

module.exports = { launchLocal }
