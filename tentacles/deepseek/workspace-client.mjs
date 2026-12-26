import { Socket } from 'node:net';

export const inject = ['tools', 'execHosts'];

export async function apply(ctx, config) {
  const socket = new Socket({ fd: config.fd, readable: true, writable: true });
  const ended = new Promise((resolve) => {
    socket.once('error', resolve);
    socket.once('close', () => resolve(new Error('Workspace disconnected')));
  });
  const handle = ctx.execHosts.handle('workspace');
  const unregister = ctx.execHosts.register(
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
  const { cwd } = await ctx.execHosts.capabilities(handle, {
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
