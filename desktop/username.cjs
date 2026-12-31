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

function agentBadge(id) {
  const badge = document.createElement('span')
  badge.className = 'agent-badge'
  const icon = document.createElement('i')
  icon.dataset.agent = id
  badge.append(icon)
  return badge
}

let currentStep = 0
let rediscover = false

function scene(name) {
  const main = document.querySelector('main')
  if (main.dataset.scene === name) return
  main.dataset.scene = name
  if (name === '#welcome' && main.classList.contains('opening')) return
  main.classList.remove('opening')
  for (const animation of main.getAnimations()) animation.currentTime = 0
}

function show(page, step = 0) {
  currentStep = step
  scene(page)
  const nav = document.querySelector('.steps')
  nav.hidden = !step
  Array.from(nav.children).forEach((dot, i) => {
    dot.removeAttribute('aria-current')
    dot.toggleAttribute('data-done', step > 0 && i < step - 1)
    if (i === step - 1) dot.setAttribute('aria-current', 'step')
  })
  for (const panel of document.querySelectorAll('main > :is(section, form, div)')) {
    panel.hidden = !panel.matches(page)
  }
  const footer = document.querySelector('.actions')
  const back = document.getElementById('back')
  const skip = document.getElementById('skip')
  const next = document.getElementById('continue')
  footer.hidden = !step
  next.hidden = page === '#habitat-progress'
  if (!step) return
  back.hidden = next.hidden || step <= (rediscover ? 2 : 1)
  skip.hidden = step < 3
  skip.disabled = false
  skip.textContent = page === '#habitat-setup' || page === '#habitat-progress'
    ? 'Skip ' + document.getElementById('habitat-setup').dataset.name.toUpperCase()
    : 'Skip'
  next.textContent = page === '#history' ? 'Import' : page === '#habitat-setup' ? 'Check setup' : 'Continue'
  if (step === 1) {
    const input = document.querySelector('#welcome').elements.username
    const tooLong = [...input.value].length > 100
    next.disabled = tooLong || !input.value.trim()
  } else {
    next.disabled = false
  }
}

function progress(stage, ids, count) {
  show('section')
  document.getElementById('installation').hidden = true
  const steps = {
    database: 'Preparing your local database.',
    discovery: 'Checking installed agents and sign-ins.',
    dependencies: 'Checking dependencies for your selection.',
    service: 'Starting the local service.',
    models: `Checking available models for ${integrationNames(ids ?? [])}.`,
    history: count
      ? `Importing ${integrationNames(ids)} conversations · ${count[0]} of ${count[1]}`
      : `Looking for conversations from ${integrationNames(ids ?? [])}.`,
  }
  document.getElementById('stage').textContent = 'Preparing Octomate'
  document.querySelector('section .subtitle').textContent = steps[stage]
}

ipcRenderer.on('progress', (_, stage, ids, count) => progress(stage, ids, count))

ipcRenderer.on('installing', (_, ids) => {
  show('section')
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
      if (['codex', 'claude', 'deepseek'].includes(id)) row.append(agentBadge(id))
      const status = document.createElement('span')
      status.className = 'status'
      row.append(names[id] ?? id, status)
      list.append(row)
    }
    row.className = 'installing'
    row.lastElementChild.textContent = 'Installing…'
  }
  list.scrollTop = list.scrollHeight
  document.getElementById('stage').textContent = 'Preparing Octomate'
  document.querySelector('section .subtitle').textContent = `Installing components for ${integrationNames(ids)}.`
  document.querySelector('.lt-scanbar').hidden = false
  document.getElementById('retry').hidden = true
})

ipcRenderer.on('retry-install', (_, ids) => {
  show('section')
  for (const row of document.querySelectorAll('#installation .installing')) {
    row.className = 'failed'
    row.lastElementChild.textContent = 'Failed'
  }
  document.getElementById('stage').textContent = `Couldn’t install ${integrationNames(ids)}`
  document.querySelector('section .subtitle').textContent = 'Check your connection and try again. Details are in logs/server.log.'
  document.querySelector('.lt-scanbar').hidden = true
  const retry = document.getElementById('retry')
  retry.hidden = false
  retry.onclick = () => {
    retry.onclick = null
    ipcRenderer.send('retry-install')
  }
})

