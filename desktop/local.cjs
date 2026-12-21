const { spawn } = require('node:child_process')
const { join } = require('node:path')
const { json } = require('node:stream/consumers')
const { app, session } = require('electron')

async function launchLocal(username) {
  const python = join(__dirname, '..', '.venv', 'bin', 'python')
  const args = [join(__dirname, 'host.py')]
  if (username) args.push(username)
  const child = spawn(python, args, {
    env: { ...process.env, OCTOMATE_HOME: process.env.OCTOMATE_HOME ?? join(__dirname, 'config') },
    stdio: ['ignore', 'inherit', 'inherit', 'pipe'],
  })
  app.once('will-quit', () => child.kill())
  child.once('error', error => child.stdio[3].destroy(error))
  const { url, cookies } = await json(child.stdio[3])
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
