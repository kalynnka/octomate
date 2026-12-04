import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { createInterface } from 'node:readline';

const [directory] = process.argv.slice(1);
const minimumVersion = '1.143.17232';
const product = JSON.parse(await readFile(join(directory, 'product.json'), 'utf8'));
if (typeof product.version !== 'string'
    || !/^\d+(\.\d+){2,3}$/.test(product.version)
    || product.version.localeCompare(minimumVersion, 'en', { numeric: true }) < 0) {
  throw new Error(`Install VSCodium REH ${minimumVersion} or newer; found ${product.version}`);
}

const input = createInterface({ input: process.stdin });
const [line] = await once(input, 'line');
input.close();
const { runtime, data, token, socketPath } = JSON.parse(line);
await mkdir(runtime, { recursive: true, mode: 0o700 });
const session = await mkdtemp(join(runtime, 'reh-'));
const storage = data ?? session;
let child;
let stopping = false;
let timer;
const stop = () => {
  stopping = true;
  if (child && child.exitCode === null && child.signalCode === null) {
    child.kill('SIGTERM');
    timer = setTimeout(() => child.kill('SIGKILL'), 2000);
  }
};
process.stdin.once('end', stop);
process.once('SIGTERM', stop);
process.once('SIGINT', stop);
process.stdin.resume();

try {
  const tokenFile = join(session, 'token');
  await writeFile(tokenFile, token, { mode: 0o600 });
  await mkdir(join(session, 'tmp'), { mode: 0o700 });
  child = spawn(process.execPath, [
    join(directory, 'out/server-main.js'),
    ...(socketPath ? ['--socket-path', socketPath] : ['--host', '0.0.0.0', '--port', '0']),
    '--connection-token-file', tokenFile,
    '--server-data-dir', join(storage, 'data'),
    '--extensions-dir', join(storage, 'extensions'),
    '--disable-telemetry', '--disable-workspace-trust',
  ], {
    stdio: ['ignore', 'inherit', 'inherit'],
    env: { ...process.env, TMPDIR: join(session, 'tmp'), XDG_RUNTIME_DIR: join(session, 'tmp') },
  });
  if (stopping) stop();
  const [code] = await once(child, 'exit');
  process.exitCode = stopping ? 0 : (code || 1);
} finally {
  clearTimeout(timer);
  process.stdin.destroy();
  await rm(session, { recursive: true, force: true });
}