let ready = false
let waiting = false
let submitAgents = null

function review() {
  if (!ready) {
    waiting = true
    progress('discovery')
    return
  }
  show('#agents', 2)
}

function welcome() {
  const form = document.getElementById('welcome')
  const input = form.elements.username
  const hint = document.getElementById('hint')
  const next = document.getElementById('continue')
  const back = document.getElementById('back')
  const skip = document.getElementById('skip')

  const validate = () => {
    const tooLong = [...input.value].length > 100
    input.setAttribute('aria-invalid', String(tooLong))
    hint.textContent = tooLong ? 'Use 100 characters or fewer.' : ''
    if (currentStep === 1) next.disabled = tooLong || !input.value.trim()
  }

  const advance = () => {
    if (currentStep === 1) {
      if (next.disabled) return
      review()
    } else if (currentStep >= 2 && currentStep <= 4) {
      submitAgents?.('next')
    } else if (currentStep === 5) {
      submitAgents?.('import')
    }
  }

  if (rediscover) {
    document.querySelector('.steps span').hidden = true
    review()
  } else {
    const headingTop = document.getElementById('stage').offsetTop
    show('#welcome', 1)
    form.style.setProperty('--entry-rise', `${headingTop - form.querySelector('h1').offsetTop}px`)
    validate()
    input.focus({ preventScroll: true })
  }
  input.addEventListener('input', validate)
  form.addEventListener('submit', event => {
    event.preventDefault()
    advance()
  })
  next.onclick = advance
  back.onclick = () => {
    if (currentStep === 2) {
      show('#welcome', 1)
      input.focus({ preventScroll: true })
    } else if (currentStep === 5 && !document.getElementById('isolation-step').hidden) {
      show('#isolation', 4)
    } else if (!document.getElementById('habitat-setup').hidden ||
      (currentStep > 3 && !document.getElementById('habitat-step').hidden)) {
      show('#habitat', 3)
    } else {
      review()
    }
  }
  skip.onclick = () => submitAgents?.('skip')
  window.addEventListener('keydown', event => {
    if (event.key === 'Escape' && currentStep === (rediscover ? 2 : 1)) window.close()
    if (event.key === 'Enter' && currentStep > 1 && !event.isComposing) {
      if (next.disabled || document.activeElement?.matches('button, a')) return
      event.preventDefault()
      advance()
    }
  })
}

ipcRenderer.once('prompt-username', welcome)
ipcRenderer.once('rediscover', () => {
  rediscover = true
  welcome()
})

