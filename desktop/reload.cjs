const { execFile } = require('node:child_process')
const { watch } = require('node:fs')
const { join } = require('node:path')
const { promisify } = require('node:util')

const run = promisify(execFile)
const root = join(__dirname, '..')

function watchSources(restart) {
  let timer
  let building = false
  let rebuild = false

  async function reload() {
    if (building) return
    if (!rebuild) return restart()
    building = true
    try {
      while (rebuild) {
        rebuild = false
        await run('pnpm', ['exec', 'vite', 'build'], { cwd: join(root, 'app') })
      }
      restart()
    } catch (error) {
      console.error(error.message)
    } finally {
      building = false
    }
  }

  for (const dir of ['desktop', 'app/src', 'app/public', 'octomate', 'tentacles', 'cli/octomate_cli', 'protocol/octomate_protocol']) {
    watch(join(root, dir), { recursive: dir !== 'desktop' }, (_, file) => {
      if (!file || !/\.(py|cjs|css|html|svg|tsx?|js|json)$/.test(file)) return
      if (dir.startsWith('app/')) rebuild = true
      clearTimeout(timer)
      timer = setTimeout(reload, 350)
    })
  }
}

module.exports = { watchSources }
