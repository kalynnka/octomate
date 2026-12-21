import { test, expect } from '@playwright/test'
import { spawn } from 'node:child_process'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { build } from 'vite'
import type { AppDocument } from './mcp-app-host'

let documents: AppDocument[]

test.beforeAll(async () => {
  const result = await build({
    configFile: false, logLevel: 'error',
    build: { write: false, target: 'esnext', lib: {
      entry: 'tests/browser/mcp-app-view.ts', name: 'TestApp', formats: ['es'],
    } },
  })
  const output = Array.isArray(result) ? result[0] : result
  if (!('output' in output)) throw new Error('Missing app build')
  const script = output.output.find(item => item.type === 'chunk')
  if (!script || script.type !== 'chunk') throw new Error('Missing app script')
  const html = `<!doctype html><meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-src 'none'"><body data-resource-uri="ui://INSTALLATION_ID/forms/index.html"><h2>Pull request form</h2><button id="submit" disabled>Submit</button><button id="hashed" disabled>FastMCP callback</button><button id="resource" disabled>Read resource</button><button id="public-resource" disabled>Public resource</button><button id="unknown" disabled>Unknown tool</button><output></output><script type="module">${script.code}</script></body>`
  const encoded = await new Promise<string>((resolve, reject) => {
    const child = spawn('.venv/bin/python', ['-m', 'tests.support.mcp_app_document'], { cwd: '..' })
    const chunks: Buffer[] = []
    let errors = ''
    child.stdout.on('data', (chunk: Buffer) => chunks.push(chunk))
    child.stderr.on('data', (chunk: Buffer) => { errors += chunk.toString() })
    child.on('error', reject)
    child.on('exit', code => code === 0 ? resolve(Buffer.concat(chunks).toString()) : reject(new Error(errors)))
    child.stdin.end(JSON.stringify(html))
  })
  documents = JSON.parse(encoded)
})

for (const sandbox of ['allow-scripts', 'allow-scripts allow-same-origin']) {
  test(`literal callbacks remain installation-bound with ${sandbox}`, async ({ page }) => {
    const errors: string[] = []
    page.on('pageerror', error => errors.push(error.message))
    await page.goto('/tests/browser/mcp-app-host.html')
    await expect(page).toHaveTitle('MCP app routing test')
    await page.waitForFunction(() => typeof window.mountApps === 'function')
    await page.evaluate(({ documents, sandbox }) => window.mountApps(documents, sandbox), { documents, sandbox })
    await Promise.all(documents.map(document => page.frameLocator(`#${document.namespace}`).frameLocator('iframe').getByRole('button', { name: 'Submit', exact: true }).click()))
    for (const document of documents) {
      const form = page.frameLocator(`#${document.namespace}`).frameLocator('iframe')
      await expect(form.locator('body')).toHaveAttribute('data-ready', 'true')
      await expect(form.locator('body')).toHaveAttribute('data-storage', sandbox.includes('allow-same-origin') ? 'available' : 'unavailable')
      await expect(form.locator('output')).toHaveText(`${document.namespace}: submitted`)
    }
    await page.screenshot({ path: join(tmpdir(), 'octomate-mcp-app-routing', `${sandbox.includes('same-origin') ? 'origin' : 'opaque'}-integration.png`) })
    for (const document of documents) {
      const form = page.frameLocator(`#${document.namespace}`).frameLocator('iframe')
      await form.getByRole('button', { name: 'FastMCP callback' }).click()
      await expect(form.locator('output')).toHaveText(`${document.namespace}: submitted`)
      await form.getByRole('button', { name: 'Read resource' }).click()
      await expect(form.locator('output')).toHaveText(`data://state?key=a%2Fb#section ${document.namespace}: saved`)
      await form.getByRole('button', { name: 'Public resource' }).click()
      await expect(form.locator('output')).toHaveText(`ui://${document.id}/forms/index.html ${document.namespace}: saved`)
      await form.getByRole('button', { name: 'Unknown tool' }).click()
      await expect(form.locator('output')).toContainText('Unknown tool in this MCP installation')
    }
    expect(await page.evaluate(() => [...window.calls].sort((a, b) => a.name.localeCompare(b.name)))).toEqual(documents.flatMap(document => Array.from({ length: 2 }, () => ({
      name: `personal_${document.namespace}_submit`, arguments: { value: 'confirmed' },
      _meta: expect.objectContaining({ 'test/source': 'form', 'octomate/installationId': document.id }),
    }))))
    expect(await page.evaluate(() => window.reads.map(read => read.uri))).toEqual(documents.flatMap(document => ['data://state?key=a%2Fb#section', 'ui://forms/index.html'].map(uri => `octomate-mcp://${document.id}/${encodeURIComponent(uri)}`)))
    await page.evaluate(() => window.bridges.forEach(bridge => bridge.setHostContext({ theme: 'dark' })))
    for (const document of documents) {
      await expect(page.frameLocator(`#${document.namespace}`).frameLocator('iframe').locator('body')).toHaveAttribute('data-theme', 'dark')
    }
    await page.evaluate(() => Promise.all(window.bridges.map(bridge => bridge.teardownResource({}))))
    for (const document of documents) {
      await expect(page.frameLocator(`#${document.namespace}`).frameLocator('iframe').locator('body')).toHaveAttribute('data-torn-down', 'true')
    }
    expect(errors).toEqual([])
  })
}
