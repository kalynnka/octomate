const { contextBridge, ipcRenderer } = require('electron')

// Expose a minimal, read-only desktop flag so Trunkline shows Desktop-only
// controls (such as Telemetry settings and Habitat install dialogs).
contextBridge.exposeInMainWorld('octomateDesktop', Object.freeze({
  isDesktop: true,
  platform: process.platform,
}))

const TIPS_STORAGE_KEY = 'octomate.desktop.tips.v2'

const AGENT_NAMES = {
  claude: 'Claude Code',
  codex: 'Codex',
  deepseek: 'DeepSeek',
}

const GUIDE_ICON_SVG = `<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9.5"/><polygon points="16.24 7.76 14.12 14.12 7.76 16.24 9.88 9.88 16.24 7.76"/></svg>`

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
    fallback: '.trk-habitat-chip',
    side: 'bottom-right',
    title: 'Settings & Feature Guides',
    text: 'Manage Habitats, Agents, Providers, MCP servers, and Skills in Settings — or open Guide here anytime for deeper walkthroughs.',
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
        summary: 'Compare Native, SRT sandbox, and SBX hosted environments.',
        detail: 'Native runs directly on this Mac; SRT isolates workspace commands with macOS sandboxing; SBX runs inside a dedicated persistent VM. Agents using the same habitat name share an environment.',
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
        title: 'Telemetry (Desktop)',
        summary: 'Export traces to Logfire or your own OpenTelemetry collector.',
        detail: 'Under Settings → Telemetry, point Octomate Desktop at Pydantic Logfire or any OTLP/HTTP collector URL while keeping tokens local in `.env`.',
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
  // Settings pages
  {
    id: 'settings-dashboard',
    match: () => isSettingsSection('Dashboard'),
    anchor: '#trk-mgmt-panel button[aria-current="page"]',
    place: 'right',
    title: 'Dashboard',
    text: 'At-a-glance counts for registered agents, active model routes, installed MCP tools, and connected channels.',
  },
  {
    id: 'settings-projects',
    match: () => isSettingsSection('Projects'),
    anchor: '#trk-mgmt-panel button[aria-current="page"]',
    place: 'right',
    title: 'Projects',
    text: 'Projects link persistent folders to your threads so agents keep working in the same repository. Archiving hides a project without deleting files.',
  },
  {
    id: 'settings-habitats',
    match: () => isSettingsSection('Habitats'),
    anchor: '#trk-mgmt-panel button[aria-current="page"]',
    place: 'right',
    wide: true,
    title: 'Habitats & Isolation',
    bullets: [
      ['Native', 'Runs directly on this Mac using your local tools and signed-in CLI profiles.'],
      ['SRT', 'Confines workspace shell commands inside a macOS OS sandbox while keeping harnesses lightweight.'],
      ['SBX', 'Runs the full agent inside a persistent isolated VM with dedicated filesystem and network policies.'],
    ],
    text: 'Agents assigned the same habitat name share an environment while keeping profiles isolated. Click Install on SRT or SBX to add stronger isolation.',
  },
  {
    id: 'settings-providers',
    match: () => isAgentsTab('Providers'),
    anchor: '.trk-bracket-tabs button[aria-pressed="true"]',
    place: 'below',
    wide: true,
    title: 'Model Providers',
    bullets: [
      ['Host', 'Auto-detected local CLI logins (Codex OAuth, Claude Code, DeepSeek) reused without copying credentials.'],
      ['Config', 'Deployment-level providers defined in your config files with custom base URLs or proxies.'],
      ['Personal', 'Your own API keys scoped to your account, matched to agents by compatible API format.'],
    ],
    text: 'Check API format and Base URL here when binding a custom provider to an agent.',
  },
  {
    id: 'settings-agents',
    match: () => isAgentsTab('Agents'),
    anchor: '#trk-mgmt-panel button[aria-current="page"]',
    place: 'right',
    wide: true,
    title: 'Agents Configuration',
    bullets: [
      ['Defaults', 'Pick your default agent for new threads, plus per-agent model and reasoning effort.'],
      ['Provider & Habitat', 'Pair each agent with a compatible provider and execution mode (Host, Workspace, or Hosted).'],
      ['Approval posture', 'Tune whether commands ask for review, auto-review, or run with full access — and reset anytime.'],
    ],
    text: 'Switch to the Providers tab above to inspect detected Host logins, API formats, and endpoints.',
  },
  {
    id: 'settings-mcp',
    match: () => isSettingsSection('MCP Servers'),
    anchor: '#trk-mgmt-panel button[aria-current="page"]',
    place: 'right',
    title: 'MCP Servers',
    text: 'Built-in tools (Gateway, Projects, History, Skills) are always available. Install external MCP servers or connect OAuth tentacles here.',
  },
  {
    id: 'settings-skills',
    match: () => isSettingsSection('Skills'),
    anchor: '#trk-mgmt-panel button[aria-current="page"]',
    place: 'right',
    title: 'Skills',
    text: 'Package reusable instructions and reference files into skill packs so every agent follows the same playbook across threads.',
  },
  {
    id: 'settings-profile',
    match: () => isSettingsSection('Profiles'),
    anchor: '#trk-mgmt-panel button[aria-current="page"]',
    place: 'right',
    title: 'Profiles',
    text: 'Your local Octomate account and any linked messaging channel identities live here. Select a card to inspect or unlink it.',
  },
  {
    id: 'settings-keys',
    match: () => isSettingsSection('API Keys'),
    anchor: '#trk-mgmt-panel button[aria-current="page"]',
    place: 'right',
    title: 'API Keys',
    text: 'Create scoped bearer tokens for CLI hooks, native session streaming (`octomate import` / `tail`), or external MCP clients.',
  },
  {
    id: 'settings-appearance',
    match: () => isSettingsSection('Appearance'),
    anchor: '#trk-mgmt-panel button[aria-current="page"]',
    place: 'right',
    title: 'Appearance',
    text: 'Switch between Warm Paper (Light), Warm Charcoal (Dark), or System palette, and adjust text & interface scale for this display.',
  },
  {
    id: 'settings-composer',
    match: () => isSettingsSection('Composer'),
    anchor: '#trk-mgmt-panel button[aria-current="page"]',
    place: 'right',
    title: 'Composer',
    text: 'Configure how follow-up messages steer an active turn while your agent is still running.',
  },
  {
    id: 'settings-telemetry',
    match: () => isSettingsSection('Telemetry'),
    anchor: '#trk-mgmt-panel button[aria-current="page"]',
    place: 'right',
    title: 'Telemetry (Desktop)',
    text: 'Connect Octomate Desktop to Pydantic Logfire or your own OpenTelemetry OTLP/HTTP endpoint. Tokens stay local in `.env` and apply on restart.',
  },
  // Workbench inspector tabs
  {
    id: 'inspector-workspace',
    match: () => Boolean(document.querySelector('#trk-trace-panel:not([data-folded]) #trk-sidebar-workspace-tab[aria-selected="true"]')),
    anchor: '#trk-sidebar-workspace-tab',
    place: 'below-left',
    title: 'Workspace Explorer',
    text: 'Browse project or temporary workspace files beside chat. Click any file to preview it or filter loaded folders.',
  },
  {
    id: 'inspector-search',
    match: () => Boolean(document.querySelector('#trk-trace-panel:not([data-folded]) #trk-sidebar-search-tab[aria-selected="true"]')),
    anchor: '#trk-sidebar-search-tab',
    place: 'below-left',
    title: 'Workspace Search',
    text: 'Search across files in this workspace (⌘⇧F) and jump directly to matching lines in a split viewer.',
  },
  {
    id: 'inspector-changes',
    match: () => Boolean(document.querySelector('#trk-trace-panel:not([data-folded]) #trk-sidebar-changes-tab[aria-selected="true"]')),
    anchor: '#trk-sidebar-changes-tab',
    place: 'below-left',
    title: 'Git Changes',
    text: 'Inspect modified files side by side with your chat, stage or discard changes, and review recorded agent edits.',
  },
  {
    id: 'inspector-timeline',
    match: () => Boolean(document.querySelector('#trk-trace-panel:not([data-folded]) #trk-sidebar-timeline-tab[aria-selected="true"]')),
    anchor: '#trk-sidebar-timeline-tab',
    place: 'below-left',
    title: 'Agent Timeline',
    text: 'Follow every turn step, command, and tool call in real time; expand any entry to inspect inputs and outputs.',
  },
]

