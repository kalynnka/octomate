import assert from 'node:assert/strict'
import { after, before, test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { createServer, type ViteDevServer } from 'vite'
import type { TlRun } from '../src/features/timeline/model.ts'
import type { ApiConversation } from '../src/lib/api/events.ts'
import type { SessionInfo } from '../src/lib/api/types.ts'

let server: ViteDevServer
let projectTimelineRuns: typeof import('../src/features/timeline/model.ts').projectTimelineRuns
let groupDialRuns: typeof import('../src/features/timeline/model.ts').groupDialRuns

const codexSession: SessionInfo = {
  n: 'S1',
  id: 'SES-0001',
  conversationId: 'conv-1',
  route: 'codex · gpt-6-astra',
  agent: 'codex',
  model: 'gpt-6-astra',
  effort: null,
  mode: null,
  kind: 'ingest',
  t: '10:00',
  reason: '12 runs tailed',
  status: 'ingested',
  tone: 'teal',
}

const claudeSession: SessionInfo = {
  n: 'S2',
  id: 'SES-0002',
  conversationId: 'conv-2',
  route: 'claude · sonnet',
  agent: 'claude',
  model: 'sonnet',
  effort: null,
  mode: null,
  kind: 'summon',
  t: '10:05',
  reason: 'summoned for review',
  status: 'active',
  tone: 'gold',
}

before(async () => {
  server = await createServer({
    root: fileURLToPath(new URL('..', import.meta.url)),
    logLevel: 'silent',
    server: { middlewareMode: true, ws: false },
    appType: 'custom',
  })
  const mod = (await server.ssrLoadModule('/src/features/timeline/model.ts')) as typeof import('../src/features/timeline/model.ts')
  projectTimelineRuns = mod.projectTimelineRuns
  groupDialRuns = mod.groupDialRuns
})

after(async () => {
  await server?.close()
})

test('projectTimelineRuns never falls back to route or model names for headless runs', () => {
  const runsBySession: TlRun[][] = [[
    {
      events: [
        { k: 'tool', title: 'bash', sub: 'pytest', t: '', uid: 't1', tgt: 'pm-t1' },
        { k: 'msg', title: 'codex', sub: 'Fixed the migration script.', t: '10:05', uid: 'm1', tgt: 'pm-m1' },
      ],
    },
  ]]
  const runs = projectTimelineRuns({
    runsBySession,
    sessions: [codexSession],
    route: codexSession.route,
    running: false,
  })
  assert.equal(runs.length, 1)
  assert.equal(runs[0].prompt, 'Fixed the migration script.')
  assert.ok(!runs[0].prompt.includes('gpt-6-astra'))
  assert.ok(!runs[0].prompt.includes('codex'))
})

test('projectTimelineRuns derives whole-thread bars from conversations without reading messages', () => {
  const conversations: ApiConversation[] = [
    {
      id: 'conv-1', external_id: null, thread_id: 'th-1', agent_tentacle_id: 'codex', subagent_id: '',
      parent_conversation_id: null, name: null, status: 'active', permission_mode: null, effort: null, allowed_tools: [],
      runs: [
        { id: 'run-1', kind: 'external', conversation_id: 'conv-1', name: null, model_name: 'gpt-6-astra', permission_mode: null, cwd: null, parent_run_id: null, parent_tool_call_id: null, started_at: '2026-10-31T06:00:00Z' },
        { id: 'run-2', kind: 'external', conversation_id: 'conv-1', name: null, model_name: 'gpt-6-astra', permission_mode: null, cwd: null, parent_run_id: null, parent_tool_call_id: null, started_at: '2026-10-31T06:02:00Z' },
      ],
    },
    {
      id: 'conv-2', external_id: null, thread_id: 'th-1', agent_tentacle_id: 'claude', subagent_id: '',
      parent_conversation_id: null, name: null, status: 'active', permission_mode: null, effort: null, allowed_tools: [],
      runs: [
        { id: 'run-3', kind: 'octomate', conversation_id: 'conv-2', name: null, model_name: 'sonnet', permission_mode: null, cwd: null, parent_run_id: null, parent_tool_call_id: null, started_at: '2026-10-31T06:05:00Z' },
      ],
    },
  ]
  const runsBySession: TlRun[][] = [
    [],
    [
      {
        head: { k: 'turn', title: 'codex', chip: 'brief', sub: 'findings so far', t: '10:05', uid: 'handoff-1', tgt: 'pm-handoff-1' },
        events: [],
      },
      {
        head: { k: 'turn', title: 'operator', sub: 'brand new live prompt', t: '10:07', uid: 'v1', tgt: 'pm-v1' },
        events: [],
      },
    ],
  ]

  const runs = projectTimelineRuns({
    runsBySession,
    sessions: [codexSession, claudeSession],
    route: claudeSession.route,
    running: true,
    conversations,
    liveUids: new Set(['v1']),
  })
  assert.deepEqual(
    runs.map((run) => ({
      id: run.id,
      uid: run.uid,
      conversationId: run.conversationId,
      sessionNumber: run.sessionNumber,
      briefLoaded: run.briefLoaded,
      prompt: run.prompt,
      reply: run.reply,
      live: run.live,
    })),
    [
      { id: 'run-1', uid: '', conversationId: 'conv-1', sessionNumber: 'S1', briefLoaded: false, prompt: '', reply: '', live: false },
      { id: 'run-2', uid: '', conversationId: 'conv-1', sessionNumber: 'S1', briefLoaded: false, prompt: '', reply: '', live: false },
      { id: 'run-3', uid: '', conversationId: 'conv-2', sessionNumber: 'S2', briefLoaded: false, prompt: '', reply: '', live: false },
      { id: 'v1', uid: 'v1', conversationId: 'conv-2', sessionNumber: 'S2', briefLoaded: true, prompt: 'brand new live prompt', reply: 'transmitting…', live: true },
    ],
  )
})

test('groupDialRuns keeps short threads unpacked and folds long threads into <= 28 stations', () => {
  const makeRuns = (count: number) =>
    Array.from({ length: count }, (_, idx) => ({
      index: idx + 1,
      id: `run-${idx + 1}`,
      uid: `msg-${idx + 1}`,
      tgt: `pm-msg-${idx + 1}`,
      conversationId: 'conv-1',
      runId: `run-${idx + 1}`,
      briefLoaded: true,
      prompt: `prompt ${idx + 1}`,
      sender: 'operator',
      reply: `reply ${idx + 1}`,
      t: `10:${String(idx % 60).padStart(2, '0')}`,
      timestamp: new Date(Date.parse('2026-12-05T00:05:00Z') + idx * 60_000).toISOString(),
      route: codexSession.route,
      sessionNumber: 'S1',
      toolCount: 0,
      eventCount: 1,
      live: false,
      attention: false,
    }))

  const shortStations = groupDialRuns(makeRuns(28))
  assert.equal(shortStations.length, 28)
  assert.ok(shortStations.every((station) => station.kind === 'run'))

  const mediumStations = groupDialRuns(makeRuns(36))
  assert.equal(mediumStations.length, 19)
  assert.equal(mediumStations[0].kind, 'group')
  if (mediumStations[0].kind === 'group') {
    assert.equal(mediumStations[0].runs.length, 18)
  }
  assert.ok(mediumStations.slice(1).every((station) => station.kind === 'run'))

  const hugeRuns = makeRuns(287)
  const hugeStations = groupDialRuns(hugeRuns)
  assert.equal(hugeStations.length, 28)
  const flattened = hugeStations.flatMap((station) => (station.kind === 'run' ? [station.run.id] : station.runs.map((run) => run.id)))
  assert.deepEqual(flattened, hugeRuns.map((run) => run.id))
  assert.equal(hugeStations.filter((station) => station.kind === 'group').length, 10)
  assert.equal(hugeStations.filter((station) => station.kind === 'run').length, 18)
})
