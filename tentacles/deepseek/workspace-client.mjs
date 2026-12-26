import { createRequire } from 'node:module';
import { Socket } from 'node:net';
import { pathToFileURL } from 'node:url';

export const inject = ['tools'];

export async function apply(ctx, config) {
  const require = createRequire(config.executable);
  const { ExecHostRegistry } = await import(
    pathToFileURL(require.resolve('@deepseek-ai/dsh-exec-host')).href
  );
  class WorkspaceHosts extends ExecHostRegistry {
    define(fn, options) {
      const run = super.define(fn, options);
      return (id, args, call) => {
        // DSH drops host-local grants on remote calls. These paths are guest mounts.
        if (id !== handle || call.sandbox?.mode !== 'workspace-write')
          return run(id, args, call);
        return run(id, args, {
          ...call,
          sandbox: {
            ...call.sandbox,
            additionalWritableRoots: config.additional_dirs,
          },
        });
      };
    }
  }
  const hosts = new WorkspaceHosts(ctx, ExecHostRegistry.Config({}));
  const socket = new Socket({ fd: config.fd, readable: true, writable: true });
  const ended = new Promise((resolve) => {
    socket.once('error', resolve);
    socket.once('close', () => resolve(new Error('Workspace disconnected')));
  });
  const handle = hosts.handle('workspace');
  const unregister = hosts.register(
    { handle, displayName: 'Workspace' },
    {
      async open() {
        return {
          input: socket,
          output: socket,
          ended,
          security: { kind: 'authenticated-transport' },
          close: () => socket.destroy(),
        };
      },
    },
  );
  const controller = new AbortController();
  ctx.on('dispose', () => {
    controller.abort();
    unregister();
    socket.destroy();
  });

  // Pin every session, including children. DSH compares tool identities between
  // declaration and execution, so each definition needs a stable bound view.
  const { cwd } = await hosts.capabilities(handle, {
    signal: controller.signal,
  });
  const target = { id: handle, cwd };
  const bound = new WeakMap();
  function bind(tool) {
    if (!tool || tool.host === 'independent' || tool.host === 'explicit')
      return tool;
    if (!bound.has(tool)) {
      bound.set(
        tool,
        Object.create(tool, {
          origin: { value: tool },
          resolveHost: { value: () => target },
        }),
      );
    }
    return bound.get(tool);
  }
  ctx.tools.setHosts({
    include(root) {
      this.root = root;
      return () => {
        this.root = undefined;
      };
    },
    get(name, scope) {
      return bind(this.root.get(name, scope));
    },
    getAll(scope) {
      return this.root.getAll(scope).map(bind);
    },
  });
  process.stdout.write('octomate: workspace ready\n');
}
