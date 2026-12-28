import { threadDetail } from './threadDetail'
import { expect, test } from '@playwright/test'

for (const reducedMotion of ['no-preference', 'reduce'] as const) {
  test(`the header and project bar stay mounted and roll their labels with ${reducedMotion} motion`, async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 })
    await page.emulateMedia({ reducedMotion })
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    const timestamp = '2026-12-11T02:00:00Z'
    const first = { id: '01a188dd-9bd4-7252-ab06-dfc69e7263a9', kind: 'thread', chat_type: 'thread', chat_id: 'owner',
      channel_tentacle_id: 'trunkline', channel_thread_id: 'first-key', title: 'Registry cutover', project_id: 'first-project',
      status: 'active', created_at: timestamp, updated_at: timestamp, handoffs: [], active_agent_tentacle_id: 'codex' }
    const second = { ...first, id: '01a18bed-47d7-75d0-b346-54d52be38615', channel_thread_id: 'second-key', title: 'CI triage', project_id: 'second-project' }
    let release!: () => void
    const loading = new Promise<void>(resolve => { release = resolve })
    const requests: string[] = []
    let respond!: () => void
    let operations = new Promise<void>(resolve => { respond = resolve })
    await page.routeWebSocket(/\/api\/live/, () => {})
    await page.route('https://fonts.googleapis.com/**', route => route.fulfill({ contentType: 'text/css', body: '' }))
    await page.route(url => url.pathname.startsWith('/api/'), async route => {
      const path = new URL(route.request().url()).pathname
      if (path.endsWith('/auth/me')) return route.fulfill({ json: { id: 'owner', username: 'owner', name: 'Owner' } })
      if (path.endsWith('/artifacts/config')) return route.fulfill({ json: { path: '/artifacts' } })
      if (path.endsWith('/threads')) return route.fulfill({ json: { items: [first, second], total: 2, has_more: false, next_cursor: '' } })
      if (path.endsWith(first.id)) return route.fulfill({ json: first })
      if (path.endsWith(second.id)) return route.fulfill({ json: second })
      if (path.endsWith('/projects') || path.endsWith('/detail')) {
        if (path.includes(second.id)) await loading
        const projects = [{ id: path.includes(second.id) ? second.project_id : first.project_id,
          name: path.includes(second.id) ? 'Trunkline' : 'Octomate',
          root: path.includes(second.id) ? '/workspace/trunkline' : '/workspace/octomate', enabled: true, description: null }]
        return route.fulfill({ json: path.endsWith('/detail') ? threadDetail(path.includes(second.id) ? second : first, { projects }) : projects })
      }
      if (path.endsWith('/messages')) return route.fulfill({ json: { items: [], total: 0, has_more: false } })
      if (path.endsWith('/usage') || path.endsWith('/permissions')) return route.fulfill({ json: {} })
      if (path.endsWith('/operations')) {
        requests.push(path)
        await operations
        return route.fulfill({ json: {
          source: null, barred: {}, teleport: { destinations: [], routes: {}, here: null, reason: path.includes(first.id) ? null : 'No destinations' },
          summon: { routes: {}, here: null, reason: path.includes(second.id) ? null : 'No agents' },
        } })
      }
      if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
      return route.fulfill({ json: [] })
    })
    await page.goto(`/threads/${first.id}`)
    await expect(page).toHaveTitle('Octomate')
    const header = page.locator('#trk-chathead')
    const project = page.locator('#trk-projstrip')
    await expect(project).toContainText('/workspace/octomate')
    await expect(project).toHaveAttribute('aria-busy', 'false')
    await expect(page.locator('#trk-thread-pane > #trk-projstrip')).toBeVisible()
    const vscode = header.getByRole('button', { name: 'Open in VS Code', exact: true })
    await expect(vscode).toBeEnabled()
    const teleport = header.getByRole('button', { name: 'Teleport', exact: true })
    const operation = await teleport.boundingBox()
    expect(requests).toEqual([])
    await teleport.click()
    await expect(teleport).toHaveText('...')
    await expect(page.getByRole('textbox', { name: 'Prompt' })).toHaveCount(0)
    respond()
    await expect(page.getByRole('textbox', { name: 'Prompt' })).toBeVisible()
    await teleport.click()
    await expect(page.getByRole('textbox', { name: 'Directive' })).toBeVisible()
    operations = new Promise<void>(resolve => { respond = resolve })
    const headerNode = await header.elementHandle()
    const projectNode = await project.elementHandle()
    const before = [await header.boundingBox(), await project.boundingBox()]
    await page.evaluate(() => {
      document.startViewTransition = () => { throw new Error('A thread switch captured the whole page') }
      for (const element of document.querySelectorAll('#trk-chathead, #trk-projstrip')) {
        element.getAnimations({ subtree: true }).forEach(animation => animation.finish())
        new MutationObserver(() => element.getAnimations({ subtree: true }).forEach(animation => animation.pause()))
          .observe(element, { childList: true, subtree: true, characterData: true })
      }
    })
    await page.evaluate(async id => {
      const path = '/src/state/console.ts'
      const { useConsole } = await import(path)
      void useConsole.getState().actions.selectThread('trunkline', id)
    }, second.id)
    await expect(header.locator('[data-text-current]').first()).toHaveText('CI triage')
    await expect(project).toHaveAttribute('aria-busy', 'true')
    await expect(vscode).toBeDisabled()
    expect(await projectNode!.evaluate(node => node.isConnected)).toBe(true)
    expect(await project.boundingBox()).toEqual(before[1])
    release()
    await expect(project).toHaveAttribute('aria-busy', 'false')
    await expect(vscode).toBeEnabled()
    await expect(project.locator('[data-text-current]').first()).toHaveText('Trunkline')
    expect(await headerNode!.evaluate(node => node.isConnected)).toBe(true)
    expect(await projectNode!.evaluate(node => node.isConnected)).toBe(true)
    expect([await header.boundingBox(), await project.boundingBox()]).toEqual(before)
    for (const element of [header, project]) {
      expect(await element.evaluate(node => node.getAnimations().length)).toBe(0)
      const incoming = element.locator('.lt-text-new').first()
      await expect(incoming).toHaveCSS('animation-name', reducedMotion === 'reduce' ? 'lt-fade-in' : 'trk-header-roll-in')
      await expect(element.locator('.lt-text-old').first()).toHaveAttribute('aria-hidden', 'true')
      await element.evaluate((node, time) => node.getAnimations({ subtree: true }).forEach(animation => { animation.currentTime = time }), reducedMotion === 'reduce' ? 40 : 120)
      const transform = await incoming.evaluate(node => getComputedStyle(node).transform)
      if (reducedMotion === 'reduce') expect(transform).toBe('none')
      else expect(transform).not.toBe('none')
    }
    await page.screenshot({ path: `/private/tmp/inky-header-motion-${reducedMotion}.png` })
    await page.evaluate(() => document.querySelectorAll('#trk-chathead, #trk-projstrip').forEach(node => node.getAnimations({ subtree: true }).forEach(animation => animation.finish())))
    await expect(page.locator('.trk-header-roll .lt-text-old')).toHaveCount(0)
    expect(requests).toEqual([`/api/threads/${first.id}/operations`])
    await expect(teleport).toBeEnabled()
    await header.getByRole('button', { name: 'Choose thread operation' }).click()
    const menu = header.getByRole('group', { name: 'Thread operations' })
    await expect(menu.locator('.trk-skeleton')).toHaveCount(2)
    respond()
    await expect(menu).toContainText('No destinations')
    const summon = header.getByRole('button', { name: 'Summon', exact: true })
    await expect(summon).toBeVisible()
    expect(await summon.boundingBox()).toEqual(operation)
    await menu.getByRole('button', { name: /Summon/ }).click()
    await expect(page.getByRole('textbox', { name: 'Brief' })).toBeVisible()
    expect(requests).toEqual([`/api/threads/${first.id}/operations`, `/api/threads/${second.id}/operations`])
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(errors).toEqual([])
  })
}
