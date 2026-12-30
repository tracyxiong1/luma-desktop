import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';

const source = readFileSync(new URL('../remote/idle.js', import.meta.url));
const {IdleWarning} = await import('data:text/javascript;base64,' + source.toString('base64'));

function viewer(t) {
  const original = {document: globalThis.document, performance, fetch, setTimeout, clearTimeout};
  t.after(() => Object.assign(globalThis, original));
  const panel = {hidden: true};
  const countdown = {};
  const button = new EventTarget();
  const requests = [];
  const timers = new Map();
  const clock = {now: () => 0};
  let reply;
  let expired = 0;
  let focused = 0;
  panel.parentElement = {};
  globalThis.document = Object.assign(new EventTarget(), {
    querySelector: id => ({'#idle-warning': panel, '#idle-countdown': countdown, '#idle-continue': button})[id],
    body: panel.parentElement,
  });
  globalThis.performance = clock;
  globalThis.setTimeout = (callback, delay) => {
    timers.set(callback, delay);
    return callback;
  };
  globalThis.clearTimeout = key => timers.delete(key);
  globalThis.fetch = async (path, options) => {
    assert.equal(path, '/idle');
    requests.push(JSON.parse(options.body));
    if (!reply) throw new Error('offline');
    return {ok: !reply.error, status: reply.error ? 409 : 200, json: () => reply};
  };
  const warning = new IdleWarning('owner', 'host', () => { expired++; }, () => { focused++; });
  t.after(() => warning.stop());
  return {warning, requests, timers, panel, countdown, button, get expired() { return expired; },
    get focused() { return focused; },
    answer(ms) { reply = typeof ms === 'number' ? {remaining_ms: ms, warning: 5} : ms; },
    async tick() {
      assert.equal(timers.size, 1);
      const [task] = timers.keys();
      timers.delete(task);
      await task();
    },
  };
}

test('only Continue can renew the lease, normal input can move the warning window', async t => {
  const v = viewer(t);
  v.answer(25000);
  await v.warning.check();
  assert.deepEqual([...v.timers.values()], [20000]);
  assert.equal(v.panel.hidden, true);
  v.answer(5000);
  await v.tick();
  assert.equal(v.panel.hidden, false);
  assert.equal(v.countdown.textContent, '5 秒');
  v.button.dispatchEvent(new Event('click')); // Untrusted.
  v.answer(24000);
  await v.tick();
  assert.equal(v.panel.hidden, true);
  v.answer(4500);
  await v.tick();
  assert.equal(v.panel.hidden, false);
  assert.deepEqual(v.requests, Array(4).fill({lease: 'owner'}));
  v.answer(30000);
  document.activeElement = v.button;
  await v.warning.check(true);
  assert.deepEqual(v.requests.at(-1), {lease: 'owner', viewer: 'host', continue: true});
  assert.equal(v.panel.hidden, true);
  assert.equal(v.focused, 1);
});

test('an ambiguous Continue is never retried, expiration needs a server reply', async t => {
  const v = viewer(t);
  v.answer(20);
  await v.warning.check();
  v.answer(null);
  await v.warning.check(true);
  assert.equal(v.expired, 0);
  assert.equal(v.panel.hidden, false);
  v.answer({error: 'idle_timeout'});
  await v.tick();
  assert.equal(v.expired, 1);
  assert.deepEqual(v.requests.at(-1), {lease: 'owner'});
  assert.equal(v.timers.size, 0);
});

test('a late warning after handoff cannot affect the new viewer', async t => {
  const v = viewer(t);
  v.answer(3000);
  const pending = v.warning.check();
  v.warning.stop();
  await pending;
  assert.equal(v.panel.hidden, true);
  assert.equal(v.timers.size, 0);
  document.dispatchEvent(new Event('visibilitychange'));
  assert.equal(v.requests.length, 1);
});

test('a rejected lease immediately removes Continue and stops polling', async t => {
  const v = viewer(t);
  v.answer(5000);
  await v.warning.check();
  v.answer({error: 'stale_connection'});
  await v.tick();
  assert.equal(v.panel.hidden, true);
  assert.equal(v.timers.size, 0);
  assert.equal(v.expired, 0);
});
