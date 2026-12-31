import { OAuthProtectedResourceMetadataSchema } from '@modelcontextprotocol/core'
import { skipToken, useQuery } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'
import { Button } from '@/components/Button'
import { CopyButton } from '@/components/CopyButton'
import { Disclose, Fold } from '@/components/Fold'
import { Icon } from '@/components/Icon'
import { ApiError, apiFetch, refuse } from '@/lib/api/auth'
import type { VsCodeTarget } from '@/lib/api/types'
import { closeDialog } from '@/lib/dialog'
import { useDialogDrag } from '@/lib/useDialogDrag'
import { useConsole } from '@/state/console'

export function VsCodeButton({ target, projectRoot }: { target?: VsCodeTarget; projectRoot?: string }) {
  const [open, setOpen] = useState(false)
  const [preferFinder, setPreferFinder] = useState(false)
  const menu = useRef<HTMLDivElement>(null)
  const launching = useConsole(s => s.vsLaunch)
  const vsOpen = useConsole(s => s.actions.vsOpen)
  const desktop = globalThis.window?.octomateDesktop
  const hasVSCode = desktop?.hasVSCode
  const { data: installed, isLoading, refetch } = useQuery({
    queryKey: ['vscode-available'],
    queryFn: hasVSCode ? () => hasVSCode() : skipToken,
    enabled: Boolean(target && hasVSCode),
    networkMode: 'always',
  })
  // A live run's cwd can be inside the habitat. Only the project root is a host path.
  const folder = target?.kind === 'local' ? target.dir : projectRoot
  const finder = Boolean(desktop?.showInFinder && folder && (preferFinder || installed === false))
  const title = finder ? `Show ${folder} in Finder`
    : installed === false ? 'VS Code is unavailable. Choose Download VS Code in the menu.'
    : target?.kind === 'local'
    ? `Open ${target.dir} in VS Code${target.session ? ' and reopen this session in its extension' : ''}`
    : target ? 'Open this workspace in VS Code' : 'No workspace is available to open in VS Code'

  const launch = (useFinder: boolean) => {
    menu.current?.hidePopover()
    setPreferFinder(useFinder)
    if (useFinder && folder) void desktop?.showInFinder?.(folder)
    else if (target?.kind === 'workspace') setOpen(true)
    else vsOpen()
  }

  return <>
    <span className="trk-head-split trk-open-workspace">
      <button
        type="button"
        className="trk-head-vscode hov-info-fill"
        aria-label={finder ? 'Show in Finder' : launching ? 'Opening in VS Code' : 'Open in VS Code'}
        aria-haspopup={!finder && target?.kind === 'workspace' ? 'dialog' : undefined}
        disabled={!target || launching || isLoading || (!finder && installed === false)}
        onClick={() => launch(finder)}
        title={title}
      >
        <Icon name={finder ? 'folder' : 'code'} size={12} />
        <span>{finder ? 'Finder' : launching ? 'Opening…' : 'VS Code'}</span>
      </button>
      <button type="button" className="trk-head-vscode hov-info-fill" disabled={!target || launching}
        aria-label="Choose workspace app" title="Choose workspace app" popoverTarget="trk-workspace-apps">
        <svg width="8" height="8" viewBox="0 0 12 12" fill="currentColor" aria-hidden="true"><path d="m2 4 4 5 4-5Z" /></svg>
      </button>
    </span>
    <div id="trk-workspace-apps" ref={menu} popover="auto" role="group" aria-label="Open workspace with"
      className="lt-menu" data-open="" onToggle={event => {
        if (event.newState !== 'open') return
        if (hasVSCode) void refetch()
        event.currentTarget.querySelector<HTMLElement>('button:enabled, a')?.focus()
      }}>
      <button type="button" disabled={installed === false || isLoading} aria-pressed={!finder && installed !== false}
        onClick={() => launch(false)}>
        <Icon name="code" size={13} /> VS Code
        {installed === false && <small>Not detected</small>}
      </button>
      {desktop?.showInFinder && <button type="button" disabled={!folder} aria-pressed={finder}
        title={folder} onClick={() => launch(true)}>
        <Icon name="folder" size={13} /> Finder
        <small>{folder ? target?.kind === 'local' ? 'Session folder' : 'Project folder' : 'No local folder'}</small>
      </button>}
      {installed !== true && <a href="https://code.visualstudio.com/Download" target="_blank" rel="noopener noreferrer"
        onClick={() => menu.current?.hidePopover()}>Download VS Code ↗</a>}
    </div>
    {open && target?.kind === 'workspace' &&
      <WorkspaceEditor threadId={target.threadId} onClose={() => setOpen(false)} />}
  </>
}

