import test from 'node:test';
import assert from 'node:assert/strict';
import { CodexCache, historyOnly, joinHistory, clearCodexCache, countToRemove } from '../src/storage/codexCache.ts';

const snapshot = (id, ids, next_cursor = null) => ({
  thread: { id, status: 'running', title: 'fixture', project_id: id, sync_seq: 102 },
  items: ids.map(x => ({ id: x, role: 'assistant', text: x, status: 'inProgress' })),
  next_cursor, queue: [{ id: 'draft' }], telemetry: { context: 3 }, approvals: [{ id: 'unsafe' }],
  questions: [{ id: 'q' }], relay: { turn_id: 'active', items: [{ text: 'pending' }] },
  writer_held: true, steer_turn_id: 'live', unverified: true,
});

test('persist only display content and pagination without changing a live reply', () => {
  const live = snapshot('one', ['1', '2'], 'cursor');
  const card = { handle: 'ref', name: 'result.pdf', size: 111, turn: 't' };
  live.items[0].files = [{ ...card, ticket: 'must-not-persist', payload: 'private', path: 'absolute' }];
  const cached = historyOnly(live);
  assert.deepEqual(cached.items[0].files, [card]);
  assert.equal(live.items[0].files[0].ticket, 'must-not-persist');
  assert.deepEqual(Object.keys(cached).sort(), ['items', 'next_cursor', 'queue', 'telemetry', 'thread']);
  assert.equal(cached.thread.status, 'idle');
  assert.equal(cached.thread.sync_seq, 0);
  assert.equal(cached.next_cursor, 'cursor');
  assert.equal(cached.items[1].status, 'cached');
  assert.deepEqual(cached.queue, []);
  assert.equal(cached.telemetry, null);
  assert.equal(live.items[1].status, 'inProgress');
  assert.equal(live.thread.status, 'running');
});

test('retain older pages only when the fresh boundary belongs to the same history', () => {
  const old = snapshot('a', ['1', '2', '3']);
  const newest = snapshot('a', ['3', '4'], 'older');
  newest.thread.sync_seq = 1;
  newest.items[0].text = 'new';
  const merged = joinHistory(old, newest);
  assert.deepEqual(merged.items.map(i => i.text), ['1', '2', 'new', '4']);
  assert.equal(merged.next_cursor, null);
  for (const changed of [
    snapshot('b', ['3', '4'], 'older'), snapshot('a', ['9', '8'], 'older'),
    snapshot('a', [], 'older'), snapshot('a', ['2']), snapshot('a', ['2', '1'], 'older'),
  ]) assert.equal(joinHistory(old, changed), changed);
});

test('delivered supplements survive receipt expiry only with both native neighbours', () => {
  const old = snapshot('t', ['a', 'phone:1', 'b']);
  Object.assign(old.items[1], { role: 'user', status: 'completed', delivery: 'relay', sent_at: 7, received_at: 10 });
  const cached = historyOnly(old);
  assert.equal(joinHistory(cached, snapshot('t', ['a', 'b'])).items[1].received_at, 10);
  assert.equal(joinHistory(cached, snapshot('t', ['a', 'c'])).items.length, 2);
  assert.equal(joinHistory(cached, snapshot('other', ['a', 'b'])).items.length, 2);
});

test('account visibility changes invalidate cached pages and old directory entries', async () => {
  const cache = new CodexCache('');
  const first = snapshot('a', ['x']);
  const second = snapshot('b', ['y']);
  cache.remember(first);
  cache.remember(second);
  cache.index([first.thread, second.thread]);
  assert.equal((await cache.restore('a')).value.items[0].id, 'x');
  assert.equal((await cache.restore('b')).value.items[0].id, 'y');
  cache.authorize(['b']);
  assert.equal(await cache.restore('a'), null);
  assert.deepEqual((await cache.search('', '')).data.map(t => t.id), ['b']);
  cache.authorize([]);
  assert.equal(await cache.restore('b'), null);
  assert.equal(await cache.search('', ''), null);
  cache.flush();
});

test('explicit clearing removes warm history even when IndexedDB is unavailable', async () => {
  globalThis.window = new EventTarget();
  const cache = new CodexCache('a'.repeat(32));
  const close = cache.start();
  try {
    cache.remember(snapshot('t', ['1']));
    assert.ok(await cache.restore('t'));
    await clearCodexCache();
    assert.equal(await cache.restore('t'), null);
  } finally { close(); delete globalThis.window; }
});

