import { threadDetail } from './threadDetail'
import { expect, test } from '@playwright/test'
import type { LedgerItem } from '../../src/lib/api/types'

for (const width of [1280, 390]) {
  test(`answered questions retain their context at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    await page.emulateMedia({ reducedMotion: 'reduce' })
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('console', message => { if (message.type() === 'error') errors.push(message.text()) })
    const timestamp = '2026-12-01T02:00:00Z'
    const thread = {
      id: 'thread-a', kind: 'thread', chat_type: 'thread', chat_id: 'owner',
      channel_tentacle_id: 'trunkline', channel_thread_id: 'key', title: 'Question context', project_id: null,
      status: 'active', created_at: timestamp, updated_at: timestamp, handoffs: [],
    }
    await page.routeWebSocket(/\/api\/live/, () => {})
    await page.route('https://fonts.googleapis.com/**', route => route.fulfill({ contentType: 'text/css', body: '' }))
    await page.route(url => url.pathname.startsWith('/api/'), async route => {
      const path = new URL(route.request().url()).pathname
      if (path.endsWith('/auth/me')) return route.fulfill({ json: { id: 'owner', username: 'owner', name: 'Owner' } })
      if (path.endsWith('/artifacts/config')) return route.fulfill({ json: { path: '/artifacts' } })
      if (path.endsWith('/threads')) return route.fulfill({ json: { items: [thread], total: 1, has_more: false, next_cursor: '' } })
      if (path.endsWith('/detail')) return route.fulfill({ json: threadDetail(thread) })
      if (path.endsWith('/thread-a')) return route.fulfill({ json: thread })
      if (path.endsWith('/projects')) return route.fulfill({ json: [] })
      if (path.endsWith('/messages')) return route.fulfill({ json: { items: [], total: 0, has_more: false } })
      if (path.endsWith('/permissions') || path.endsWith('/usage')) return route.fulfill({ json: {} })
      if (path.endsWith('/operations')) return route.fulfill({ json: {
        source: null, barred: {}, teleport: { destinations: [], routes: {}, here: null, reason: 'No destinations' },
        summon: { destinations: [], routes: {}, here: null, reason: 'No agents' },
      } })
      if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
      return route.fulfill({ json: [] })
    })
    await page.goto('/threads/thread-a')
    await expect(page).toHaveTitle('Octomate')
    await expect(page).toHaveURL(/\/threads\/thread-a$/)
    await expect.poll(() => page.evaluate(async () => {
      const path = '/src/state/console.ts'
      const { useConsole } = await import(path)
      return useConsole.getState().detail?.sendKey
    })).toBe('key')
    const ledger: LedgerItem[] = [
      { kind: 'plan', uid: 'plan', steps: [
        { n: '01', text: 'Inspect current agent integration contracts and build the checklist', status: 'done' },
        { n: '02', text: 'Resolve the Linear team and requested assignee', status: 'done' },
        { n: '03', text: 'Create and verify the assigned integration ticket', status: 'active' },
      ] },
      { kind: 'ask', uid: 'single', title: 'Choose environment', tool: 'ask', meta: 'Answer recorded', state: 'answered',
        resolvedT: '16:47', via: 'selected option', questions: [
          { body: 'Which environment should receive the release?', options: [], multiSelect: false, answer: 'Staging' },
        ] },
      { kind: 'ask', uid: 'multiple', title: 'Release preferences', tool: 'ask', meta: 'Answers recorded', state: 'answered',
        resolvedT: '16:48', via: 'submitted answers', questions: [
          { body: 'Which packages should ship?', options: [], multiSelect: true, answer: ['Core', 'CLI'] },
          { body: 'What should the release notes include?', options: [], multiSelect: false, answer: 'Describe the interruption controls and preserve the existing API behavior.' },
        ] },
      { kind: 'approval', uid: 'permission', title: 'Permission required', tool: 'list_directory', desc: '', args: { path: '.' }, state: 'waiting' },
      { kind: 'ask', uid: 'pending', title: 'Question', tool: 'ask', meta: '', state: 'waiting', questions: [
        { body: 'Deploy to staging?', options: [{ label: 'Deploy', sum: '', desc: '' }], multiSelect: false },
      ] },
    ]
    await page.evaluate(async ledger => {
      const path = '/src/state/console.ts'
      const { useConsole } = await import(path)
      useConsole.setState({ detail: { ...useConsole.getState().detail, ledger } })
    }, ledger)
    const single = page.locator('#pm-single')
    const multiple = page.locator('#pm-multiple')
    await expect(single.getByRole('button')).toContainText('Which environment should receive the release?')
    await expect(single.getByRole('button')).toContainText('Staging')
    await expect(multiple.getByRole('button')).toContainText('Which packages should ship?')
    await expect(multiple.getByRole('button')).toContainText('Core, CLI')
    await expect(multiple.getByRole('button')).toContainText('+1')
    const bar = await single.boundingBox()
    const reduced = width === 390
    await page.emulateMedia({ reducedMotion: reduced ? 'reduce' : 'no-preference' })
    for (const [id, choice] of [['permission', 'Approve'], ['pending', 'Deploy']]) {
      const row = page.locator(`#pm-${id}`)
      const before = await row.boundingBox()
      await row.getByText(choice, { exact: true }).click()
      const motion = await row.evaluate(el => {
        const animation = el.getAnimations().find(a => a.effect instanceof KeyframeEffect && a.effect.getKeyframes().some(frame => frame.minHeight))
        if (!animation) return null
        animation.pause()
        animation.currentTime = Number(animation.effect!.getTiming().duration) / 2
        const height = el.getBoundingClientRect().height
        animation.finish()
        return height
      })
      if (reduced) expect(motion).toBeNull()
      else {
        expect(motion).toBeGreaterThan(bar!.height)
        expect(motion).toBeLessThan(before!.height)
      }
      await expect(row.getByRole('button')).toHaveAttribute('aria-expanded', 'false')
      const after = await row.boundingBox()
      for (const key of ['x', 'width', 'height'] as const) expect(after![key]).toBeCloseTo(bar![key], 1)
    }
    await page.emulateMedia({ reducedMotion: 'reduce' })
    await single.getByRole('button').press('Enter')
    await expect(single.getByText('Which environment should receive the release?', { exact: true })).toBeVisible()
    await expect(single.getByText('“Staging”', { exact: true })).toBeVisible()
    await multiple.click()
    await expect(multiple.getByText('Which packages should ship?', { exact: true })).toBeVisible()
    await expect(multiple.getByText('What should the release notes include?', { exact: true })).toBeVisible()
    await expect(multiple).toContainText('Describe the interruption controls and preserve the existing API behavior.')
    for (const theme of ['light', 'dark']) {
      await page.evaluate(theme => { document.documentElement.dataset.theme = theme }, theme)
      const completed = page.locator('#pm-plan').getByText('Inspect current agent integration contracts and build the checklist', { exact: true })
      await expect(completed).toHaveCSS('text-decoration-line', 'line-through')
      await expect(completed).toHaveCSS('text-decoration-thickness', '2px')
      await expect(page.locator('#pm-plan').getByText('Create and verify the assigned integration ticket', { exact: true })).toHaveCSS('text-decoration-line', 'none')
      expect(await page.locator('#trk-chatlog').evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
      await page.screenshot({ animations: 'disabled', path: `/private/tmp/trunkline-question-cards-${theme}-${width}.png` })
    }
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(errors).toEqual([])
  })
}
