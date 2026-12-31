const { contextBridge, ipcRenderer } = require('electron')

contextBridge.exposeInMainWorld('octomateDesktop', Object.freeze({
  isDesktop: true,
  platform: process.platform,
  hasVSCode: () => ipcRenderer.invoke('vscode-available'),
  showInFinder: process.platform === 'darwin' && process.argv.includes('--octomate-local')
    ? directory => ipcRenderer.invoke('desktop-config', 'show-in-finder', directory)
    : undefined,
  toggleGuides: () => tourApi?.toggleGuides(),
  config: process.argv.includes('--octomate-local') ? {
    rediscoverAgents: () => ipcRenderer.invoke('desktop-config', 'rediscover-agents'),
    updateChannel: process.argv.includes('--octomate-updates')
      ? (value) => ipcRenderer.invoke('desktop-config', 'update-channel', value)
      : undefined,
    openFolder: () => ipcRenderer.invoke('desktop-config', 'open'),
    restart: () => ipcRenderer.invoke('desktop-config', 'restart'),
  } : undefined,
}))

const TIPS_STORAGE_KEY = 'octomate.desktop.tips.v2'

const AGENT_NAMES = {
  claude: 'Claude Code',
  codex: 'Codex',
  deepseek: 'DeepSeek',
}

const TOUR_STEPS = [
  {
    id: 'threads',
    selector: '#trk-sidebar-index',
    fallback: '#trk-sb-panel',
    panel: 'left',
    side: 'left',
    title: 'Threads & History',
    text: 'Conversations, imported CLI history, and channels stay organized here. Press / to search or + New to start fresh.',
  },
  {
    id: 'composer',
    selector: '.trk-composer-frame',
    side: 'bottom',
    title: 'Ask Any Agent',
    text: 'Describe a task, attach files, and choose your agent, model, or approval mode right from the composer.',
  },
  {
    id: 'gateway',
    selector: ':has(> .trk-head-operation-toggle)',
    fallback: '.trk-head-operation-toggle',
    side: 'top-right',
    title: 'Teleport & Summon',
    text: 'Signature Gateway moves: Teleport carries your thread with full history to another destination — Slack, Discord, Lark, Trunkline, or a fresh thread. Summon hands a focused brief to another agent (such as Codex → Claude or DeepSeek) to take over or collaborate.',
  },
  {
    id: 'inspector',
    selector: '.trk-workbench-sidebar-tabs',
    panel: 'right',
    side: 'top-right',
    title: 'Files, Diffs & Timeline',
    text: 'Switch between Workspace files, code Search, Git Changes, and the agent Timeline right beside your chat.',
  },
  {
    id: 'guides',
    selector: '#desktop-guide-trigger',
    side: 'bottom',
    title: 'Feature Guides',
    text: 'In Settings, select Guide under Help to browse feature guides or replay this tour.',
  },
]

const FEATURE_GUIDES = [
  {
    group: 'Signature Workflows',
    items: [
      {
        id: 'gateway',
        title: 'Teleport & Summon',
        summary: 'Move full history across destinations or hand off to another agent.',
        detail: 'Open the top-right Gateway button inside any active thread: Teleport moves the conversation with full history to another channel (Slack, Discord, Lark, Trunkline) or thread, while Summon dispatches a brief to another agent to take over or review.',
        action: { type: 'highlight', selector: ':has(> .trk-head-operation-toggle)' },
      },
      {
        id: 'filters',
        title: 'Quick Filters & Search',
        summary: 'Narrow threads by Live status, agent, channel, or project.',
        detail: 'Use the left activity rail to filter by status, agent, or channel, and press / anywhere to jump straight to thread search.',
        action: { type: 'left', selector: '.trk-sidebar-search' },
      },
    ],
  },
  {
    group: 'Workbench',
    items: [
      {
        id: 'workspace',
        title: 'Workspace & Code Search',
        summary: 'Browse repository files and jump to text matches beside chat.',
        detail: 'Open the right inspector to explore workspace files side by side with your thread, or switch to Search (⌘⇧F) to jump straight to matching lines.',
        action: { type: 'right-tab', selector: '#trk-sidebar-workspace-tab' },
      },
      {
        id: 'changes',
        title: 'Git Changes & Timeline',
        summary: 'Inspect repository diffs and expand agent tool calls.',
        detail: 'Changes shows modified files in Git repositories for side-by-side comparison. Timeline lets you expand every step and tool call your agent took.',
        action: { type: 'right-tab', selector: '#trk-sidebar-changes-tab' },
      },
    ],
  },
  {
    group: 'Settings & Runtime',
    items: [
      {
        id: 'agents',
        title: 'Agents & Providers',
        summary: 'Choose default models, reasoning effort, providers, and habitats.',
        detail: 'Under Settings → Agents, pick your default agent, model, reasoning effort, approval mode, and habitat. Switch to the Providers tab to inspect Host CLI sign-ins, Config providers, and Personal keys.',
        action: { type: 'settings', label: 'Agents' },
      },
      {
        id: 'habitats',
        title: 'Habitats',
        summary: 'Set up a habitat and connect your first agent.',
        detail: 'Start with Native to use this Mac directly. For isolated workspace commands choose SRT. For a persistent virtual machine choose SBX. Open Habitats and click Install for the setup steps. No agent yet? Read configure-provider in Settings → Skills → Octomate to set up Inkling, or sign in to a supported CLI and restart the app.',
        action: { type: 'settings', label: 'Habitats' },
      },
      {
        id: 'mcp',
        title: 'MCP Servers & Skills',
        summary: 'Connect external tools and reusable instruction packs.',
        detail: 'Install MCP servers to give agents external tool access, and manage reusable Skills playbooks that apply consistently across threads.',
        action: { type: 'settings', label: 'MCP Servers' },
      },
      {
        id: 'telemetry',
        title: 'Telemetry',
        summary: 'Export traces to Logfire or your own OpenTelemetry collector.',
        detail: 'Under Settings → Telemetry, point the app at Pydantic Logfire or any OTLP/HTTP collector URL while keeping tokens local in `.env`.',
        action: { type: 'settings', label: 'Telemetry' },
      },
    ],
  },
]

