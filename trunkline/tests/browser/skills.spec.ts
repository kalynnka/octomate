import { expect, test } from '@playwright/test'
import type { ApiSkill, ApiSkillPack } from '../../src/lib/api/skills'

for (const theme of ['dark', 'light'] as const) {
  test(`install and manage standard skills (${theme})`, async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 })
    await page.emulateMedia({ reducedMotion: 'reduce', colorScheme: theme })
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('console', message => {
      // Firefox's localhost tracking-protection notice is unrelated to app code.
      if (message.text().includes('has been classified as a bounce tracker')) return
      // These responses exercise the install and delete error UI below.
      if (message.type() === 'error' && /^Failed to load resource: the server responded with a status of (400|409) /.test(message.text())) return
      if (message.type() === 'error' || message.type() === 'warning') errors.push(message.text())
    })
    const user = { id: 'owner', username: 'owner', name: 'Owner', nickname: null }
    const skills: ApiSkill[] = []
    const fileReads: string[] = []
    let deleteAttempts = 0
    let installResponse: Promise<void> | undefined
    let releaseInstall!: () => void
    const description = 'Review changes to application code, configuration, database schemas, and tests. Check ownership, validation, compatibility, and error handling. Explain the concrete impact of each finding, include reproduction steps where possible, and distinguish verified failures from assumptions that still need investigation. Use this skill whenever the user asks to inspect a patch or prepare changes for review.'
    const files = {
      'SKILL.md': `---\nname: review\ndescription: ${description}\n---\n# Review checklist\n\nCheck **ownership** before changing code.\n\n- Read references/check.md.\n- Run focused tests.\n\n\`\`\`python\nprint("review")\n\`\`\`\n\n${'Verify that each change preserves ownership and has focused validation.\n\n'.repeat(24)}## End of checklist`,
      'references/check.md': '<script>alert("never execute")</script>\nCheck ownership.',
      'scripts/check.py': '# ``` stays literal\nprint("review")',
      'references/nested/check.md': '# Nested checklist\nCheck nested paths.',
      'assets/data.bin': Buffer.from([0, 255]),
    }
    await page.routeWebSocket(/\/api\/trunkline\/live/, () => {})
    await page.route(url => url.pathname.startsWith('/api/'), async route => {
      const request = route.request()
      const path = new URL(request.url()).pathname
      if (path === '/api/auth/me') return route.fulfill({ json: user })
      if (path === '/api/trunkline/profile') return route.fulfill({ json: { user, profiles: [], mcps: [] } })
      if (path === '/api/artifacts/config') return route.fulfill({ json: { path: '/artifacts' } })
      if (path === '/api/skills' && request.method() === 'GET') return route.fulfill({ json: skills })
      if (path === '/api/skills' || path === '/api/skills/upload') {
        await installResponse
        expect(request.headers()['x-octomate-request']).toBe('1')
        const source: ApiSkillPack['source'] = path.endsWith('/upload') ? { source: 'upload' } : request.postDataJSON()
        if (path === '/api/skills') {
          if (source?.source === 'vercel') {
            expect(source).toEqual({ source: 'vercel', command: 'npx skills add example/skills --skill review' })
          } else if (source?.source === 'github') {
            expect(source.source).toBe('github')
            expect(Object.keys(source).sort()).toEqual(['source', 'url'])
            if (source.url.includes('missing')) {
              return route.fulfill({ status: 400, json: { detail: 'Choose one skill directory containing SKILL.md' } })
            }
          }
        }
        if (path.endsWith('/upload')) expect(request.headers()['content-type']).toContain('multipart/form-data')
        const installed: ApiSkill = {
          id: `skill-${skills.length}`, pack_id: `pack-${skills.length}`, created_at: '2026-11-29T02:00:00Z',
          manifest: { frontmatter: { name: 'review', description, license: 'MIT', 'allowed-tools': ['Read', 'Bash'], metadata: { author: 'Example', review: { required: true } } },
            files: Object.fromEntries(Object.entries(files).map(([name, data]) => [name, { size: Buffer.byteLength(data), digest: `sha256:${'a'.repeat(64)}` }])) },
        }
        const members = source?.source === 'vercel' ? [installed, {
          ...installed, id: `${installed.id}-second`,
          manifest: { ...installed.manifest, frontmatter: { ...installed.manifest.frontmatter, name: 'ship' } },
        }] : [installed]
        const pack: ApiSkillPack = {
          id: installed.pack_id, name: members.length === 1 ? 'review' : 'Review pack',
          source, created_at: installed.created_at, skills: members,
        }
        skills.push(...members)
        return route.fulfill({ status: 201, json: pack })
      }
      if (path.startsWith('/api/skills/') && request.method() === 'DELETE') {
        expect(request.headers()['x-octomate-request']).toBe('1')
        deleteAttempts++
        if (deleteAttempts === 1) return route.fulfill({ status: 409, json: { detail: 'Skill is in use. Try again.' } })
        skills.splice(skills.findIndex(skill => path.endsWith(`/${skill.id}`)), 1)
        return route.fulfill({ status: 204 })
      }
      if (path.startsWith('/api/skills/')) {
        const filename = path.split('/files/')[1] as keyof typeof files
        fileReads.push(filename)
        return route.fulfill({ body: files[filename], contentType: 'application/octet-stream' })
      }
      if (path.endsWith('/permissions')) return route.fulfill({ json: {} })
      if (path.endsWith('/health')) return route.fulfill({ json: { ok: true } })
      return route.fulfill({ json: [] })
    })
    await page.goto('/settings/skills')
    await expect(page).toHaveTitle('Trunkline · Octomate')
    await expect(page).toHaveURL(/\/settings\/skills$/)
    await expect(page.getByText('No skills installed yet.')).toBeVisible()
    await expect(page.locator('.trk-settings-header')).toContainText('0 Installed')
    await expect(page.getByRole('columnheader')).toHaveText(['Name', 'Description', 'Files', 'Installed', 'Inspect', ''])
    expect(fileReads).toEqual([])
    await page.getByRole('button', { name: '+ Install skill', exact: true }).click()
    const installDialog = page.getByRole('dialog', { name: 'Install skill', exact: true })
    await expect(installDialog).toBeVisible()
    await expect(installDialog.getByLabel('Install from', { exact: true })).toHaveValue('vercel')
    await expect(installDialog.getByRole('textbox', { name: 'Install command', exact: true })).toBeVisible()
    await installDialog.getByLabel('Install from', { exact: true }).selectOption('github')
    await installDialog.getByLabel('GitHub skill URL').fill('https://github.com/example/skills/tree/main/missing')
    const progress = installDialog.getByRole('progressbar', { name: 'Installing skill' })
    await expect(progress).toHaveCount(0)
    installResponse = new Promise(resolve => { releaseInstall = resolve })
    await installDialog.getByRole('button', { name: 'Install skill', exact: true }).click()
    await expect(progress).toBeVisible()
    expect(await progress.getAttribute('aria-valuenow')).toBeNull()
    expect(await progress.evaluate(element => getComputedStyle(element, '::after').animationName)).toBe('none')
    releaseInstall()
    await expect(page.getByRole('alert')).toHaveText('Choose one skill directory containing SKILL.md')
    await expect(progress).toHaveCount(0)
    await installDialog.getByLabel('GitHub skill URL').fill('https://github.com/example/skills/tree/main/skills/review')
    await installDialog.getByRole('button', { name: 'Install skill', exact: true }).click()
    await expect(installDialog).not.toBeVisible()
    const details = page.getByRole('dialog', { name: 'review', exact: true })
    await expect(details).toBeVisible()
    await details.getByRole('button', { name: 'Close skill manager' }).click()
    await expect(page.getByRole('status').filter({ hasText: 'Installed review.' })).toBeVisible()
    await expect(page.locator('.trk-settings-header')).toContainText('1 Installed')
    expect(fileReads).toEqual([])
    const descriptionCell = page.locator('.trk-skill-description')
    await expect(descriptionCell).toHaveAttribute('title', description)
    expect(await descriptionCell.evaluate(element => element.scrollWidth > element.clientWidth)).toBe(true)
    const inspect = page.getByRole('button', { name: 'Manage', exact: true })
    const inspectBounds = await inspect.boundingBox()
    expect(inspectBounds!.width).toBeGreaterThan(inspectBounds!.height)
    await inspect.press('Enter')
    const tree = details.getByRole('navigation', { name: 'Skill files' })
    await expect(details.getByRole('heading', { name: 'Package details' })).toBeVisible()
    await expect(tree.locator('details[open]')).toHaveCount(0)
    expect(fileReads).toEqual([])
    await details.screenshot({ path: `/private/tmp/octomate-skill-manage-default-${theme}.png` })
    await tree.getByRole('button', { name: 'SKILL.md', exact: true }).click()
    await expect(details.getByRole('heading', { name: 'Review checklist', level: 1 })).toBeVisible()
    await expect(details.locator('.trk-md strong')).toHaveText('ownership')
    await expect(details.locator('.trk-md code')).toHaveText('print("review")\n')
    await expect(details.getByRole('button', { name: 'Copy code' })).toBeVisible()
    await expect(details.locator('.trk-md')).not.toContainText('name: review')
    expect(await details.locator('.trk-skill-summary').evaluate(element => element.scrollHeight > element.clientHeight)).toBe(true)
    await details.screenshot({ path: `/private/tmp/octomate-skill-details-${theme}.png` })
    const originalSize = (await details.boundingBox())!
    expect(originalSize.width).toBeGreaterThan(1000)
    expect(originalSize.height).toBeGreaterThan(500)
    expect(originalSize.height).toBeLessThan(730)
    const preview = details.locator('.trk-skill-markdown')
    expect(await preview.evaluate(element => element.scrollHeight > element.clientHeight)).toBe(true)
    const originalPreview = (await preview.boundingBox())!
    await page.mouse.move(originalSize.x + originalSize.width - 4, originalSize.y + originalSize.height - 4)
    await page.mouse.down()
    await page.mouse.move(originalSize.x + originalSize.width - 184, originalSize.y + originalSize.height - 124, { steps: 5 })
    await page.mouse.up()
    const resized = (await details.boundingBox())!
    expect(resized.width).toBeLessThan(originalSize.width - 50)
    expect(resized.height).toBeLessThan(originalSize.height - 50)
    expect((await preview.boundingBox())!.height).toBeLessThan(originalPreview.height)
    const header = (await details.locator('.trk-dialog-header').boundingBox())!
    await page.mouse.move(header.x + header.width / 2, header.y + header.height / 2)
    await page.mouse.down()
    await page.mouse.move(header.x + header.width / 2 - 60, header.y + header.height / 2 + 40, { steps: 5 })
    await page.mouse.up()
    const moved = (await details.boundingBox())!
    expect(moved.x).toBeCloseTo(resized.x - 60, 0)
    expect(moved.y).toBeCloseTo(resized.y + 40, 0)
    await details.getByRole('heading', { name: 'End of checklist' }).scrollIntoViewIfNeeded()
    await expect(details.getByRole('heading', { name: 'End of checklist' })).toBeInViewport()
    await details.screenshot({ path: `/private/tmp/octomate-skill-details-resized-${theme}.png` })
    await expect(details.getByRole('combobox')).toHaveCount(0)
    await expect(tree.getByRole('button', { name: 'references/check.md', exact: true })).not.toBeVisible()
    await tree.locator('summary').filter({ hasText: /^references$/ }).press('Enter')
    await tree.locator('summary').filter({ hasText: /^nested$/ }).press('Enter')
    await tree.getByRole('button', { name: 'references/nested/check.md', exact: true }).click()
    await expect(details.getByRole('heading', { name: 'Nested checklist', level: 1 })).toBeVisible()
    await tree.getByRole('button', { name: 'references/check.md', exact: true }).click()
    await expect(details.locator('.trk-md')).toContainText('<script>alert("never execute")</script>')
    await expect(details.locator('.trk-md script')).toHaveCount(0)
    await tree.locator('summary').filter({ hasText: /^scripts$/ }).press('Enter')
    await tree.getByRole('button', { name: 'scripts/check.py', exact: true }).click()
    await expect(details.getByRole('region', { name: 'Python code' })).toBeVisible()
    await expect(details.locator('pre code')).toHaveText('# ``` stays literal\nprint("review")\n')
    await expect(details.locator('.trk-code-gutter')).toHaveText('1\n2')
    await expect(details.locator('.hljs-built_in')).toHaveText('print')
    await details.screenshot({ path: `/private/tmp/octomate-skill-code-${theme}.png` })
    await tree.locator('summary').filter({ hasText: /^assets$/ }).press('Enter')
    await tree.getByRole('button', { name: 'assets/data.bin', exact: true }).click()
    await expect(details.getByText('Binary file. Download it to inspect its contents.')).toBeVisible()
    await expect(details.getByRole('link', { name: 'Download file' })).toHaveAttribute('href', '/api/skills/skill-0/files/assets/data.bin')
    await page.keyboard.press('Escape')
    await expect(details).not.toBeVisible()
    await expect(inspect).toBeFocused()
    await inspect.click()
    await expect(details.getByRole('heading', { name: 'Package details' })).toBeVisible()
    await expect(tree.locator('details[open]')).toHaveCount(0)
    const restored = (await details.boundingBox())!
    expect(restored.x).toBeCloseTo(moved.x, 0)
    expect(restored.y).toBeCloseTo(moved.y, 0)
    expect(restored.width).toBeCloseTo(moved.width, 0)
    expect(restored.height).toBeCloseTo(moved.height, 0)
    await details.getByRole('button', { name: 'Close skill manager' }).click()
    await page.getByRole('button', { name: '+ Install skill', exact: true }).click()
    await installDialog.getByLabel('Install from', { exact: true }).selectOption('upload')
    await installDialog.getByLabel('Skill ZIP').setInputFiles({ name: 'review.zip', mimeType: 'application/zip', buffer: Buffer.from('fixture') })
    await installDialog.getByRole('button', { name: 'Install skill', exact: true }).click()
    await expect(installDialog).not.toBeVisible()
    await expect(page.locator('.trk-skill-table tbody tr')).toHaveCount(2)
    await expect(page.locator('.trk-settings-header')).toContainText('2 Installed')
    await expect(page.locator('.trk-settings-footer')).toContainText('2 records')
    await expect(details).toBeVisible()
    const manifest = details.getByRole('region', { name: 'Skill manifest' })
    await expect(manifest.getByRole('heading', { name: 'Package details' })).toBeVisible()
    await expect(manifest.getByText('MIT', { exact: true })).toBeVisible()
    await expect(manifest.getByText('Example', { exact: true })).toBeVisible()
    await expect(manifest.getByText('Yes', { exact: true })).toBeVisible()
    await expect(manifest.locator('pre')).toHaveCount(0)
    await expect(manifest.getByRole('button', { name: 'Copy checksum for SKILL.md', exact: true })).toBeVisible()
    const manifestRow = manifest.getByRole('row').filter({ has: page.getByRole('cell', { name: 'SKILL.md', exact: true }) })
    await expect(manifestRow.getByRole('cell', { name: 'SKILL.md', exact: true })).toHaveCSS('text-decoration-line', 'none')
    await details.screenshot({ path: `/private/tmp/octomate-skill-manifest-${theme}.png` })
    await manifest.getByRole('columnheader', { name: 'Checksum', exact: true }).scrollIntoViewIfNeeded()
    await details.screenshot({ path: `/private/tmp/octomate-skill-manifest-files-${theme}.png` })
    await manifest.locator('tbody tr').last().hover()
    expect(await manifest.evaluate(element => element.scrollTop)).toBeGreaterThan(0)
    await page.mouse.wheel(0, -1600)
    await expect.poll(() => manifest.evaluate(element => element.scrollTop)).toBe(0)
    await expect(manifest.getByRole('heading', { name: 'Package details' })).toBeInViewport()
    await manifest.getByRole('button', { name: 'Copy checksum for SKILL.md', exact: true }).click()
    await expect(manifest).toBeVisible()
    await manifest.getByRole('button', { name: 'Copy checksum for SKILL.md', exact: true }).press('Enter')
    await expect(manifest).toBeVisible()
    await manifestRow.getByRole('cell').nth(1).click()
    await expect(details.getByRole('heading', { name: 'Review checklist', level: 1 })).toBeVisible()
    await expect(tree.getByRole('button', { name: 'SKILL.md', exact: true })).toHaveAttribute('aria-current', 'page')
    await tree.getByRole('button', { name: 'Manifest', exact: true }).click()
    await manifest.getByRole('row').filter({ has: page.getByRole('cell', { name: 'scripts/check.py', exact: true }) }).press('Enter')
    await expect(details.locator('.trk-skill-current-file')).toHaveText('scripts/check.py')
    await expect(details.getByRole('region', { name: 'Python code' })).toBeVisible()
    await details.screenshot({ path: `/private/tmp/octomate-skill-manifest-file-open-${theme}.png` })
    await details.getByRole('button', { name: 'Close skill manager' }).click()
    await expect(details).not.toBeVisible()
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    await page.locator('#trk-page').screenshot({ path: `/private/tmp/octomate-skills-table-${theme}.png` })
    // Reopen the skills page at the mobile viewport.
    // Reopen at that size and use keyboard navigation to inspect the dialog.
    await page.setViewportSize({ width: 390, height: 844 })
    await page.goto('/settings/skills')
    await page.getByRole('button', { name: '+ Install skill', exact: true }).press('Enter')
    await expect(installDialog).toBeVisible()
    await installDialog.getByLabel('Install from', { exact: true }).selectOption('upload')
    await expect(installDialog.getByLabel('Skill ZIP')).toBeVisible()
    const bounds = await installDialog.boundingBox()
    expect(bounds).not.toBeNull()
    expect(bounds!.x).toBeGreaterThanOrEqual(0)
    expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(390)
    await page.screenshot({ path: `/private/tmp/octomate-skill-install-mobile-${theme}.png` })
    await installDialog.getByRole('button', { name: 'Cancel', exact: true }).click()
    await expect(installDialog).not.toBeVisible()
    await page.getByRole('button', { name: 'Manage', exact: true }).last().press('Enter')
    await expect(details.getByRole('heading', { name: 'Package details' })).toBeVisible()
    await expect(tree.locator('details[open]')).toHaveCount(0)
    await manifest.locator('tbody tr').last().hover()
    // Firefox caps a wheel gesture to roughly one viewport of content.
    for (let step = 0; step < 8; step++) {
      const before = await manifest.evaluate(element => element.scrollTop)
      if (before === 0) break
      await page.mouse.wheel(0, -800)
      await expect.poll(() => manifest.evaluate(element => element.scrollTop)).toBeLessThan(before)
    }
    await expect.poll(() => manifest.evaluate(element => element.scrollTop)).toBe(0)
    await manifest.locator('tbody tr').last().hover()
    await page.mouse.wheel(240, 0)
    await expect.poll(() => manifest.evaluate(element => element.scrollLeft)).toBeGreaterThan(0)
    await page.mouse.wheel(-1000, 0)
    await expect.poll(() => manifest.evaluate(element => element.scrollLeft)).toBe(0)
    await details.screenshot({ path: `/private/tmp/octomate-skill-manifest-mobile-${theme}.png` })
    await manifestRow.click()
    await expect(details.getByRole('heading', { name: 'Review checklist', level: 1 })).toBeVisible()
    const mobileBounds = (await details.boundingBox())!
    expect(mobileBounds.x).toBeGreaterThanOrEqual(0)
    expect(mobileBounds.y).toBeGreaterThanOrEqual(0)
    expect(mobileBounds.x + mobileBounds.width).toBeLessThanOrEqual(390)
    expect(mobileBounds.y + mobileBounds.height).toBeLessThanOrEqual(844)
    await details.screenshot({ path: `/private/tmp/octomate-skill-details-mobile-${theme}.png` })
    await details.getByRole('button', { name: 'Delete', exact: true }).click()
    await expect(details.getByRole('button', { name: 'Confirm delete', exact: true })).toBeVisible()
    await expect(details.getByRole('button', { name: 'Cancel', exact: true })).toHaveCount(0)
    await expect(details.getByRole('button', { name: 'Delete', exact: true })).toBeVisible({ timeout: 5000 })
    expect(deleteAttempts).toBe(0)
    await details.getByRole('button', { name: 'Delete', exact: true }).click()
    await details.getByRole('button', { name: 'Confirm delete', exact: true }).click()
    await expect(details.getByRole('alert')).toContainText('Skill is in use. Try again.')
    await details.getByRole('button', { name: 'Delete', exact: true }).click()
    await details.getByRole('button', { name: 'Confirm delete', exact: true }).click()
    await expect(details).not.toBeVisible()
    await expect(page.locator('.trk-skill-table tbody tr')).toHaveCount(1)
    await page.getByRole('button', { name: 'Delete review', exact: true }).press('Enter')
    await page.getByRole('button', { name: 'Confirm delete', exact: true }).press('Enter')
    await expect(page.getByText('No skills installed yet.')).toBeVisible()
    await expect(page.locator('.trk-settings-header')).toContainText('0 Installed')
    await page.getByRole('button', { name: '+ Install skill', exact: true }).click()
    await installDialog.getByLabel('Install from', { exact: true }).selectOption('vercel')
    await expect(installDialog.getByLabel('GitHub skill URL')).toHaveCount(0)
    const submit = installDialog.getByRole('button', { name: 'Install skill', exact: true })
    await expect(submit).toBeDisabled()
    await installDialog.getByRole('textbox', { name: 'Install command', exact: true }).fill('npx skills add example/skills --skill review')
    await expect(submit).toBeEnabled()
    await installDialog.getByLabel('Install from', { exact: true }).selectOption('github')
    await expect(installDialog.getByLabel('GitHub skill URL')).toBeVisible()
    await expect(installDialog.getByRole('textbox', { name: 'Install command', exact: true })).toHaveCount(0)
    await installDialog.getByLabel('Install from', { exact: true }).selectOption('vercel')
    await expect(installDialog.getByRole('textbox', { name: 'Install command', exact: true })).toHaveValue('npx skills add example/skills --skill review')
    await page.screenshot({ path: `/private/tmp/octomate-vercel-install-mobile-${theme}.png` })
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    await page.setViewportSize({ width: 1440, height: 900 })
    await installDialog.screenshot({ path: `/private/tmp/octomate-vercel-install-desktop-${theme}.png` })
    installResponse = new Promise(resolve => { releaseInstall = resolve })
    await submit.click()
    await expect(progress).toBeVisible()
    await expect(installDialog.getByRole('button', { name: 'Installing…', exact: true })).toBeDisabled()
    const modalBox = (await installDialog.boundingBox())!
    const progressBox = (await progress.boundingBox())!
    expect(progressBox.width).toBeGreaterThan(modalBox.width - 3)
    expect(Math.abs(progressBox.y + progressBox.height - modalBox.y - modalBox.height)).toBeLessThan(2)
    await page.emulateMedia({ reducedMotion: 'no-preference' })
    const initialTransform = await progress.evaluate(element => getComputedStyle(element, '::after').transform)
    await expect.poll(() => progress.evaluate(element => getComputedStyle(element, '::after').transform)).not.toBe(initialTransform)
    await installDialog.screenshot({ path: `/private/tmp/octomate-skill-install-loading-desktop-${theme}.png` })
    await page.setViewportSize({ width: 390, height: 844 })
    await expect(progress).toBeInViewport()
    await installDialog.screenshot({ path: `/private/tmp/octomate-skill-install-loading-mobile-${theme}.png` })
    await page.emulateMedia({ reducedMotion: 'reduce' })
    releaseInstall()
    await expect(installDialog).not.toBeVisible()
    await expect(progress).toHaveCount(0)
    await expect(details).not.toBeVisible()
    await expect(page.getByRole('status').filter({ hasText: 'Installed Review pack.' })).toBeVisible()
    await expect(page.locator('.trk-settings-header')).toContainText('2 Installed')
    await expect(page.locator('.trk-skill-table tbody tr')).toHaveCount(2)
    await expect(page.getByRole('button', { name: 'Manage', exact: true })).toHaveCount(2)
    await page.getByRole('button', { name: 'Manage', exact: true }).last().click()
    await expect(page.getByRole('dialog', { name: 'ship', exact: true })).toBeVisible()
    expect(errors).toEqual([])
  })
}
