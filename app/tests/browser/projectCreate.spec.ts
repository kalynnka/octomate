import { test, expect } from '@playwright/test'
import type { ApiProject, ApiProjectInfo, DirectiveBody } from '../../src/lib/api/events'

test('creating a project from the new-thread picker selects it, supports worktree, and clears via No Project', async ({ page, browserName }) => {
  await page.setViewportSize({ width: 1280, height: 900 })
  const projects: ApiProject[] = [
    { id: 'proj-arcanus', name: 'arcanus', root: '/work/arcanus', description: 'ORM persistence', enabled: true },
    { id: 'proj-octoverse', name: 'octoverse', root: '/work/octoverse', description: null, enabled: true },
  ]
  const createdPayloads: { name: string; description?: string | null }[] = []
  const directives: DirectiveBody[] = []
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  page.on('console', message => { if (['error', 'warning'].includes(message.type())) errors.push(message.text()) })
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({ contentType: 'text/css', body: '' }))
  await page.routeWebSocket(/\/api\/live/, () => {})
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const url = new URL(route.request().url())
    const path = url.pathname
    if (path === '/api/auth/me') return route.fulfill({ json: { id: 'owner', username: 'owner', name: 'Owner', nickname: null } })
    if (path === '/api/system/profile/preferences') return route.fulfill({ json: {} })
    if (path === '/api/files/limits') return route.fulfill({ json: { max_files_per_message: 16, max_file_size: 100_000_000 } })
    if (path === '/api/artifacts/config') return route.fulfill({ json: { path: '/artifacts' } })
    if (path === '/api/projects' && route.request().method() === 'GET') {
      const query = (url.searchParams.get('query') ?? '').toLowerCase()
      const enabled = url.searchParams.get('enabled')
      const items = projects.filter(project =>
        (enabled === null || String(project.enabled) === enabled)
        && `${project.name} ${project.description ?? ''}`.toLowerCase().includes(query)
      )
      return route.fulfill({ json: { items, total: items.length, has_more: false, next_cursor: '' } })
    }
    if (path === '/api/projects' && route.request().method() === 'POST') {
      const body = route.request().postDataJSON() as { name: string; description?: string | null }
      createdPayloads.push(body)
      if (projects.some(existing => existing.name === body.name.trim())) {
        return route.fulfill({ status: 409, json: { detail: 'A project with this name already exists' } })
      }
      const created: ApiProjectInfo = {
        id: 'proj-mora',
        volume_id: 'vol-mora',
        name: body.name.trim(),
        description: body.description ?? null,
        enabled: true,
      }
      projects.push({ ...created, root: '/work/mora' })
      return route.fulfill({ status: 201, json: created })
    }
    if (route.request().method() === 'POST' && /^\/api\/threads\/[^/]+\/messages$/.test(path)) {
      directives.push(route.request().postDataJSON() as DirectiveBody)
      return route.fulfill({ status: 202 })
    }
    if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
    if (path.endsWith('/permissions')) return route.fulfill({ json: {} })
    if (path === '/api/threads') return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: '' } })
    if (['/api/system/channels', '/api/agents'].includes(path)) {
      return route.fulfill({ json: [] })
    }
    if (path === '/api/agents/routes') {
      return route.fulfill({ json: [{ id: 'codex:', agent: 'codex', model: null }] })
    }
    return route.fulfill({ status: 404, json: { detail: `Unmocked test API: ${path}` } })
  })

  await page.goto('/threads/new')
  const drafts = page.getByRole('tablist', { name: 'Thread tabs' }).getByRole('tab', { name: 'New thread' })
  await expect(drafts).toHaveCount(1)
  const trigger = page.getByRole('button', { name: 'Project', exact: true })
  await expect(trigger).toBeVisible()
  await expect(page.getByRole('button', { name: 'Git worktree', exact: true })).toHaveCount(0)

  await trigger.click()
  const menu = page.getByRole('group', { name: 'Project choices' })
  await expect(menu.getByRole('button', { name: 'New Project', exact: true })).toBeVisible()
  await expect(menu.getByRole('button', { name: 'No Project', exact: true })).toHaveCount(0)
  await menu.screenshot({ path: '/private/tmp/trk-project-menu-empty.png' })

  const search = menu.getByRole('searchbox', { name: 'Search projects' })
  await search.fill('Mora')
  await expect(menu.getByRole('status')).toHaveText('No matching projects.')
  await menu.getByRole('button', { name: 'New Project', exact: true }).click()

  const dialog = page.getByRole('dialog', { name: 'Create project' })
  await expect(dialog).toBeVisible()
  const nameInput = dialog.getByLabel('Project name')
  await expect(nameInput).toHaveValue('Mora')
  await dialog.screenshot({ path: '/private/tmp/trk-project-create-dialog.png' })

  // Duplicate name reports the server refusal inline and stays open.
  await nameInput.fill('arcanus')
  await dialog.getByRole('button', { name: 'Create project', exact: true }).click()
  await expect(dialog.getByRole('alert')).toContainText('A project with this name already exists')
  await expect(nameInput).toHaveAttribute('aria-invalid', 'true')
  if (browserName === 'webkit' || browserName === 'chromium') expect(errors.shift()).toBe('Failed to load resource: the server responded with a status of 409 (Conflict)')

  // Valid submission creates and selects the project.
  await nameInput.fill('Mora')
  await dialog.getByLabel(/Description/).fill('Field telemetry workspace')
  await dialog.getByRole('button', { name: 'Create project', exact: true }).click()
  await expect(dialog).toHaveCount(0)
  expect(createdPayloads.at(-1)).toEqual({ name: 'Mora', description: 'Field telemetry workspace' })

  await expect(trigger).toContainText('Mora')
  await expect(page.locator('#trk-ntstrip')).toContainText('Field telemetry workspace')
  const worktree = page.getByRole('button', { name: 'Git worktree', exact: true })
  await expect(worktree).toBeVisible()
  await expect(worktree).toHaveAttribute('aria-pressed', 'false')
  await worktree.click()
  await expect(worktree).toHaveAttribute('aria-pressed', 'true')

  await page.getByRole('button', { name: 'New thread', exact: true }).click()
  await expect(drafts).toHaveCount(2)
  await expect(trigger).toContainText('no project')
  await drafts.first().click()
  await expect(trigger).toContainText('Mora')
  await expect(worktree).toHaveAttribute('aria-pressed', 'true')

  const arcanus = page.getByRole('button', { name: 'arcanus threads', exact: true })
  await arcanus.click()
  await expect(arcanus).toHaveAttribute('aria-expanded', 'false')
  await page.getByRole('button', { name: 'New thread in arcanus' }).click()
  await expect(drafts).toHaveCount(3)
  await expect(arcanus).toHaveAttribute('aria-expanded', 'true')
  await expect(trigger).toContainText('arcanus')
  await expect(worktree).toHaveAttribute('aria-pressed', 'false')
  await drafts.first().click()
  await expect(trigger).toContainText('Mora')
  await expect(worktree).toHaveAttribute('aria-pressed', 'true')

  // Opening the menu while selected exposes No Project and clears both project and worktree.
  await trigger.click()
  await expect(menu.getByRole('button', { name: 'No Project', exact: true })).toBeVisible()
  await menu.screenshot({ path: '/private/tmp/trk-project-menu-selected.png' })
  await menu.getByRole('button', { name: 'No Project', exact: true }).click()
  await expect(trigger).toContainText('no project')
  await expect(worktree).toHaveCount(0)

  // Re-select newly created project, toggle worktree, and verify directive payload.
  await trigger.click()
  await menu.getByRole('button', { name: 'Mora Field telemetry workspace', exact: true }).click()
  await search.press('Escape')
  await worktree.click()
  await expect(worktree).toHaveAttribute('aria-pressed', 'true')

  const composer = page.getByPlaceholder('first directive — registers the thread on send')
  await composer.fill('Initialize repository')
  await composer.press('Enter')
  await expect.poll(() => directives.length).toBe(1)
  expect(directives[0].projects).toEqual(['proj-mora'])
  expect(directives[0].worktree).toBe(true)

  await expect(page.locator('vite-error-overlay')).toHaveCount(0)
  expect(errors).toEqual([])
})

