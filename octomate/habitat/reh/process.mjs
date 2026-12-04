import { spawn } from 'node:child_process';

process.stdin.setRawMode(true);
let child;
let input = '';
let stopping;
const send = value => process.stdout.write(JSON.stringify(value) + '\n');
const signal = name => {
  if (!child?.pid) return;
  try {
    process.kill(-child.pid, name);
  } catch (error) {
    if (error.code !== 'ESRCH') throw error;
  }
};
const stop = () => {
  if (!child) {
    send({ type: 'exit', code: 0, signal: null });
    process.stdin.pause();
    return;
  }
  signal('SIGTERM');
  stopping ??= setTimeout(() => signal('SIGKILL'), 2000);
};
const output = (stream, data) => {
  if (!send({ type: stream, data: data.toString('base64') })) {
    child.stdout.pause();
    child.stderr.pause();
  }
};
process.stdout.on('drain', () => {
  child?.stdout.resume();
  child?.stderr.resume();
});
const fail = error => {
  send({ type: 'error', message: error.message, code: error.code ?? null });
  stop();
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
      child.on('exit', () => signal('SIGKILL'));
      child.on('close', (code, signal) => {
        clearTimeout(stopping);
        send({ type: 'exit', code, signal });
        process.stdin.pause();
      });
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
      stop();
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
process.stdin.on('end', stop);
for (const name of ['SIGHUP', 'SIGTERM', 'SIGINT']) process.on(name, stop);
send({ type: 'ready' });
