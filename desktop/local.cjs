const { spawn } = require('node:child_process')
const { once } = require('node:events')
const { closeSync, mkdirSync, openSync, realpathSync } = require('node:fs')
const { homedir } = require('node:os')
const { isAbsolute, join } = require('node:path')
const { pathToFileURL } = require('node:url')
const { createInterface } = require('node:readline')
const { app, BrowserWindow, dialog, nativeTheme, session } = require('electron')

const themeBackground = () => (nativeTheme.shouldUseDarkColors ? '#2B2925' : '#EDE6D6')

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
  async function nextReply(contents) {
    while (true) {
      const message = JSON.parse((await messages.next()).value)
      if (!message.stage) return message
      contents?.send('progress', message.stage, message.ids, message.count)
    }
  }
  let reply = firstLaunch ? null : await nextReply()
  let prompted = false
  if (!reply || reply.installing || reply.chooseUsername) {
    const page = pathToFileURL(join(__dirname, 'setup.html')).href
    const setup = new BrowserWindow({
      width: 680, height: 520, useContentSize: true, resizable: false, show: false,
      backgroundColor: themeBackground(),
      titleBarStyle: process.platform === 'darwin' ? 'hiddenInset' : 'default',
      trafficLightPosition: process.platform === 'darwin' ? { x: 18, y: 18 } : undefined,
      webPreferences: {
        sandbox: true, contextIsolation: true, nodeIntegration: false,
        preload: join(__dirname, 'username.cjs'), backgroundThrottling: false,
      },
    })
    const contents = setup.webContents
    contents.on('will-navigate', event => event.preventDefault())
    async function ask(stage, data) {
      const show = () => {
        if (contents.getURL() === page) contents.send(stage, data)
      }
      contents.on('did-finish-load', show)
      show()
      const [event, answer] = await once(contents.ipc, stage)
      contents.off('did-finish-load', show)
      if (event.senderFrame !== contents.mainFrame || event.senderFrame.url !== page) {
        throw new Error('Unexpected setup response')
      }
      return answer
    }
    const cancel = () => {
      pipe.end()
      app.quit()
    }
    setup.once('closed', cancel)
    try {
      await setup.loadURL(page)
      setup.show()
      reply ??= await nextReply(contents)
      if (reply.chooseUsername) {
        prompted = true
        contents.send('prompt-username')
        reply = await nextReply(contents)
        if (reply.agents) {
          const choices = await ask('review-agents', reply.agents)
          pipe.write(JSON.stringify(choices) + '\n')
          contents.send('progress', 'dependencies')
          reply = await nextReply(contents)
        }
      }
      while (reply.installing) {
        const integrations = reply.installing
        contents.send('installing', integrations)
        reply = await nextReply(contents)
        if (reply.installFailed) {
          await ask('retry-install', integrations)
          pipe.write('retry\n')
          reply = await nextReply(contents)
        }
      }
      if (prompted && reply.url) await ask('finish')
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
    dialog.showErrorBox('Could not reset the app', 'The temporary service skipped onboarding. No workspace was opened.')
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

  let latestImport = reply.importing
    ? {
        type: 'discovering',
        agent: null,
        conversationsDone: 0,
        conversationsTotal: 0,
        imported: 0,
        messages: 0,
        failed: 0,
        done: false,
      }
    : null
  const importListeners = new Set()
  const onImportProgress = listener => {
    importListeners.add(listener)
    if (latestImport) listener(latestImport)
    return () => importListeners.delete(listener)
  }

  if (reply.importing) {
    ;(async () => {
      try {
        while (true) {
          const next = await messages.next()
          if (next.done) break
          const parsed = JSON.parse(next.value)
          if (!parsed.importProgress) continue
          latestImport = parsed.importProgress
          for (const listener of importListeners) listener(latestImport)
        }
      } catch {
        // Pipe closed on exit or service shutdown.
      }
    })()
  }

  return {
    origin,
    local,
    configHome: reply.configHome,
    restart() {
      if (child.killed) return
      app.relaunch()
      child.kill() // The exit listener quits Desktop once the service releases its lock.
    },
    tour: prompted ? { importing: Boolean(reply.importing) } : null,
    onImportProgress,
  }
}

module.exports = { launchLocal, themeBackground }
