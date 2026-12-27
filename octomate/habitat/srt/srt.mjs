import { spawn } from 'node:child_process';
import { readFile } from 'node:fs/promises';

const [sdk, settings, command, option] = process.argv.slice(1);
const { SandboxManager, SandboxRuntimeConfigSchema } = await import(sdk);
const policy = JSON.parse(await readFile(settings, 'utf8'));
if (option === '--credential') {
  // The first guest RPC may arrive in the same chunk as the launcher frame.
  let frame = Buffer.alloc(0);
  for await (const chunk of process.stdin.iterator({ destroyOnReturn: false })) {
    frame = Buffer.concat([frame, chunk]);
    const end = frame.indexOf(10);
    if (end === -1) continue;
    process.stdin.unshift(frame.subarray(end + 1));
    frame = frame.subarray(0, end);
    break;
  }
  const credential = JSON.parse(frame.toString());
  policy.network.tlsTerminate = {};
  policy.network.requireHostMatch = true;
  policy.network.filterRequest = request => {
    const bearer = request.headers.get('authorization') === `Bearer ${credential.placeholder}`;
    const apiKey = request.headers.get('x-api-key') === credential.placeholder;
    if (!bearer && !apiKey) {
      return { action: 'allow' };
    }
    const url = new URL(request.url);
    if (url.protocol !== 'https:' || request.method !== 'POST' ||
        !credential.endpoints.includes(url.origin + url.pathname)) {
      return { action: 'deny' };
    }
    const header = bearer ? ['Authorization', `Bearer ${credential.key}`] : ['x-api-key', credential.key];
    return { action: 'allow', setHeaders: [header] };
  };
}
const config = SandboxRuntimeConfigSchema.parse(policy);
if (option === '--credential' &&
    !(config.network.tlsTerminate && config.network.requireHostMatch && config.network.filterRequest)) {
  throw new Error('The installed SRT runtime does not support credential injection');
}

try {
  // The SDK checks deniedDomains before consulting this callback.
  await SandboxManager.initialize(config, async () => true);
  const wrapped = await SandboxManager.wrapWithSandbox(command);
  // Separate pipes prevent stdout's nonblocking flags from changing stdin.
  const child = spawn(wrapped, { shell: true, stdio: ['pipe', 'pipe', 'inherit'] });
  process.stdin.pipe(child.stdin);
  child.stdout.pipe(process.stdout);
  process.on('SIGTERM', () => child.kill('SIGTERM'));
  process.on('SIGINT', () => child.kill('SIGINT'));
  process.exitCode = await new Promise((resolve, reject) => {
    child.once('error', reject);
    child.once('exit', code => resolve(code ?? 1));
  });
} finally {
  process.stdin.destroy();
  await SandboxManager.reset();
}
