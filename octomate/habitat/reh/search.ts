import { isUtf8 } from 'node:buffer';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { closeSync, constants, fstatSync, openSync, readSync, realpathSync } from 'node:fs';
import { createRequire } from 'node:module';
import { basename, join, matchesGlob } from 'node:path';
import { json } from 'node:stream/consumers';

type Search = {
  roots: Record<string, string>;
  request: { query: string; case_sensitive: boolean; include: string[]; exclude: string[] };
};

const { roots, request } = await json(process.stdin) as Search;
const { rgPath } = createRequire(import.meta.url)('./node_modules/@vscode/ripgrep-universal');
const pattern = new RegExp(request.query.replace(/[.*+?^$()|[\]\\]/g, '\\$&'), request.case_sensitive ? 'gu' : 'giu');
const limit = 1000;
const maxFileBytes = 5 * 1024 * 1024;
const buffer = Buffer.allocUnsafe(maxFileBytes + 1);
const summary = { type: 'complete', matches: 0, files: 0, oversized: 0, max_file_bytes: maxFileBytes, truncated: false };

function accepts(path: string) {
  const matches = (glob: string) => matchesGlob(glob.includes('/') ? path : basename(path), glob);
  return (!request.include.length || request.include.some(matches)) && !request.exclude.some(matches);
}

async function* candidates(root: string) {
  // Positive rg globs override ignore rules, so apply user filters after enumeration.
  const child = spawn(rgPath, [
    '--files', '--null', '--hidden', '--no-config', '--no-ignore-parent', '--no-require-git',
    '--glob', '!.git', '--glob', '!.worktrees',
  ], { cwd: root, stdio: ['ignore', 'pipe', 'inherit'] });
  await once(child, 'spawn');
  const closed = once(child, 'close');
  let tail = '';
  try {
    for await (const chunk of child.stdout.setEncoding('utf8')) {
      const paths = (tail + chunk).split('\0');
      tail = paths.pop()!;
      for (const path of paths) yield path;
    }
    const [code] = await closed;
    if (code !== 0 && code !== 1) throw new Error('Workspace enumeration failed');
  } finally {
    if (child.exitCode === null) child.kill();
    await closed;
  }
}

function readText(path: string) {
  const fd = openSync(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    const info = fstatSync(fd);
    if (!info.isFile() || realpathSync.native(path) !== path) return;
    let size = 0;
    while (info.size <= maxFileBytes && size < buffer.length) {
      const count = readSync(fd, buffer, size, buffer.length - size, null);
      if (!count) break;
      size += count;
    }
    if (info.size > maxFileBytes || size > maxFileBytes) {
      summary.oversized++;
      return;
    }
    const bytes = buffer.subarray(0, size);
    if (!bytes.includes(0) && isUtf8(bytes)) return bytes.toString('utf8').replace(/^\uFEFF/, '');
  } finally {
    closeSync(fd);
  }
}

async function searchFile(path: string, text: string) {
  let line = 1;
  let offset = 0;
  let next = text.indexOf('\n');
  let first = true;
  for (const match of text.matchAll(pattern)) {
    if (summary.matches === limit) {
      summary.truncated = true;
      return;
    }
    while (next !== -1 && next < match.index) {
      offset = next + 1;
      next = text.indexOf('\n', offset);
      line++;
    }
    const start = match.index - offset;
    const end = start + match[0].length;
    let from = Math.max(offset, match.index - 80);
    let to = Math.min(next === -1 ? text.length : next, offset + end + 80);
    if (/[\uDC00-\uDFFF]/.test(text[from])) from--;
    if (/[\uD800-\uDBFF]/.test(text[to - 1])) to++;
    const result = {
      type: 'match', resource: { scheme: 'vscode-remote', authority: 'octomate', path },
      line, start, end, preview: text.slice(from, to).replace(/\r$/, ''), preview_start: from - offset,
    };
    if (!process.stdout.write(JSON.stringify(result) + '\n')) await once(process.stdout, 'drain');
    if (first) summary.files++;
    first = false;
    summary.matches++;
  }
}

for (const [volume, directory] of Object.entries(roots)) {
  const root = realpathSync.native(directory);
  for await (const path of candidates(root)) {
    if (!accepts(path)) continue;
    const text = readText(join(root, path));
    if (text) await searchFile('/' + volume + '/' + path, text);
    if (summary.truncated) break;
  }
  if (summary.truncated) break;
}
process.stdout.write(JSON.stringify(summary) + '\n');
