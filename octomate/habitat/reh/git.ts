import { execFile } from 'node:child_process';
import { lstatSync, readFileSync, readdirSync, realpathSync, unlinkSync } from 'node:fs';
import { dirname, join, relative, resolve } from 'node:path';

type DiffRequest = {
  repository: string;
  scope: 'staged' | 'unstaged' | 'conflict' | 'untracked';
  path: string;
  original: string | null;
  context: 3 | 20;
};
type Counts = { additions: number; deletions: number } | { binary: true };
type GitUpdate = Pick<DiffRequest, 'repository' | 'scope'> & {
  action: 'stage' | 'unstage' | 'discard';
  paths: string[];
};
type Change = { status: string; path: string; original: string | null; staged?: Counts; unstaged?: Counts };

const [checkout, request, size] = process.argv.slice(1);
const limit = Number(size);
const controller = new AbortController();
process.once('SIGTERM', () => controller.abort());
const denied = new Error('Unsupported repository or file');
const tooLarge = new Error('Review limit exceeded');

function git(cwd: string, args: string[], input?: string): Promise<string> {
  const checking = args[0] === 'check-ignore';
  return new Promise((accept, reject) => {
    const child = execFile('git', [
      '--no-pager', '--git-dir=.git', '--work-tree=.',
      '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null', '-c', 'core.untrackedCache=false',
      ...args,
    ], {
      cwd, maxBuffer: limit, signal: controller.signal,
      env: {
        PATH: process.env.PATH, LC_ALL: 'C', GIT_CONFIG_NOSYSTEM: '1', GIT_CONFIG_GLOBAL: '/dev/null',
        GIT_OPTIONAL_LOCKS: '0', GIT_LITERAL_PATHSPECS: checking ? '0' : '1', GIT_TERMINAL_PROMPT: '0', GIT_ALLOW_PROTOCOL: '',
      },
    }, (error, stdout) => {
      if (!error || (error.code === 1 && (checking || args[1] === '--no-index'))) accept(stdout);
      else reject(error.code === 'ERR_CHILD_PROCESS_STDIO_MAXBUFFER' ? tooLarge : error);
    });
    if (input !== undefined) child.stdin?.on('error', reject).end(input);
  });
}

function metadataPath(file: string, prefix: string): string {
  const info = lstatSync(file);
  if (!info.isFile() || info.size > 4096) throw denied;
  const content = readFileSync(file, 'utf8').trimEnd();
  if (!content.startsWith(prefix)) throw denied;
  const path = resolve(dirname(file), content.slice(prefix.length));
  if (realpathSync(path) !== path) throw denied;
  return path;
}

async function checkRepository(repository: string) {
  if (!lstatSync(repository).isDirectory()) throw denied;
  const marker = join(repository, '.git');
  const info = lstatSync(marker, { throwIfNoEntry: false });
  let common = marker;
  let admin = marker;
  if (repository === '.' && checkout === 'worktree' && info?.isFile()) {
    common = resolve('../../.git');
    admin = metadataPath(marker, 'gitdir: ');
    if (dirname(admin) !== join(common, 'worktrees')
        || metadataPath(join(admin, 'commondir'), '') !== common) throw denied;
    for (const name of ['HEAD', 'index']) {
      if (lstatSync(join(admin, name), { throwIfNoEntry: false })?.isSymbolicLink()) throw denied;
    }
  } else if (!info?.isDirectory() || lstatSync(join(common, 'commondir'), { throwIfNoEntry: false })) {
    throw denied;
  }
  for (const name of ['config', 'objects', 'refs', 'HEAD', 'index', 'objects/info']) {
    if (lstatSync(join(common, name), { throwIfNoEntry: false })?.isSymbolicLink()) throw denied;
  }
  if (lstatSync(join(common, 'objects/info/alternates'), { throwIfNoEntry: false })) throw denied;
  for (const file of [resolve(common, 'config'), resolve(admin, 'config.worktree')]) {
    const config = lstatSync(file, { throwIfNoEntry: false });
    if (!config) continue;
    if (!config.isFile()) throw denied;
    const keys = await git(repository, ['config', '--file', file, '--no-includes', '--name-only', '--list']);
    if (/^(filter\.|include(if)?\.)/im.test(keys)) throw denied;
    if (!/^extensions\.worktreeconfig$/im.test(keys)) break;
  }
}

async function status(repository: string, paths: string[] = []) {
  const output = await git(repository, [
    'status', '--porcelain=v1', '-z', '--branch', '--renames', '--ignore-submodules=all', '--untracked-files=all', '--', ...paths,
  ]);
  const [head, ...records] = output.split('\0');
  const files: Change[] = [];
  for (let i = 0; i < records.length - 1; i++) {
    const status = records[i].slice(0, 2);
    const path = records[i].slice(3);
    // Porcelain -z puts the destination first and the source in the next record.
    const original = /[RC]/.test(status) ? records[++i] : null;
    if (path.endsWith('/')) continue;
    files.push({ status, path, original });
    if (files.length > 10000) throw tooLarge;
  }
  return { repository, branch: head.slice(3).replace(/^No commits yet on /, ''), files };
}

function matches(status: string, scope: DiffRequest['scope']) {
  if (status === '??') return scope === 'untracked';
  if (status.includes('U') || status === 'AA' || status === 'DD') return scope === 'conflict';
  return (scope === 'staged' && status[0] !== ' ') || (scope === 'unstaged' && status[1] !== ' ');
}

