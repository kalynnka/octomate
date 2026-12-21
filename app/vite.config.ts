import { fileURLToPath } from 'node:url'
import { createRequire } from 'node:module'
import { dirname, join } from 'node:path'
import { viteStaticCopy } from 'vite-plugin-static-copy'
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// The Octomate FastAPI server (127.0.0.1:8000) ships no CORS middleware, so the
// dev server proxies same-origin paths straight through to it.
const apiUrl = 'http://127.0.0.1:8000'
const pdfjsDir = dirname(createRequire(import.meta.url).resolve('pdfjs-dist/package.json'))

export default defineConfig({
  plugins: [react(), viteStaticCopy({ targets: ['cmaps', 'standard_fonts', 'wasm'].map(name => ({ src: join(pdfjsDir, name), dest: 'pdfjs' })) })],
  define: { 'import.meta.env.VITE_API_URL': JSON.stringify(apiUrl) },
  optimizeDeps: { include: ['@lezer/javascript', '@lezer/python'] },
  resolve: {
    alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) },
  },
  build: {
    // Public font imports must stay embedded for the isolated artifact sandbox.
    assetsInlineLimit: (path) => /\/(?:PlusJakartaSans|FiraCode-400-latin)\.woff2$/.test(path) ? true : undefined,
    rolldownOptions: {
      output: {
        codeSplitting: {
          groups: [
            { name: 'react', test: /node_modules\/(?:react|react-dom|scheduler)\//, priority: 20 },
            { name: 'chat-runtime', test: /node_modules\/@assistant-ui\//, priority: 10 },
          ],
        },
      },
    },
  },
  server: {
    // Bind the IPv4 loopback explicitly: `localhost` resolves to `::1` first on
    // current Node, and a `tailscale serve` proxy to 127.0.0.1 then gets
    // nothing. Requests that arrive that way carry the tailnet hostname.
    host: '127.0.0.1',
    allowedHosts: ['.ts.net'],
    headers: { 'Content-Security-Policy': "frame-ancestors 'none'", 'X-Frame-Options': 'DENY' },
    proxy: {
      // `ws` carries the console's live socket, `/api/trunkline/live`, through too.
      '/api': { target: apiUrl, ws: true },
      '/oauth': apiUrl,
      '/mcp': apiUrl,
      '/.well-known': apiUrl,
      '^/artifacts/sandbox(?:\\.js)?(?:\\?|$)': apiUrl,
    },
  },
})