function isSettingsSection(label) {
  const active = document.querySelector('#trk-mgmt-panel button[aria-current="page"]')
  if (!active) return false
  return Array.from(active.querySelectorAll('span')).some(span => span.textContent?.trim() === label)
}

function isAgentsTab(tabLabel) {
  if (!isSettingsSection('Agents')) return false
  const selected = document.querySelector(
    '.trk-settings-content .trk-bracket-tabs button[aria-pressed="true"], .trk-bracket-tabs button[aria-pressed="true"]'
  )
  if (!selected) return tabLabel === 'Agents'
  return selected.textContent?.trim().toLowerCase().includes(tabLabel.toLowerCase())
}

const LAZY_TIPS = [
  // Only show first-visit tips for Octomate-specific concepts; straightforward
  // views (Dashboard, Appearance, Profiles, API Keys, Composer, Workspace,
  // Search, Changes, Timeline) stay uncluttered.
  {
    id: 'settings-projects',
    match: () => isSettingsSection('Projects'),
    title: 'Projects',
    text: 'Projects link persistent folders to your threads so agents keep working in the same repository. Archiving hides a project without deleting files.',
  },
  {
    id: 'settings-habitats',
    match: () => isSettingsSection('Habitats'),
    title: 'Habitats & Isolation',
    bullets: [
      ['Native', 'Runs directly on this Mac using your local tools and signed-in CLI profiles.'],
      ['SRT', 'Isolates workspace commands with the macOS sandbox.'],
      ['SBX', 'Runs the full agent inside a persistent isolated VM with dedicated filesystem and network policies.'],
    ],
    text: 'Agents assigned the same habitat name share an environment while keeping profiles isolated. Click Install on SRT or SBX for a guided setup.',
  },
  {
    id: 'settings-providers',
    match: () => isAgentsTab('Providers'),
    title: 'Model Providers',
    bullets: [
      ['Host', 'Auto-detected local CLI logins (Codex OAuth, Claude Code, DeepSeek) reused without copying credentials.'],
      ['Config', 'Deployment-level providers defined in your config files with custom base URLs or proxies.'],
    ],
    text: 'Check API format and Base URL here when binding a custom provider to an agent.',
  },
  {
    id: 'settings-agents',
    match: () => isAgentsTab('Agents'),
    title: 'Agents Configuration',
    bullets: [
      ['Defaults', 'Pick your default agent for new threads, plus per-agent model and reasoning effort.'],
      ['Provider & Habitat', 'Pair each agent with a compatible provider and execution mode (Host, Workspace, or Hosted).'],
      ['Approval posture', 'Tune whether commands ask for review, auto-review, or run with full access — and reset anytime.'],
    ],
    text: 'Choose Rediscover to review local agents and import conversations. Use Providers to inspect API formats and endpoints.',
  },
  {
    id: 'settings-mcp',
    match: () => isSettingsSection('MCP Servers'),
    title: 'MCP Servers',
    text: 'Built-in tools (Gateway, Projects, History, Skills) are always available. Install external MCP servers or connect OAuth tentacles here.',
  },
  {
    id: 'settings-skills',
    match: () => isSettingsSection('Skills'),
    title: 'Skills',
    text: 'The Octomate pack installed during setup covers habitats, agents and providers. Select a skill and open SKILL.md to read the steps yourself.',
  },
  {
    id: 'settings-telemetry',
    match: () => isSettingsSection('Telemetry'),
    title: 'Telemetry',
    text: 'Connect the app to Pydantic Logfire or your own OpenTelemetry OTLP/HTTP endpoint. Tokens stay local in `.env` and apply on restart.',
  },
]

