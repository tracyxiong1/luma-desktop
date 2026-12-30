import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const source = readFileSync(new URL('../remote/wheel-input.js', import.meta.url));
const { wheelBurst, wheelUnit, wholePixels, secondaryWheel } = await import(`data:text/javascript;base64,${source.toString('base64')}`);

const step = {clientX: 30, clientY: 20, isTrusted: true, deltaX: 0, deltaY: 60, deltaMode: 0};
const first = wheelBurst(null, step, 10);
const double = {...step, deltaY: 120};

test('an isolated mouse detent is one notch, even for a large delta', () => {
  for (const deltaY of [50, 60, -80, 100, 120, 240, -360]) {
    assert.equal(wheelBurst(null, {...step, deltaY}, 0)?.count ?? 1, 1);
  }
});

test('merged Chromium pixel and Firefox line events retain the original unit', () => {
  for (const [deltaMode, unit] of [[0, 60], [0, -80], [0, 120], [0, 66.666666], [1, 6], [1, -3]]) {
    let burst;
    for (const [index, count] of [1, 2, 3, 1, 4, 1].entries()) {
      burst = wheelBurst(burst, {...step, deltaMode, deltaY: unit * count}, index * 17);
      assert.equal(burst.count, count);
    }
  }
});

test('modifiers, drag, diagonal, non-physical and small deltas cannot start or extend a burst', () => {
  for (const override of [{shiftKey:true}, {altKey:true}, {ctrlKey:true}, {metaKey:true},
                          {isTrusted:false}, {deltaX:1}, {buttons:1}, {deltaY:18}, {deltaMode:2}]) {
    assert.equal(wheelBurst(first, {...double, ...override}, 20), null);
  }
});

test('direction, target, pause or unit changes and ambiguous packets never multiply a step', () => {
  for (const override of [{clientX:31}, {clientY:21}, {deltaY:-120}, {deltaY:100},
                          {deltaMode:1, deltaY:6}, {deltaY:60*17}]) {
    assert.equal(wheelBurst(first, {...double, ...override}, 20)?.count ?? 1, 1);
  }
  assert.equal(wheelBurst(first, double, 261).count, 1);
});

test('fractional trackpad distances and discrete units keep their rounding rules', () => {
  assert.deepEqual([0,1,2].map(wheelUnit), [1,19,50]);
  for (const sign of [-1,1]) {
    assert.equal(wholePixels(Array(10).fill(.1 * sign).reduce((x, y) => x + y)), sign);
    assert.equal(wholePixels(sign * 1.8), sign);
  }
});

test('secondary wheel residue never crosses a target, modifier, time or unit boundary', () => {
  const initial = secondaryWheel(null, 800, 10, {...step, timeStamp: 0, deltaY: 40});
  const next = (overrides, x = 800, y = 10) =>
    secondaryWheel(initial, x, y, {...step, timeStamp: 12, deltaY: 10, ...overrides});
  assert.deepEqual(initial.steps, []);
  assert.deepEqual(next({}).steps, [16]);
  assert.deepEqual(next({timeStamp: 1000, ctrlKey: true}, 910).steps, []);
  assert.deepEqual(next({}, 801).steps, []);
  assert.deepEqual(next({}, 800, 11).steps, []);
  for (const change of [{timeStamp: 120}, {deltaMode: 1, deltaY: 1}, {buttons: 1},
                        {ctrlKey: true}, {shiftKey: true}, {metaKey: true}, {altKey: true}]) {
    assert.deepEqual(next(change).steps, []);
  }
  assert.equal(next({deltaY: -10}).dy, -10);
  assert.deepEqual(next({deltaX: -120, deltaY: 1, deltaMode: 2}).steps, [32, 16]);
});
