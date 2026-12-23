import type { Snapshot, Thread, ThreadList } from '../api/codex';

// Separate from Antigravity's store. No bearer tokens, draft uploads, actions,
// answers, queues, download tickets, or live steering state are persisted.
const DB = 'agypocket-codex-v1';
const DAY = 86400000;
const ENABLE_KEY = 'agypocket-codex-cache';
const POLICY_KEY = 'agypocket-codex-cache-policy-v1';
const RESET_KEY = 'agypocket-codex-cache-reset';
export type CachePolicy = Readonly<{ count: number | null; days: number | null }>;
export const DEFAULT_POLICY: CachePolicy = Object.freeze({ count: 40, days: 7 });
export const MAX_SETTING = 999999;

export function validSetting(value: unknown): value is number | null {
  return value === null || typeof value === 'number' && Number.isInteger(value) && value > 0 && value <= MAX_SETTING;
}

function readPolicy(): CachePolicy {
  try {
    const data = JSON.parse(localStorage.getItem(POLICY_KEY) || 'null');
    if (data && validSetting(data.count) && validSetting(data.days)) {
      return Object.freeze({ count: data.count, days: data.days });
    }
  } catch { /* Old or inaccessible preferences. */ }
  return DEFAULT_POLICY;
}

function readEnabled() {
  try { return localStorage.getItem(ENABLE_KEY) !== 'off'; } catch { return true; }
}

export function describePolicy({ count, days }: CachePolicy) {
  return [count === null ? '不限数量' : `最多 ${count} 个`, days === null ? '永久保留' : `保留 ${days} 天`].join(' · ');
}

const MB = 1024 * 1024;
const limits = {
  history: [Infinity, Infinity],
  index: [1, 2 * MB],
  thumb: [180, 32 * MB],
};
type Kind = keyof typeof limits;
type Meta = { key: string; kind: Kind; saved: number; size: number };
export type CacheInventory = { bytes: number; saved: number[] };
export function countToRemove({ saved }: CacheInventory, { count, days }: CachePolicy) {
  const cutoff = days === null ? -Infinity : Date.now() - days * DAY;
  const current = saved.reduce((sum, stamp) => sum + Number(stamp > cutoff), 0);
  return saved.length - Math.min(current, count ?? Infinity);
}
type Saved<T> = { value: T; saved: number };
type Page = Saved<Snapshot>;
const observers = new Set<() => void>();
let opening: Promise<IDBDatabase> | null = null;
let generation = 0;

function database() {
  if (opening) return opening;
  opening = new Promise<IDBDatabase>((resolve, reject) => {
    const req = indexedDB.open(DB, 1);
    req.onupgradeneeded = () => {
      req.result.createObjectStore('meta', { keyPath: 'key' });
      req.result.createObjectStore('data');
    };
    req.onerror = () => reject(req.error);
    req.onblocked = () => reject(new Error('Cache in use'));
    req.onsuccess = () => {
      const db = req.result;
      db.onversionchange = () => { db.close(); opening = null; };
      resolve(db);
    };
  });
  opening.catch(() => { opening = null; });
  return opening;
}

function done(tx: IDBTransaction) {
  return new Promise<void>((resolve, reject) => {
    tx.oncomplete = () => resolve();
    tx.onabort = tx.onerror = () => reject(tx.error);
  });
}

export async function clearCodexCache() {
  generation++;
  for (const listener of observers) listener();
  try { localStorage.setItem(RESET_KEY, String(Date.now())); } catch { /* local tab only */ }
  if (typeof indexedDB === 'undefined') return false;
  try {
    const tx = (await database()).transaction(['meta', 'data'], 'readwrite');
    tx.objectStore('meta').clear();
    tx.objectStore('data').clear();
    await done(tx);
    return true;
  } catch { return false; }
}

export function historyOnly(page: Snapshot): Snapshot {
  return {
    thread: { ...page.thread, status: 'idle', sync_seq: 0 },
    items: page.items.map(item => ({
      id: item.id, role: item.role, label: item.label, text: item.text,
      ...(item.received_at ? { received_at: item.received_at } : {}),
      ...(item.sent_at ? { sent_at: item.sent_at } : {}),
      ...(item.delivery ? { delivery: item.delivery } : {}),
      status: item.status === 'streaming' || item.status === 'inProgress' ? 'cached' : item.status,
      ...(item.images ? { images: item.images } : {}),
      ...(item.attachments ? {
        attachments: item.attachments.map(({ name, size, expires_at }) => ({ name, size, expires_at })),
      } : {}),
      ...(item.files ? { files: item.files.map(({ handle, name, size, turn }) => ({ handle, name, size, turn })) } : {}),
    })),
    next_cursor: page.next_cursor, queue: [], telemetry: null,
  };
}

