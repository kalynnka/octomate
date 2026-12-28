import { pageOf, threadDetail } from './threadDetail'
import { test, expect, type WebSocketRoute } from '@playwright/test'
import type { ApiModelMessage, ApiThread, ApiThreadMessage } from '../../src/lib/api/events'

const timestamp = '2026-10-31T01:00:00Z'
const thread: ApiThread = {
  id: 'thread-a', kind: 'thread', chat_type: 'thread', chat_id: 'owner',
  channel_tentacle_id: 'trunkline', channel_thread_id: 'thread-key', title: 'Late diagram layout',
  project_id: null, status: 'active', created_at: timestamp, updated_at: timestamp, handoffs: [],
}
const messages: ApiThreadMessage[] = Array.from({ length: 40 }, (_, index) => ({
  kind: 'message', id: `history-${String(index).padStart(2, '0')}`, thread_id: thread.id, platform_message_id: null,
  reply_id: '', happened_at: timestamp, direction: 'inbound', actor_kind: 'human',
  agent_tentacle_id: null, sender: null, segments: [], created_at: timestamp,
  message_text: `Earlier message ${index}. ${'This message stays in the conversation. '.repeat(6)}`,
}))
const response: ApiModelMessage = {
  id: 'reply', run_id: 'run', kind: 'response', timestamp, thread_messages: [],
  parts: [{ part_kind: 'text', content: 'A diagram that renders after history loads.\n\n```mermaid\nflowchart TD\nStart --> Read --> Think --> Build --> Test --> Finish\n```\n\nEnd of latest answer.' }],
}

