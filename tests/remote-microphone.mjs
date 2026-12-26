import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const source = readFileSync(new URL('../remote/microphone.js', import.meta.url));
const { MicrophoneWindow } = await import(`data:text/javascript;base64,${source.toString('base64')}`);

test('a full microphone window cannot recycle six simultaneous ACKs as a new burst', () => {
  const credits = new MicrophoneWindow(6, 40);
  assert.equal(credits.acknowledge(0), false);
  for (let t = 0; t < 240; t += 40) assert.equal(credits.take(t), true);
  assert.equal(credits.take(240), false);
  for (let i = 0; i < 6; i++) {
    assert.equal(credits.acknowledge(270), true);
    assert.equal(credits.take(270), false);
  }
  assert.equal(credits.acknowledge(270), false);
  assert.equal(credits.take(280), false);
  for (let t = 320; t <= 520; t += 40) {
    assert.equal(credits.take(t), true);
    assert.equal(credits.take(t), false);
  }
  assert.equal(credits.take(2000), false);
});

test('coalesced replies reserve the gateway charge of every frame in the burst', () => {
  const credits = new MicrophoneWindow(6, 40);
  for (let i = 0; i < 6; i++) assert.equal(credits.take(i * 40), true);
  for (let i = 0; i < 6; i++) assert.equal(credits.acknowledge(270), true);
  // Six replies at 270 ms cost 228 ms. Frame seven costs another 38 ms
  // within a fixed 240 ms budget. Keep counting the unacknowledged frame.
  assert.equal(credits.take(295.99), false);
  assert.equal(credits.take(296), true);
  assert.equal(credits.take(333.99), false);
  assert.equal(credits.take(334), true);
});

test('delayed ACKs retain full capture cadence at normal and high round-trip times', () => {
  for (const delay of [20, 80, 150, 176, 200, 214]) {
    const credits = new MicrophoneWindow(6, 40);
    const replies = [];
    for (let t = 0; t < 40000; t += 40) {
      while (replies.length && replies[0] <= t) {
        assert.equal(credits.acknowledge(replies.shift()), true);
      }
      assert.equal(credits.take(t), true, `delay=${delay}, t=${t}`);
      replies.push(t + delay);
    }
  }
});

test('legacy one-frame streams reuse their single credit as soon as it is returned', () => {
  const credits = new MicrophoneWindow(1, 40);
  assert.equal(credits.take(0), true);
  assert.equal(credits.take(20), false);
  assert.equal(credits.acknowledge(35), true);
  assert.equal(credits.take(40), true);
});
