import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const source = readFileSync(new URL('../remote/shortcuts.js', import.meta.url));
const { sendChord } = await import(`data:text/javascript;base64,${source.toString('base64')}`);

function send(held, key) {
  const events = [];
  sendChord({
    sendKey(...args) { events.push(args); },
    requestKeyboardFrame() { events.push('frame'); },
  }, held, key);
  return events;
}

function paired(...keys) {
  return [...keys.map(k => [...k, true]), ...keys.reverse().map(k => [...k, false]), 'frame'];
}

test('every keypad button sends one supported RFB press and release', () => {
  const html = readFileSync(new URL('../remote/index.html', import.meta.url), 'utf8');
  const keys = [...html.matchAll(/data-key="([^"]+)"/g)].map(m => m[1]);
  const symbols = {
    Escape: 0xff1b, Tab: 0xff09, Enter: 0xff0d, Space: 32, Backspace: 0xff08, Delete: 0xffff,
    ArrowUp: 0xff52, ArrowDown: 0xff54, ArrowLeft: 0xff51, ArrowRight: 0xff53,
    Home: 0xff50, End: 0xff57, PageUp: 0xff55, PageDown: 0xff56, Insert: 0xff63,
  };
  for (let i = 0; i < 12; i++) symbols['F' + (i + 1)] = 0xffbe + i;
  const letters = [...'abcdefghijklmnopqrstuvwxyz'];
  const digits = [...'0123456789'];
  assert.deepEqual(keys.sort(), [...Object.keys(symbols), ...letters, ...digits].sort());
  for (const [key, sym] of Object.entries(symbols)) assert.deepEqual(send([], key), paired([sym, key]));
  for (const c of letters) assert.deepEqual(send([], c), paired([c.charCodeAt(0), 'Key' + c.toUpperCase()]));
  for (const c of digits) assert.deepEqual(send([], c), paired([c.charCodeAt(0), 'Digit' + c]));
});

test('Shift alone requests the shifted symbol, other modifiers preserve shortcut key identity', () => {
  const shift = [0xffe1, 'ShiftLeft'];
  assert.deepEqual(send(['shift'], 'a'), paired(shift, [65, 'KeyA']));
  assert.deepEqual(send(['shift'], '1'), paired(shift, [33, 'Digit1']));
  assert.deepEqual(send(['ctrl', 'shift'], 't'), paired([0xffe3, 'ControlLeft'], shift, [116, 'KeyT']));
  assert.deepEqual(send(['shift', 'super'], 'ArrowLeft'),
    paired([0xffeb, 'MetaLeft'], shift, [0xff51, 'ArrowLeft']));
  assert.deepEqual(send(['super', 'shift'], 'Tab'), paired([0xffeb, 'MetaLeft'], shift, [0xff09, 'Tab']));
});

test('unknown keys and private markers never send even a modifier', () => {
  for (const key of ['F0', 'F13', 'F22', 'F23', 'F24', 'toString', 'AltLeft', '']) {
    assert.deepEqual(send(['alt'], key), []);
  }
  assert.deepEqual(send(['meta'], 'Tab'), []);
});