const PANELS = {
  left: '[aria-controls="trk-channel-list"]',
  right: '[aria-controls="trk-trace-panel"]',
}

function readSeenTips() {
  try {
    const raw = JSON.parse(localStorage.getItem(TIPS_STORAGE_KEY) ?? '[]')
    return new Set(Array.isArray(raw) ? raw.filter(item => typeof item === 'string') : [])
  } catch {
    return new Set()
  }
}

function markTipSeen(id) {
  const seen = readSeenTips()
  seen.add(id)
  try {
    localStorage.setItem(TIPS_STORAGE_KEY, JSON.stringify([...seen]))
  } catch {
    // Ignore storage quota or private mode failures.
  }
}

function isVisible(element) {
  if (!element?.isConnected) return false
  const rect = element.getBoundingClientRect()
  return rect.width > 0 && rect.height > 0
}

function queryVisible(selector, fallback) {
  const primary = selector ? document.querySelector(selector) : null
  if (isVisible(primary)) return primary
  const backup = fallback ? document.querySelector(fallback) : null
  return isVisible(backup) ? backup : null
}

function clamp(value, min, max) {
  return Math.max(min, Math.min(max, value))
}

function ensurePanel(side, openedSet) {
  const selector = PANELS[side]
  if (!selector) return
  const toggle = document.querySelector(`${selector}[aria-expanded=false]`)
  if (toggle) {
    openedSet?.add(selector)
    toggle.click()
  }
}

function openSettingsSection(label) {
  if (!document.querySelector('.trk-settings-page')) {
    document.querySelector('.trk-rail-settings[aria-pressed="false"]')?.click()
  }
  const selectSection = () => {
    const span = Array.from(document.querySelectorAll('#trk-mgmt-panel button span'))
      .find(node => node.textContent === label)
    const button = span?.closest('button')
    if (button && !button.hasAttribute('aria-current')) button.click()
    if (button && !button.closest('[data-folded]')) button.scrollIntoView({ block: 'nearest' })
  }
  selectSection()
  requestAnimationFrame(selectSection)
}

function installMacTitlebarAndThemeSync() {
  const syncTheme = () => {
    const isDark = document.documentElement.dataset.theme === 'dark'
    ipcRenderer.send('theme-change', isDark)
  }

  const mountChrome = () => {
    if (process.platform === 'darwin') {
      document.documentElement.classList.add('octomate-desktop-mac')
    }
    if (!document.getElementById('desktop-titlebar')) {
      const bar = document.createElement('div')
      bar.id = 'desktop-titlebar'
      document.body.prepend(bar)
    }
    syncTheme()
    const themeObserver = new MutationObserver(syncTheme)
    themeObserver.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ['data-theme'],
    })
  }

  if (document.body) mountChrome()
  else window.addEventListener('DOMContentLoaded', mountChrome, { once: true })
}

installMacTitlebarAndThemeSync()

let initialized = false
let tourApi = null
let pendingImportProgress = null

