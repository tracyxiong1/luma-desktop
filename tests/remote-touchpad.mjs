import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const source = readFileSync(new URL('../remote/touchpad.js', import.meta.url));
const { Touchpad } = await import(`data:text/javascript;base64,${source.toString('base64')}`);

function finger(identifier, clientX, clientY = 100) {
  return {identifier, clientX, clientY};
}

const first = finger(1, 20);
const second = finger(2, 70);
const third = finger(3, 110);
const left = [['button', 1, true], ['button', 1, false]];

function fixture() {
  const log = [];
  const pad = new Touchpad({
    button: (mask, down) => log.push(['button', mask, down]),
    move: (x, y) => log.push(['move', x, y]),
    scroll: steps => log.push(['scroll', steps]),
    cancel: () => log.push(['cancel']),
  });
  let previous = [];
  function send(type, timeStamp, ...targetTouches) {
    const [from, to] = type === 'end' ? [previous, targetTouches] : [targetTouches, previous];
    const changedTouches = from.filter(t => !to.includes(t));
    previous = targetTouches;
    pad.handle({type: 'touch' + type, targetTouches, changedTouches, timeStamp});
  }
  return {pad, log, send};
}

test('movement preserves the first delta, subpixel corrections and reversal without clicking', () => {
  const {send, log} = fixture();
  send('start', 0, first);
  send('move', 5, finger(1, 22));
  send('move', 20, finger(1, 32));
  send('move', 30, finger(1, 32.5, 99));
  send('move', 400, first);
  send('end', 410);
  send('start', 500, third);
  send('move', 600, finger(3, 120));
  send('end', 610);
  assert.deepEqual(log, [['move', 12, 0], ['move', .5, -1], ['move', -12.5, 1], ['move', 10, 0]]);
});

test('tremor does not displace clicks, holds do not click, and a distant swipe cannot drag', () => {
  const {send, log} = fixture();
  send('start', 0, first);
  send('end', 500);
  for (const time of [600, 700]) {
    send('start', time, first);
    send('move', time + 20, finger(1, 22, 102));
    send('end', time + 60);
  }
  send('start', 800, third);
  send('move', 850, finger(3, 80));
  send('end', 900);
  assert.deepEqual(log, [...left, ...left, ['move', -30, 0]]);
});

test('tap then swipe and hold then swipe press before moving and release exactly once', () => {
  for (const repeat of [true, false]) {
    const {send, log} = fixture();
    if (repeat) {
      send('start', 0, first);
      send('end', 50);
    }
    send('start', 100, first);
    send('move', repeat ? 150 : 550, finger(1, 32));
    send('move', 600, finger(1, 42));
    send('end', 700);
    assert.deepEqual(log, [...(repeat ? left : []), left[0], ['move', 12, 0], ['move', 10, 0], left[1]]);
  }
});

test('two fingers can land and lift separately, right-clicking only after both lift', () => {
  const {send, log} = fixture();
  send('start', 0, first);
  send('end', 50);
  send('start', 100, first);
  send('start', 130, second, first);
  send('end', 170, second);
  assert.deepEqual(log, left);
  send('end', 200);
  assert.deepEqual(log, [...left, ['button', 4, true], ['button', 4, false]]);
});

test('scroll accumulates centroid travel and ignores residual motion after the first lift', () => {
  const {send, log} = fixture();
  send('start', 0, first, second);
  send('move', 10, finger(1, 20, 50), second);
  send('move', 20, finger(2, 70, 50), finger(1, 20, 50));
  send('move', 30, finger(1, 20, 20), finger(2, 70, 20));
  send('move', 50, first, second);
  send('end', 60, first);
  send('move', 80, finger(1, 25, 30));
  send('end', 90);
  assert.deepEqual(log, [['scroll', 1], ['scroll', 1], ['scroll', -2]]);
});

test('pinch, short scroll, trailing finger motion and extra contacts cannot click', () => {
  const {send, log} = fixture();
  for (const pair of [[finger(1, 0), finger(2, 90)], [finger(1, 20, 90), finger(2, 70, 90)]]) {
    send('start', 0, first, second);
    send('move', 30, ...pair);
    send('end', 50);
  }
  send('start', 100, first, second);
  send('end', 130, first);
  send('move', 150, finger(1, 30));
  send('end', 160);
  send('start', 200, first, second, third);
  send('end', 220, second);
  send('start', 230, second, third);
  send('end', 240);
  assert.deepEqual(log, []);
});

test('interrupting a drag cancels rather than dropping, then a fresh gesture works', () => {
  const {send, log} = fixture();
  send('start', 0, first);
  const moved = finger(1, 32);
  send('move', 400, moved);
  send('start', 410, moved, second);
  send('end', 450, moved);
  send('end', 460);
  send('start', 500, first);
  send('end', 550);
  assert.deepEqual(log, [left[0], ['move', 12, 0], ['cancel'], ...left]);
});

test('viewer reset forgets repeated taps and pending contacts without sending releases', () => {
  const {pad, send, log} = fixture();
  send('start', 0, first);
  send('end', 30);
  pad.reset();
  send('start', 100, first);
  send('move', 130, finger(1, 30));
  send('end', 150);
  send('start', 200, first);
  pad.reset();
  send('end', 250);
  send('start', 300, first);
  send('move', 700, finger(1, 40));
  pad.reset();
  send('end', 750);
  assert.deepEqual(log, [...left, ['move', 10, 0], left[0], ['move', 20, 0]]);
});

test('final displacement suppresses taps, without starting a drag on release', () => {
  const {pad, send, log} = fixture();
  send('start', 0, first);
  pad.handle({type: 'touchend', timeStamp: 400, targetTouches: [], changedTouches: [third, finger(1, 32)]});
  assert.deepEqual(log, [['move', 12, 0]]);
});