const diffOptions = ['--no-color', '--no-ext-diff', '--no-textconv'];
const trackedOptions = [...diffOptions, '--ignore-submodules=all', '--find-renames'];

async function statistics(repository: string, files: Change[], side: 'staged' | 'unstaged') {
  const selected = new Map(files.filter(file => matches(file.status, side)).map(file => [file.path, file]));
  if (!selected.size) return;
  const cached = side === 'staged' ? ['--cached'] : [];
  const output = await git(repository, ['diff', ...trackedOptions, ...cached, '--numstat', '-z', '--']);
  const records = output.split('\0');
  for (let i = 0; i < records.length - 1; i++) {
    const record = records[i];
    const first = record.indexOf('\t');
    const second = record.indexOf('\t', first + 1);
    // A rename has an empty path field followed by two NUL-delimited paths.
    let path = record.slice(second + 1);
    if (!path) {
      i += 2;
      path = records[i];
    }
    const file = selected.get(path);
    if (!file) continue;
    file[side] = record[0] === '-' ? { binary: true } : {
      additions: Number(record.slice(0, first)), deletions: Number(record.slice(first + 1, second)),
    };
  }
}

async function ignored(directory: string) {
  if (realpathSync(directory) !== resolve(directory)) throw denied;
  let repository = directory;
  while (!lstatSync(join(repository, '.git'), { throwIfNoEntry: false })) {
    if (repository === '.') return [];
    repository = dirname(repository);
  }
  await checkRepository(repository);
  const prefix = './' + (repository === directory ? '' : relative(repository, directory) + '/');
  const names = readdirSync(directory).filter(name => name !== '.git');
  if (!names.length) return [];
  const input = names.map(name => prefix + name + '\0').join('');
  const output = await git(repository, ['check-ignore', '-z', '--stdin'], input);
  return output.split('\0').filter(Boolean).map(path => path.slice(prefix.length));
}

async function changes() {
  const repositories = [];
  let bytes = 0;
  const children = readdirSync('.', { withFileTypes: true })
    .filter(entry => entry.isDirectory() && !['.git', '.worktrees'].includes(entry.name));
  for (const directory of ['.', ...children.map(entry => entry.name)]) {
    const marker = lstatSync(join(directory, '.git'), { throwIfNoEntry: false });
    if (!marker || (directory !== '.' && marker.isFile())) continue;
    await checkRepository(directory);
    const repo = await status(directory);
    await Promise.all([statistics(directory, repo.files, 'staged'), statistics(directory, repo.files, 'unstaged')]);
    bytes += Buffer.byteLength(JSON.stringify(repo));
    if (bytes > limit) throw tooLarge;
    repositories.push(repo);
  }
  return repositories;
}

async function diff({ repository, path, original, context, scope }: DiffRequest) {
  await checkRepository(repository);
  const paths = original === null ? [path] : [path, original];
  const { files } = await status(repository, paths);
  const file = files.find(item => item.path === path && matches(item.status, scope));
  if (!file && scope !== 'untracked') return '';
  if (!file || (scope === 'staged' && file.original !== original)) throw denied;
  const lines = '-U' + context;
  if (scope === 'untracked') {
    const target = resolve(repository, path);
    if (realpathSync(target) !== target || !lstatSync(target).isFile()) throw denied;
    return git(repository, ['diff', '--no-index', ...diffOptions, lines, '--', '/dev/null', './' + path]);
  }
  const flags = scope === 'staged' ? ['--cached'] : scope === 'conflict' ? ['--ours'] : [];
  return git(repository, ['diff', ...trackedOptions, lines, ...flags, '--', ...paths]);
}

async function update({ repository, action, scope, paths }: GitUpdate) {
  await checkRepository(repository);
  const { files } = await status(repository);
  const current = new Map(files.filter(file => matches(file.status, scope)).map(file => [file.path, file]));
  const selected = new Set<string>();
  for (const path of paths) {
    const file = current.get(path);
    if (!file || lstatSync(join(repository, path), { throwIfNoEntry: false })?.isDirectory()) throw denied;
    selected.add(path);
    if (action === 'unstage' && file.status[0] === 'R' && file.original) selected.add(file.original);
  }
  if (action === 'discard') {
    if (scope === 'untracked') {
      const target = resolve(repository, paths[0]);
      if (realpathSync(target) !== target || !lstatSync(target).isFile()) throw denied;
      unlinkSync(target);
    } else {
      await git(repository, ['restore', '--worktree', '--', paths[0]]);
    }
  } else {
    const args = action === 'stage' ? ['add', '-A'] : ['reset', '-q'];
    await git(repository, [...args, '--pathspec-from-file=-', '--pathspec-file-nul'], [...selected].join('\0') + '\0');
  }
  return null;
}

try {
  const target: DiffRequest | GitUpdate | { directory: string } | null = JSON.parse(request);
  const result = !target ? await changes() : 'directory' in target ? await ignored(target.directory)
    : 'action' in target ? await update(target) : await diff(target);
  if (typeof result === 'string' && result.split('\n').length > 10001) throw tooLarge;
  const output = JSON.stringify(result);
  if (Buffer.byteLength(output) > limit) throw tooLarge;
  process.stdout.write(output);
} catch (error) {
  controller.abort();
  process.exitCode = error === denied ? 2 : error === tooLarge ? 3 : 1;
}
