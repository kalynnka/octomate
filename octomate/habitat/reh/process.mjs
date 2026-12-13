import { spawn } from 'node:child_process';
import { once } from 'node:events';

process.stdin.setRawMode(true);
let child;
let input = '';
let stopping;
let termination;
let reaping;
// Keep one frame in flight while core consumes the other, across both pipes.
const outputWindow = 2;
let pendingOutput = 0;
const send = value => process.stdout.write(JSON.stringify(value) + '\n');
const signal = async name => {
  if (!child?.pid) return;
  try {
    process.kill(-child.pid, name);
  } catch (error) {
    if (error.code === 'ESRCH') return;
    if (error.code !== 'EPERM') throw error;
    // Reap an exiting leader before retrying; preserve live or persistent denial.
    if (child.exitCode === null && child.signalCode === null) {
      try {
        await once(child, 'exit', { signal: AbortSignal.timeout(2000) });
      } catch {
        throw error;
      }
    }
    try {
      process.kill(-child.pid, name);
    } catch (retry) {
      if (retry.code !== 'ESRCH') throw retry;
    }
  }
};
const stop = async () => {
  if (!child || child.exitCode !== null || child.signalCode !== null) {
    if (!child) send({ type: 'exit', code: 0, signal: null });
    process.stdin.pause();
    return;
  }
  stopping ??= setTimeout(() => signal('SIGKILL').catch(fail), 2000);
  termination ??= signal('SIGTERM').catch(fail);
  await termination;
};
const output = (stream, data) => {
  pendingOutput++;
  if (!send({ type: stream, data: data.toString('base64') }) || pendingOutput >= outputWindow) {
    child.stdout.pause();
    child.stderr.pause();
  }
};
const resumeOutput = () => {
  if (pendingOutput >= outputWindow || process.stdout.writableNeedDrain) return;
  child?.stdout.resume();
  child?.stderr.resume();
};
process.stdout.on('drain', resumeOutput);
const fail = error => {
  send({ type: 'error', message: error.message, code: error.code ?? null });
  stop().catch(error => send({ type: 'error', message: error.message, code: error.code ?? null }));
  process.stdin.pause();
  process.exitCode = 1;
};
const receive = message => {
  switch (message.type) {
    case 'start':
      if (child) throw new Error('Process already started');
      child = spawn(message.command[0], message.command.slice(1), {
        cwd: message.cwd,
        env: {
          ...(message.envAllowlist === null
            ? process.env
            : Object.fromEntries(message.envAllowlist
              .filter(name => process.env[name] !== undefined)
              .map(name => [name, process.env[name]]))),
          ...message.env,
        },
        stdio: ['pipe', 'pipe', 'pipe'],
        detached: true,
      });
      child.on('spawn', () => send({ type: 'started' }));
      child.on('error', fail);
      child.stdin.on('error', error => {
        if (error.code !== 'EPIPE') fail(error);
      });
      child.stdout.on('data', data => output('stdout', data));
      child.stderr.on('data', data => output('stderr', data));
      child.stdout.on('end', () => send({ type: 'stdoutClosed' }));
      child.on('exit', () => { reaping = signal('SIGKILL').catch(fail); });
      child.on('close', async (code, signal) => {
        clearTimeout(stopping);
        await reaping;
        await termination;
        send({ type: 'exit', code, signal });
        // Core releases the terminal after draining the child's output.
      });
      break;
    case 'outputRead':
      pendingOutput--;
      resumeOutput();
      break;
    case 'input':
      child.stdin.write(Buffer.from(message.data, 'base64'), error => {
        send({ type: 'accepted', error: error?.code ?? null });
      });
      break;
    case 'endInput':
      child.stdin.end(() => send({ type: 'accepted', error: null }));
      break;
    case 'terminate':
      stop().catch(fail);
      break;
    default:
      throw new Error('Unknown process message');
  }
};
process.stdin.on('data', data => {
  input += data.toString();
  const lines = input.split('\n');
  input = lines.pop();
  try {
    for (const line of lines) receive(JSON.parse(line));
  } catch (error) {
    fail(error);
  }
});
const disconnect = () => {
  // No reader remains to acknowledge output and resume paused pipes.
  process.stdin.pause();
  child?.stdout.destroy();
  child?.stderr.destroy();
  stop().catch(fail);
};
process.stdin.on('end', disconnect);
for (const name of ['SIGHUP', 'SIGTERM', 'SIGINT']) process.on(name, disconnect);
send({ type: 'ready' });
