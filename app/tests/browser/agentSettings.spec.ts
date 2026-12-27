import { expect, test } from '@playwright/test'
import type { ApiAgentChoice, ApiAgentOptions, ApiUnavailableChoice, ApiUserPreferences } from '../../src/lib/api/events'

test('agent execution choices preserve unrelated settings and require explicit repairs', async ({ page }) => {
  const user = { id: 'owner', username: 'owner', name: 'Owner', nickname: null }
  const native = { name: 'native', mode: 'native' } as const
  const workspace = { name: 'tools', mode: 'workspace' } as const
  const hosted = { name: 'tools', mode: 'hosted' } as const
  const longUrl = 'https://inference.example.com/providers/bigmodel/api/paas/v4'
  const agents = ['codex', 'external'].map(id => ({
    id, description: '', gateway: false, driven_sessions: 0, native_sessions: id === 'codex' ? 2 : 0,
    default_model: id === 'external' ? 'company-gateway:an-extra-long-model-name' : 'model-one',
    permission_modes: [{ value: 'review', name: 'Review' }, { value: 'allow', name: 'Allow' }], default_permission_mode: 'review',
    routes: [{ agent_id: id, model: 'model-one', meta: { description: '', efforts: ['low', 'high'], default_effort: 'high' } }],
  }))
  const catalog = (index: number, choices: ApiAgentChoice[], unavailable: ApiUnavailableChoice[] = []) => ({
    choices, unavailable, routes: agents[index].routes, default_model: agents[index].default_model,
  })
  const requiresHttps = 'codex hosted providers require HTTPS'
  const requiresSandbox = "Hosted codex requires nested OS sandbox support in 'isolated'"
  const isolatedMode = { habitat: { name: 'isolated', mode: 'hosted' }, reason: requiresSandbox } as const
  const options: Record<string, ApiAgentOptions> = {
    codex: {
      catalogs: [catalog(0, [
        { habitat: native }, { habitat: hosted }, { habitat: workspace },
        ...[native, workspace].map(habitat => ({ provider: 'team', habitat })),
      ], [{ habitat: hosted, provider: 'team', reason: requiresHttps }, isolatedMode])],
      agent_provider: 'openai',
      default: { habitat: native },
    },
    external: {
      catalogs: [catalog(1, [{ habitat: native }, { habitat: hosted }], [
        { habitat: workspace, reason: "Agent 'external' does not support workspace mode." },
      ])],
      agent_provider: 'custom-acp', default: { habitat: hosted },
    },
  }
  const stale = { provider: 'removed', habitat: { name: 'tools', mode: 'workspace' as const } }
  const refusal = 'The operator changed the available providers while you were editing these settings. '
    + 'Review the current provider and habitat choices before you try to save again. '
    + 'If you need access to the previous provider, ask the operator to enable it for this agent and confirm which habitat modes are available. '
    + 'Your saved settings have not changed. The following providers are currently unavailable for this agent. '
    + Array.from({ length: 20 }, (_, i) => `company-gateway-${i}`).join(', ')
  let preferences: ApiUserPreferences = { agents: { external: stale, codex: { extra: 1 } } }
  let attempts = 0
  await page.routeWebSocket(/\/api\/live/, () => {})
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const request = route.request()
    switch (new URL(request.url()).pathname) {
      case '/api/auth/me': return route.fulfill({ json: user })
      case '/api/system/profile': return route.fulfill({ json: { user, profiles: [], mcps: [] } })
      case '/api/agents/routes': return route.fulfill({ json: agents.map(({ id }) => {
        const model = preferences.agents?.[id]?.provider === 'work' ? 'work:pro:v2' : 'model-one'
        return { id: id + ':' + model, agent: id, model }
      }) })
      case '/api/agents': return route.fulfill({ json: agents.map(agent => {
        const selected = preferences.agents?.[agent.id]?.provider ?? options[agent.id].default.provider
        const current = options[agent.id].catalogs.find(entry => entry.choices.some(choice => choice.provider === selected))
        return current ? { ...agent, routes: current.routes, default_model: current.default_model } : agent
      }) })
      case '/api/agents/providers': return route.fulfill({ json: [
        ...Object.entries({ another: 'openai', codex: 'openai', claude: 'anthropic', deepseek: 'deepseek-official' }).map(([id, display_name]) => ({
          name: `octomate-${id}`, agent_id: id, display_name, description: `Detected on the server host for ${id}.`,
          type: 'host', source: 'operator',
          api_format: id === 'codex' ? 'openai-responses' : id === 'another' ? null : 'anthropic-messages',
          auth_type: { codex: 'oauth', claude: 'oauth', deepseek: 'api_key' }[id] ?? null,
          base_url: id === 'claude' ? 'https://proxy.example/v1' : null,
        })),
        { name: 'octomate-external', agent_id: 'external', display_name: 'custom-acp', type: 'host', source: 'operator', api_format: null, auth_type: null, base_url: null },
        { name: 'openai', type: 'openai', source: 'operator', api_format: 'responses', auth_type: 'api_key', base_url: 'https://api.openai.com/v1' },
        { name: 'glm', type: 'openai-chat', source: 'operator', api_format: 'chat', auth_type: 'api_key', base_url: longUrl },
        { name: 'team', type: 'openai', source: 'operator', api_format: 'responses', auth_type: 'api_key', base_url: 'http://team.example/v1' },
      ] })
      case '/api/agents/options': return route.fulfill({ json: options })
      case '/api/system/profile/preferences':
        if (request.method() === 'GET') return route.fulfill({ json: preferences })
        expect(request.method()).toBe('PUT')
        expect(request.headers()['x-octomate-request']).toBe('1')
        if (++attempts === 1) return route.fulfill({ status: 409, json: { detail: refusal } })
        preferences = request.postDataJSON()
        return route.fulfill({ status: 204 })
      case '/api/threads': return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: '' } })
      case '/api/system/health': return route.fulfill({ json: { ok: true } })
      case '/api/artifacts/config': return route.fulfill({ json: { path: '/artifacts' } })
      case '/api/agents/permissions': return route.fulfill({ json: {} })
      default: return route.fulfill({ json: [] })
    }
  })
  await page.goto('/settings/agents')
  const table = page.locator('.trk-agent-list')
  const codex = table.getByRole('row', { name: /^Codex / })
  const external = table.getByRole('row', { name: /^External / })
  await expect(codex).toHaveAttribute('aria-expanded', 'false')
  await expect(page.locator('.trk-settings-header')).toContainText('Your default agent for new chats')
  await expect(table.getByRole('columnheader', { name: 'Agent', exact: true })).toHaveAttribute('title', /Drag an agent to the top/)
  await expect(codex.locator('.trk-agent-name i')).toHaveCount(1)
  await expect(codex.getByText('Codex')).toHaveAttribute('title', 'Reading 2')
  const accent = await codex.locator('.trk-agent-name').evaluate(el => getComputedStyle(el).color)
  const neutral = await external.locator('.trk-agent-name').evaluate(el => getComputedStyle(el).color)
  expect(accent).not.toBe(neutral)
  await codex.click()
  const panel = table.getByRole('region', { name: 'Codex' })
  const workspaceChoice = panel.getByRole('radio', { name: /tools Workspace/ })
  const actions = panel.locator('.trk-agent-actions')
  const cancel = actions.getByRole('button', { name: 'Cancel' })
  const save = panel.getByRole('button', { name: 'Save', exact: true })
  const provider = panel.getByRole('radiogroup', { name: 'Provider' })
  const agentDefault = provider.getByRole('radio', { name: /\(default provider\)/ })
  const unsaved = codex.getByRole('img', { name: 'Unsaved changes' })
  const team = provider.getByRole('radio', { name: /team/ })
  await expect(agentDefault).toBeChecked()
  await expect(agentDefault).toHaveAccessibleName('openai(host) (default provider)')
  await expect(codex.locator('td')).toHaveText(['Codex', 'openai(host)', 'native', 'Host', 'model-one', '1'])
  await expect(codex.locator('mark')).toHaveText(['openai(host)', 'native'])
  await expect(provider.locator('mark')).toHaveText('openai(host)')
  await expect(panel).not.toContainText('[ default ]')
  await expect(unsaved).toHaveCount(0)
  await expect(cancel).toBeDisabled()
  await expect(save).toBeDisabled()
  const saveWidth = await save.evaluate(el => el.clientWidth)
  const actionHeight = await actions.evaluate(el => el.clientHeight)
  const footer = await actions.boundingBox()
  for (const column of [panel.locator('.trk-agent-settings'), panel.locator('.trk-agent-capabilities')]) {
    const box = await column.boundingBox()
    expect(footer!.y).toBeGreaterThanOrEqual(box!.y + box!.height)
    expect(footer!.x).toBeLessThanOrEqual(box!.x)
    expect(footer!.x + footer!.width).toBeGreaterThanOrEqual(box!.x + box!.width)
  }
  const tools = panel.getByRole('group', { name: 'tools', exact: true })
  const hostedChoice = tools.getByRole('radio', { name: /Hosted/ })
  const isolated = panel.getByRole('radio', { name: 'isolated Hosted' })
  await expect(isolated).toBeDisabled()
  await expect(isolated).toHaveAccessibleDescription(requiresSandbox)
  await expect(isolated.locator('..')).toHaveAttribute('title', requiresSandbox)
  await expect(tools).toHaveCount(1)
  await expect(tools.locator('label')).toHaveText(['Workspace', 'Hosted'])
  await expect(external).toContainText('Unavailable')
  await expect(codex).toHaveAttribute('aria-expanded', 'true')
  await expect(provider).toContainText('openai')
  await expect(provider).toContainText('Detected on the server host for codex.')
  await expect(provider).toContainText('Host · OAuth')
  await expect(provider).toContainText('http://team.example/v1')
  await expect(provider).toContainText('Config · API key')
  await expect(provider).toContainText('OpenAI Responses')
  expect(await table.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0)
  const nativeChoice = panel.getByRole('radio', { name: 'native Host', exact: true })
  await expect(nativeChoice).toBeChecked()
  await workspaceChoice.check()
  await expect(panel.getByRole('button', { name: 'Use default' })).toHaveCount(0)
  await panel.getByRole('group', { name: 'native', exact: true }).getByText('Host').click()
  await expect(nativeChoice).toBeChecked()
  await expect(workspaceChoice).not.toBeChecked()
  await expect(save).toBeDisabled()
  await expect(cancel).toBeDisabled()
  await hostedChoice.check()
  await expect(agentDefault).toHaveAccessibleName('openai(host) (default provider)')
  await expect(codex.locator('td').nth(1)).toHaveText('openai(host)')
  await expect(provider.getByText('tools', { exact: true })).toBeVisible()
  await expect(provider).not.toContainText('OAuth')
  await expect(workspaceChoice).not.toBeChecked()
  await agentDefault.press('ArrowRight')
  await expect(team).toBeChecked()
  await expect(tools.locator('label')).toHaveText(['Workspace', 'Hosted'])
  const blocked = actions.getByRole('button', { name: 'Blocked' })
  await expect(blocked).toBeDisabled()
  await expect(blocked).toHaveJSProperty('clientWidth', saveWidth)
  await expect(actions.getByRole('alert')).toHaveText(requiresHttps)
  await expect(hostedChoice).toHaveAccessibleDescription(requiresHttps)
  await expect(isolated).toHaveAccessibleDescription(requiresSandbox)
  await expect(actions.getByRole('button', { name: 'Show full message' })).toHaveCount(0)
  await expect(actions).toHaveJSProperty('clientHeight', actionHeight)
  await expect(cancel).toBeEnabled()
  await expect(hostedChoice).toBeVisible()
  await expect(hostedChoice).toBeDisabled()
  await expect(hostedChoice).toBeChecked()
  const heights = await table.locator('.trk-table-row').evaluateAll(rows => rows.map(row => row.clientHeight))
  expect(new Set(heights).size).toBe(1)
  await expect(tools).toHaveAttribute('data-selected', 'false')
  await agentDefault.check()
  await expect(hostedChoice).toBeEnabled()
  await expect(hostedChoice).toBeChecked()
  await team.check()
  await workspaceChoice.check()
  await expect(hostedChoice).toBeDisabled()
  await expect(hostedChoice).not.toBeChecked()
  await external.click()
  await expect(external).toHaveAttribute('aria-expanded', 'true')
  await expect(codex).toHaveAttribute('aria-expanded', 'false')
  await expect(unsaved).toBeVisible()
  await expect(codex.locator('td')).toHaveText(['Codex', 'team', 'tools', 'Workspace', 'model-one', '1'])
  await codex.click()
  await expect(external).toHaveAttribute('aria-expanded', 'false')
  await expect(workspaceChoice).toBeChecked()
  await panel.evaluate(async el => {
    await Promise.all(el.closest('.lt-fold')!.getAnimations().map(animation => animation.finished))
  })
  await cancel.click()
  await expect(unsaved).toHaveCount(0)
  await expect(codex.locator('td')).toHaveText(['Codex', 'openai(host)', 'native', 'Host', 'model-one', '1'])
  await expect(cancel).toBeDisabled()
  await expect(save).toBeDisabled()
  await expect(agentDefault).toBeChecked()
  await expect(workspaceChoice).not.toBeChecked()
  expect(attempts).toBe(0)
  await team.check()
  await workspaceChoice.check()
  preferences.theme = 'light'
  await save.click()
  await expect(actions.getByRole('alert')).toHaveText(refusal)
  await expect(actions).toHaveJSProperty('clientHeight', actionHeight)
  await actions.getByRole('button', { name: 'Show full message' }).press('Enter')
  const message = actions.locator('[popover]')
  await expect(message).toBeVisible()
  await expect(message).toHaveText(refusal)
  await page.keyboard.press('Escape')
  await expect(message).toBeHidden()
  await expect(save).toBeEnabled()
  await expect(unsaved).toBeVisible()
  await expect(workspaceChoice).toBeChecked()
  expect(preferences.agents?.codex.habitat).toBeUndefined()
  await save.click()
  await expect(codex.locator('td')).toHaveText(['Codex', 'team', 'tools', 'Workspace', 'model-one', '1'])
  await expect(unsaved).toHaveCount(0)
  await expect(codex.locator('mark')).toHaveCount(0)
  expect(preferences).toEqual({ theme: 'light', agents: { external: stale, codex: { extra: 1, provider: 'team', habitat: workspace } } })
  await page.reload()
  await codex.click()
  await expect(team).toBeChecked()
  await expect(workspaceChoice).toBeChecked()
  await agentDefault.check()
  await expect(workspaceChoice).toBeChecked()
  await expect(save).toBeEnabled()
  await nativeChoice.check()
  await save.click()
  await expect(actions.getByRole('status')).toHaveText('Agent settings saved.')
  await expect(cancel).toBeDisabled()
  await expect(save).toBeDisabled()
  expect(preferences.agents?.codex).toEqual({ extra: 1 })
  await external.press('Enter')
  await expect(codex).toHaveAttribute('aria-expanded', 'false')
  const other = table.getByRole('region', { name: 'External' })
  await expect(other.getByRole('alert')).toContainText('removed')
  await expect(other.getByRole('radio', { name: /Workspace/ })).toBeDisabled()
  await other.getByRole('radio', { name: 'custom-acp(host) (default provider)' }).check()
  const otherSave = other.getByRole('button', { name: 'Save', exact: true })
  await expect(other.getByRole('button', { name: 'Blocked' })).toBeDisabled()
  await expect(other.getByRole('alert')).toHaveText("Agent 'external' does not support workspace mode.")
  await other.getByRole('radio', { name: 'tools Hosted' }).check()
  await otherSave.click()
  await expect(external).not.toContainText('Unavailable')
  await expect(external.locator('td')).toHaveText(['External', 'custom-acp(host)', 'tools', 'Hosted', agents[1].default_model, '1'])
  expect(preferences).toEqual({ theme: 'light', agents: { codex: { extra: 1 } } })

  await expect(codex.getByRole('img', { name: 'Server default' })).toBeVisible()
  const summaries = table.locator('.trk-table-row')
  await expect(external.getByRole('button')).toHaveCount(0)
  await table.evaluate(el => { el.scrollTop = 0 })
  await expect(external.locator('.trk-agent-name')).toHaveCSS('color', neutral)
  await external.dragTo(codex)
  await expect(summaries.first()).toContainText('External')
  await expect(external.locator('.trk-agent-name')).toHaveCSS('color', accent)
  await expect(codex.locator('.trk-agent-name')).toHaveCSS('color', neutral)
  await expect(codex.getByRole('img', { name: 'Server default' })).toBeVisible()
  await expect(external).toHaveAttribute('aria-expanded', 'true')
  expect(preferences).toEqual({ agent: 'external', agent_order: ['external', 'codex'], theme: 'light', agents: { codex: { extra: 1 } } })
  await page.reload()
  await expect(summaries.first()).toContainText('External')
  await external.press('Alt+ArrowDown')
  await expect(summaries.first()).toContainText('Codex')
  expect(preferences).toEqual({ theme: 'light', agents: { codex: { extra: 1 } } })

  agents[0].routes.push({ agent_id: 'codex', model: 'model-two', meta: { description: '', efforts: ['medium', 'max'], default_effort: 'medium' } })
  await page.reload()
  await codex.click()
  const second = panel.getByRole('button', { name: 'model-two' })
  const max = panel.getByRole('button', { name: 'Max', exact: true })
  const allow = panel.getByRole('button', { name: 'Allow' })
  await second.click()
  await max.click()
  await allow.click()
  await expect(codex.locator('td').nth(4)).toHaveText('model-two')
  await cancel.click()
  await expect(second).toHaveAttribute('aria-pressed', 'false')
  await expect(save).toBeDisabled()
  await second.click()
  await max.click()
  await allow.click()
  await save.click()
  await expect(save).toBeDisabled()
  await expect(unsaved).toHaveCount(0)
  expect(preferences.agents?.codex).toEqual({ extra: 1, model: 'model-two', permission_mode: 'allow', efforts: { 'model-two': 'max' } })
  options.codex.catalogs.push({
    choices: [{ provider: 'work', habitat: native }], default_model: 'work:pro:v2',
    unavailable: [isolatedMode, { habitat: hosted, provider: 'work', reason: 'Work requires a native habitat.' }],
    routes: [{ agent_id: 'codex', model: 'work:pro:v2', meta: { description: '', efforts: ['high', 'ultra'], default_effort: 'high' } }],
  })
  await page.reload()
  await codex.click()
  for (const choice of [second, max, allow]) await expect(choice).toHaveAttribute('aria-pressed', 'true')
  await team.check()
  for (const choice of [second, max]) await expect(choice).toHaveAttribute('aria-pressed', 'true')
  const work = provider.getByRole('radio', { name: 'work', exact: true })
  await work.check()
  await expect(isolated).toHaveAccessibleDescription(requiresSandbox)
  await expect(hostedChoice).toBeDisabled()
  await expect(hostedChoice).toHaveAccessibleDescription('Work requires a native habitat.')
  await expect(codex.locator('td')).toHaveText(['Codex', 'work', 'native', 'Host', 'work:pro:v2', '1'])
  await expect(second).toHaveCount(0)
  await expect(panel.getByRole('button', { name: /work:pro:v2/ })).toHaveAttribute('aria-pressed', 'true')
  await expect(panel.getByRole('button', { name: /High/ })).toHaveAttribute('aria-pressed', 'true')
  await expect(actions).toContainText('Saving replaces')
  await expect(save).toBeEnabled()
  await agentDefault.check()
  await expect(hostedChoice).toBeEnabled()
  await expect(save).toBeDisabled()
  await work.check()
  await cancel.click()
  for (const choice of [second, max, allow]) await expect(choice).toHaveAttribute('aria-pressed', 'true')
  await work.check()
  await panel.getByRole('button', { name: 'Ultra' }).click()
  const refresh = ['/api/agents', '/api/agents/routes'].map(path => page.waitForResponse(response => new URL(response.url()).pathname === path))
  await save.click()
  await Promise.all(refresh)
  await expect(unsaved).toHaveCount(0)
  expect(preferences.agents?.codex).toEqual({ extra: 1, provider: 'work', permission_mode: 'allow', efforts: { 'work:pro:v2': 'ultra' } })
  await agentDefault.check()
  await expect(second).toBeVisible()
  await save.click()
  await expect(unsaved).toHaveCount(0)
  expect(preferences.agents?.codex).toEqual({ extra: 1, permission_mode: 'allow' })
  options.codex.catalogs.pop()
  await panel.getByRole('button', { name: /model-one/ }).click()
  await panel.getByRole('button', { name: /Review/ }).click()
  await panel.getByRole('button', { name: /Medium/ }).click()
  await expect(save).toBeEnabled()
  await save.click()
  await expect(unsaved).toHaveCount(0)
  expect(preferences.agents?.codex).toEqual({ extra: 1 })
  agents[0].routes.pop()
  preferences = { agents: { codex: { model: 'model-two', efforts: { 'model-two': 'max', 'model-one': 'low' } } } }
  await page.reload()
  await codex.click()
  await expect(panel.getByRole('alert')).toContainText('model-two')
  await panel.evaluate(async el => {
    await Promise.all(el.closest('.lt-fold')!.getAnimations().map(animation => animation.finished))
  })
  await panel.getByRole('button', { name: 'Reset unavailable' }).click()
  await save.click()
  await expect(unsaved).toHaveCount(0)
  expect(preferences.agents?.codex).toEqual({ efforts: { 'model-one': 'low' } })

  const choices = options.codex.catalogs[0].choices
  choices.push({ provider: 'openai', habitat: native })
  await page.reload()
  await codex.click()
  await expect(agentDefault).toBeChecked()
  const configured = provider.getByRole('radio', { name: 'openai', exact: true })
  await expect(configured.locator('..')).toContainText('https://api.openai.com/v1')
  await configured.check()
  await save.click()
  await expect(unsaved).toHaveCount(0)
  expect(preferences.agents?.codex.provider).toBe('openai')
  choices.pop()

  for (let i = 3; i <= 10; i++) choices.push({ provider: `team-${i}`, habitat: native })
  preferences = { agents: { codex: { provider: 'team-10' } } }
  await page.reload()
  await codex.click()
  const lastProvider = provider.getByRole('radio', { name: 'team-10' })
  await expect(provider.getByRole('radio')).toHaveCount(10)
  await expect(lastProvider).toBeChecked()
  await expect(lastProvider).toBeInViewport()
  await expect(agentDefault).not.toBeInViewport()
  await agentDefault.check()
  await cancel.click()
  await expect(lastProvider).toBeInViewport()

  options.codex = { catalogs: [catalog(0, choices.filter(choice => choice.provider))], default: { provider: 'team', habitat: native } }
  preferences = {}
  await page.reload()
  await codex.click()
  await expect(agentDefault).toHaveAccessibleName('team (default provider)')
  await expect(agentDefault).toBeChecked()
  await expect(provider.getByRole('radio')).toHaveCount(9)
  await expect(codex).toContainText('team')
  await lastProvider.check()
  await agentDefault.check()
  await expect(save).toBeDisabled()

  for (const [id, name] of Object.entries({ claude: 'anthropic', deepseek: 'deepseek-official' })) {
    agents.push({ ...agents[0], id })
    options[id] = { catalogs: [catalog(0, [{ habitat: hosted }])], agent_provider: name, default: { habitat: hosted } }
  }
  agents.push({ ...agents[0], id: 'writer' })
  options.writer = { catalogs: [catalog(0, [{ habitat: native }])], default: { habitat: native }, model_providers: ['team', 'deepseek'] }
  await page.reload()
  for (const name of ['anthropic(host)', 'deepseek-official(host)']) {
    const row = table.getByRole('row').filter({ has: page.getByRole('cell', { name }) })
    await expect(row.locator('td').nth(1)).toHaveText(name)
    await row.click()
    await expect(table.getByRole('radio', { name: `${name} (default provider)` })).toBeChecked()
    await expect(table.getByRole('radiogroup', { name: 'Provider' }).getByText('tools', { exact: true })).toBeVisible()
  }
  const writer = table.getByRole('row', { name: /^Writer / })
  await expect(writer.locator('td').nth(1)).toHaveText('team +1')
  await expect(writer.locator('small')).toHaveText('+1')
  await writer.click()
  const modelProviders = table.getByRole('group', { name: 'Provider', exact: true })
  await expect(modelProviders.locator('strong')).toHaveText(['team', 'deepseek'])
  await expect(modelProviders.locator('mark')).toHaveText('team')
  await expect(modelProviders).toContainText('http://team.example/v1')
  await expect(modelProviders.getByRole('radio')).toHaveCount(0)
  await expect(page.getByRole('group', { name: 'Workspace', exact: true }).getByRole('button', { name: /Habitats/ })).toBeVisible()
  await expect(page.getByRole('group', { name: 'Execution', exact: true })).toHaveCount(0)
  await expect(page.getByRole('group', { name: 'Capabilities', exact: true }).getByRole('button', { name: /Agents/ })).toBeVisible()
  const tabs = page.locator('.trk-bracket-tabs')
  await page.setViewportSize({ width: 1440, height: 760 })
  await writer.press('Alt+ArrowUp')
  await expect(summaries.nth(3)).toContainText('Writer')
  expect(preferences.agent).toBeUndefined()
  expect(preferences.agent_order).toEqual(['codex', 'external', 'claude', 'writer', 'deepseek'])
  const agentHeight = await writer.evaluate(row => row.clientHeight)
  await tabs.getByRole('button', { name: /Providers/ }).click()
  await expect(page).toHaveURL(/\/settings\/agents$/)
  await expect(page.getByRole('columnheader', { name: 'Authentication' })).toBeVisible()
  const acpRow = page.locator('.trk-provider-list .trk-table-row').filter({ hasText: 'custom-acp(host)' })
  await expect(acpRow.locator('td')).toHaveText(['custom-acp(host)', 'Host', '—', '—', '—'])
  const openaiRows = page.locator('.trk-provider-list .trk-table-row').filter({ has: page.getByText(/^openai(?:\(host\))?$/) })
  await expect(openaiRows.locator('td:first-child')).toHaveText(['openai(host)', 'openai(host)', 'openai'])
  await expect(openaiRows.locator('td:nth-child(2)')).toHaveText(['Host', 'Host', 'Config'])
  await expect(openaiRows.locator('td:nth-child(4)')).toHaveText(['—', 'OAuth', 'API key'])
  const claudeRow = page.locator('.trk-provider-list .trk-table-row').filter({ has: page.getByText('anthropic(host)', { exact: true }) })
  await expect(claudeRow.locator('td')).toHaveText(['anthropic(host)', 'Host', 'Anthropic Messages', 'OAuth', 'https://proxy.example/v1'])
  await expect(page.locator('.trk-provider-list')).not.toContainText('octomate-codex')
  const url = page.getByText(longUrl, { exact: true })
  await expect(url).toHaveAttribute('title', longUrl)
  const cell = url.locator('..')
  await expect(cell).toHaveCSS('text-overflow', 'ellipsis')
  await expect(cell).toHaveCSS('white-space', 'nowrap')
  expect(await cell.evaluate(el => el.scrollWidth > el.clientWidth)).toBe(true)
  const providerHeights = await page.locator('.trk-provider-list .trk-table-row').evaluateAll(rows => rows.map(row => row.clientHeight))
  expect([...new Set(providerHeights)]).toEqual([agentHeight])
  await tabs.getByRole('button', { name: /Agents/ }).click()
  await expect(writer).toBeVisible()
  await expect(page).toHaveURL(/\/settings\/agents$/)

  preferences = { agent: 'removed', theme: 'dark' }
  await page.reload()
  await expect(page.getByRole('alert')).toContainText('“removed” is unavailable')
  await page.getByRole('button', { name: 'Use the server default' }).click()
  await expect(page.getByRole('alert')).toHaveCount(0)
  expect(preferences).toEqual({ theme: 'dark' })

  let reads = 0
  await page.route('**/api/system/profile/preferences', route => {
    reads++
    return route.fulfill({ status: 500, body: 'Internal Server Error' })
  })
  await page.reload()
  const notice = page.getByRole('status', { name: 'System notice' })
  await expect(notice).toContainText('Could not load your saved preferences.')
  await expect(table.locator('[draggable=true]')).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Retry' })).toHaveCount(0)
  await codex.click()
  await expect(panel.getByRole('radio')).toHaveCount(0)
  await expect(panel.locator('dt')).toHaveText('model-one')
  await external.click()
  await expect(other.locator('dt')).toHaveText('model-one')
  await expect(notice.locator('strong')).toHaveText('Agent settings are read-only.')
  await external.click()
  await expect(table.locator('[aria-expanded=true]')).toHaveCount(0)
  expect(reads).toBe(1)
})