// Only splice previously opened older pages when their boundary is present in
// the server's latest page. A rollback, new account or missing range wins.
export function joinHistory(old: Snapshot | null | undefined, fresh: Snapshot): Snapshot {
  if (!old || old.thread.id !== fresh.thread.id || !fresh.items.length) return fresh;
  // The gateway retires hook receipts after a day. A phone with a longer
  // cache policy may keep an acknowledged bubble only between two surviving,
  // adjacent native items. A rollback, reordering or missing anchor wins.
  if (old.items.some(m => m.delivery === 'relay')) {
    const native = new Map(fresh.items.map((m, i) => [m.id, i]));
    const insert = new Map<number, Snapshot['items']>();
    for (let i = 1; i < old.items.length - 1; i++) {
      const item = old.items[i];
      if (item.delivery !== 'relay' || !item.received_at || native.has(item.id) ||
          Date.now() - item.received_at * 1000 < DAY - 60000) continue;
      const before = native.get(old.items[i - 1].id);
      const start = i;
      while (old.items[i + 1]?.delivery === 'relay' && !native.has(old.items[i + 1].id)) i++;
      if (before !== undefined && native.get(old.items[i + 1]?.id) === before + 1) {
        insert.set(before, old.items.slice(start, i + 1));
      }
    }
    if (insert.size) fresh = { ...fresh, items: fresh.items.flatMap((m, i) => [m, ...(insert.get(i) || [])]) };
  }
  if (!fresh.next_cursor) return fresh;
  const start = old.items.findIndex(item => item.id === fresh.items[0].id);
  if (start <= 0) return fresh;
  const latest = new Set(fresh.items.map(item => item.id));
  const earlier = old.items.slice(0, start);
  if (earlier.some(item => latest.has(item.id))) return fresh;
  return { ...fresh, next_cursor: old.next_cursor, items: [...earlier, ...fresh.items] };
}

export class CodexCache {
  private pages = new Map<string, Page>();
  private pending = new Map<string, ReturnType<typeof setTimeout>>();
  private visible = new Set<string>();
  private authorized = false;
  private active = true;
  private scope: string;
  private directory: Thread[] = [];
  private directorySaved = 0;
  private enabled = readEnabled();
  private policy = readPolicy();
  private writeFailed = false;
  private resets = new Set<() => void>();
  private known = new Set<string>();
  private listeners = new Set<() => void>();

  constructor(scope: string) {
    this.scope = /^[a-f0-9]{32}$/.test(scope) ? scope : '';
  }

  available = () => Boolean(this.scope && typeof indexedDB !== 'undefined');
  persistent = () => this.enabled && this.available();
  preferences = () => this.policy;
  storageError = () => this.writeFailed;
  async inventory(): Promise<CacheInventory | null> {
    if (!this.persistent()) return null;
    try {
      const tx = (await database()).transaction('meta');
      const query = tx.objectStore('meta').getAll();
      await done(tx);
      const rows = (query.result as Meta[]).filter(row => row.key.startsWith(this.scope + '/'));
      return {
        bytes: rows.reduce((sum, row) => sum + row.size, 0),
        saved: rows.filter(row => row.kind === 'history').map(row => row.saved),
      };
    } catch { return null; }
  }

  private fresh(saved: number) {
    return this.policy.days === null || Date.now() - saved < this.policy.days * DAY;
  }

  private applyPolicy(next: CachePolicy) {
    this.policy = next;
    this.trimMemory();
    if (!this.fresh(this.directorySaved)) this.directory = [];
    this.notify(new Set(this.known));
    return this.trim();
  }

  async configure(next: CachePolicy) {
    if (!validSetting(next.count) || !validSetting(next.days)) return false;
    const policy = Object.freeze({ count: next.count, days: next.days });
    try { localStorage.setItem(POLICY_KEY, JSON.stringify(policy)); } catch { return false; }
    await this.applyPolicy(policy);
    return true;
  }

  async optIn(enabled: boolean) {
    try { localStorage.setItem(ENABLE_KEY, enabled ? 'on' : 'off'); } catch { return false; }
    this.enabled = enabled;
    const ok = enabled || await clearCodexCache();
    this.notify(new Set());
    return ok;
  }

  subscribe = (fn: () => void) => { this.listeners.add(fn); return () => { this.listeners.delete(fn); }; };
  onReset = (fn: () => void) => { this.resets.add(fn); return () => { this.resets.delete(fn); }; };
  savedIds = () => this.known;
  private notify(next: Set<string>) {
    this.known = next;
    for (const fn of this.listeners) fn();
  }

