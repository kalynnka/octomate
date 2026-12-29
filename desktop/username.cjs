const { ipcRenderer } = require('electron')

window.addEventListener('DOMContentLoaded', () => {
  const dark = window.matchMedia('(prefers-color-scheme: dark)')
  const updateTheme = () => {
    document.documentElement.dataset.theme = dark.matches ? 'dark' : 'light'
  }
  updateTheme()
  dark.addEventListener('change', updateTheme)
})

const names = {
  codex: 'Codex', 'codex-runtime': 'Codex CLI', claude: 'Claude Code', deepseek: 'DeepSeek',
  acp: 'ACP', acp_agent: 'ACP agents', inkling: 'Inkling', lark: 'Lark', slack: 'Slack', discord: 'Discord',
  web: 'Web',
}
const integrationNames = ids => new Intl.ListFormat('en').format(new Set(ids.map(id => names[id] ?? id)))

ipcRenderer.on('progress', (_, stage, ids) => {
  document.querySelector('form').hidden = true
  document.getElementById('agents').hidden = true
  document.getElementById('installation').hidden = true
  document.querySelector('section').hidden = false
  const steps = {
    database: 'Preparing your local database.',
    discovery: 'Checking installed agents and sign-ins.',
    dependencies: 'Checking dependencies for your selection.',
    service: 'Starting the local service.',
    models: `Checking available models for ${integrationNames(ids ?? [])}.`,
  }
  document.getElementById('stage').textContent = 'Preparing Octomate'
  document.querySelector('section p').textContent = steps[stage]
})

ipcRenderer.on('installing', (_, ids) => {
  const installation = document.getElementById('installation')
  installation.hidden = false
  const list = installation.querySelector('ul')
  for (const row of list.children) {
    row.className = 'done'
    row.lastElementChild.textContent = 'Installed'
  }
  for (const id of ids) {
    let row = Array.from(list.children).find(item => item.dataset.id === id)
    if (!row) {
      row = document.createElement('li')
      row.dataset.id = id
      if (['codex', 'claude', 'deepseek'].includes(id)) {
        const icon = document.createElement('i')
        icon.dataset.agent = id
        row.append(icon)
      }
      row.append(names[id] ?? id, document.createElement('span'))
      list.append(row)
    }
    row.className = 'installing'
    row.lastElementChild.textContent = 'Installing…'
  }
  list.scrollTop = list.scrollHeight
  document.getElementById('stage').textContent = 'Preparing Octomate'
  document.querySelector('section p').textContent = `Installing components for ${integrationNames(ids)}.`
  document.querySelector('.lt-scanbar').hidden = false
  document.getElementById('retry').hidden = true
})

ipcRenderer.on('retry-install', (_, ids) => {
  for (const row of document.querySelectorAll('#installation .installing')) {
    row.className = 'failed'
    row.lastElementChild.textContent = 'Failed'
  }
  document.getElementById('stage').textContent = `Couldn’t install ${integrationNames(ids)}`
  document.querySelector('section p').textContent = 'Check your connection and try again. Details are in logs/server.log.'
  document.querySelector('.lt-scanbar').hidden = true
  const retry = document.getElementById('retry')
  retry.hidden = false
  retry.focus()
  retry.onclick = () => {
    retry.onclick = null
    ipcRenderer.send('retry-install')
  }
})

ipcRenderer.once('prompt-username', () => {
  const form = document.querySelector('form')
  const input = form.elements.username
  const button = form.querySelector('button')
  const hint = document.getElementById('hint')
  const validate = () => {
    const tooLong = [...input.value].length > 100
    input.setAttribute('aria-invalid', String(tooLong))
    hint.textContent = tooLong ? 'Use 100 characters or fewer.' : ''
    button.disabled = tooLong || !input.value.trim()
  }

  document.querySelector('section').hidden = true
  form.hidden = false
  validate()
  input.focus()
  input.addEventListener('input', validate)
  form.addEventListener('submit', event => {
    event.preventDefault()
    if (button.disabled) return
    input.disabled = button.disabled = true
    ipcRenderer.send('prompt-username', input.value.trim())
  })
  window.addEventListener('keydown', event => {
    if (event.key === 'Escape' && !input.disabled) window.close()
  })
})

ipcRenderer.once('review-agents', (_, agents) => {
  document.querySelector('section').hidden = true
  document.getElementById('agents').hidden = false
  const list = document.querySelector('#agents ul')
  const detected = Object.values(agents).filter(status => status === 'credentials detected').length
  document.getElementById('summary').textContent = detected
    ? 'Select the agents to enable on this habitat.'
    : 'No sign-ins found. You can still explore Octomate.'
  for (const [id, status] of Object.entries(agents)) {
    const row = document.createElement('li')
    const label = document.createElement('label')
    const icon = document.createElement('i')
    icon.dataset.agent = id
    label.append(icon, names[id])
    const detail = document.createElement('span')
    const command = id === 'deepseek' ? 'dsh' : id
    const guidance = {
      'credentials detected': 'Detected',
      unavailable: `Install the ${command} CLI`,
      unconfigured: `Run ${command} in Terminal to get started`,
      'signed out': id === 'codex' ? 'Run codex login in Terminal' : `Sign in with ${command} in Terminal`,
      'check failed': `Check ${command} in Terminal`,
    }
    detail.textContent = guidance[status]
    const checkbox = document.createElement('input')
    checkbox.type = 'checkbox'
    checkbox.value = id
    checkbox.checked = status === 'credentials detected'
    checkbox.disabled = !checkbox.checked
    label.append(detail, checkbox)
    row.append(label)
    list.append(row)
  }
  document.getElementById('guidance').textContent = detected === list.children.length
    ? 'Selected agents use their existing sign-ins and settings.'
    : 'After installing or signing in, quit and reopen Octomate to check again.'
  const open = document.getElementById('open')
  open.onclick = () => {
    open.disabled = true
    const selected = Array.from(list.querySelectorAll('input:checked'), input => input.value)
    ipcRenderer.send('review-agents', selected)
  }
  open.focus()
})
