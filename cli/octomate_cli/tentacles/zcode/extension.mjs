import { spawn } from 'node:child_process';
import { readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

/** Official read-only API consumer. A revision is a watermark, not a row dedup key. */
export class DesktopObserver {
  constructor(ctx, emit, health) {
    this.ctx = ctx;
    this.emit = emit;
    this.health = health;
    this.dirty = new Set();
    this.sessions = new Map();
    this.subscriptions = new Map();
    this.pending = new Map();
    this.closed = false;
    this.seen = new Set();
    this.refreshing = null;
  }

  async record(item, fields) {
    await this.emit({ version: 1, source: 'desktop', session_id: item.session.sessionId,
      cwd: item.session.workspacePath, title: item.title, ...fields });
  }

  async failed(item, error) {
    const detail = `ZCode observation unavailable: ${error.code ?? 'source-error'}`;
    this.ctx.log.warn(detail);
    this.health?.('unavailable', detail);
    if (item && error.code !== 'forbidden') await this.record(item, { kind: 'unavailable', detail });
    if (['not-granted', 'incompatible', 'disposed'].includes(error.code)) {
      for (const handles of this.subscriptions.values()) handles.forEach(handle => handle.dispose());
      this.subscriptions.clear();
    }
  }

  read(item) {
    const id = item.session.sessionId;
    this.dirty.add(id);
    if (this.pending.has(id)) return this.pending.get(id);
    const task = (async () => {
      do {
        this.dirty.delete(id);
        await this.history(item);
      } while (this.dirty.has(id) && !this.closed);
      return true;
    })().catch(async error => { await this.failed(item, error); return false; })
      .finally(() => this.pending.delete(id));
    this.pending.set(id, task);
    return task;
  }

  async history(item) {
    const rows = new Map();
    let beforeRowId;
    let watermark;
    do {
      const page = await this.ctx.sessions.readRows({ sessionId: item.session.sessionId,
        limit: 200, ...(beforeRowId === undefined ? {} : { beforeRowId }) });
      if (this.closed) return;
      const next = `${page.logEpoch}:${page.revision}`;
      if (watermark !== undefined && watermark !== next) {
        await this.record(item, { kind: 'status', delayed: true,
          detail: 'ZCode history changed during pagination; waiting for a consistent snapshot' });
        return;
      }
      watermark = next;
      for (const row of page.rows) rows.set(row.rowId, row);
      if (!page.hasMore) {
        await this.record(item, { kind: 'snapshot', log_epoch: page.logEpoch,
          revision: page.revision, historical: !this.seen.has(item.session.sessionId),
          rows: [...rows.values()].sort((a, b) => a.rowId - b.rowId) });
        this.seen.add(item.session.sessionId);
        return;
      }
      const oldest = Math.min(...page.rows.map(row => row.rowId));
      if (!Number.isFinite(oldest) || (beforeRowId !== undefined && oldest >= beforeRowId)) {
        throw new Error('ZCode row pagination did not advance');
      }
      beforeRowId = oldest;
    } while (!this.closed);
  }

  refresh() {
    this.refreshDirty = true;
    if (this.refreshing) return this.refreshing;
    this.refreshing = (async () => {
      do {
        this.refreshDirty = false;
        await this.discover();
      } while (this.refreshDirty && !this.closed);
    })().catch(error => this.failed(null, error))
      .finally(() => { this.refreshing = null; });
    return this.refreshing;
  }

  async discover() {
    const discovered = new Map();
    const cursors = new Set();
    let cursor;
    do {
      const page = await this.ctx.sessions.listSessions({ archived: 'include', limit: 200,
        ...(cursor ? { cursor } : {}) });
      if (this.closed) return;
      for (const item of page.sessions) discovered.set(item.session.sessionId, item);
      cursor = page.nextCursor;
      if (cursor && cursors.has(cursor)) throw new Error('ZCode session pagination did not advance');
      cursors.add(cursor);
    } while (cursor);
    this.sessions = discovered;
    const ordered = [...discovered.values()].sort((a, b) =>
      Number(['running', 'needs_attention'].includes(b.status)) -
      Number(['running', 'needs_attention'].includes(a.status)));
    const readable = [];
    for (const item of ordered) {
      if (this.closed) return;
      // readRows applies the host's local-source authorization before subscribing.
      if (await this.read(item)) readable.push(item);
    }
    const selected = new Set(readable.slice(0, 8).map(item => item.session.sessionId));
    for (const [id, handles] of this.subscriptions) {
      if (!selected.has(id)) {
        handles.forEach(handle => handle.dispose());
        this.subscriptions.delete(id);
      }
    }
    for (const item of readable) {
      if (this.closed) return;
      const id = item.session.sessionId;
      if (!selected.has(id)) {
        await this.record(item, { kind: 'status', delayed: true,
          detail: 'ZCode sync delayed: history is polled every 15 seconds' });
        continue;
      }
      if (this.subscriptions.has(id)) continue;
      const onError = error => { void this.failed(item, error); };
      const rows = this.ctx.sessions.onDidChangeRows({ sessionId: id }, event => {
        if (event.kind !== 'rows') { void this.read(item); return; }
        void this.record(item, { kind: 'rows', log_epoch: event.logEpoch,
          revision: event.revision, rows: event.upserted }).catch(onError);
        // A complete read, not this partial event, authorizes terminal settlement.
        if (event.upserted.some(row => row.kind === 'turnHeader' && row.state !== 'running')) {
          void this.read(item);
        }
      }, onError);
      const state = this.ctx.sessions.onDidChangeConversation({ sessionId: id }, event => {
        void this.record(item, { kind: 'status', phase: event.phase,
          log_epoch: event.logEpoch, revision: event.revision }).catch(onError);
        if (!['running', 'prewarming'].includes(event.phase)) void this.read(item);
      }, onError);
      this.subscriptions.set(id, [rows, state]);
    }
  }

  async start() {
    this.list = this.ctx.sessions.onDidChangeList(() => { void this.refresh(); },
      error => { void this.failed(null, error); });
    this.timer = setInterval(() => { void this.refresh(); }, 15000);
    await this.refresh();
  }

  async stop() {
    this.closed = true;
    clearInterval(this.timer);
    this.list?.dispose();
    for (const handles of this.subscriptions.values()) handles.forEach(handle => handle.dispose());
    this.subscriptions.clear();
    await Promise.allSettled([...this.pending.values(), this.refreshing]);
  }
}

let observer;
let child;
export async function activate(ctx) {
  const config = JSON.parse(readFileSync(join(ctx.extension.path, 'relay.json'), 'utf8'));
  child = spawn(config.command, config.args, { stdio: ['pipe', 'ignore', 'pipe'], cwd: ctx.extension.path });
  const status = (state, detail) => writeFileSync(join(ctx.extension.path, 'status.json'),
    JSON.stringify({ state, detail, updatedAt: new Date().toISOString() }), { mode: 0o600 });
  child.stderr.on('data', data => ctx.log.warn(String(data)));
  child.on('error', error => { status('unavailable', error.code); void observer?.stop(); });
  child.on('exit', code => { status('stopped', `relay exit ${code}`); void observer?.stop(); });
  child.stdin.on('error', error => { status('unavailable', error.code); void observer?.stop(); });
  observer = new DesktopObserver(ctx, record => new Promise((resolve, reject) => {
    child.stdin.write(`${JSON.stringify(record)}\n`, error => error ? reject(error) : resolve());
    status(record.kind === 'unavailable' ? 'unavailable' : 'observing', record.detail ?? null);
  }), status);
  await observer.start();
}

export async function deactivate() {
  await observer?.stop();
  child?.stdin.end();
}