function WorkspaceEditor({ threadId, onClose }: { threadId: string; onClose: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [setupOpen, setSetupOpen] = useState(false)
  const drag = useDialogDrag(dialog)
  const close = () => void closeDialog(dialog.current, onClose)
  useEffect(() => {
    const element = dialog.current!
    element.showModal()
    return () => element.close()
  }, [])

  const { data: target, error, isFetching, refetch } = useQuery({
    queryKey: ['workspace-editor', threadId],
    gcTime: 0,
    networkMode: 'always',
    retry: false,
    refetchOnWindowFocus: false,
    queryFn: async () => {
      const editor = await apiFetch(`/api/workspace/editor?thread_id=${encodeURIComponent(threadId)}`, { method: 'POST' })
      if (!editor.ok) return refuse(editor)
      const { directory, os }: { directory: unknown; os: unknown } = await editor.json()
      if (typeof directory !== 'string' || !directory.startsWith('/') || (os !== 'macOS' && os !== 'linux')) {
        throw new Error('Invalid workspace editor target')
      }
      const path = directory.split('/').map(encodeURIComponent).join('/')
      if (!window.isSecureContext) {
        throw new Error('Open Octomate over HTTPS to connect to this habitat.')
      }
      const response = await fetch('/.well-known/oauth-protected-resource/api', { credentials: 'omit' })
      if (!response.ok) throw new Error('Could not discover the Octomate API for SSH login.')
      const metadata = OAuthProtectedResourceMetadataSchema.parse(await response.json())
      if (!metadata.scopes_supported?.includes('habitat:ssh')) {
        throw new Error('This Octomate server does not support habitat SSH. Check which version of Core is running.')
      }
      const api = new URL(metadata.resource)
      if (api.protocol !== 'https:' && !(api.protocol === 'http:' && ['localhost', '127.0.0.1', '[::1]'].includes(api.hostname))) {
        throw new Error('Habitat SSH requires an HTTPS or loopback API.')
      }
      if (!/^[0-9a-f-]{36}$/.test(threadId) || api.origin.includes("'")) throw new Error('Invalid SSH target')
      // Match the CLI's server-specific OpenSSH rule without putting the API URL in the SSH host.
      const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(api.origin))
      const server = Array.from(new Uint8Array(digest, 0, 16), byte => byte.toString(16).padStart(2, '0')).join('')
      const host = `${os.toLowerCase()}.${threadId}.${server}.octomate.invalid`
      return { directory, os, api, host, href: `vscode://vscode-remote/ssh-remote+${host}${path}?windowId=_blank` }
    },
  })
  const data = isFetching || error ? undefined : target
  const denied = error instanceof ApiError && error.status === 403

  return <dialog ref={dialog} className="trk-dialog trk-vscode" aria-labelledby="vscode-title"
    onCancel={event => { event.preventDefault(); close() }}>
    <div className="trk-dialog-layout">
      <aside className="trk-dialog-panel" {...drag}>
        <span className="trk-dialog-eyebrow">Remote-SSH</span>
        <h2 id="vscode-title">Open in VS&nbsp;Code</h2>
        <p className="trk-dialog-caption">{data?.api.host ?? location.host}</p>
      </aside>
      <div className="trk-dialog-main">
        <header className="trk-dialog-header" {...drag}>
          <span>{denied ? 'Access denied' : 'Workspace folder'}</span>
          <button type="button" className="trk-dialog-close hov-wash" aria-label="Close" onClick={close}>×</button>
        </header>
        {isFetching && <p role="status" className="trk-dialog-hint">Preparing your workspace…</p>}
        {error && <>
          <p role="alert" className="trk-dialog-hint">{error.message}</p>
          <div className="trk-dialog-actions">
            {denied ? <Button onClick={close}>Dismiss</Button> : <Button onClick={() => void refetch()}>Retry</Button>}
          </div>
        </>}
        {data && <>
          <code className="trk-vscode-folder">{data.directory}</code>
          <div className="trk-vscode-setup">
            <button type="button" aria-expanded={setupOpen} onClick={() => setSetupOpen(open => !open)}>
              <Disclose open={setupOpen} />Set up Remote-SSH on this computer
            </button>
            <Fold open={setupOpen}>
              <div inert={!setupOpen} aria-hidden={!setupOpen}>
                <p>Only needed once per Octomate server.</p>
                <p>Install Remote-SSH. In VS Code’s local User settings, enable <a href="vscode://settings/remote.SSH.remoteServerListenOnSocket">Remote Server Listen On Socket</a>. This applies to all SSH hosts in this profile.</p>
                <Command text={'"remote.SSH.remoteServerListenOnSocket": true'} label="Copy VS Code socket setting" />
                <p>Habitats require a Unix socket. If VS Code reports “Failed to parse remote port”, turn on this setting and reconnect.</p>
                <p>If prompted, choose <strong>{data.os === 'linux' ? 'Linux' : 'macOS'}</strong>. To skip the prompt, merge these rules into your VS Code User settings.</p>
                <Command text={'"remote.SSH.remotePlatform": { "macos.*.octomate.invalid": "macOS", "linux.*.octomate.invalid": "linux" }'} label="Copy VS Code platform rules" />
                <p>Run this command in a local terminal to authorize SSH access. The Octomate CLI adds an <code>Include</code> to <code>~/.ssh/config</code>.</p>
                <Command text={`octomate login --ssh --url '${data.api.origin}'`} label="Copy login command" />
                <p>To check the connection, print the workspace folder over SSH.</p>
                <Command text={`ssh -T ${data.host} pwd`} label="Copy SSH command" />
              </div>
            </Fold>
          </div>
          <div className="trk-dialog-actions">
            <a className="hov-panel" href={data.href} onClick={close}>Open in VS Code</a>
          </div>
        </>}
      </div>
    </div>
  </dialog>
}

function Command({ text, label }: { text: string; label: string }) {
  return <div className="trk-vscode-command"><code>{text}</code><CopyButton text={text} label={label} /></div>
}
