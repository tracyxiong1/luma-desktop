import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';

const capabilities = readFileSync(new URL('../remote/transfer-capabilities.js', import.meta.url));
const {normalizeTransferCapabilities} = await import('data:text/javascript;base64,' + capabilities.toString('base64'));
const source = readFileSync(new URL('../remote/quick-clipboard.js', import.meta.url));
const {QuickClipboard, clipboardShortcut} = await import('data:text/javascript;base64,' + source.toString('base64'));

test('only explicit Ctrl or Command shortcuts transfer text', () => {
  const key = {isTrusted: true, ctrlKey: true, metaKey: false, altKey: true, shiftKey: true,
    code: 'KeyV', getModifierState: () => false};
  assert.equal(clipboardShortcut(key), 'send');
  assert.equal(clipboardShortcut({...key, metaKey: true, ctrlKey: false, code: 'KeyC'}), 'receive');
  for (const change of [{isTrusted: false}, {ctrlKey: false}, {metaKey: true}, {altKey: false},
      {shiftKey: false}, {isComposing: true}, {keyCode: 229}, {code: 'KeyP'}, {repeat: true},
      {defaultPrevented: true}, {getModifierState: () => true}]) {
    assert.equal(clipboardShortcut({...key, ...change}), null);
  }
});

function setup(t) {
  const calls = [];
  const client = {_canvas: {}, inputConnected: () => true, health: {check: () => true}};
  const clipboard = {
    async readText() { calls.push('read'); return 'local'; },
    async writeText() { calls.push('write'); },
  };
  globalThis.window = new EventTarget();
  globalThis.document = {activeElement: client._canvas, hasFocus: () => true,
    querySelector: selector => selector === 'dialog[open]' ? null : new EventTarget()};
  Object.defineProperty(globalThis, 'navigator', {value: {clipboard}, configurable: true});
  const input = {
    ready: true, limit: 2048,
    async request(edit, operation) { calls.push(operation); return {ticket: '1'}; },
    cancelTicket(edit) {
      if (edit.ticket) calls.push('cancel');
      edit.ticket = null;
    },
  };
  const quick = new QuickClipboard(input, () => 1, () => {});
  quick.update(client, 'first', normalizeTransferCapabilities({clipboard: {max_bytes: 3072}}).clipboard);
  quick.transfer = async (_, operation) => { calls.push(operation); return {text: 'remote'}; };
  t.after(() => { quick.cancel(); clearTimeout(quick.timer); });
  return {quick, client, clipboard, input, calls};
}

test('direction gates run before browser access, clipboard requests and text input prepare', async t => {
  const {quick, calls, client} = setup(t);
  for (const operation of ['send', 'receive']) {
    for (const caps of [null, {max_bytes: 3072, send: operation !== 'send', receive: operation !== 'receive'}]) {
      quick.update(client, 'first', caps);
      assert.equal(quick.buttons[operation].disabled, true);
      assert.equal(quick.buttons[operation].hidden, true);
      assert.equal(quick.allowed(operation), false);
      await quick.start(operation);
    }
  }
  quick.update(client, 'first', normalizeTransferCapabilities({clipboard: {max_bytes: 3072}}).clipboard);
  client.inputConnected = () => false;
  await quick.start('send');
  await quick.start('receive');
  assert.deepEqual(calls, []);
});

test('a changed lease invalidates a delayed reply before writing to the local clipboard', async t => {
  const {quick, client, calls} = setup(t);
  const operation = quick.start('receive');
  quick.update(client, 'next', quick.capability);
  await operation;
  assert.deepEqual(calls, ['receive']);
  await quick.start('receive');
  assert.deepEqual(calls, ['receive', 'receive', 'write']);
});

test('browser refusal, invalid text and oversize UTF-8 never submit a payload', async t => {
  const {quick, calls, clipboard} = setup(t);
  clipboard.readText = async () => { throw new Error('denied'); };
  await quick.start('send');
  assert.match(quick.status.textContent, /剪贴板/);
  for (const text of ['', 'x\0', '中'.repeat(1025)]) {
    clipboard.readText = async () => text;
    await quick.start('send');
  }
  assert.match(quick.status.textContent, /3072/);
  assert.deepEqual(calls, Array(4).fill(['prepare', 'cancel']).flat());
});

test('the negotiated clipboard limit can exceed the direct input limit', async t => {
  const {quick, client, clipboard, calls} = setup(t);
  quick.update(client, 'first', {max_bytes: 262144, send: true, receive: false});
  clipboard.readText = async () => '🙂'.repeat(65536);
  await quick.start('send');
  assert.deepEqual(calls, ['prepare', 'send', 'cancel']);
});

test('server size refusal reports the negotiated limit without retrying or writing locally', async t => {
  const {quick, calls} = setup(t);
  delete quick.transfer;
  t.mock.method(globalThis, 'fetch', async () => {
    calls.push('receive');
    return new Response(null, {status: 413});
  });
  await quick.start('receive');
  assert.match(quick.status.textContent, /3072/);
  assert.deepEqual(calls, ['receive']);
});

test('line breaks and tabs go through the application paste command for confirmation', async t => {
  const {quick, clipboard, calls} = setup(t);
  for (const text of ['a\rb', 'a\nb', 'a\tb']) {
    clipboard.readText = async () => text;
    await quick.start('send');
  }
  assert.deepEqual(calls, Array(3).fill(['prepare', 'send', 'cancel']).flat());
});

test('lock, changed target and uncertain commit never retry or fall back to a clipboard write', async t => {
  const {quick, calls, input} = setup(t);
  for (const reason of ['text_input_locked', 'text_input_changed', 'network']) {
    input.request = async (_, operation) => {
      calls.push(operation);
      if (operation === 'prepare' && reason !== 'text_input_locked') return {ticket: '1'};
      throw new Error(reason);
    };
    await quick.start('send');
  }
  assert.deepEqual(calls, ['read', 'prepare', 'read', 'prepare', 'commit', 'cancel',
    'read', 'prepare', 'commit', 'cancel']);
});
