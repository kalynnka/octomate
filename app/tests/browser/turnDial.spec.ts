import { pageOf, threadDetail } from './threadDetail'
import { test, expect } from '@playwright/test'
import type { ApiAgentRunBrief, ApiConversation, ApiModelMessage, ApiThread, ApiThreadMessage } from '../../src/lib/api/events'

test('turn dial shares timeline runs, shows wave shape and preview, bookmarks, and jumps', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.addInitScript(() => {
    window.localStorage.setItem('trk-theme', 'dark')
  })

  const turns = [
    { id: '1', prompt: 'Inspect the database schema and migration history.', reply: 'I reviewed the Arcanus models and Alembic revisions. All foreign keys are enforced via PRAGMA.' },
    { id: '2', prompt: 'Should we expose project deletion over MCP or keep it REST-only?', reply: 'Keep permanent deletion on the owner-scoped REST route so automated agents cannot destroy volumes.' },
    { id: '3', prompt: 'and, in theory, user could use paseo with octomate right?', reply: 'Yes, in principle — and that is a useful way to position Octomate. Someone could choose Paseo as their desktop/mobile workspace and connect it to the relay.' },
    { id: '4', prompt: 'Align the timeline summary border with the project strip.', reply: 'Updated TimelinePanel so the route summary bar shares the 30px height and aligns flush with ProjectStrip.' },
    { id: '5', prompt: 'Add the radio-channel mini turn dial on the left chat margin.', reply: 'Added TurnDial backed by the shared timeline projection, with a wave profile, station preview card, and persistent bookmarks.' },
  ]
  const baseTime = Date.parse('2026-10-31T06:10:00Z')
  const iso = (minutes: number) => new Date(baseTime + minutes * 60_000).toISOString()

  const thread: ApiThread = {
    id: 'thread-dial', kind: 'thread', chat_type: 'thread', chat_id: 'owner',
    channel_tentacle_id: 'trunkline', channel_thread_id: 'dial-key', title: 'Radio Turn Dial',
    project_id: null, status: 'active', created_at: iso(0), updated_at: iso(15), handoffs: [],
  }
  const conversation: ApiConversation = {
    id: 'conv-1', external_id: null, thread_id: thread.id, agent_tentacle_id: 'codex', subagent_id: '',
    parent_conversation_id: null, name: null, status: 'active', permission_mode: null, effort: null, allowed_tools: [],
    runs: turns.map((turn, idx) => ({
      id: `run-${turn.id}`, kind: 'octomate', conversation_id: 'conv-1', name: null, model_name: 'gpt-5',
      permission_mode: null, cwd: '/work/octomate', parent_run_id: null, parent_tool_call_id: null, started_at: iso(idx * 3),
    })),
  }
  const messages: ApiThreadMessage[] = turns.map((turn, idx) => ({
    kind: 'message', id: `turn-${turn.id}-a-msg`, thread_id: thread.id, platform_message_id: null, reply_id: '',
    happened_at: iso(idx * 3), direction: 'inbound', actor_kind: 'human', agent_tentacle_id: null,
    sender: null, segments: [], created_at: iso(idx * 3), message_text: turn.prompt,
  }))
  const modelMessages: ApiModelMessage[] = turns.map((turn, idx) => ({
    id: `turn-${turn.id}-b-resp`, run_id: `run-${turn.id}`, kind: 'response', timestamp: iso(idx * 3 + 1), thread_messages: [],
    parts: [
      { part_kind: 'builtin-tool-call', tool_name: 'codex_command_execution', tool_call_id: `call-${turn.id}`, args: { command: `echo turn-${turn.id}` } },
      { part_kind: 'builtin-tool-return', tool_name: 'codex_command_execution', tool_call_id: `call-${turn.id}`, content: `ok-${turn.id}` },
      { part_kind: 'text', content: `${turn.reply}\n\n${'Detailed notes about this turn to make the ledger scrollable. '.repeat(14)}` },
    ],
  }))

  const briefById = new Map<string, ApiAgentRunBrief>(turns.map((turn, idx) => [
    `run-${turn.id}`,
    {
      run_id: `run-${turn.id}`,
      conversation_id: 'conv-1',
      uid: `turn-${turn.id}-a-msg`,
      prompt: turn.prompt,
      reply: turn.reply,
      timestamp: iso(idx * 3),
    },
  ]))

  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({ contentType: 'text/css', body: '' }))
  await page.routeWebSocket(/\/api\/live/, () => {})
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const url = new URL(route.request().url())
    const path = url.pathname
    if (path === '/api/auth/me') return route.fulfill({ json: { id: 'owner', username: 'owner', name: 'Owner', nickname: null } })
    if (path === '/api/artifacts/config') return route.fulfill({ json: { path: '/artifacts' } })
    if (path === '/api/projects') return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: '' } })
    if (path === '/api/agents') return route.fulfill({ json: [{
      id: 'codex', icon_url: '/agent-icons/openai.svg', description: '', gateway: true, default_model: 'gpt-5',
      permission_modes: [], default_permission_mode: null, routes: [], driven_sessions: 0, native_sessions: 0,
    }] })
    if (path === '/api/threads') return route.fulfill({ json: { items: [thread], total: 1, has_more: false, next_cursor: '' } })
    if (path.endsWith('/detail')) return route.fulfill({ json: threadDetail(thread, { conversations: [conversation], model: pageOf(modelMessages), unbound: pageOf(messages) }) })
    if (path === `/api/threads/${thread.id}`) return route.fulfill({ json: thread })
    if (path.endsWith(`/${thread.id}/conversations`)) return route.fulfill({ json: [conversation] })
    if (path.endsWith(`/${thread.id}/runs/briefs`)) {
      expect(route.request().method()).toBe('POST')
      expect(url.search).toBe('')
      const { run_ids: requested }: { run_ids: string[] } = route.request().postDataJSON()
      return route.fulfill({ json: requested.flatMap((id) => (briefById.has(id) ? [briefById.get(id)!] : [])) })
    }
    if (path.endsWith(`/${thread.id}/conversations/messages`)) {
      return route.fulfill({ json: { items: modelMessages, total: modelMessages.length, has_more: false, next_cursor: null } })
    }
    if (path.endsWith(`/${thread.id}/messages`)) {
      return route.fulfill({ json: { items: messages, total: messages.length, has_more: false, next_cursor: null } })
    }
    if (path.endsWith(`/${thread.id}/projects`) || path.endsWith(`/${thread.id}/batches`)) return route.fulfill({ json: [] })
    if (path.endsWith(`/${thread.id}/usage`) || path.endsWith('/permissions')) return route.fulfill({ json: {} })
    if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
    if (['/api/system/channels', '/api/agents/routes'].includes(path)) return route.fulfill({ json: [] })
    return route.fulfill({ status: 404, json: { detail: `Unmocked test API: ${path}` } })
  })

  await page.goto(`/threads/${thread.id}`)
  const dial = page.getByRole('navigation', { name: 'Thread turn dial' })
  const rail = dial.locator('.trk-dial-rail')
  await expect(dial).toBeAttached()
  await expect(rail).toHaveCSS('opacity', '0')
  const ticks = dial.locator('.trk-dial-tick')
  await expect(ticks).toHaveCount(5)

  // Hover CH 03: rail reveals, wave peak centers on CH 03, and preview card opens.
  await ticks.nth(2).hover()
  await expect(rail).toHaveCSS('opacity', '1')
  const card = dial.getByRole('region', { name: 'Channel 03 preview' })
  await expect(card).toBeVisible()
  await expect(card.locator('.trk-dial-prompt-initial')).toHaveText('A')
  await expect(card).toContainText('And, in theory, user could use paseo with octomate right?')
  await expect(card).toContainText('Yes, in principle')

  await expect.poll(async () => {
    const widths = await dial.locator('.trk-dial-bar').evaluateAll((bars) =>
      bars.map((bar) => parseFloat(getComputedStyle(bar).width)),
    )
    return widths[2] > widths[1] && widths[1] > widths[0] && widths[2] > widths[3] && widths[3] > widths[4]
  }).toBe(true)

  // Toggle bookmark on CH 03 and verify the pip indicator appears and persists.
  const bookmarkBtn = card.getByRole('button', { name: 'Bookmark turn', exact: true })
  await bookmarkBtn.click()
  await expect(card.getByRole('button', { name: 'Remove bookmark', exact: true })).toHaveAttribute('aria-pressed', 'true')
  await expect(ticks.nth(2)).toHaveAttribute('data-bookmarked', 'true')
  await expect(card).toHaveCSS('opacity', '1')

  // Clicking CH 01 jumps the chat ledger upward and flashes the bubble, not the full row.
  const scrollBefore = await page.locator('#trk-chatlog').evaluate((el) => el.scrollTop)
  await ticks.nth(0).click()
  await expect.poll(async () => page.locator('#trk-chatlog').evaluate((el) => el.scrollTop)).toBeLessThan(scrollBefore)
  const firstUserRow = page.locator('#pm-turn-1-a-msg')
  await expect(firstUserRow).toHaveCSS('animation-name', 'lt-fade-up')
  await expect(firstUserRow.locator('> .trk-user-bubble')).toHaveCSS('animation-name', 'trkFlash')

  // Moving the cursor back into the chat hides the dial again.
  await page.mouse.move(720, 450)
  await expect(rail).toHaveCSS('opacity', '0')
  await expect(card).toHaveCount(0)

  // Bookmark persists across page reload, and dial stays hidden until hovered again.
  await page.reload()
  await expect(dial.locator('.trk-dial-rail')).toHaveCSS('opacity', '0')
  await expect(dial.locator('.trk-dial-tick').nth(2)).toHaveAttribute('data-bookmarked', 'true')

  await expect(page.locator('vite-error-overlay')).toHaveCount(0)
  expect(errors).toEqual([])
})

