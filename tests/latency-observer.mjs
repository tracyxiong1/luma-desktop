import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { runInNewContext } from 'node:vm';

const source = readFileSync(new URL('../scripts/measure-latency.py', import.meta.url), 'utf8');
const observer = source.match(/OBSERVER = """([\s\S]*?)"""/)[1];

async function setup(inputKind = 'pointer-release') {
  const canvas = {};
  const listeners = new Map();
  const clock = {time: 100, focused: true};
  const window = {
    addEventListener(name, fn) {
      assert.ok(!listeners.has(name));
      listeners.set(name, fn);
    },
    removeEventListener(name, fn) {
      assert.equal(listeners.get(name), fn);
      listeners.delete(name);
    },
  };
  const start = runInNewContext('(' + observer + ')', {
    window, document: {querySelector: () => canvas, hasFocus: () => clock.focused},
    performance: {now: () => clock.time}, cancelAnimationFrame() {},
  });
  assert.equal(await start({marker: {}, sequence: 0, inputKind, windowPixelsOnly: true}), 0);
  const send = (type, overrides = {}) => listeners.get(type)({
    type, target: canvas, isTrusted: true, pointerId: 1, pointerType: 'mouse',
    button: 0, buttons: type === 'pointerup' ? 0 : 1, clientX: 20, clientY: 50, ...overrides,
  });
  return {clock, send, state: window.latency, listeners};
}

test('pointer release starts the clock on up and keeps the actual hold separately', async () => {
  const {clock, send, state, listeners} = await setup();
  send('pointerdown');
  assert.equal(state.samples.length, 0);
  clock.time += 128;
  send('pointerup', {target: {}});
  assert.equal(state.samples.length, 1);
  const sample = state.samples[0];
  assert.equal(sample.browser_hold_ms, 128);
  assert.equal(sample.start_ms, 228);
  assert.equal(sample.sequence, 1);
  assert.ok(sample.trusted);
  state.stop();
  assert.equal(listeners.size, 0);
});

test('a displaced, cancelled or untrusted click cannot supply a release sample', async () => {
  for (const invalid of [{isTrusted: false}, {buttons: 1}, {clientX: 21}, {pointerId: 4}, {pointerType: 'touch'}]) {
    const {send, state} = await setup();
    send('pointerdown');
    send('pointerup', invalid);
    assert.ok(state.error);
    assert.equal(state.samples.length, 0);
  }
  for (const type of ['blur', 'pointerdown', 'pointermove', 'pointercancel', 'wheel', 'keydown']) {
    const {send, state} = await setup();
    send('pointerdown');
    send(type, {clientY: 49});
    send('pointerup');
    assert.ok(state.error);
    assert.equal(state.samples.length, 0);
  }
  const {send, state} = await setup();
  send('pointerup');
  assert.ok(state.error);
  assert.equal(state.samples.length, 0);
});

test('ordinary click and keyboard measurements start on the original down edge', async () => {
  for (const kind of ['pointer', 'keyboard']) {
    const {send, state, listeners} = await setup(kind);
    assert.equal(listeners.size, 1);
    if (kind === 'pointer') send('pointerdown');
    else send('keydown', {code: 'Space'});
    assert.equal(state.samples.length, 1);
    assert.equal(state.samples[0].start_ms, 100);
    assert.ok(!('browser_hold_ms' in state.samples[0]));
  }
});
