import assert from 'node:assert/strict';
import test from 'node:test';
import { primaryAction, remoteText } from '../src/utils/codexComposer.ts';

const page = (status, fields) => ({ thread: { status }, ...fields });

test('a desktop-owned session uses one tap and keeps explicit model choices intact', () => {
  const known = { last_turn_id: 'turn', writer_held: true };
  assert.equal(primaryAction(page('idle', known)), 'auto');
  assert.equal(primaryAction(page('idle', known), true), 'send');
  assert.equal(primaryAction(page('external', known)), 'auto');
  assert.equal(primaryAction(page('external', { ...known, relay: { turn_id: 'turn' } })), 'relay');
});

test('new, idle, paused and failed threads send directly, even after a writer conflict', () => {
  assert.equal(primaryAction(null), 'send');
  for (const status of ['idle', 'paused', 'error']) {
    assert.equal(primaryAction(page(status, { writer_held: true })), 'send');
  }
});

test('phone task steers by default irrespective of the queue or a rolling upgrade', () => {
  assert.equal(primaryAction(page('running')), 'steer');
  assert.equal(primaryAction(page('running', { steer_turn_id: 'one', queue: [{ id: 'two' }] })), 'steer');
});

test('desktop input needs a confirmed live turn on the same server', () => {
  assert.equal(primaryAction(page('external')), 'remote');
  assert.equal(primaryAction(page('external', { steer_turn_id: null })), 'remote');
  assert.equal(primaryAction(page('external', { steer_turn_id: 'one', unverified: true })), 'remote');
  assert.equal(primaryAction(page('external', { steer_turn_id: 'one' })), 'steer');
});

test('draft transfer cannot turn line breaks into remote Enter keystrokes', () => {
  const draft = '第一行\r\n第二行 👋\n\n\t第三行\u2028第四行\u0000!';
  assert.equal(remoteText(draft), '第一行 第二行 👋 第三行 第四行 !');
  assert.equal(remoteText('a  b'), 'a  b');
  assert.equal(remoteText(''), '');
});

test('only a live matched desktop plugin may add to the turn, never silently queue', () => {
  const relay = { turn_id: 'desktop-one', kind: 'hook', items: [] };
  assert.equal(primaryAction(page('external', { relay })), 'relay');
  assert.equal(primaryAction(page('external', { relay, steer_turn_id: 'native' })), 'steer');
  assert.equal(primaryAction(page('external', { relay: { ...relay, turn_id: null } })), 'remote');
  assert.equal(primaryAction(page('idle', { relay })), 'send');
});