test('settings projects panel creates, edits, archives, restores, and deletes projects', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 900 })
  await page.addInitScript(() => {
    document.addEventListener('animationstart', event => {
      const row = event.target
      if (!(row instanceof HTMLTableRowElement)) return
      const phase = row.hasAttribute('data-exiting') ? 'exit' : 'entry'
      document.documentElement.setAttribute(`data-table-${phase}`, event.animationName)
      if (phase === 'exit') document.documentElement.setAttribute('data-table-exit-inert', String(row.inert))
    })
  })
  const managed: ApiProjectInfo[] = [
    { id: 'proj-1', volume_id: 'vol-1', name: 'arcanus', description: 'ORM persistence', enabled: true },
    { id: 'proj-2', volume_id: 'vol-2', name: 'octoverse', description: null, enabled: true },
    { id: 'proj-3', volume_id: 'vol-3', name: 'legacy', description: 'Old prototype', enabled: false },
  ]
  const patches: { id: string; body: Record<string, unknown> }[] = []
  const deletedIds: string[] = []
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  page.on('console', message => { if (['error', 'warning'].includes(message.type())) errors.push(message.text()) })
  await page.route('https://fonts.googleapis.com/**', route => route.fulfill({ contentType: 'text/css', body: '' }))
  await page.routeWebSocket(/\/api\/live/, () => {})
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const url = new URL(route.request().url())
    const path = url.pathname
    const method = route.request().method()
    if (path === '/api/auth/me') return route.fulfill({ json: { id: 'owner', username: 'owner', name: 'Owner', nickname: null } })
    if (path === '/api/artifacts/config') return route.fulfill({ json: { path: '/artifacts' } })
    if (path === '/api/projects' && method === 'GET') {
      const enabled = url.searchParams.get('enabled')
      const query = (url.searchParams.get('query') ?? '').toLowerCase()
      const items = managed.filter(project =>
        (enabled === null || String(project.enabled) === enabled)
        && `${project.name} ${project.description ?? ''}`.toLowerCase().includes(query),
      )
      return route.fulfill({ json: { items, total: items.length, has_more: false, next_cursor: '' } })
    }
    if (path === '/api/projects' && method === 'POST') {
      const body = route.request().postDataJSON() as { name: string; description?: string | null }
      const created: ApiProjectInfo = {
        id: 'proj-4',
        volume_id: 'vol-4',
        name: body.name.trim(),
        description: body.description ?? null,
        enabled: true,
      }
      managed.push(created)
      return route.fulfill({ status: 201, json: created })
    }
    if (path.startsWith('/api/projects/') && method === 'PATCH') {
      const id = path.split('/').at(-1)!
      const body = route.request().postDataJSON() as Record<string, unknown>
      patches.push({ id, body })
      const target = managed.find(project => project.id === id)
      if (!target) return route.fulfill({ status: 404, json: { detail: 'Project not found' } })
      if ('name' in body && typeof body.name === 'string') target.name = body.name
      if ('description' in body) target.description = (body.description as string | null) ?? null
      if ('enabled' in body && typeof body.enabled === 'boolean') target.enabled = body.enabled
      return route.fulfill({ json: target })
    }
    if (path.startsWith('/api/projects/') && method === 'DELETE') {
      const id = path.split('/').at(-1)!
      const index = managed.findIndex(project => project.id === id)
      if (index < 0) return route.fulfill({ status: 404, json: { detail: 'Project not found' } })
      if (managed[index].enabled) return route.fulfill({ status: 409, json: { detail: 'Archive the project before deleting it' } })
      managed.splice(index, 1)
      deletedIds.push(id)
      return route.fulfill({ status: 204 })
    }
    if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
    if (path.endsWith('/permissions')) return route.fulfill({ json: {} })
    if (path === '/api/threads') return route.fulfill({ json: { items: [], total: 0, has_more: false, next_cursor: '' } })
    if (['/api/system/channels', '/api/agents/routes', '/api/agents', '/api/mcp', '/api/mcp/tentacles'].includes(path)) {
      return route.fulfill({ json: [] })
    }
    if (path === '/api/system/profile/preferences') return route.fulfill({ json: {} })
    if (path === '/api/system/profile') {
      return route.fulfill({ json: { user: { id: 'owner', username: 'owner', name: 'Owner', nickname: null }, profiles: [], mcps: [] } })
    }
    return route.fulfill({ status: 404, json: { detail: `Unmocked test API: ${path}` } })
  })

  await page.goto('/settings/projects')
  await expect(page).toHaveURL(/\/settings\/projects$/)
  const panel = page.getByRole('region', { name: 'Your projects' })
  await expect(panel.getByText('arcanus', { exact: true })).toBeVisible()
  await expect(panel.getByText('octoverse', { exact: true })).toBeVisible()
  await expect(panel.getByText('legacy', { exact: true })).toHaveCount(0)

  // Edit arcanus: rename and clear description.
  const arcanusRow = panel.locator('tr', { hasText: 'arcanus' })
  await arcanusRow.getByRole('button', { name: 'Edit', exact: true }).click()
  const editDialog = page.getByRole('dialog', { name: 'Edit project' })
  await expect(editDialog).toBeVisible()
  await editDialog.getByLabel('Project name').fill('arcanus-core')
  await editDialog.getByLabel(/Description/).fill('')
  await editDialog.getByRole('button', { name: 'Save changes', exact: true }).click()
  await expect(editDialog).toHaveCount(0)
  expect(patches.at(-1)).toEqual({ id: 'proj-1', body: { name: 'arcanus-core', description: null } })
  await expect(panel.getByText('arcanus-core', { exact: true })).toBeVisible()

  // Archive arcanus-core with 2-click confirmation (no Cancel button; auto-recovers on timeout).
  const renamedRow = panel.locator('tr', { hasText: 'arcanus-core' })
  const archive = renamedRow.getByRole('button', { name: 'Archive', exact: true })
  const archiveWidth = await archive.evaluate(button => button.clientWidth)
  await archive.click()
  await expect(renamedRow.getByRole('button', { name: 'Cancel', exact: true })).toHaveCount(0)
  const confirmArchive = renamedRow.getByRole('button', { name: 'Confirm', exact: true })
  await expect(confirmArchive).toHaveJSProperty('clientWidth', archiveWidth)
  await expect(renamedRow.getByRole('button', { name: 'Archive', exact: true })).toBeVisible({ timeout: 5000 })
  await archive.click()
  await confirmArchive.click()
  expect(patches.at(-1)).toEqual({ id: 'proj-1', body: { enabled: false } })
  await expect(panel.getByText('arcanus-core', { exact: true })).toHaveCount(0)

  // Switch to Archived tab: permanently delete legacy (2-click confirm), and restore arcanus-core.
  await panel.getByRole('button', { name: /Archived/ }).click()
  const legacyRow = panel.locator('tr', { hasText: 'legacy' })
  await expect(legacyRow).toBeVisible()
  const deleteButton = legacyRow.getByRole('button', { name: 'Delete', exact: true })
  const deleteWidth = await deleteButton.evaluate(button => button.clientWidth)
  await deleteButton.click()
  await expect(legacyRow.getByRole('button', { name: 'Cancel', exact: true })).toHaveCount(0)
  const confirmDelete = legacyRow.getByRole('button', { name: 'Confirm', exact: true })
  await expect(confirmDelete).toHaveJSProperty('clientWidth', deleteWidth)
  await confirmDelete.click()
  expect(deletedIds).toEqual(['proj-3'])
  await expect(panel.getByText('legacy', { exact: true })).toHaveCount(0)
  const archivedRow = panel.locator('tr', { hasText: 'arcanus-core' })
  await expect(panel.getByText('Deleted legacy.', { exact: true })).toHaveCount(0)
  await expect(archivedRow).toBeVisible()
  await archivedRow.getByRole('button', { name: 'Restore', exact: true }).click()
  expect(patches.at(-1)).toEqual({ id: 'proj-1', body: { enabled: true } })

  // Switch back to Active and create a new project from Settings.
  await panel.getByRole('button', { name: /Active/ }).click()
  await expect(panel.getByText('arcanus-core', { exact: true })).toBeVisible()
  await panel.getByRole('button', { name: '+ Create project', exact: true }).click()
  const createDialog = page.getByRole('dialog', { name: 'Create project' })
  await createDialog.getByLabel('Project name').fill('mora')
  await createDialog.getByLabel(/Description/).fill('Telemetry volume')
  await createDialog.getByRole('button', { name: 'Create project', exact: true }).click()
  await expect(createDialog).toHaveCount(0)
  await expect(panel.getByText('mora', { exact: true })).toBeVisible()
  const reduced = await page.evaluate(() => matchMedia('(prefers-reduced-motion: reduce)').matches)
  await expect(page.locator('html')).toHaveAttribute('data-table-entry', reduced ? 'lt-fade-in' : 'lt-fade-up')
  await expect(page.locator('html')).toHaveAttribute('data-table-exit', 'lt-fade-out')
  await expect(page.locator('html')).toHaveAttribute('data-table-exit-inert', 'true')
  await expect(panel.locator('tr[data-entering], tr[data-exiting]')).toHaveCount(0)
  await page.screenshot({ path: '/private/tmp/trk-settings-projects.png' })

  await expect(page.locator('vite-error-overlay')).toHaveCount(0)
  expect(errors).toEqual([])
})