test('turn dial derives bars from conversations with zero upfront brief fetches, lazy-fetches hovered runs, and jumps lazily', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.addInitScript(() => {
    window.localStorage.setItem('trk-theme', 'dark')
  })

  const runs = [
    { id: '1', prompt: 'first older prompt outside the initial page', reply: 'first older reply' },
    { id: '2', prompt: 'second older prompt outside the initial page', reply: 'second older reply' },
    { id: '3', prompt: 'third older prompt outside the initial page', reply: 'third older reply' },
    { id: '4', prompt: 'latest run prompt clipped off the newest page', reply: 'latest assistant response on page one' },
  ]
  const baseTime = Date.parse('2026-10-31T06:10:00Z')
  const iso = (minutes: number) => new Date(baseTime + minutes * 60_000).toISOString()

  const thread: ApiThread = {
    id: 'thread-lazy-dial', kind: 'native_thread', chat_type: 'thread', chat_id: 'codex-session',
    channel_tentacle_id: 'codex', channel_thread_id: null, title: 'Lazy Run Brief Dial',
    project_id: null, status: 'active', created_at: iso(0), updated_at: iso(20), handoffs: [],
  }
  const conversation: ApiConversation = {
    id: 'conv-lazy', external_id: null, thread_id: thread.id, agent_tentacle_id: 'codex', subagent_id: '',
    parent_conversation_id: null, name: null, status: 'active', permission_mode: null, effort: null, allowed_tools: [],
    runs: runs.map((run, idx) => ({
      id: `run-${run.id}`, kind: 'external', conversation_id: 'conv-lazy', name: null, model_name: 'gpt-6-astra',
      permission_mode: null, cwd: '/work/octomate', parent_run_id: null, parent_tool_call_id: null, started_at: iso(idx * 3),
    })),
  }
  const briefById = new Map<string, ApiAgentRunBrief>(runs.map((run, idx) => [
    `run-${run.id}`,
    {
      run_id: `run-${run.id}`,
      conversation_id: 'conv-lazy',
      uid: `turn-${run.id}-a-msg`,
      prompt: run.prompt,
      reply: run.reply,
      timestamp: iso(idx * 3),
    },
  ]))

  // Fill both panes so the older prompts stay buffered until a jump.
  const page1ModelMessages: ApiModelMessage[] = Array.from({ length: 40 }, (_, i) => ({
    id: `turn-4-b-${String(39 - i).padStart(2, '0')}`,
    run_id: 'run-4',
    kind: 'response',
    timestamp: iso(10),
    thread_messages: [],
    parts: [{ part_kind: 'text', content: `${runs[3].reply} ${39 - i}` }],
  }))
  const page2ModelMessages: ApiModelMessage[] = runs.flatMap((run, idx) => {
    const req: ApiModelMessage = {
      id: `turn-${run.id}-a-req`,
      run_id: `run-${run.id}`,
      kind: 'request',
      timestamp: iso(idx * 3),
      thread_messages: [{
        kind: 'message',
        id: `turn-${run.id}-a-msg`,
        thread_id: thread.id,
        platform_message_id: null,
        reply_id: '',
        happened_at: iso(idx * 3),
        direction: 'inbound',
        actor_kind: 'human',
        agent_tentacle_id: null,
        sender: null,
        segments: [],
        created_at: iso(idx * 3),
        message_text: run.prompt,
      }],
      parts: [{ part_kind: 'user-prompt', content: run.prompt }],
    }
    if (run.id === '4') return [req]
    const resp: ApiModelMessage = {
      id: `turn-${run.id}-b-resp`,
      run_id: `run-${run.id}`,
      kind: 'response',
      timestamp: iso(idx * 3 + 1),
      thread_messages: [],
      parts: [{ part_kind: 'text', content: `${run.reply}\n\n${'Older turn filler text. '.repeat(20)}` }],
    }
    return [req, resp]
  }).reverse()

  const modelFetches: string[] = []
  const briefFetches: string[][] = []
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({ contentType: 'text/css', body: '' }))
  await page.routeWebSocket(/\/api\/live/, () => {})
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const url = new URL(route.request().url())
    const path = url.pathname
    if (path === '/api/auth/me') return route.fulfill({ json: { id: 'owner', username: 'owner', name: 'Owner', nickname: null } })
    if (path === '/api/artifacts/config') return route.fulfill({ json: { path: '/artifacts' } })
    if (path === '/api/projects') return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: '' } })
    if (path === '/api/agents') return route.fulfill({ json: [{
      id: 'codex', icon_url: '/agent-icons/openai.svg', description: '', gateway: true, default_model: 'gpt-6-astra',
      permission_modes: [], default_permission_mode: null, routes: [], driven_sessions: 0, native_sessions: 0,
    }] })
    if (path === '/api/threads') return route.fulfill({ json: { items: [thread], total: 1, has_more: false, next_cursor: '' } })
    if (path.endsWith('/detail')) return route.fulfill({ json: threadDetail(thread, {
      conversations: [conversation], model: pageOf(page1ModelMessages, page1ModelMessages.length + page2ModelMessages.length, 'page-2'),
    }) })
    if (path === `/api/threads/${thread.id}`) return route.fulfill({ json: thread })
    if (path.endsWith(`/${thread.id}/conversations`)) return route.fulfill({ json: [conversation] })
    if (path.endsWith(`/${thread.id}/runs/briefs`)) {
      expect(route.request().method()).toBe('POST')
      expect(url.search).toBe('')
      const { run_ids: requested }: { run_ids: string[] } = route.request().postDataJSON()
      briefFetches.push(requested)
      return route.fulfill({ json: requested.flatMap((id) => (briefById.has(id) ? [briefById.get(id)!] : [])) })
    }
    if (path.endsWith(`/${thread.id}/conversations/messages`)) {
      const cursor = url.searchParams.get('cursor')
      if (url.searchParams.has('id')) {
        expect(url.searchParams.get('id')).toBe('{"gt":"turn-4-b-39"}')
        return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: '' } })
      }
      modelFetches.push(url.search)
      const total = page1ModelMessages.length + page2ModelMessages.length
      if (!cursor) {
        return route.fulfill({ json: { items: page1ModelMessages, total, has_more: true, next_cursor: 'page-2' } })
      }
      return route.fulfill({ json: { items: page2ModelMessages, total, has_more: false, next_cursor: null } })
    }
    if (path.endsWith(`/${thread.id}/messages`)) {
      return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: null } })
    }
    if (path.endsWith(`/${thread.id}/projects`) || path.endsWith(`/${thread.id}/batches`)) return route.fulfill({ json: [] })
    if (path.endsWith(`/${thread.id}/usage`) || path.endsWith('/permissions')) return route.fulfill({ json: {} })
    if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
    if (['/api/system/channels', '/api/agents/routes'].includes(path)) return route.fulfill({ json: [] })
    return route.fulfill({ status: 404, json: { detail: `Unmocked test API: ${path}` } })
  })

  await page.goto(`/threads/${thread.id}`)
  const dial = page.getByRole('navigation', { name: 'Thread turn dial' })
  const ticks = dial.locator('.trk-dial-tick')
  await expect(ticks).toHaveCount(4)

  // No briefs on initial load. The older page is buffered but not mounted.
  const initialReads = ['?cursor=page-2&limit=80']
  await expect.poll(() => modelFetches).toEqual(initialReads)
  expect(briefFetches).toEqual([])
  await expect(page.locator('#pm-turn-1-a-msg')).toHaveCount(0)

  // Moving across three uncached bars within one window batches their briefs.
  await page.clock.install()
  await page.clock.pauseAt(new Date())
  const boxOf = async (index: number) => {
    const box = await ticks.nth(index).boundingBox()
    if (!box) throw new Error(`Missing dial tick ${index}`)
    return { x: box.x + box.width / 2, y: box.y + box.height / 2 }
  }
  const [p1, p2, p3] = await Promise.all([boxOf(1), boxOf(2), boxOf(3)])
  await page.mouse.move(p1.x, p1.y)
  await expect(dial.getByRole('region', { name: 'Channel 02 preview' })).toBeVisible()
  await page.clock.runFor(10)
  await page.mouse.move(p2.x, p2.y)
  await expect(dial.getByRole('region', { name: 'Channel 03 preview' })).toBeVisible()
  await page.clock.runFor(10)
  await page.mouse.move(p3.x, p3.y)
  const tailCard = dial.getByRole('region', { name: 'Channel 04 preview' })
  await expect(tailCard.locator('.trk-dial-skeleton')).toBeVisible()
  expect(briefFetches).toEqual([])
  await page.clock.runFor(10)
  await page.clock.resume()
  await expect(tailCard).toContainText('Latest run prompt clipped off the newest page')
  await expect(tailCard).not.toContainText('gpt-6-astra')
  await expect(tailCard).not.toContainText('Codex')
  expect(briefFetches).toEqual([['run-2', 'run-3', 'run-4']])

  // Revisiting a bar from that batch reuses its individual cached brief.
  await ticks.nth(1).hover()
  await expect(dial.getByRole('region', { name: 'Channel 02 preview' })).toContainText('Second older prompt outside the initial page')
  expect(briefFetches).toHaveLength(1)

  // Hovering an unloaded older bar (CH 01) lazily fetches ONLY run-1 without paging messages.
  await ticks.nth(0).hover()
  const firstCard = dial.getByRole('region', { name: 'Channel 01 preview' })
  await expect(firstCard).toContainText('First older prompt outside the initial page')
  await expect(firstCard).toContainText('first older reply')
  expect(briefFetches).toEqual([['run-2', 'run-3', 'run-4'], ['run-1']])
  expect(modelFetches).toEqual(initialReads)

  // Clicking the older bar consumes the buffer, mounts the bubble, and flashes it.
  await ticks.nth(0).click()
  const firstUserRow = page.locator('#pm-turn-1-a-msg')
  await expect(firstUserRow).toBeVisible()
  await expect(firstUserRow.locator('> .trk-user-bubble')).toHaveCSS('animation-name', 'trkFlash')
  expect(modelFetches).toEqual(initialReads)

  await expect(page.locator('vite-error-overlay')).toHaveCount(0)
  expect(errors).toEqual([])
})