function withStorage(run) {
  const values = new Map();
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: {
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
  } });
  return Promise.resolve().then(() => run(values)).finally(() => {
    if (previous) Object.defineProperty(globalThis, 'localStorage', previous);
    else delete globalThis.localStorage;
  });
}

test('keep previous defaults and reject invalid, incomplete or unpersistable settings', async () => {
  await withStorage(async values => {
    const key = 'agypocket-codex-cache-policy-v1';
    const defaults = { count: 40, days: 7 };
    const cache = new CodexCache('');
    assert.deepEqual(cache.preferences(), defaults);
    for (const value of [undefined, 0, -1, 1.5, '30', true, NaN, Infinity, 1000000]) {
      assert.equal(await cache.configure({ count: value, days: null }), false);
      assert.equal(await cache.configure({ count: 1, days: value }), false);
    }
    for (const damaged of ['[]', 'not-json', '{"count": 9}', '{"count": 0, "days": 42}']) {
      values.set(key, damaged);
      assert.deepEqual(new CodexCache('').preferences(), defaults);
    }
    const preference = { count: 150, days: 80 };
    assert.ok(await cache.configure(preference));
    preference.count = 2;
    assert.deepEqual(new CodexCache('').preferences(), { count: 150, days: 80 });
    globalThis.localStorage.setItem = () => { throw Error('quota'); };
    assert.equal(await cache.configure(defaults), false);
    assert.deepEqual(cache.preferences(), { count: 150, days: 80 });
  });
});

test('custom age is applied at the expiration boundary, forever still respects count and visibility', async t => {
  const day = 86400000;
  let now = 100 * day;
  t.mock.method(Date, 'now', () => now);
  await withStorage(async () => {
    const cache = new CodexCache('');
    await cache.configure({ count: null, days: 17 });
    const page = snapshot('1', ['a']);
    cache.remember(page);
    cache.index([page.thread]);
    now += 17 * day - 1;
    assert.ok(await cache.restore('1'));
    assert.ok(await cache.search('', ''));
    now++;
    assert.equal(await cache.restore('1'), null);
    assert.equal(await cache.search('', ''), null);
    await cache.configure({ count: 1, days: null });
    cache.remember(snapshot('2', ['b']));
    now += 36500 * day;
    assert.ok(await cache.restore('2'));
    cache.remember(snapshot('3', ['c']));
    assert.equal(await cache.restore('2'), null);
    assert.ok(await cache.restore('3'));
    await cache.configure({ count: null, days: null });
    assert.deepEqual(new CodexCache('').preferences(), { count: null, days: null });
    cache.authorize([]);
    assert.equal(await cache.restore('3'), null);
    cache.flush();
  });
});

test('preview counts each expired and over-limit history once, at the same boundary as reads', t => {
  const day = 86400000;
  t.mock.method(Date, 'now', () => 20 * day);
  const inventory = { saved: [1, 4, 13, 16, 17].map(n => n * day), bytes: 100 };
  assert.equal(countToRemove(inventory, { count: 1, days: 7 }), 4);
  assert.equal(countToRemove(inventory, { count: 5, days: 7 }), 3);
  assert.equal(countToRemove(inventory, { count: 4, days: null }), 1);
  assert.equal(countToRemove(inventory, { count: null, days: null }), 0);
});

test('changing the policy trims warm pages immediately, including changes from another tab', async () => {
  await withStorage(async values => {
    globalThis.window = new EventTarget();
    const cache = new CodexCache('');
    const close = cache.start();
    try {
      for (const id of ['a', 'b', 'c']) cache.remember(snapshot(id, ['item']));
      await cache.configure({ count: 2, days: null });
      assert.equal(cache.peek('a'), null);
      assert.ok(cache.peek('b'));
      const key = 'agypocket-codex-cache-policy-v1';
      values.set(key, JSON.stringify({ count: 1, days: 90 }));
      window.dispatchEvent(Object.assign(new Event('storage'), { key }));
      assert.deepEqual(cache.preferences(), { count: 1, days: 90 });
      assert.equal(cache.peek('b'), null);
      assert.ok(cache.peek('c'));
    } finally { close(); delete globalThis.window; }
  });
});