function setupGuideShell(options) {
  if (initialized) {
    if (options?.action === 'tour') tourApi?.startTour()
    else if (options?.action === 'guides') tourApi?.openGuides()
    return
  }
  initialized = true

  const layer = document.createElement('div')
  layer.id = 'desktop-guide-layer'

  const bell = document.createElement('button')
  bell.id = 'desktop-notification-toggle'
  bell.type = 'button'
  bell.setAttribute('aria-label', 'Notifications')
  bell.setAttribute('aria-controls', 'desktop-notifications')
  bell.innerHTML = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M18 9a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9M10 21q2 2 4 0"/>
  </svg>`
  const notifications = document.createElement('div')
  notifications.id = 'desktop-notifications'

  // --- Background History Import Corner Widget ---
  const importWidget = document.createElement('aside')
  importWidget.id = 'desktop-import-widget'
  importWidget.hidden = true
  importWidget.setAttribute('role', 'status')
  importWidget.setAttribute('aria-live', 'polite')
  importWidget.innerHTML = `
    <div class="diw-head">
      <span class="diw-dot" aria-hidden="true"></span>
      <strong class="diw-title">Importing history</strong>
      <strong class="diw-title diw-compact-title"></strong>
      <span class="diw-agent" hidden></span>
      <button type="button" class="diw-toggle">
        <svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true">
          <path d="M2.5 4.25 6 7.75 9.5 4.25" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"/>
        </svg>
      </button>
      <button type="button" class="diw-close" aria-label="Dismiss import status" hidden>×</button>
    </div>
    <div class="diw-body">
      <div class="diw-counts">
        <span class="diw-conversations"><b></b> <span></span></span>
        <span class="diw-messages"><b></b> <span></span></span>
      </div>
      <div class="diw-bar"><div class="diw-fill"></div></div>
      <div class="diw-sub" hidden></div>
    </div>`

  // --- Self-check Feature Guides Popover ---
  const popover = document.createElement('aside')
  popover.id = 'desktop-guides-popover'
  popover.hidden = true
  popover.setAttribute('role', 'dialog')
  popover.setAttribute('aria-label', 'Feature Guides')
  popover.innerHTML = `
    <header class="dg-head">
      <div>
        <h2>Feature Guides</h2>
        <p>Explore workspace features at your own pace.</p>
      </div>
      <button type="button" class="dg-close" aria-label="Close guides">×</button>
    </header>
    <div class="dg-body"></div>
    <footer class="dg-foot">
      <button type="button" class="dg-replay">Replay Quick Tour</button>
      <span>${TOUR_STEPS.length} steps</span>
    </footer>`

  const popoverBody = popover.querySelector('.dg-body')
  for (const section of FEATURE_GUIDES) {
    const heading = document.createElement('h3')
    heading.className = 'dg-group'
    heading.textContent = section.group
    popoverBody.append(heading)

    const list = document.createElement('div')
    list.className = 'dg-list'
    for (const item of section.items) {
      const details = document.createElement('details')
      details.className = 'dg-item'
      const summary = document.createElement('summary')
      const textWrap = document.createElement('div')
      textWrap.className = 'dg-item-head'
      const title = document.createElement('strong')
      title.textContent = item.title
      const sub = document.createElement('span')
      sub.textContent = item.summary
      textWrap.append(title, sub)
      const chevron = document.createElement('span')
      chevron.className = 'dg-chevron'
      chevron.setAttribute('aria-hidden', 'true')
      chevron.textContent = '›'
      summary.append(textWrap, chevron)

      const content = document.createElement('div')
      content.className = 'dg-item-body'
      const desc = document.createElement('p')
      desc.textContent = item.detail
      content.append(desc)

      if (item.action) {
        const showBtn = document.createElement('button')
        showBtn.type = 'button'
        showBtn.className = 'dg-show'
        showBtn.textContent = 'Show in app'
        showBtn.onclick = () => runGuideAction(item.action)
        content.append(showBtn)
      }

      details.append(summary, content)
      list.append(details)
    }
    popoverBody.append(list)
  }

  // --- Non-blocking Contextual First-Visit Tip Card (bottom-right dock) ---
  const lazyTip = document.createElement('aside')
  lazyTip.id = 'desktop-lazy-tip'
  lazyTip.hidden = true
  lazyTip.setAttribute('role', 'status')
  lazyTip.innerHTML = `
    <div class="dlt-head">
      <span class="dlt-badge">Tip</span>
      <h3></h3>
      <button type="button" class="dlt-dismiss" aria-label="Dismiss tip">×</button>
    </div>
    <ul class="dlt-bullets" hidden></ul>
    <p></p>
    <div class="dlt-actions">
      <button type="button" class="dlt-more">All guides</button>
      <button type="button" class="dlt-ok">Got it</button>
    </div>
    <div class="dlt-countdown" aria-hidden="true"></div>`

  // --- First-run 5-step Quick Tour Overlay ---
  const tour = document.createElement('aside')
  tour.id = 'desktop-tour'
  tour.hidden = true
  tour.setAttribute('role', 'dialog')
  tour.setAttribute('aria-label', 'Quick Tour')
  tour.innerHTML = `
    <div class="dt-spot"></div>
    <div class="dt-card" tabindex="-1">
      <header class="dt-head">
        <div class="dt-dots" aria-hidden="true"></div>
        <button type="button" class="dt-skip">Skip</button>
      </header>
      <div class="dt-content" aria-live="polite">
        <h2></h2>
        <p></p>
        <div class="dt-note" hidden></div>
      </div>
      <footer class="dt-foot">
        <button type="button" class="dt-back">Back</button>
        <button type="button" class="dt-next">Next</button>
      </footer>
    </div>`

  const spot = tour.querySelector('.dt-spot')
  const card = tour.querySelector('.dt-card')
  const dotsWrap = tour.querySelector('.dt-dots')
  const skipBtn = tour.querySelector('.dt-skip')
  const backBtn = tour.querySelector('.dt-back')
  const nextBtn = tour.querySelector('.dt-next')
  const tourTitle = tour.querySelector('h2')
  const tourCopy = tour.querySelector('p')
  const tourNote = tour.querySelector('.dt-note')

  for (let i = 0; i < TOUR_STEPS.length; i++) {
    dotsWrap.append(document.createElement('span'))
  }

  const pulse = document.createElement('div')
  pulse.id = 'desktop-guide-pulse'
  pulse.hidden = true

  notifications.append(importWidget, lazyTip)
  layer.append(notifications, popover, tour, pulse)

  let activeTour = false
  let tourIndex = 0
  let tourImporting = Boolean(options?.importing)
  const tourResize = new ResizeObserver(positionTour)
  let activeLazyTip = null
  let pulseTimer = null
  let importDismissed = false
  let importCollapsed = false
  let importHovering = false
  let importRendered = false
  let importAutoHideTimer = null
  let importFadeTimer = null
  let importAutoHideScheduled = false
  const openedPanels = new Set()

  function topSafeInset() {
    return process.platform === 'darwin' ? 38 : 14
  }

  let chatHistory = null
  const historyObserver = new ResizeObserver(updateFloatingOffsets)

  function updateFloatingOffsets() {
    const widgetVisible = !notifications.hidden && !importWidget.hidden
    const expanded = widgetVisible || (!notifications.hidden && !lazyTip.hidden)
    bell.disabled = !pendingImportProgress && lazyTip.hidden
    bell.title = bell.disabled ? 'No notifications' : expanded ? 'Hide notifications' : 'Show notifications'
    if (bell.ariaExpanded !== String(expanded)) bell.ariaExpanded = String(expanded)
    const history = chatHistory?.getBoundingClientRect()
    const sideRoom = history?.width ? window.innerWidth - history.right : 0
    const besideComposer = sideRoom >= 192
    layer.toggleAttribute('data-beside-composer', besideComposer)
    layer.toggleAttribute('data-compact', besideComposer && sideRoom < 280)
    layer.style.setProperty('--dg-side-room', `${sideRoom}px`)
    layer.toggleAttribute('data-above-composer', (history?.height ?? 0) >= importWidget.offsetHeight + 10)
  }

  function clearImportTimers() {
    clearTimeout(importAutoHideTimer)
    clearTimeout(importFadeTimer)
    importAutoHideTimer = null
    importFadeTimer = null
  }

  function dismissImportWidget() {
    clearImportTimers()
    if (importWidget.hidden) {
      importDismissed = true
      return
    }
    importDismissed = true
    importWidget.dataset.closing = 'true'
    importFadeTimer = setTimeout(() => {
      importFadeTimer = null
      importWidget.hidden = true
      delete importWidget.dataset.closing
      updateFloatingOffsets()
    }, 220)
  }

  function scheduleImportAutoHide(delayMs) {
    clearTimeout(importAutoHideTimer)
    importAutoHideTimer = setTimeout(() => {
      importAutoHideTimer = null
      if (!importHovering) dismissImportWidget()
    }, delayMs)
  }

  importWidget.addEventListener('mouseenter', () => {
    importHovering = true
    clearTimeout(importAutoHideTimer)
    importAutoHideTimer = null
  })
  importWidget.addEventListener('mouseleave', () => {
    importHovering = false
    if (importAutoHideScheduled && !importDismissed && !importWidget.hidden) {
      scheduleImportAutoHide(900)
    }
  })

  function renderImportProgress(progress) {
    if (!progress) return
    const done = Boolean(progress.done)
    if (!done) {
      importDismissed = false
      importAutoHideScheduled = false
      clearImportTimers()
      delete importWidget.dataset.closing
    }
    if (importDismissed) return
    importRendered = true
    importWidget.hidden = false
    const convDone = Number(progress.conversationsDone ?? 0)
    const convTotal = Number(progress.conversationsTotal ?? 0)
    const imported = Number(progress.imported ?? 0)
    const msgs = Number(progress.messages ?? 0)
    const failed = Number(progress.failed ?? 0)
    const agentLabel = progress.agent ? (AGENT_NAMES[progress.agent] ?? progress.agent) : ''

    importWidget.dataset.state = done ? (failed && !imported && convTotal ? 'error' : 'done') : 'running'
    importWidget.dataset.collapsed = importCollapsed ? 'true' : 'false'

    const titleEl = importWidget.querySelector('.diw-title')
    const compactTitle = importWidget.querySelector('.diw-compact-title')
    const agentEl = importWidget.querySelector('.diw-agent')
    const conversationsEl = importWidget.querySelector('.diw-conversations')
    const messagesEl = importWidget.querySelector('.diw-messages')
    const subEl = importWidget.querySelector('.diw-sub')
    const closeBtn = importWidget.querySelector('.diw-close')
    const toggleBtn = importWidget.querySelector('.diw-toggle')

    closeBtn.hidden = !done
    toggleBtn.title = importCollapsed ? 'Expand' : 'Collapse'
    toggleBtn.setAttribute('aria-expanded', String(!importCollapsed))
    toggleBtn.setAttribute('aria-label', importCollapsed ? 'Expand import status' : 'Collapse import status')
    agentEl.textContent = agentLabel
    agentEl.hidden = !agentLabel || done

    const convLabel = n => n === 1 ? 'conversation' : 'conversations'

    const discovering = progress.type === 'discovering'
    const pct = done ? 100 : convTotal > 0 ? Math.min(100, convDone / convTotal * 100) : 0
    importWidget.classList.toggle('diw-indeterminate', discovering)
    importWidget.style.setProperty('--diw-progress', discovering ? '35%' : `${pct}%`)
    messagesEl.hidden = discovering || (done && !imported)
    messagesEl.querySelector('b').textContent = msgs.toLocaleString('en-US')
    messagesEl.querySelector('span').textContent = msgs === 1 ? 'message' : 'messages'
    const count = conversationsEl.querySelector('b')
    const label = conversationsEl.querySelector('span')
    count.hidden = messagesEl.hidden

    if (discovering) {
      titleEl.textContent = 'Importing history'
      compactTitle.textContent = importCollapsed ? 'Scanning' : 'Import'
      label.textContent = 'Scanning local conversations…'
      subEl.hidden = true
    } else if (!done) {
      titleEl.textContent = importCollapsed
        ? `Importing · ${convDone}/${convTotal} · ${msgs.toLocaleString('en-US')} msgs`
        : 'Importing history'
      compactTitle.textContent = importCollapsed ? `Import · ${convDone}/${convTotal}` : 'Import'
      count.textContent = `${convDone} / ${convTotal}`
      label.textContent = convLabel(convTotal)
      subEl.hidden = !failed
      if (failed) subEl.textContent = `${failed} skipped or failed (see logs/server.log)`
    } else {
      titleEl.textContent = imported > 0
        ? (importCollapsed ? `Imported ${imported} · ${msgs.toLocaleString('en-US')} msgs` : 'History imported')
        : 'History up to date'
      compactTitle.textContent = imported > 0
        ? (importCollapsed ? `Imported ${imported}` : 'Imported')
        : (failed ? 'Import failed' : 'Up to date')
      count.textContent = String(imported)
      label.textContent = imported > 0
        ? convLabel(imported)
        : (convTotal > 0 ? `${convTotal} ${convLabel(convTotal)} already synced` : 'No recent conversations found')
      subEl.hidden = !failed
      if (failed) subEl.textContent = `${failed} item${failed === 1 ? '' : 's'} failed (see logs/server.log)`
      if (!importAutoHideScheduled) {
        importAutoHideScheduled = true
        scheduleImportAutoHide(failed ? 4500 : 1800)
      }
    }
    requestAnimationFrame(updateFloatingOffsets)
  }

  importWidget.querySelector('.diw-toggle').onclick = () => {
    importCollapsed = !importCollapsed
    if (pendingImportProgress) renderImportProgress(pendingImportProgress)
  }
  importWidget.querySelector('.diw-close').onclick = () => {
    pendingImportProgress = null
    dismissImportWidget()
  }

  bell.onclick = () => {
    notifications.hidden = bell.ariaExpanded === 'true'
    if (!notifications.hidden && pendingImportProgress) {
      clearImportTimers()
      importDismissed = false
      delete importWidget.dataset.closing
      renderImportProgress(pendingImportProgress)
    }
    updateFloatingOffsets()
  }

  function syncLayout() {
    const history = document.querySelector('.trk-chat-history')
    if (chatHistory !== history) {
      historyObserver.disconnect()
      chatHistory = history
      if (chatHistory) historyObserver.observe(chatHistory)
      updateFloatingOffsets()
    }
    const statusBar = document.querySelector('.trk-sbar')
    if (statusBar && statusBar.lastElementChild !== bell) {
      statusBar.append(bell)
      updateFloatingOffsets()
    }
  }

  function closeGuides() {
    if (popover.hidden) return
    const trigger = document.getElementById('desktop-guide-trigger')
    if (popover.contains(document.activeElement) && trigger?.closest('#trk-mgmt-panel:not([data-folded])')) {
      trigger.focus({ preventScroll: true })
    }
    popover.hidden = true
    trigger?.setAttribute('aria-expanded', 'false')
  }

  function openGuides() {
    if (activeTour) finishTour()
    hideLazyTip()
    updateFloatingOffsets()
    popover.hidden = false
    document.getElementById('desktop-guide-trigger')?.setAttribute('aria-expanded', 'true')
    popover.querySelector('.dg-close')?.focus()
  }

  function hideLazyTip() {
    lazyTip.hidden = true
    activeLazyTip = null
    updateFloatingOffsets()
  }

  function showPulse(selector) {
    const target = queryVisible(selector)
    if (!target) return
    const rect = target.getBoundingClientRect()
    const pad = 4
    pulse.style.left = `${Math.max(2, rect.left - pad)}px`
    pulse.style.top = `${Math.max(2, rect.top - pad)}px`
    pulse.style.width = `${rect.width + pad * 2}px`
    pulse.style.height = `${rect.height + pad * 2}px`
    pulse.hidden = false
    for (const anim of pulse.getAnimations()) anim.currentTime = 0
    clearTimeout(pulseTimer)
    pulseTimer = setTimeout(() => { pulse.hidden = true }, 1600)
  }

  function runGuideAction(action) {
    closeGuides()
    if (action.type !== 'settings') document.querySelector('.trk-settings-header button')?.click()
    if (action.type === 'left') {
      ensurePanel('left')
      requestAnimationFrame(() => showPulse(action.selector))
    } else if (action.type === 'right-tab') {
      ensurePanel('right')
      requestAnimationFrame(() => {
        const tab = document.querySelector(action.selector)
        if (tab?.getAttribute('aria-selected') === 'false') tab.click()
        requestAnimationFrame(() => showPulse(action.selector))
      })
    } else if (action.type === 'settings') {
      openSettingsSection(action.label)
    } else if (action.type === 'highlight') {
      requestAnimationFrame(() => showPulse(action.selector))
    }
  }

  function checkLazyTips() {
    if (activeTour || !popover.hidden) {
      if (!lazyTip.hidden) hideLazyTip()
      return
    }
    const seen = readSeenTips()
    const matched = LAZY_TIPS.find(tip => !seen.has(tip.id) && tip.match())
    if (!matched) {
      if (activeLazyTip) hideLazyTip()
      return
    }
    if (activeLazyTip?.id === matched.id && !lazyTip.hidden) {
      updateFloatingOffsets()
      return
    }
    activeLazyTip = matched
    lazyTip.querySelector('h3').textContent = matched.title
    lazyTip.querySelector('p').textContent = matched.text
    const list = lazyTip.querySelector('.dlt-bullets')
    list.innerHTML = ''
    if (matched.bullets?.length) {
      for (const [term, desc] of matched.bullets) {
        const li = document.createElement('li')
        const strong = document.createElement('strong')
        strong.textContent = term
        li.append(strong, ` — ${desc}`)
        list.append(li)
      }
      list.hidden = false
    } else {
      list.hidden = true
    }
    lazyTip.hidden = false
    updateFloatingOffsets()
    for (const anim of lazyTip.getAnimations({ subtree: true })) anim.currentTime = 0
  }

  function positionTour() {
    if (!activeTour) return
    const step = TOUR_STEPS[tourIndex]
    const target = queryVisible(step.selector, step.fallback)
    if (!target) return
    if (step.id === 'guides') target.scrollIntoView({ block: 'nearest' })
    const rect = target.getBoundingClientRect()
    const pad = step.id === 'threads' || step.id === 'composer' ? 2 : step.id === 'guides' ? 2 : 5
    const sx = clamp(rect.left - pad, 3, window.innerWidth - 6)
    const sy = clamp(rect.top - pad, 3, window.innerHeight - 6)
    const sw = Math.min(rect.width + pad * 2, window.innerWidth - sx - 3)
    const sh = Math.min(rect.height + pad * 2, window.innerHeight - sy - 2)

    spot.style.left = `${sx}px`
    spot.style.top = `${sy}px`
    spot.style.width = `${sw}px`
    spot.style.height = `${sh}px`
    spot.style.borderRadius = step.id === 'threads' || step.id === 'composer' ? '8px' : '10px'

    const cw = card.offsetWidth || 340
    const ch = card.offsetHeight || 200
    const gap = 16
    const margin = 16
    const topMin = topSafeInset()
    let cx = margin
    let cy = topMin

    if (step.side === 'left') {
      cx = sx + sw + gap
      cy = sy + Math.min(72, sh * 0.25)
    } else if (step.side === 'bottom') {
      cx = sx + sw / 2 - cw / 2
      cy = sy - ch - gap
    } else if (step.side === 'top-right') {
      cx = sx + sw - cw
      cy = sy + sh + gap
    } else if (step.side === 'right') {
      const panelRect = document.querySelector('#trk-trace-panel')?.getBoundingClientRect()
      const rightEdge = panelRect && panelRect.width > 0 ? panelRect.left : sx
      cx = rightEdge - cw - gap
      cy = sy + 12
    }

    card.style.left = `${clamp(cx, margin, window.innerWidth - cw - margin)}px`
    card.style.top = `${clamp(cy, topMin, window.innerHeight - ch - margin)}px`
    tour.hidden = false
  }

  function showTourStep(index) {
    if (index < 0) return
    if (index >= TOUR_STEPS.length) {
      finishTour()
      return
    }
    tourIndex = index
    const step = TOUR_STEPS[tourIndex]
    tourResize.disconnect()
    if (step.panel) ensurePanel(step.panel, openedPanels)
    if (step.id === 'guides') {
      const guide = document.querySelector(step.selector)
      if (guide) tourResize.observe(guide)
      document.querySelector('.trk-rail-settings[aria-pressed="false"]')?.click()
    } else if (document.querySelector('.trk-settings-page')) {
      document.querySelector('.trk-settings-header button')?.click()
    }

    Array.from(dotsWrap.children).forEach((dot, i) => {
      dot.toggleAttribute('data-active', i === tourIndex)
      dot.toggleAttribute('data-done', i < tourIndex)
    })
    tourTitle.textContent = step.title
    tourCopy.textContent = step.text
    if (tourIndex === 0 && tourImporting) {
      tourNote.textContent = 'Your local history is importing in the background — watch progress in the bottom-right corner.'
      tourNote.hidden = false
    } else {
      tourNote.hidden = true
    }

    backBtn.hidden = tourIndex === 0
    nextBtn.textContent = tourIndex === TOUR_STEPS.length - 1 ? 'Done' : 'Next'
    for (const anim of card.getAnimations()) anim.currentTime = 0
    requestAnimationFrame(() => {
      syncLayout()
      positionTour()
    })
  }

  function startTour() {
    closeGuides()
    hideLazyTip()
    activeTour = true
    openedPanels.clear()
    tour.hidden = false
    tour.inert = false
    showTourStep(0)
    card.focus({ preventScroll: true })
  }

  async function finishTour() {
    if (!activeTour) return
    activeTour = false
    if (TOUR_STEPS[tourIndex].id === 'guides') document.querySelector('.trk-settings-header button')?.click()
    tourResize.disconnect()
    tour.inert = true
    await Promise.allSettled(tour.getAnimations().map(anim => anim.finished))
    tour.hidden = true
    tour.inert = false
    for (const selector of openedPanels) {
      document.querySelector(`${selector}[aria-expanded=true]`)?.click()
    }
    openedPanels.clear()
    checkLazyTips()
  }

  function toggleGuides() {
    if (popover.hidden) openGuides()
    else closeGuides()
  }
  popover.querySelector('.dg-close').onclick = closeGuides
  popover.querySelector('.dg-replay').onclick = () => startTour()
  function dismissTip() {
    if (activeLazyTip) markTipSeen(activeLazyTip.id)
    hideLazyTip()
  }
  lazyTip.querySelector('.dlt-dismiss').onclick = dismissTip
  lazyTip.querySelector('.dlt-ok').onclick = dismissTip
  lazyTip.querySelector('.dlt-countdown').onanimationend = dismissTip
  lazyTip.querySelector('.dlt-more').onclick = () => {
    dismissTip()
    openGuides()
  }

  backBtn.onclick = () => showTourStep(tourIndex - 1)
  nextBtn.onclick = () => showTourStep(tourIndex + 1)
  skipBtn.onclick = () => finishTour()

  window.addEventListener('keydown', event => {
    if (activeTour) {
      if (event.key === 'Escape') {
        event.preventDefault()
        event.stopPropagation()
        finishTour()
      } else if (event.key === 'ArrowRight') {
        event.preventDefault()
        event.stopPropagation()
        showTourStep(tourIndex + 1)
      } else if (event.key === 'ArrowLeft') {
        event.preventDefault()
        event.stopPropagation()
        if (tourIndex > 0) showTourStep(tourIndex - 1)
      } else if (event.key === 'Enter') {
        if (document.activeElement?.tagName === 'BUTTON') return
        event.preventDefault()
        event.stopPropagation()
        showTourStep(tourIndex + 1)
      }
      return
    }
    if (!popover.hidden && event.key === 'Escape') {
      event.stopPropagation()
      closeGuides()
    }
  }, true)

  window.addEventListener('mousedown', event => {
    if (popover.hidden) return
    if (!popover.contains(event.target) && !event.target.closest('#desktop-guide-trigger')) closeGuides()
  })

  window.addEventListener('resize', () => {
    syncLayout()
    if (activeTour) positionTour()
    updateFloatingOffsets()
  })

  let pendingAutoTour = Boolean(options?.autoTour)
  let rafScheduled = false

  function sync() {
    if (rafScheduled) return
    rafScheduled = true
    requestAnimationFrame(() => {
      rafScheduled = false
      if (!layer.isConnected && document.body) document.body.append(layer)
      syncLayout()
      if (pendingImportProgress && !importRendered) renderImportProgress(pendingImportProgress)
      if (pendingAutoTour && document.querySelector('.trk-composer-input')) {
        pendingAutoTour = false
        startTour()
        return
      }
      if (activeTour) {
        positionTour()
      } else {
        checkLazyTips()
      }
    })
  }

  const observer = new MutationObserver(sync)
  const attach = () => {
    if (!document.body) return
    document.body.append(layer)
    observer.observe(document.body, {
      subtree: true,
      childList: true,
      attributes: true,
      attributeFilter: ['aria-expanded', 'aria-selected', 'aria-current', 'data-folded'],
    })
    sync()
  }

  if (document.body) attach()
  else window.addEventListener('DOMContentLoaded', attach, { once: true })

  tourApi = { startTour, openGuides, toggleGuides, renderImportProgress }
}

ipcRenderer.on('tour', (_, payload) => setupGuideShell(payload))
ipcRenderer.on('import-progress', (_, progress) => {
  pendingImportProgress = progress
  tourApi?.renderImportProgress(progress)
})