const PANELS = {
  left: '.trk-sidebar-brand',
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
    document.querySelector('.trk-habitat-chip')?.click()
  }
  const selectSection = () => {
    const span = Array.from(document.querySelectorAll('#trk-mgmt-panel button span'))
      .find(node => node.textContent === label)
    const button = span?.closest('button')
    if (button && !button.hasAttribute('aria-current')) button.click()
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
      if (!document.getElementById('desktop-titlebar') && document.body) {
        const bar = document.createElement('div')
        bar.id = 'desktop-titlebar'
        bar.setAttribute('aria-hidden', 'true')
        bar.innerHTML = `<span class="dtb-title">Octomate</span>`
        document.body.prepend(bar)
      }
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

  const trigger = document.createElement('button')
  trigger.type = 'button'
  trigger.id = 'desktop-guide-trigger'
  trigger.hidden = true
  trigger.title = 'Feature Guides & Quick Tour'
  trigger.setAttribute('aria-haspopup', 'dialog')
  trigger.setAttribute('aria-expanded', 'false')
  trigger.innerHTML = `${GUIDE_ICON_SVG}<span>guide</span>`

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
      <span class="diw-agent" hidden></span>
      <button type="button" class="diw-toggle" aria-label="Collapse import status" title="Collapse">▾</button>
      <button type="button" class="diw-close" aria-label="Dismiss import status" hidden>×</button>
    </div>
    <div class="diw-body">
      <div class="diw-counts">Discovering local conversations…</div>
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

  // --- Non-blocking Contextual First-Visit Tip Card (positioned near click/anchor) ---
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
    </div>`

  // --- First-run 5-step Quick Tour Overlay ---
  const tour = document.createElement('aside')
  tour.id = 'desktop-tour'
  tour.hidden = true
  tour.setAttribute('role', 'dialog')
  tour.setAttribute('aria-label', 'Quick Tour')
  tour.innerHTML = `
    <div class="dt-spot"></div>
    <div class="dt-card">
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

  layer.append(trigger, importWidget, popover, lazyTip, tour, pulse)

  let activeTour = false
  let tourIndex = 0
  let tourImporting = Boolean(options?.importing)
  let tourTarget = null
  let activeLazyTip = null
  let pulseTimer = null
  let importDismissed = false
  let importCollapsed = false
  let lastClick = null
  const openedPanels = new Set()

  window.addEventListener('pointerdown', event => {
    if (layer.contains(event.target)) return
    lastClick = {
      x: event.clientX,
      y: event.clientY,
      target: event.target instanceof Element ? event.target : null,
      at: Date.now(),
    }
  }, true)

  function topSafeInset() {
    return process.platform === 'darwin' ? 38 : 14
  }

  function updatePopoverOffset() {
    const widgetVisible = !importWidget.hidden
    const extra = widgetVisible ? importWidget.offsetHeight + 10 : 0
    popover.style.bottom = `${34 + extra}px`
  }

  function renderImportProgress(progress) {
    if (!progress || importDismissed) return
    importWidget.hidden = false
    const done = Boolean(progress.done)
    const convDone = Number(progress.conversationsDone ?? 0)
    const convTotal = Number(progress.conversationsTotal ?? 0)
    const imported = Number(progress.imported ?? 0)
    const msgs = Number(progress.messages ?? 0)
    const failed = Number(progress.failed ?? 0)
    const agentLabel = progress.agent ? (AGENT_NAMES[progress.agent] ?? progress.agent) : ''

    importWidget.dataset.state = done ? (failed && !imported && convTotal ? 'error' : 'done') : 'running'
    importWidget.dataset.collapsed = importCollapsed ? 'true' : 'false'

    const titleEl = importWidget.querySelector('.diw-title')
    const agentEl = importWidget.querySelector('.diw-agent')
    const countsEl = importWidget.querySelector('.diw-counts')
    const fillEl = importWidget.querySelector('.diw-fill')
    const subEl = importWidget.querySelector('.diw-sub')
    const closeBtn = importWidget.querySelector('.diw-close')
    const toggleBtn = importWidget.querySelector('.diw-toggle')

    closeBtn.hidden = !done
    toggleBtn.textContent = importCollapsed ? '▴' : '▾'
    toggleBtn.setAttribute('aria-label', importCollapsed ? 'Expand import status' : 'Collapse import status')
    agentEl.textContent = agentLabel
    agentEl.hidden = !agentLabel || done

    const convWord = n => `${n} conversation${n === 1 ? '' : 's'}`
    const msgWord = n => `${n.toLocaleString('en-US')} message${n === 1 ? '' : 's'}`

    if (progress.type === 'discovering') {
      titleEl.textContent = 'Importing history'
      countsEl.textContent = 'Scanning local conversations…'
      fillEl.classList.add('diw-indeterminate')
      fillEl.style.width = '35%'
      subEl.hidden = true
    } else if (!done) {
      titleEl.textContent = importCollapsed
        ? `Importing · ${convDone}/${convTotal} · ${msgs.toLocaleString('en-US')} msgs`
        : 'Importing history'
      countsEl.textContent = `${convDone} / ${convTotal} conversations · ${msgWord(msgs)}`
      fillEl.classList.remove('diw-indeterminate')
      const pct = convTotal > 0 ? Math.max(4, Math.min(100, Math.round((convDone / convTotal) * 100))) : 100
      fillEl.style.width = `${pct}%`
      subEl.hidden = !failed
      if (failed) subEl.textContent = `${failed} skipped or failed (see logs/server.log)`
    } else {
      titleEl.textContent = imported > 0
        ? (importCollapsed ? `Imported ${imported} · ${msgs.toLocaleString('en-US')} msgs` : 'History imported')
        : 'History up to date'
      countsEl.textContent = imported > 0
        ? `${convWord(imported)} · ${msgWord(msgs)}`
        : (convTotal > 0 ? `${convWord(convTotal)} already synced` : 'No recent conversations found')
      fillEl.classList.remove('diw-indeterminate')
      fillEl.style.width = '100%'
      subEl.hidden = !failed
      if (failed) subEl.textContent = `${failed} item${failed === 1 ? '' : 's'} failed (see logs/server.log)`
    }
    requestAnimationFrame(updatePopoverOffset)
  }

  importWidget.querySelector('.diw-toggle').onclick = () => {
    importCollapsed = !importCollapsed
    if (pendingImportProgress) renderImportProgress(pendingImportProgress)
  }
  importWidget.querySelector('.diw-close').onclick = () => {
    importDismissed = true
    importWidget.hidden = true
    updatePopoverOffset()
  }

  function positionTrigger() {
    const habitatChip = document.querySelector('.trk-habitat-chip')
    if (!isVisible(habitatChip)) {
      trigger.hidden = true
      return
    }
    const rect = habitatChip.getBoundingClientRect()
    trigger.hidden = false
    trigger.style.right = `${Math.round(window.innerWidth - rect.left)}px`
    trigger.style.top = `${Math.round(rect.top)}px`
    trigger.style.height = `${Math.round(rect.height)}px`
  }

  function closeGuides() {
    if (popover.hidden) return
    popover.hidden = true
    trigger.setAttribute('aria-expanded', 'false')
  }

  function openGuides() {
    if (activeTour) finishTour()
    hideLazyTip()
    updatePopoverOffset()
    popover.hidden = false
    trigger.setAttribute('aria-expanded', 'true')
    popover.querySelector('.dg-close')?.focus()
  }

  function hideLazyTip() {
    lazyTip.hidden = true
    activeLazyTip = null
  }

  function positionLazyTip(tip) {
    if (!tip || lazyTip.hidden) return
    const width = lazyTip.offsetWidth || (tip.wide ? 356 : 312)
    const height = lazyTip.offsetHeight || 168
    const margin = 14
    const topMin = topSafeInset()
    const bottomReserve = 36 + (importWidget.hidden ? 0 : importWidget.offsetHeight + 12)
    const maxTop = Math.max(topMin, window.innerHeight - height - bottomReserve)
    const maxLeft = Math.max(margin, window.innerWidth - width - margin)

    const anchorEl = tip.anchor ? queryVisible(tip.anchor) : null
    const freshClick = lastClick && (Date.now() - lastClick.at < 1500) ? lastClick : null
    let x = window.innerWidth - width - 16
    let y = maxTop

    if (anchorEl) {
      const rect = anchorEl.getBoundingClientRect()
      if (tip.place === 'right') {
        x = rect.right + 14
        y = rect.top - 6
        if (x + width + margin > window.innerWidth) {
          x = rect.left + 12
          y = rect.bottom + 10
        }
      } else if (tip.place === 'below') {
        x = rect.left
        y = rect.bottom + 12
      } else if (tip.place === 'below-left') {
        x = rect.right - width
        y = rect.bottom + 12
      }
    } else if (freshClick) {
      x = freshClick.x + 14
      y = freshClick.y + 14
      if (x + width + margin > window.innerWidth) x = freshClick.x - width - 14
      if (y + height + bottomReserve > window.innerHeight) y = freshClick.y - height - 14
    }

    lazyTip.style.left = `${Math.round(clamp(x, margin, maxLeft))}px`
    lazyTip.style.top = `${Math.round(clamp(y, topMin, maxTop))}px`
    lazyTip.style.right = 'auto'
    lazyTip.style.bottom = 'auto'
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
      showPulse(action.selector)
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
      positionLazyTip(matched)
      return
    }
    activeLazyTip = matched
    lazyTip.dataset.wide = matched.wide ? 'true' : 'false'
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
    for (const anim of lazyTip.getAnimations()) anim.currentTime = 0
    requestAnimationFrame(() => positionLazyTip(matched))
  }

  function positionTour() {
    if (!activeTour) return
    const step = TOUR_STEPS[tourIndex]
    const target = queryVisible(step.selector, step.fallback)
    if (!target) return
    tourTarget = target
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
    } else if (step.side === 'bottom-right') {
      cx = sx + sw - cw
      cy = sy - ch - gap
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
    if (step.panel) ensurePanel(step.panel, openedPanels)
    if (document.querySelector('.trk-settings-page')) {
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
      positionTrigger()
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
  }

  async function finishTour() {
    if (!activeTour) return
    activeTour = false
    tourTarget = null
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

  trigger.onclick = () => {
    if (popover.hidden) openGuides()
    else closeGuides()
  }
  popover.querySelector('.dg-close').onclick = closeGuides
  popover.querySelector('.dg-replay').onclick = () => startTour()
  lazyTip.querySelector('.dlt-dismiss').onclick = () => {
    if (activeLazyTip) markTipSeen(activeLazyTip.id)
    hideLazyTip()
  }
  lazyTip.querySelector('.dlt-ok').onclick = () => {
    if (activeLazyTip) markTipSeen(activeLazyTip.id)
    hideLazyTip()
  }
  lazyTip.querySelector('.dlt-more').onclick = () => {
    if (activeLazyTip) markTipSeen(activeLazyTip.id)
    openGuides()
  }

  backBtn.onclick = () => showTourStep(tourIndex - 1)
  nextBtn.onclick = () => showTourStep(tourIndex + 1)
  skipBtn.onclick = () => finishTour()

  window.addEventListener('keydown', event => {
    if (activeTour) {
      if (event.key === 'Escape') {
        event.stopPropagation()
        finishTour()
      } else if (event.key === 'ArrowRight' || event.key === 'Enter') {
        if (document.activeElement?.tagName === 'BUTTON') return
        event.preventDefault()
        event.stopPropagation()
        showTourStep(tourIndex + 1)
      } else if (event.key === 'ArrowLeft' && tourIndex > 0) {
        event.preventDefault()
        event.stopPropagation()
        showTourStep(tourIndex - 1)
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
    if (!popover.contains(event.target) && !trigger.contains(event.target)) closeGuides()
  })

  window.addEventListener('resize', () => {
    positionTrigger()
    if (activeTour) positionTour()
    else if (activeLazyTip) positionLazyTip(activeLazyTip)
    updatePopoverOffset()
  })

  let pendingAutoTour = Boolean(options?.autoTour)
  let rafScheduled = false

  function sync() {
    if (rafScheduled) return
    rafScheduled = true
    requestAnimationFrame(() => {
      rafScheduled = false
      if (!layer.isConnected && document.body) document.body.append(layer)
      positionTrigger()
      if (pendingImportProgress) renderImportProgress(pendingImportProgress)
      if (pendingAutoTour && document.querySelector('.trk-composer-input')) {
        pendingAutoTour = false
        startTour()
        return
      }
      if (activeTour) {
        if (!tourTarget?.isConnected || !isVisible(tourTarget)) positionTour()
        else positionTour()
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

  tourApi = { startTour, openGuides, renderImportProgress }
}

ipcRenderer.on('tour', (_, payload) => setupGuideShell(payload))
ipcRenderer.on('import-progress', (_, progress) => {
  pendingImportProgress = progress
  tourApi?.renderImportProgress(progress)
})
