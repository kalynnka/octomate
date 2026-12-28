import { threadDetail } from './threadDetail'
import { test, expect, type WebSocketRoute } from '@playwright/test'
import type { ApiConversation, ApiThread, WireEvent } from '../../src/lib/api/events'

const timestamp = '2026-10-17T08:00:00Z'
const thread: ApiThread = {
  id: 'thread-a', kind: 'thread', chat_type: 'thread', chat_id: 'owner',
  channel_tentacle_id: 'trunkline', channel_thread_id: 'thread-key', title: 'Interruptible conversation',
  project_id: null, status: 'active', created_at: timestamp, updated_at: timestamp, handoffs: [],
}
const conversation: ApiConversation = {
  id: 'conversation', external_id: null, thread_id: thread.id, agent_tentacle_id: 'codex', subagent_id: '',
  parent_conversation_id: null, name: null, status: 'active', permission_mode: null, effort: null,
  allowed_tools: [], runs: [],
}

for (const width of [1280, 390]) {
  for (const rejected of [false, true]) {
    test(`interrupt waits for completion and preserves drafts at ${width}${rejected ? ' after a rejected request' : ''}`, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 })
      await page.emulateMedia({ reducedMotion: 'reduce' })
      const errors: string[] = []
      page.on('pageerror', error => errors.push(error.message))
      page.on('console', message => {
        if (message.type() === 'error' && !(rejected && message.text().includes('409'))) errors.push(message.text())
      })
      await page.route('https://fonts.googleapis.com/**', route => route.fulfill({ contentType: 'text/css', body: '' }))
      let stream: WebSocketRoute | undefined
      let interrupts = 0
      let directives = 0
      let accept!: () => void
      const accepted = new Promise<void>(resolve => { accept = resolve })
      const send = (event: WireEvent) => stream!.send(JSON.stringify(event))
      await page.routeWebSocket(/\/api\/live/, socket => { stream = socket })
      await page.route(url => url.pathname.startsWith('/api/'), async route => {
        const path = new URL(route.request().url()).pathname
        if (path === '/api/threads/thread-a/interrupt') {
          expect(route.request().method()).toBe('POST')
          expect(route.request().headers()['x-octomate-request']).toBe('1')
          interrupts++
          if (rejected && interrupts === 1) return route.fulfill({ status: 409, json: { detail: 'Interruption refused' } })
          await accepted
          return route.fulfill({ status: 202 })
        }
        if (route.request().method() === 'POST' && path.endsWith('/thread-key/messages')) {
          directives++
          send({ event_kind: 'reflex_awake' })
          send({ event_kind: 'run_started', address: {
            channel_tentacle_id: 'trunkline', chat_type: 'thread', chat_id: 'owner',
            user_id: 'owner', channel_thread_id: 'thread-key', shared: false,
          } })
          return route.fulfill({ status: 202 })
        }
        if (path === '/api/auth/me') return route.fulfill({ json: { id: 'owner', username: 'owner', name: 'Owner', nickname: null } })
        if (path === '/api/system/profile/preferences') return route.fulfill({ json: {} })
        if (path === '/api/files/limits') return route.fulfill({ json: { max_files_per_message: 16, max_file_size: 100_000_000 } })
        if (path === '/api/artifacts/config') return route.fulfill({ json: { path: '/artifacts' } })
        if (path === '/api/threads') return route.fulfill({ json: { items: [thread], total: 1, has_more: false, next_cursor: '' } })
        if (path.endsWith('/detail')) return route.fulfill({ json: threadDetail(thread, { conversations: [conversation] }) })
        if (path === '/api/threads/thread-a') return route.fulfill({ json: thread })
        if (path === '/api/threads/thread-a/conversations') return route.fulfill({ json: [conversation] })
        if (path.endsWith('/messages') || path === '/api/projects') return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: null } })
        if (path.endsWith('/projects')) return route.fulfill({ json: [] })
        if (path.endsWith('/usage') || path === '/api/agents/permissions') return route.fulfill({ json: {} })
        if (path.endsWith('/operations')) return route.fulfill({ json: {
          source: null, barred: {}, teleport: { destinations: [], routes: {}, here: null, reason: 'No destinations' },
          summon: { destinations: [], routes: {}, here: null, reason: 'No agents' },
        } })
        if (path === '/api/system/health') return route.fulfill({ json: { ok: true } })
        if (['/api/system/channels', '/api/agents/routes', '/api/agents',
          '/api/threads/thread-a/batches'].includes(path)) return route.fulfill({ json: [] })
        return route.fulfill({ status: 404, json: { detail: 'Unmocked test API' } })
      })
      await page.goto('/threads/thread-a')
      await expect(page).toHaveTitle('Octomate')
      await expect(page).toHaveURL(/\/threads\/thread-a$/)
      const composer = page.getByRole('textbox', { name: 'Directive', exact: true })
      await composer.fill('Start working')
      await composer.press('Enter')
      const starting = page.getByRole('button', { name: 'Waiting for agent', exact: true })
      await expect(starting).toBeDisabled()
      await expect(starting).toHaveText('Send ↵')
      await composer.fill('Keep this draft for later')
      await composer.press('Enter')
      await expect(starting).toBeDisabled()
      expect(interrupts).toBe(0)
      expect(directives).toBe(1)
      await expect(composer).toHaveValue('Keep this draft for later\n')
      await composer.fill('Keep this draft for later')
      if (!rejected) {
        send({ event_kind: 'run_error', message: 'Harness startup failed', trace_id: 'startup-failure' })
        send({ event_kind: 'run_ended', outcome: 'failed' })
        send({ event_kind: 'reflex_asleep', outcome: 'failed' })
        await expect(page.getByRole('button', { name: 'Send ↵', exact: true })).toBeEnabled()
        await expect(composer).toHaveValue('Keep this draft for later')
        await composer.press('Enter')
        await expect(starting).toBeDisabled()
        expect(directives).toBe(2)
        await composer.fill('Keep this draft for later')
      }
      if (!rejected) await page.screenshot({ animations: 'disabled', path: `/private/tmp/trunkline-interrupt-starting-${width}.png` })
      send({ event_kind: 'run_ready' })
      const stop = page.getByRole('button', { name: 'Interrupt run', exact: true })
      await expect(stop).toBeEnabled()
      if (!rejected) await page.screenshot({ animations: 'disabled', path: `/private/tmp/trunkline-interrupt-ready-${width}.png` })
      await stop.click()
      if (rejected) {
        await expect(page.getByText('could not interrupt the run — Interruption refused')).toBeVisible()
        await expect(stop).toBeEnabled()
        await stop.click()
      }
      const stopping = page.getByRole('button', { name: 'Interrupt requested', exact: true })
      await expect(stopping).toBeDisabled()
      await expect(stopping).toHaveText('Stop')
      await expect(composer).toHaveValue('Keep this draft for later')
      if (!rejected) await page.screenshot({ animations: 'disabled', path: `/private/tmp/trunkline-interrupt-pending-${width}.png` })
      expect(interrupts).toBe(rejected ? 2 : 1)
      const response = page.waitForResponse(response => response.url().endsWith('/thread-a/interrupt') && response.status() === 202)
      accept()
      await response
      await expect(stopping).toBeDisabled()
      await expect(page.getByRole('button', { name: 'Send ↵', exact: true })).toHaveCount(0)
      send({ event_kind: 'run_ended', outcome: 'cancelled' })
      send({ event_kind: 'reflex_asleep', outcome: 'cancelled' })
      await expect(page.getByRole('button', { name: 'Send ↵', exact: true })).toBeEnabled()
      await expect(composer).toHaveValue('Keep this draft for later')
      await expect(stopping).toHaveCount(0)
      await expect(page.locator('#trk-chatlog').getByText('run cancelled', { exact: true })).toHaveCount(1)
      await expect(page.getByText('the run settled without a result', { exact: true })).toHaveCount(0)
      if (!rejected) await page.screenshot({ animations: 'disabled', path: `/private/tmp/trunkline-interrupt-cancelled-${width}.png` })
      await page.getByRole('button', { name: 'Timeline panel', exact: true }).click()
      const cancelled = page.locator('#trk-timeline').getByRole('button', { name: 'cancel run cancelled', exact: true })
      await expect(cancelled).toBeVisible()
      await expect(cancelled).not.toContainText('end of turn')
      if (!rejected) await page.locator('#trk-timeline').screenshot({ animations: 'disabled', path: `/private/tmp/trunkline-timeline-cancel-${width}.png` })
      await cancelled.click()
      await expect(page.locator('#trk-chatlog').getByText('run cancelled', { exact: true })).toBeInViewport()
      await expect(page.locator('vite-error-overlay')).toHaveCount(0)
      expect(errors).toEqual([])
    })
  }
}