  start = () => {
    this.active = true;
    observers.add(this.reset);
    const flush = () => this.flush();
    const sync = (event: StorageEvent) => {
      if (event.key === RESET_KEY) {
        generation++;
        this.reset();
        return;
      }
      if (event.key === ENABLE_KEY || event.key === null) {
        this.enabled = readEnabled();
        this.reset();
      }
      if (event.key === POLICY_KEY || event.key === null) void this.applyPolicy(readPolicy());
    };
    window.addEventListener('pagehide', flush);
    window.addEventListener('storage', sync);
    return () => {
      this.flush();
      this.active = false;
      observers.delete(this.reset);
      window.removeEventListener('pagehide', flush);
      window.removeEventListener('storage', sync);
    };
  };

  private reset = () => {
    for (const id of this.pending.values()) clearTimeout(id);
    this.pending.clear();
    this.pages.clear();
    this.directory = [];
    this.writeFailed = false;
    this.notify(new Set());
    for (const fn of this.resets) fn();
  };

  authorize(ids: string[]) {
    this.authorized = true;
    this.visible = new Set(ids);
    for (const id of this.pages.keys()) {
      if (!this.visible.has(id)) this.forget(id);
    }
    this.directory = this.directory.filter(row => this.visible.has(row.id));
    if (this.scope) void this.trim();
  }

  forget(id: string) {
    this.visible.delete(id);
    this.pages.delete(id);
    clearTimeout(this.pending.get(id));
    this.pending.delete(id);
    this.directory = this.directory.filter(row => row.id !== id);
    if (this.known.has(id)) {
      const next = new Set(this.known);
      next.delete(id);
      this.notify(next);
    }
  }

  private key(kind: Kind, id: string) { return [this.scope, kind, id].join('/'); }

