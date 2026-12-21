const { spawn } = require('node:child_process')
const { closeSync, mkdirSync, openSync, realpathSync } = require('node:fs')
const { homedir } = require('node:os')
const { isAbsolute, join } = require('node:path')
const { json } = require('node:stream/consumers')
const { app, dialog, session } = require('electron')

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
  const python = join(__dirname, '..', '.venv', 'bin', 'python')
  const args = [join(__dirname, 'host.py')]
  if (username) args.push(username)
  let child
  try {
    child = spawn(python, args, {
      cwd: root,
      env: { ...process.env, OCTOMATE_DATA_ROOT: root },
      stdio: ['ignore', log, log, 'pipe'],
    })
  } finally {
    closeSync(log)
  }
  app.once('will-quit', () => child.kill())
  child.once('error', error => child.stdio[3].destroy(error))
  const { url, cookies, error } = await json(child.stdio[3])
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
  await Promise.all(cookies.map(cookie => local.cookies.set(cookie)))
  if (child.exitCode !== null || child.signalCode !== null) throw new Error('Local service stopped')
  child.once('exit', () => app.quit())
  return { origin, local }
}

module.exports = { launchLocal }
