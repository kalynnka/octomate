const { spawn } = require('node:child_process')
const { once } = require('node:events')
const { closeSync, mkdirSync, openSync, realpathSync } = require('node:fs')
const { homedir } = require('node:os')
const { delimiter, isAbsolute, join } = require('node:path')
const { pathToFileURL } = require('node:url')
const { createInterface } = require('node:readline')
const { app, BrowserWindow, dialog, nativeTheme, session, shell } = require('electron')

const themeBackground = () => (nativeTheme.shouldUseDarkColors ? '#2B2925' : '#EDE6D6')

async function launchLocal({ username, previous }) {
  const rediscover = Boolean(previous)
  const root = process.env.OCTOMATE_DATA_ROOT ?? join(homedir(), '.octomate')
  if (!isAbsolute(root)) throw new Error('OCTOMATE_DATA_ROOT must be an absolute path')
  let firstLaunch = false
  if (!previous) {
    const profile = join(root, 'electron')
    firstLaunch = mkdirSync(profile, { recursive: true, mode: 0o700 }) !== undefined
    app.setPath('userData', realpathSync(profile))
    if (!app.requestSingleInstanceLock()) return null
    await app.whenReady()
  }

  mkdirSync(join(root, 'logs'), { recursive: true, mode: 0o700 })
  const log = openSync(join(root, 'logs', 'server.log'), 'a', 0o600)
  const python = process.defaultApp
    ? join(__dirname, '..', '.venv', 'bin', 'python')
    : join(process.resourcesPath, 'python', 'bin', 'python3')
  const args = [join(__dirname, 'host.py')]
  const env = { ...process.env, OCTOMATE_DATA_ROOT: root }
  if (!process.defaultApp) args.unshift('-I', '-B')
  // Finder and IDE launches don't always inherit the interactive shell's tool paths.
  env.PATH = [process.env.PATH, '/opt/homebrew/bin', '/usr/local/bin', join(homedir(), '.local', 'bin')]
    .filter(Boolean).join(delimiter)
  if (previous) args.push('--rediscover-agents')
  else if (username) args.push(username)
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
  const stop = () => child.kill()
  app.once('will-quit', stop)
  child.once('exit', () => app.off('will-quit', stop))
  const pipe = child.stdio[3]
  child.once('error', error => pipe.destroy(error))
  const messages = createInterface({ input: pipe })[Symbol.asyncIterator]()
  async function nextReply(contents) {
    while (true) {
      const message = JSON.parse((await messages.next()).value)
      if (!message.stage) return message
      if (message.stage === 'habitat') contents?.send('habitat-progress', message.count, message.detail)
      else contents?.send('progress', message.stage, message.ids, message.count)
    }
  }
  let reply = firstLaunch || previous ? null : await nextReply()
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
    contents.ipc.on('skip-habitat', event => {
      if (event.senderFrame === contents.mainFrame && event.senderFrame.url === page) {
        pipe.write('skip\n')
      }
    })
    contents.on('will-navigate', event => event.preventDefault())
    contents.setWindowOpenHandler(({ url }) => {
      if (['https://github.com/docker/sbx-releases/releases/tag/v0.51.0',
        'https://kalynnka.github.io/octomate/en/concepts/architecture/habitats-and-volumes/#2-agent--habitat-execution--test-coverage-matrix'].includes(url)) {
        void shell.openExternal(url)
      }
      return { action: 'deny' }
    })
    const closed = new AbortController()
    async function ask(stage, data) {
      const show = () => {
        if (contents.getURL() === page) contents.send(stage, data)
      }
      contents.on('did-finish-load', show)
      show()
      const [event, answer] = await once(contents.ipc, stage, { signal: closed.signal })
      contents.off('did-finish-load', show)
      if (event.senderFrame !== contents.mainFrame || event.senderFrame.url !== page) {
        throw new Error('Unexpected setup response')
      }
      return answer
    }
    const cancel = () => {
      closed.abort()
      pipe.end()
      if (previous) child.kill()
      else app.quit()
    }
    setup.once('closed', cancel)
    try {
      await setup.loadURL(page)
      setup.show()
      if (previous) contents.send('rediscover')
      reply ??= await nextReply(contents)
      if (reply.chooseUsername) {
        prompted = true
        contents.send('prompt-username')
        reply = await nextReply(contents)
      }
      while (reply.agents || reply.checked) {
        const choices = await ask('review-agents', reply)
        pipe.write(JSON.stringify(choices) + '\n')
        if (!choices.check) contents.send('progress', 'dependencies')
        reply = await nextReply(contents)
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
      if (previous && reply.readyToRestart) {
        const { response } = await dialog.showMessageBox(setup, {
          type: 'question', message: 'Apply your agent selection?',
          detail: 'Restarting the local service interrupts active runs and imports. Save your work first.',
          buttons: ['Cancel', 'Restart service'], defaultId: 0, cancelId: 0,
        })
        if (!response || setup.isDestroyed()) {
          pipe.end()
          return null
        }
        setup.setClosable(false)
        await previous.stop()
        previous = null
        pipe.write('restart\n')
        reply = await nextReply(contents)
      }
      if (prompted && reply.url) await ask('finish')
    } catch (error) {
      if (setup.isDestroyed()) return null
      if (rediscover && !previous) {
        dialog.showErrorBox('Could not restart the local service', 'Check logs/server.log in your Octomate data folder.')
        app.quit()
        return null
      }
      throw error
    } finally {
      setup.off('closed', cancel)
      if (!setup.isDestroyed()) setup.destroy()
    }
  }
  const { url, cookies, error } = reply
  if (error) {
    dialog.showErrorBox('Could not start local Octomate', error)
    if (rediscover && !previous) app.quit()
    return null
  }
  const playground = app.commandLine.hasSwitch('playground')
  if (playground && !rediscover && app.commandLine.getSwitchValue('playground') !== 'resume' && !prompted) {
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
  let restartPlayground = false
  const quit = () => restartPlayground ? app.exit(75) : app.quit()
  child.once('exit', quit)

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
    async stop() {
      child.off('exit', quit)
      const stopped = once(child, 'exit')
      child.kill()
      await stopped
    },
    restart() {
      if (child.killed) return
      // The playground launcher must keep its profile lock across restarts.
      if (playground) restartPlayground = true
      else app.relaunch()
      child.kill() // The exit listener quits Desktop once the service releases its lock.
    },
    tour: prompted ? { importing: Boolean(reply.importing) } : null,
    onImportProgress,
  }
}

module.exports = { launchLocal, themeBackground }