  private async read<T>(kind: Kind, id: string): Promise<Saved<T> | null> {
    if (!this.scope || !this.enabled) return null;
    const at = generation;
    try {
      const request = (await database()).transaction('data').objectStore('data').get(this.key(kind, id));
      const row = await new Promise<Saved<T> | undefined>((resolve, reject) => {
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error);
      });
      return row && this.enabled && this.fresh(row.saved) && at === generation ? row : null;
    } catch { return null; }
  }

  // Evict by metadata without loading old image blobs into phone memory.
  private async trim(add?: { kind: Kind; id: string; data: Saved<unknown>; size: number }) {
    if (!this.persistent()) return;
    const at = generation;
    try {
      const db = await database();
      if (generation !== at || !this.enabled) return;
      const tx = db.transaction(['meta', 'data'], 'readwrite');
      const meta = tx.objectStore('meta');
      const data = tx.objectStore('data');
      if (add) {
        const key = this.key(add.kind, add.id);
        meta.put({ key, kind: add.kind, size: add.size, saved: add.data.saved });
        data.put(add.data, key);
      }
      const query = meta.getAll();
      const known = new Set<string>();
      const evicted = new Map<string, number>();
      query.onsuccess = () => {
        const retained = new Set<string>();
        const used = { history: [0, 0], index: [0, 0], thumb: [0, 0] };
        const latest = add && this.key(add.kind, add.id);
        // Process history before thumbnails. A preference change before the
        // first catalog response must not treat an empty allowlist as final.
        const rows = (query.result as Meta[]).sort((a, b) =>
          Number(b.kind === 'history') - Number(a.kind === 'history') ||
          b.saved - a.saved || Number(b.key === latest) - Number(a.key === latest));
        for (const m of rows) {
          const [scope, , tid] = m.key.split('/');
          const count = used[m.kind], max = limits[m.kind];
          const limit = m.kind === 'history' ? this.policy.count ?? Infinity : max?.[0];
          if (!count || scope !== this.scope || !this.fresh(m.saved) ||
            (this.authorized && m.kind !== 'index' && !this.visible.has(tid)) ||
            (m.kind === 'thumb' && !retained.has(tid)) ||
            count[0] >= limit || count[1] + m.size > max[1]) {
            meta.delete(m.key);
            data.delete(m.key);
            if (m.kind === 'history' && scope === this.scope) evicted.set(tid, m.saved);
          } else {
            count[0]++; count[1] += m.size;
            if (m.kind === 'history') {
              retained.add(tid);
              if (this.visible.has(tid)) known.add(tid);
            }
          }
        }
      };
      await done(tx);
      if (at !== generation || !this.enabled) return;
      for (const [id, saved] of evicted) {
        const page = this.pages.get(id);
        if (page && page.saved <= saved && !this.pending.has(id)) this.pages.delete(id);
      }
      const recovered = this.writeFailed && add?.kind === 'history';
      if (recovered) this.writeFailed = false;
      if (recovered || known.size !== this.known.size || [...known].some(t => !this.known.has(t))) {
        this.notify(known);
      }
    } catch {
      if (at === generation && !this.writeFailed && (!add || add.kind === 'history')) {
        this.writeFailed = true;
        this.notify(new Set(this.known));
      }
    }
  }

  private write(kind: Kind, id: string, data: Saved<unknown>) {
    if (!this.scope || !this.enabled) return;
    const size = data.value instanceof Blob ? data.value.size : new Blob([JSON.stringify(data.value)]).size;
    if (kind === 'history' || size <= 2 * MB) void this.trim({ kind, id, data, size });
  }

  peek(id: string) {
    const page = this.pages.get(id);
    return page && this.visible.has(id) && this.fresh(page.saved) ? page : null;
  }

  private trimMemory() {
    const limit = Math.min(8, this.policy.count ?? Infinity);
    for (const [id, page] of this.pages) {
      if (!this.fresh(page.saved) || this.pages.size > limit) {
        this.flush(id);
        this.pages.delete(id);
      }
    }
  }

  async restore(id: string) {
    if (!id || !this.visible.has(id)) return null;
    const saved = this.peek(id) || await this.read<Snapshot>('history', id);
    if (!saved || saved.value?.thread?.id !== id || !Array.isArray(saved.value.items) || !this.visible.has(id)) return null;
    return { value: historyOnly(saved.value), saved: saved.saved };
  }

  remember(value: Snapshot) {
    if (!this.active) return;
    const id = value.thread.id;
    const previous = this.pages.get(id)?.value;
    this.visible.add(id);
    this.pages.delete(id);
    this.pages.set(id, { value: historyOnly(value), saved: Date.now() });
    this.trimMemory();
    // Write structural updates immediately. A pagehide flush alone can lose
    // the last image when the phone reloads right after the turn finishes.
    if (!previous || value.thread.status === 'idle' || value.thread.status === 'paused' ||
      previous.items.length !== value.items.length || previous.items.at(-1)?.images?.length !== value.items.at(-1)?.images?.length) {
      clearTimeout(this.pending.get(id));
      this.pending.delete(id);
      this.write('history', id, this.pages.get(id)!);
      return;
    }
    if (!this.pending.has(id)) {
      this.pending.set(id, setTimeout(() => this.flush(id), 650));
    }
  }

  async saveRecent(value: Snapshot) {
    if (!this.persistent() || !this.visible.has(value.thread.id)) return false;
    const at = generation;
    const existing = await this.restore(value.thread.id);
    if (at !== generation || !this.active || !this.visible.has(value.thread.id)) return false;
    const clean = historyOnly(joinHistory(existing?.value, value));
    const size = new Blob([JSON.stringify(clean)]).size;
    const id = value.thread.id;
    if (this.pages.has(id)) return this.known.has(id);
    await this.trim({ kind: 'history', id, data: { value: clean, saved: Date.now() }, size });
    return this.known.has(id);
  }

  flush(id?: string) {
    for (const [tid, timer] of this.pending) {
      if (id && tid !== id) continue;
      clearTimeout(timer);
      this.pending.delete(tid);
      const page = this.peek(tid);
      if (page) this.write('history', tid, page);
    }
  }

  index(data: Thread[]) {
    this.directory = data.slice(0, 1200).map(row => ({ ...row, status: 'idle', sync_seq: 0 }));
    this.directorySaved = Date.now();
    this.write('index', 'all', { value: this.directory, saved: this.directorySaved });
  }

  async search(query: string, project: string): Promise<ThreadList | null> {
    if (!this.visible.size) return null;
    const rows = this.directory.length && this.fresh(this.directorySaved) ? this.directory :
      (await this.read<Thread[]>('index', 'all'))?.value;
    if (!Array.isArray(rows)) return null;
    const q = query.trim().toLowerCase();
    return { next_cursor: null, data: rows.filter(t => this.visible.has(t.id)
      && (!project || (t.project_id || '-') === project)
      && (t.title + ' ' + t.project_name).toLowerCase().includes(q)) };
  }

  async thumb(id: string, handle: string) {
    if (!this.visible.has(id)) return null;
    const data = await this.read<Blob>('thumb', id + '/' + handle);
    return this.visible.has(id) && data?.value instanceof Blob ? data.value : null;
  }

  preview(id: string, handle: string, value: Blob) {
    if (this.visible.has(id) && this.active) this.write('thumb', id + '/' + handle, { value, saved: Date.now() });
  }
}