test('long threads fold older runs into grouped dial ticks that lazily fetch only their group briefs on hover', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.addInitScript(() => {
    window.localStorage.setItem('trk-theme', 'dark')
  })

  const total = 36
  const baseTime = Date.parse('2026-12-05T00:05:00Z')
  const iso = (minutes: number) => new Date(baseTime + minutes * 60_000).toISOString()
  const runs = Array.from({ length: total }, (_, idx) => ({
    id: String(idx + 1).padStart(2, '0'),
    prompt: `long thread directive number ${idx + 1}`,
    reply: `reply for directive ${idx + 1}`,
    ts: iso(idx * 3),
  }))

  const thread: ApiThread = {
    id: 'thread-long-grouped', kind: 'native_thread', chat_type: 'thread', chat_id: 'codex-long',
    channel_tentacle_id: 'codex', channel_thread_id: null, title: 'Long Grouped Dial',
    project_id: null, status: 'active', created_at: iso(0), updated_at: iso(total * 3), handoffs: [],
  }
  const conversation: ApiConversation = {
    id: 'conv-long', external_id: null, thread_id: thread.id, agent_tentacle_id: 'codex', subagent_id: '',
    parent_conversation_id: null, name: null, status: 'active', permission_mode: null, effort: null, allowed_tools: [],
    runs: runs.map((run) => ({
      id: `run-${run.id}`, kind: 'external', conversation_id: 'conv-long', name: null, model_name: 'gpt-6-astra',
      permission_mode: null, cwd: '/work/octomate', parent_run_id: null, parent_tool_call_id: null, started_at: run.ts,
    })),
  }
  const briefById = new Map<string, ApiAgentRunBrief>(runs.map((run) => [
    `run-${run.id}`,
    {
      run_id: `run-${run.id}`,
      conversation_id: 'conv-long',
      uid: `run-${run.id}-a-msg`,
      prompt: run.prompt,
      reply: run.reply,
      timestamp: run.ts,
    },
  ]))

  const makePair = (run: (typeof runs)[number]): ApiModelMessage[] => [
    {
      id: `run-${run.id}-a-req`,
      run_id: `run-${run.id}`,
      kind: 'request',
      timestamp: run.ts,
      thread_messages: [{
        kind: 'message', id: `run-${run.id}-a-msg`, thread_id: thread.id, platform_message_id: null, reply_id: '',
        happened_at: run.ts, direction: 'inbound', actor_kind: 'human', agent_tentacle_id: null,
        sender: null, segments: [], created_at: run.ts, message_text: run.prompt,
      }],
      parts: [{ part_kind: 'user-prompt', content: run.prompt }],
    },
    {
      id: `run-${run.id}-b-resp`,
      run_id: `run-${run.id}`,
      kind: 'response',
      timestamp: run.ts,
      thread_messages: [],
      parts: [{ part_kind: 'text', content: `${run.reply}\n\n${'Long thread content filler. '.repeat(10)}` }],
    },
  ]

  const page1 = runs.slice(-4).flatMap(makePair).reverse()
  const page2 = runs.slice(0, -4).flatMap(makePair).reverse()

  const briefFetches: string[][] = []
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({ contentType: 'text/css', body: '' }))
  await page.routeWebSocket(/\/api\/live/, () => {})
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const url = new URL(route.request().url())
    const path = url.pathname
    if (path === '/api/auth/me') return route.fulfill({ json: { id: 'owner', username: 'owner', name: 'Owner', nickname: null } })
    if (path === '/api/artifacts/config') return route.fulfill({ json: { path: '/artifacts' } })
    if (path === '/api/projects') return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: '' } })
    if (path === '/api/agents') return route.fulfill({ json: [{
      id: 'codex', icon_url: '/agent-icons/openai.svg', description: '', gateway: true, default_model: 'gpt-6-astra',
      permission_modes: [], default_permission_mode: null, routes: [], driven_sessions: 0, native_sessions: 0,
    }] })
    if (path === '/api/threads') return route.fulfill({ json: { items: [thread], total: 1, has_more: false, next_cursor: '' } })
    if (path.endsWith('/detail')) return route.fulfill({ json: threadDetail(thread, {
      conversations: [conversation], model: pageOf(page1, total * 2, 'page-2'),
    }) })
    if (path === `/api/threads/${thread.id}`) return route.fulfill({ json: thread })
    if (path.endsWith(`/${thread.id}/conversations`)) return route.fulfill({ json: [conversation] })
    if (path.endsWith(`/${thread.id}/runs/briefs`)) {
      expect(route.request().method()).toBe('POST')
      expect(url.search).toBe('')
      const { run_ids: requested }: { run_ids: string[] } = route.request().postDataJSON()
      briefFetches.push(requested)
      return route.fulfill({ json: requested.flatMap((id) => (briefById.has(id) ? [briefById.get(id)!] : [])) })
    }
    if (path.endsWith(`/${thread.id}/conversations/messages`)) {
      if (!url.searchParams.get('cursor')) {
        return route.fulfill({ json: { items: page1, total: total * 2, has_more: true, next_cursor: 'page-2' } })
      }
      return route.fulfill({ json: { items: page2, total: total * 2, has_more: false, next_cursor: null } })
    }
    if (path.endsWith(`/${thread.id}/messages`)) {
      return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: null } })
    }
    if (path.endsWith(`/${thread.id}/projects`) || path.endsWith(`/${thread.id}/batches`)) return route.fulfill({ json: [] })
    if (path.endsWith(`/${thread.id}/usage`) || path.endsWith('/permissions')) return route.fulfill({ json: {} })
    if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
    if (['/api/system/channels', '/api/agents/routes'].includes(path)) return route.fulfill({ json: [] })
    return route.fulfill({ status: 404, json: { detail: `Unmocked test API: ${path}` } })
  })

  await page.goto(`/threads/${thread.id}`)
  const dial = page.getByRole('navigation', { name: 'Thread turn dial' })
  const ticks = dial.locator('.trk-dial-tick')
  // 36 runs fold into 1 group of 18 + 18 unpacked recent runs = 19 ticks, with 0 brief fetches upfront.
  await expect(ticks).toHaveCount(19)
  await expect(ticks.first()).toHaveAttribute('data-group', 'true')
  expect(briefFetches).toEqual([])
  await expect(page.locator('#pm-run-03-a-msg')).toHaveCount(0)

  // Hovering the group tick shows row skeletons during dwell/load, then fetches ONLY its 18 run_ids.
  await ticks.first().hover()
  const groupCard = dial.locator('.trk-dial-card-group')
  await expect(groupCard).toBeVisible()
  await expect(groupCard).toContainText('18 runs')
  await expect(groupCard.locator('.trk-dial-group-skeleton').first()).toBeVisible()
  const rows = groupCard.locator('.trk-dial-group-row')
  await expect(rows).toHaveCount(18)
  await expect(rows.nth(2)).toContainText('long thread directive number 3')
  await expect(groupCard.locator('.trk-dial-group-skeleton')).toHaveCount(0)
  expect(briefFetches).toHaveLength(1)
  expect(briefFetches[0]).toHaveLength(18)

  // Bookmarking a run inside the cluster marks the cluster tick as bookmarked.
  await rows.nth(2).hover()
  await rows.nth(2).getByRole('button', { name: 'Bookmark turn', exact: true }).click()
  await expect(ticks.first()).toHaveAttribute('data-bookmarked', 'true')

  // Clicking run #3 inside the cluster lazily loads page 2, mounts the bubble, and flashes it.
  await rows.nth(2).locator('.trk-dial-group-hit').click()
  const targetRow = page.locator('#pm-run-03-a-msg')
  await expect(targetRow).toBeVisible()
  await expect(targetRow.locator('> .trk-user-bubble')).toHaveCSS('animation-name', 'trkFlash')

  await expect(page.locator('vite-error-overlay')).toHaveCount(0)
  expect(errors).toEqual([])
})