for (const width of [1280, 390]) {
  for (const mode of ['latest', 'history', 'approval', 'fold', 'fold-offset', 'expand', 'expand-fit', 'expand-bottom', 'expand-group'] as const) {
    const readingHistory = mode === 'history'
    const expanding = mode.startsWith('expand')
    const folding = mode.startsWith('fold')
    const grouped = mode === 'expand-group'
    const nearBottom = mode === 'expand-bottom' || grouped
    const scenario = mode === 'approval' ? 'approval follows the resumed reply until the reader scrolls'
      : `${expanding || folding ? mode : readingHistory ? 'keeps the reader in history' : 'follows the latest answer'} after delayed layout`
    test(`${scenario} at ${width}px`, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 })
      if (mode === 'expand-bottom' || (folding && width === 390)) await page.emulateMedia({ reducedMotion: 'reduce' })
      await page.route('https://fonts.googleapis.com/**', route => route.fulfill({ contentType: 'text/css', body: '' }))
      const current: ApiModelMessage = expanding ? { ...response, parts: [
        ...(grouped ? [{ part_kind: 'thinking' as const, content: 'Checking the output before continuing.' }] : []),
        { part_kind: 'builtin-tool-call', tool_name: 'anchor_read', tool_call_id: 'anchor-read', args: { path: 'output.log' } },
        { part_kind: 'builtin-tool-return', tool_name: 'anchor_read', tool_call_id: 'anchor-read', content: 'Output line.\n'.repeat(mode === 'expand' ? 80 : 4) },
        ...response.parts,
      ] } : response
      let renderDiagrams!: () => void
      const diagramsReady = new Promise<void>(resolve => { renderDiagrams = resolve })
      await page.route(url => url.pathname.includes('/pele'), async route => {
        await diagramsReady
        await route.continue()
      })
      let stream: WebSocketRoute
      await page.routeWebSocket(/\/api\/live/, socket => {
        if (new URL(socket.url()).searchParams.has('thread_id')) stream = socket
      })
      // Every API read stays in the fixture, away from the developer's backend.
      await page.route(url => url.pathname.startsWith('/api/'), async route => {
        const path = new URL(route.request().url()).pathname
        const batches = mode === 'approval' ? [{
          id: 'batch', status: 'pending', questions: [], approvals: [{ id: 'action', kind: 'approval', status: 'pending',
            args: { tool_name: 'teleport', title: 'Assign project', description: 'Attach the project to this thread.' } }],
        }] : []
        if (path.endsWith('/thread-a/batches')) return route.fulfill({ json: batches })
        if (path.endsWith('/batches/batch/resolve')) return route.fulfill({ status: 202 })
        if (path === '/api/projects') return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: '' } })
        if (path === '/api/auth/me') return route.fulfill({ json: { id: 'owner', username: 'owner', name: 'Owner', nickname: null } })
        if (path === '/api/artifacts/config') return route.fulfill({ json: { path: '/artifacts' } })
        if (path === '/api/threads') return route.fulfill({ json: { items: [thread], total: 1, has_more: false, next_cursor: '' } })
        if (path === '/api/threads/thread-a') return route.fulfill({ json: thread })
        if (path.endsWith('/thread-a/conversations/messages')) return route.fulfill({ json: { items: [current], total: 1, has_more: false, next_cursor: null } })
        if (path.endsWith('/thread-a/messages') || path.endsWith('/detail')) {
          const history = expanding && !nearBottom ? messages.slice(-1) : messages
          if (path.endsWith('/detail')) return route.fulfill({ json: threadDetail(thread, { batches, model: pageOf([current]), unbound: pageOf([...history].reverse()) }) })
          return route.fulfill({ json: { items: [...history].reverse(), total: history.length, has_more: false, next_cursor: null } })
        }
        if (path.endsWith('/thread-a/projects')) return route.fulfill({ json: [] })
        if (path.endsWith('/thread-a/usage')) return route.fulfill({ json: {} })
        if (path === '/api/system/health') return route.fulfill({ json: { ok: true } })
        if (path === '/api/agents/permissions') return route.fulfill({ json: {} })
        if (['/api/system/channels', '/api/agents/routes', '/api/agents',
          '/api/threads/thread-a/conversations'].includes(path)) return route.fulfill({ json: [] })
        return route.fulfill({ status: 404, json: { detail: 'Unmocked test API' } })
      })
      const errors: string[] = []
      page.on('pageerror', error => errors.push(error.message))
      await page.goto('/threads/thread-a', { waitUntil: 'domcontentloaded' })
      await expect(page).toHaveTitle('Octomate')
      const log = page.locator('#trk-chatlog')
      await expect.poll(() => log.evaluate(el => {
        const bounds = el.getBoundingClientRect()
        return (document.querySelector('.trk-composer-frame')!.getBoundingClientRect().top - bounds.bottom) / (bounds.height / el.clientHeight)
      })).toBeCloseTo(0, 0)
      await expect(log.getByText('End of latest answer.', { exact: true })).toBeVisible()
      await page.evaluate(async () => { await document.fonts.ready })
      await expect.poll(() => log.evaluate(el => el.scrollHeight - el.scrollTop - el.clientHeight)).toBeLessThan(2)
      await expect(log.locator('svg.pele')).toHaveCount(0)
      const height = await log.evaluate(el => el.scrollHeight)
      if (folding) {
        const add = (lines: number) => page.evaluate(async lines => {
          const path = '/src/state/console.ts'
          const { useConsole } = await import(path)
          const row = lines === 0
            ? { kind: 'approval', uid: 'request', batchId: 'batch', actionId: 'permission', state: 'waiting', title: 'Permission required',
                tool: 'list_directory', desc: 'Inspect the workspace.', args: { path: '.', recursive: false } }
            : { kind: 'agent', uid: 'reply-' + lines, label: 'Octomate', blocks: [{ type: 'p', text: 'Next message.\n\n'.repeat(lines) }] }
          useConsole.setState({ live: [...useConsole.getState().live, row] })
        }, lines)
        const settle = () => log.evaluate(async el => {
          await new Promise(requestAnimationFrame)
          await Promise.allSettled(el.getAnimations({ subtree: true }).filter(a => a.effect?.getComputedTiming().iterations !== Infinity).map(a => a.finished))
          await new Promise(requestAnimationFrame)
        })
        const answer = log.getByText('End of latest answer.', { exact: true })
        await add(0)
        const card = log.locator('#pm-request')
        await expect(card).toBeVisible()
        await settle()
        if (mode === 'fold-offset') {
          await log.evaluate(el => { el.scrollTop -= 48 })
          await settle()
        }
        const before = (await answer.boundingBox())!.y
        const movement = answer.evaluate(el => new Promise<number>(resolve => {
          const start = performance.now()
          const top = el.getBoundingClientRect().top
          let drift = 0
          const sample = () => {
            drift = Math.max(drift, Math.abs(el.getBoundingClientRect().top - top))
            if (performance.now() - start < 500) requestAnimationFrame(sample)
            else resolve(drift)
          }
          requestAnimationFrame(sample)
        }))
        await card.getByText('Approve', { exact: true }).click()
        await expect(card.getByRole('button')).toContainText('approved')
        expect(await movement).toBeLessThan(2)
        await add(1)
        await settle()
        expect(Math.abs((await answer.boundingBox())!.y - before)).toBeLessThan(2)
        await add(12)
        await settle()
        expect((await answer.boundingBox())!.y).toBeLessThan(before - 50)
        expect(await log.evaluate(el => el.scrollHeight - el.clientHeight - el.scrollTop)).toBeLessThan(2)
        renderDiagrams()
        expect(errors).toEqual([])
        return
      }
      if (mode === 'approval') {
        const resolved = page.waitForResponse(response => response.url().endsWith('/batches/batch/resolve'))
        await log.getByText('Approve', { exact: true }).click()
        await resolved
        await expect(log.locator('.trk-request[data-state=approved]')).toBeVisible()
        const collapsed = await log.evaluate(el => el.scrollTop)
        stream!.send(JSON.stringify({ event_kind: 'part_start', index: 0,
          part: { part_kind: 'text', content: 'Continuing work. '.repeat(200) + 'Project ready.' } }))
        await expect(log.getByText(/Project ready\./)).toBeVisible()
        const gap = () => log.evaluate(el => el.scrollHeight - el.scrollTop - el.clientHeight)
        await expect.poll(gap).toBeLessThan(2)
        // Reproduce a delayed scroll restoration after the resumed reply has grown.
        await log.evaluate((el, top) => { el.scrollTop = top }, collapsed)
        await expect.poll(gap).toBeLessThan(2)
        await log.hover()
        await page.mouse.wheel(0, -480)
        await expect.poll(gap).toBeGreaterThan(120)
        renderDiagrams()
        await expect(log.locator('svg.pele')).toBeVisible()
        expect(await gap()).toBeGreaterThan(120)
        const jump = page.getByRole('button', { name: 'Jump to latest message' })
        await expect(jump).toBeVisible()
        const idleColor = await jump.evaluate(el => getComputedStyle(el).color)
        stream!.send(JSON.stringify({ event_kind: 'part_delta', index: 0, delta: { part_delta_kind: 'text', content_delta: ' New reply.'.repeat(60) + ' More news.' } }))
        await expect(log).toContainText('New reply.')
        await expect(jump).toHaveCSS('color', idleColor)
        await jump.click()
        await expect(log.getByText(/More news\./)).toBeVisible()
        await expect.poll(gap).toBeLessThan(2)
        await expect(jump).toBeHidden()
        expect(errors).toEqual([])
        return
      }
      if (expanding) {
        await expect(log.locator('details.trk-trace-group')).toHaveCount(grouped ? 1 : 0)
        await page.evaluate(async () => {
          await Promise.allSettled(document.getAnimations().filter(animation => animation.effect?.getComputedTiming().iterations !== Infinity).map(animation => animation.finished))
        })
        const button = log.locator(grouped ? '.trk-trace-summary' : '.trk-tool-toggle')
        if (nearBottom) await button.evaluate(el => {
          const log = document.getElementById('trk-chatlog')!
          const viewport = log.getBoundingClientRect()
          log.scrollTop += (el.getBoundingClientRect().top - viewport.bottom + 50) / (viewport.height / log.clientHeight)
        })
        await expect(button).toBeInViewport()
        const answer = log.getByText('End of latest answer.', { exact: true })
        const answerBefore = (await answer.boundingBox())!.y
        if (!nearBottom) expect(await log.evaluate(el => el.scrollHeight <= el.clientHeight)).toBe(true)
        const column = log.locator('.trk-ledger-col')
        const panelBefore = (await log.boundingBox())!
        const columnBefore = (await column.boundingBox())!
        await log.screenshot({ animations: 'disabled', path: `/private/tmp/trunkline-tool-reading-${width}-${mode}-folded.png` })
        const positions = button.evaluate(el => new Promise<{ before: number; samples: number[] }>(resolve => {
          el.addEventListener('pointerdown', () => {
            const before = el.getBoundingClientRect().top
            const samples: number[] = []
            const start = performance.now()
            const sample = () => {
              samples.push(el.getBoundingClientRect().top)
              if (performance.now() - start < 700) requestAnimationFrame(sample)
              else resolve({ before, samples })
            }
            requestAnimationFrame(sample)
          }, { once: true })
        }))
        await button.click()
        if (grouped) await expect(log.locator('details.trk-trace-group')).toHaveAttribute('open')
        else await expect(button).toHaveAttribute('aria-expanded', 'true')
        const { before, samples } = await positions
        const offTail = () => log.evaluate(el => el.scrollHeight - el.scrollTop - el.clientHeight)
        const scrolled = await log.evaluate(el => el.scrollTop > 0)
        if (mode === 'expand-fit') {
          // Opening a card is not scrolling away: the tail stays pinned, the header just clicked
          // never leaves the view, and it does not move at all while everything still fits.
          expect(Math.min(...samples)).toBeGreaterThanOrEqual((await log.boundingBox())!.y)
          if (!scrolled) expect(Math.max(...samples.map(top => Math.abs(top - before)))).toBeLessThan(2)
          await expect.poll(offTail).toBeLessThan(2)
        } else await expect.poll(() => button.evaluate((el, mode) => {
          const log = document.getElementById('trk-chatlog')!
          const viewport = log.getBoundingClientRect()
          const card = el.closest('.trk-trace-row, details.trk-trace-group')!.getBoundingClientRect()
          const margin = 8 * viewport.height / log.clientHeight
          return Math.abs(mode === 'expand' ? card.top - viewport.top - margin : card.bottom - viewport.bottom + margin)
        }, mode)).toBeLessThan(2)
        const columnAfter = (await column.boundingBox())!
        const panelAfter = (await log.boundingBox())!
        expect(columnAfter.x - panelAfter.x).toBeCloseTo(columnBefore.x - panelBefore.x, 0)
        expect(panelAfter.x + panelAfter.width - columnAfter.x - columnAfter.width)
          .toBeCloseTo(panelBefore.x + panelBefore.width - columnBefore.x - columnBefore.width, 0)
        if (!nearBottom && !scrolled) expect((await answer.boundingBox())!.y).toBeGreaterThan(answerBefore + 50)
        await log.screenshot({ animations: 'disabled', path: `/private/tmp/trunkline-tool-reading-${width}-${mode}-expanded.png` })
        const top = await log.evaluate(el => el.scrollTop)
        renderDiagrams()
        await expect(log.locator('svg.pele')).toBeVisible()
        // A reader still on the tail follows the late layout; one holding a card stays put.
        if (mode === 'expand-fit') await expect.poll(offTail).toBeLessThan(2)
        else expect(Math.abs(await log.evaluate(el => el.scrollTop) - top)).toBeLessThan(2)
        if (mode !== 'expand-fit') {
          await log.evaluate(el => new Promise<void>(resolve => {
            el.addEventListener('scroll', () => requestAnimationFrame(() => resolve()), { once: true })
            el.scrollTop = el.scrollHeight
          }))
          await expect.poll(() => log.evaluate(el => el.scrollHeight - el.scrollTop - el.clientHeight)).toBeLessThan(2)
          await page.setViewportSize({ width, height: 700 })
          await expect.poll(() => log.evaluate(el => el.scrollHeight - el.scrollTop - el.clientHeight)).toBeLessThan(2)
        }
        await expect(page.locator('vite-error-overlay')).toHaveCount(0)
        expect(errors).toEqual([])
        return
      }
      if (readingHistory) {
        const drift = await log.evaluate(async el => {
          // A streaming reply grows in the same frame as the first upward scroll.
          el.scrollTop -= 500
          const top = el.scrollTop
          el.querySelector<HTMLElement>('.trk-ledger-col')!.style.paddingBottom = '60px'
          for (let frame = 0; frame < 4; frame++) await new Promise(requestAnimationFrame)
          return el.scrollTop - top
        })
        expect(Math.abs(drift)).toBeLessThan(2)
        await expect.poll(() => log.evaluate(el => el.scrollHeight - el.scrollTop - el.clientHeight)).toBeGreaterThan(450)
      }
      const top = await log.evaluate(el => new Promise<number>(resolve => requestAnimationFrame(() => resolve(el.scrollTop))))
      renderDiagrams()
      await expect(log.locator('svg.pele')).toBeVisible()
      await expect.poll(() => log.evaluate(el => el.scrollHeight)).toBeGreaterThan(height + 100)
      if (readingHistory) {
        expect(await log.evaluate(el => el.scrollTop)).toBeCloseTo(top, 0)
      } else {
        await expect.poll(() => log.evaluate(el => el.scrollHeight - el.scrollTop - el.clientHeight)).toBeLessThan(2)
        await expect(log.getByText('End of latest answer.', { exact: true })).toBeInViewport()
        await log.getByText('End of latest answer.', { exact: true }).hover()
        const copy = log.getByRole('button', { name: 'Copy message', exact: true }).last()
        await copy.hover()
        await page.mouse.wheel(0, 1000)
        await expect.poll(() => log.evaluate(el => el.scrollHeight - el.scrollTop - el.clientHeight)).toBeLessThan(2)
        await expect(copy).toBeInViewport({ ratio: 1 })
        const tailGap = await copy.evaluate(el => {
          const log = document.getElementById('trk-chatlog')!
          const bounds = log.getBoundingClientRect()
          return (bounds.bottom - el.getBoundingClientRect().bottom) / (bounds.height / log.clientHeight)
        })
        expect(Math.abs(tailGap - 20)).toBeLessThan(1)
      }
      await page.setViewportSize({ width, height: 700 })
      if (readingHistory) {
        expect(await log.evaluate(el => el.scrollTop)).toBeCloseTo(top, 0)
      } else {
        await expect.poll(() => log.evaluate(el => el.scrollHeight - el.scrollTop - el.clientHeight)).toBeLessThan(2)
        // A replay can replace a tall provisional tail with a much shorter group.
        const replay = (count: number) => page.evaluate(async count => {
          const path = '/src/state/console.ts'
          const { useConsole } = await import(path)
          const live = Array.from({ length: count }, (_, i) => ({
            uid: 'step-' + i, kind: 'think', thinking: false, text: 'Checking changes', dur: '',
          }))
          useConsole.setState({ live, running: true, replayVersion: useConsole.getState().replayVersion + 1 })
        }, count)
        await replay(12)
        await expect(log.locator('.trk-trace-items > *')).toHaveCount(12)
        await expect.poll(() => log.evaluate(el => el.scrollHeight - el.scrollTop - el.clientHeight)).toBeLessThan(2)
        await replay(3)
        await expect(log.locator('.trk-trace-items > *')).toHaveCount(3)
        await expect.poll(() => log.evaluate(el => {
          const column = el.querySelector('.trk-ledger-col')!
          return el.getBoundingClientRect().bottom - column.getBoundingClientRect().bottom
        })).toBeLessThan(60)
      }
      await expect(page.locator('vite-error-overlay')).toHaveCount(0)
      expect(errors).toEqual([])
    })
  }
}
