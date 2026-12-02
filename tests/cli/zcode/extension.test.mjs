import test from 'node:test';
import assert from 'node:assert/strict';
import { DesktopObserver } from '../../../cli/octomate_cli/tentacles/zcode/extension.mjs';

const item = id => ({ session: { sessionId: id, workspacePath: '/client/project' }, title: id, status: 'idle' });

test('discovers all pages and gives running sessions the eight subscription slots', async () => {
  const records = [];
  const watched = [];
  const items = Array.from({ length: 10 }, (_, i) => item(`s${i}`));
  items[9].status = 'running';
  const observer = new DesktopObserver({ log: { warn() {} }, sessions: {
    async listSessions({ cursor }) { return cursor ? { sessions: items.slice(5) } : { sessions: items.slice(0, 5), nextCursor: 'next' }; },
    async readRows() { return { logEpoch: 'e', revision: 1, rows: [], hasMore: false }; },
    onDidChangeRows({ sessionId }) { watched.push(sessionId); return { dispose() {} }; },
    onDidChangeConversation() { return { dispose() {} }; },
  } }, record => { records.push(record); });
  await observer.refresh();
  assert.equal(records.filter(record => record.kind === 'snapshot').length, 10);
  assert.equal(watched.length, 8);
  assert.ok(watched.includes('s9'));
  assert.equal(records.filter(record => record.delayed).length, 2);
  await observer.stop();
});

test('pagination crosses all history and rejects an epoch change midway', async () => {
  const records = [];
  let changed = false;
  const observer = new DesktopObserver({ log: { warn() {} }, sessions: {
    async readRows({ beforeRowId }) { return beforeRowId === undefined
      ? { logEpoch: 'e', revision: 1, rows: [{ rowId: 3 }], hasMore: true }
      : { logEpoch: changed ? 'new' : 'e', revision: 1, rows: [{ rowId: 1 }], hasMore: false }; },
  } }, record => { records.push(record); });
  await observer.history(item('s'));
  assert.deepEqual(records[0].rows.map(row => row.rowId), [1, 3]);
  changed = true;
  await observer.history(item('s'));
  assert.equal(records[1].kind, 'status');
  assert.equal(records[1].delayed, true);
});

test('same revision content updates flow, reset and stale cause full history reads', async () => {
  const records = [];
  let rowsListener;
  let reads = 0;
  const observer = new DesktopObserver({ log: { warn() {} }, sessions: {
    async listSessions() { return { sessions: [item('s')] }; },
    async readRows() { reads++; return { logEpoch: 'e', revision: 1, rows: [], hasMore: false }; },
    onDidChangeRows(_input, listener) { rowsListener = listener; return { dispose() {} }; },
    onDidChangeConversation() { return { dispose() {} }; },
  } }, record => { records.push(record); });
  await observer.refresh();
  for (const text of ['a', 'ab']) rowsListener({ kind: 'rows', logEpoch: 'e', revision: 1, upserted: [{ rowId: 1, text }] });
  assert.deepEqual(records.filter(record => record.kind === 'rows').map(record => record.rows[0].text), ['a', 'ab']);
  rowsListener({ kind: 'reset' });
  await Promise.all(observer.pending.values());
  rowsListener({ kind: 'stale' });
  await Promise.all(observer.pending.values());
  assert.equal(reads, 3);
  await observer.stop();
});

test('permission revocation disposes subscriptions and exposes unavailable health', async () => {
  const records = [];
  const health = [];
  let denied = false;
  let disposed = 0;
  const observer = new DesktopObserver({ log: { warn() {} }, sessions: {
    async listSessions() { if (denied) throw { code: 'not-granted' }; return { sessions: [item('s')] }; },
    async readRows() { return { logEpoch: 'e', revision: 1, rows: [], hasMore: false }; },
    onDidChangeRows() { return { dispose() { disposed++; } }; },
    onDidChangeConversation() { return { dispose() { disposed++; } }; },
  } }, record => records.push(record), (...args) => health.push(args));
  await observer.refresh();
  denied = true;
  await observer.refresh();
  assert.equal(disposed, 2);
  assert.equal(observer.subscriptions.size, 0);
  assert.match(health.at(-1)[1], /not-granted/);
  assert.equal(records.length, 1);
  await observer.stop();
});

test('remote sources refused by the host consume no subscription slots or journal rows', async () => {
  const watched = [];
  const records = [];
  const observer = new DesktopObserver({ log: { warn() {} }, sessions: {
    async listSessions() { return { sessions: [item('remote'), ...Array.from({ length: 8 }, (_, i) => item(`s${i}`))] }; },
    async readRows({ sessionId }) { if (sessionId === 'remote') throw { code: 'forbidden' }; return { logEpoch: 'e', revision: 1, rows: [], hasMore: false }; },
    onDidChangeRows({ sessionId }) { watched.push(sessionId); return { dispose() {} }; },
    onDidChangeConversation() { return { dispose() {} }; },
  } }, record => records.push(record));
  await observer.refresh();
  assert.equal(watched.length, 8);
  assert.ok(!watched.includes('remote'));
  assert.ok(records.every(record => record.session_id !== 'remote'));
  await observer.stop();
});

test('reset during a history read causes a second read before completion', async () => {
  let release;
  let reads = 0;
  const barrier = new Promise(resolve => { release = resolve; });
  const observer = new DesktopObserver({ log: { warn() {} }, sessions: {
    async readRows() { reads++; if (reads === 1) await barrier; return { logEpoch: 'e', revision: 1, rows: [], hasMore: false }; },
  } }, () => {});
  const first = observer.read(item('s'));
  const second = observer.read(item('s'));
  release();
  await Promise.all([first, second]);
  assert.equal(reads, 2);
  await observer.stop();
});