ipcRenderer.once('review-agents', (_, { agents, disabled = [], habitats, agentModes = {} }) => {
  if (!waiting && document.getElementById('welcome').hidden) welcome()
  const list = document.querySelector('#agents ul')
  const detected = Object.values(agents).filter(status => status === 'credentials detected').length
  document.getElementById('summary').textContent = detected
    ? (rediscover ? 'Choose which local agents to enable.' : 'Enable the agents you want to start with.')
    : 'No sign-ins found yet. You can still explore Octomate.'
  for (const [id, status] of Object.entries(agents)) {
    const row = document.createElement('li')
    const label = document.createElement('label')
    label.append(agentBadge(id), names[id])
    const detail = document.createElement('span')
    detail.className = 'status'
    const command = id === 'deepseek' ? 'dsh' : id
    const guidance = {
      'credentials detected': 'Detected',
      unavailable: `Install ${command} CLI`,
      unconfigured: `Run ${command} in Terminal`,
      'signed out': id === 'codex' ? 'Run codex login' : `Sign in with ${command}`,
      'check failed': `Check ${command} in Terminal`,
    }
    detail.textContent = guidance[status]
    const toggle = document.createElement('input')
    toggle.type = 'checkbox'
    toggle.setAttribute('role', 'switch')
    toggle.value = id
    toggle.disabled = status !== 'credentials detected'
    toggle.checked = !toggle.disabled && !disabled.includes(id)
    label.append(detail, toggle)
    row.append(label)
    list.append(row)
  }
  document.getElementById('guidance').textContent = detected && detected === list.children.length
    ? 'Selected agents reuse their existing sign-ins and settings.'
    : 'After signing in, choose Settings → Agents → Rediscover.'

  const selected = () => Array.from(list.querySelectorAll('input:checked'), input => input.value)
  const habitat = document.getElementById('habitat')
  const setup = document.getElementById('habitat-setup')
  const result = document.getElementById('check-result')
  const isolation = document.querySelector('#isolation ul')
  const isolationStep = document.getElementById('isolation-step')
  const command = document.getElementById('srt-command')
  const copy = document.getElementById('copy-srt')
  command.textContent = habitats?.srt?.command ?? ''
  let resetCopy
  copy.onclick = async () => {
    clearTimeout(resetCopy)
    try {
      await navigator.clipboard.writeText(command.textContent)
      copy.classList.add('copied')
      copy.title = copy.ariaLabel = 'Copied'
    } catch {
      window.getSelection().selectAllChildren(command)
      result.textContent = 'Copy failed. Press ⌘C to copy the selected command.'
    }
    resetCopy = setTimeout(() => {
      copy.classList.remove('copied')
      copy.title = copy.ariaLabel = 'Copy command'
    }, 1800)
  }
  const options = Array.from(habitat.querySelectorAll('input:enabled'))
  const chosen = () => options.filter(input => input.checked).map(input => input.value)
  const next = document.getElementById('continue')
  const back = document.getElementById('back')
  document.getElementById('habitat-step').hidden = !habitats
  isolationStep.hidden = true

  function updateHabitats() {
    isolationStep.hidden = !chosen().length || !selected().length
    for (const input of options) {
      const state = habitats?.[input.value]
      const row = input.closest('li')
      row.hidden = !state
      if (!state) continue
      const button = row.querySelector('button')
      input.disabled = input.hidden = !state.ready
      button.hidden = state.ready
      button.textContent = state.installed ? 'Set up' : 'Install & Setup'
      row.querySelector('.status').textContent = state.ready ? 'Ready' : ''
    }
  }

  function showSetup(name) {
    setup.dataset.name = name
    setup.querySelector('h1').textContent = 'Set up ' + name.toUpperCase()
    document.getElementById('srt-setup').hidden = name !== 'srt'
    document.getElementById('sbx-setup').hidden = name !== 'sbx'
    result.textContent = result.title = ''
    show('#habitat-setup', 3)
    if (name === 'sbx') {
      document.getElementById('sbx-install').hidden = habitats.sbx.installed
      document.getElementById('sbx-build').hidden = habitats.sbx.configured
      if (!habitats.sbx.configured) next.textContent = 'Build & Check'
    }
  }

  habitat.onchange = updateHabitats
  for (const button of habitat.querySelectorAll('[data-setup]')) {
    button.onclick = () => showSetup(button.dataset.setup)
  }

  const skip = document.getElementById('skip')
  const progressPanel = document.getElementById('habitat-progress')
  const bar = document.getElementById('habitat-bar')
  const detail = progressPanel.querySelector('.subtitle')
  const step = progressPanel.querySelector('.footnote span')
  const elapsed = progressPanel.querySelector('time')
  ipcRenderer.on('habitat-progress', (_, [current, total], message) => {
    detail.textContent = message
    step.textContent = `Step ${current} of ${total}`
    bar.setAttribute('aria-valuemax', total)
    bar.setAttribute('aria-valuenow', current - 1)
    bar.setAttribute('aria-valuetext', step.textContent + ' · ' + message)
    if (bar.children.length !== total) {
      bar.replaceChildren(...Array.from({ length: total }, () => document.createElement('span')))
    }
    Array.from(bar.children).forEach((segment, i) => {
      segment.className = i + 1 < current ? 'done' : i + 1 === current ? 'lt-scanbar' : ''
    })
  })

  function verifyHabitat(name) {
    show('#habitat-progress', 3)
    next.disabled = back.disabled = true
    document.getElementById('habitat-title').textContent = 'Setting up ' + name.toUpperCase()
    detail.textContent = 'Starting checks…'
    step.textContent = ''
    bar.replaceChildren()
    elapsed.textContent = '0:00 elapsed'
    const start = performance.now()
    const timer = setInterval(() => {
      const seconds = Math.floor((performance.now() - start) / 1000)
      elapsed.textContent = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')} elapsed`
    }, 1000)
    ipcRenderer.once('review-agents', (_, reply) => {
      clearInterval(timer)
      next.disabled = back.disabled = false
      if (skip.disabled) return show('#habitat', 3)
      if (reply.error) {
        showSetup(name)
        result.textContent = result.title = reply.error
        next.textContent = 'Retry'
        return
      }
      habitats[name].ready = true
      options.find(input => input.value === name).checked = true
      updateHabitats()
      show('#habitat', 3)
    })
    ipcRenderer.send('review-agents', { check: name })
  }

  function showIsolation() {
    const previous = new Map(Array.from(isolation.querySelectorAll(':checked'), input => [input.name, input.value]))
    isolation.replaceChildren()
    for (const id of selected()) {
      const choices = chosen().filter(name => habitats[name].modes.includes(agentModes[id]))
      const row = document.createElement('li')
      row.append(agentBadge(id), names[id])
      isolation.append(row)
      if (!choices.length) {
        const fixed = document.createElement('span')
        fixed.className = 'status'
        fixed.textContent = 'Native'
        row.append(fixed)
        continue
      }
      const group = document.createElement('fieldset')
      group.setAttribute('aria-label', names[id])
      row.append(group)
      const saved = previous.get(id)
      const preferred = choices.includes(saved) ? saved : 'native'
      for (const name of ['native', ...choices]) {
        const label = document.createElement('label')
        const input = document.createElement('input')
        input.type = 'radio'
        input.name = id
        input.value = name
        input.checked = name === preferred
        if (name === 'srt' && agentModes[id] === 'hosted') {
          const warning = document.createElement('p')
          warning.id = 'srt-warning-' + id
          warning.className = 'srt-warning'
          warning.textContent = 'Hosted mode selected. Shell tool calls may expose login credentials.'
          input.setAttribute('aria-describedby', warning.id)
          row.append(warning)
        }
        label.append(input, name === 'native' ? 'Native' : name.toUpperCase())
        group.append(label)
      }
    }
    show('#isolation', 4)
  }

  function submit(history) {
    const username = rediscover ? undefined : document.getElementById('welcome').elements.username.value.trim()
    const defaults = {}
    if (!isolationStep.hidden) {
      for (const input of isolation.querySelectorAll(':checked')) {
        if (input.value !== 'native') defaults[input.name] = { name: input.value, mode: agentModes[input.name] }
      }
    }
    progress('dependencies')
    ipcRenderer.send('review-agents', { username, agents: selected(), history, habitats: chosen(), isolation: defaults })
  }
  submitAgents = action => {
    if (action === 'skip') {
      if (currentStep === 5) return submit(null)
      if (!progressPanel.hidden) {
        skip.disabled = true
        skip.textContent = 'Skipping…'
        ipcRenderer.send('skip-habitat')
        return
      }
      if (!setup.hidden) return show('#habitat', 3)
      if (currentStep === 3) {
        for (const input of options) input.checked = false
        updateHabitats()
      } else {
        for (const input of isolation.querySelectorAll('[value=native]')) input.checked = true
      }
    }
    if (action === 'import') return submit(document.querySelector('#history input:checked').value)
    if (currentStep === 2 && habitats) {
      updateHabitats()
      show('#habitat', 3)
      return
    }
    if (currentStep === 3) {
      if (!setup.hidden) return verifyHabitat(setup.dataset.name)
      if (!isolationStep.hidden) return showIsolation()
    }
    if (!selected().length) return submit(null)
    show('#history', 5)
  }
  ready = true
  if (waiting) review()
})

ipcRenderer.once('finish', async () => {
  scene('finish')
  document.querySelector('.actions').hidden = true
  document.querySelector('.steps').hidden = true
  await Promise.allSettled(document.querySelector('main').getAnimations().map(animation => animation.finished))
  ipcRenderer.send('finish')
})
