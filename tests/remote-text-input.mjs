import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const source = readFileSync(new URL('../remote/text-input.js', import.meta.url));
const { needsPeriodFallback, TextInputPanel, ViewerKeyGuard } =
  await import(`data:text/javascript;base64,${source.toString('base64')}`);

test('only plain physical Period with an unusable host IME symbol needs a fallback', () => {
  const event = {code: 'Period', key: '。', getModifierState: () => false};
  for (const key of ['。', '．', 'Process', 'Unidentified']) {
    assert.equal(needsPeriodFallback({...event, key}), true);
  }
  for (const key of ['.', '>', ',', 'Dead', 'Delete']) {
    assert.equal(needsPeriodFallback({...event, key}), false);
  }
  for (const overrides of [{code: 'NumpadDecimal'}, {code: 'Comma'}, {code: ''},
                           {shiftKey: true}, {ctrlKey: true}, {altKey: true}, {metaKey: true},
                           {getModifierState: () => true}, {repeat: true}, {isComposing: true},
                           {defaultPrevented: true}]) {
    assert.equal(needsPeriodFallback({...event, ...overrides}), false);
  }
});

test('only a deliberate insert shortcut submits a ready local draft once', t => {
  const element = () => Object.assign(new EventTarget(), {value: '', querySelector: element});
  globalThis.document = {querySelector: element};
  t.after(() => { delete globalThis.document; });
  const panel = new TextInputPanel(() => true, () => {}, () => true);
  const requests = [];
  panel.request = (edit, op, text) => {
    requests.push([op, text]);
    return new Promise(() => {});
  };
  panel.ready = true;
  panel.limit = 8;
  panel.edit = {ticket: 'current'};
  const enter = overrides => {
    const event = Object.assign(new Event('keydown', {cancelable: true}),
      {key: 'Enter', ctrlKey: true, metaKey: false}, overrides);
    panel.field.dispatchEvent(event);
  };
  for (const value of ['', '你好🙂']) {
    panel.field.value = value;
    panel.render();
    enter();
  }
  panel.field.value = '你好';
  panel.field.dispatchEvent(new Event('compositionstart'));
  enter();
  panel.field.dispatchEvent(new Event('compositionend'));
  for (const overrides of [{ctrlKey:false}, {shiftKey:true}, {altKey:true}, {metaKey:true},
                           {repeat:true}, {isComposing:true}, {keyCode:229}]) enter(overrides);
  assert.deepEqual(requests, []);
  enter();
  enter();
  assert.deepEqual(requests, [['commit', '你好']]);
});

test('local keys stay local until release even across a dialog close', () => {
  const guard = new ViewerKeyGuard();
  const dialog = {};
  const field = {closest: () => dialog};
  const canvas = {closest: () => { throw new Error('canvas is not a local control'); }};
  let target = field;
  const down = (code, repeat = false) => guard.consumes({type:'keydown', code, repeat, target}, canvas);
  const up = code => guard.consumes({type:'keyup', code, target}, canvas);
  assert.equal(down('ControlLeft'), false);
  assert.equal(down('Enter'), false);
  assert.equal(down('Enter', true), false);
  assert.equal(up('ControlLeft'), false);
  target = canvas;
  assert.equal(down('Enter', true), true);
  assert.equal(down('NumpadEnter'), false);
  assert.equal(up('NumpadEnter'), false);
  assert.equal(up('Enter'), true);
  assert.equal(down('Enter'), false);
  assert.equal(down('Enter', true), false);
  assert.equal(up('Enter'), false);

  // If the operating system consumed a keyup, never eat the next press.
  target = field;
  assert.equal(down('Escape'), false);
  target = canvas;
  assert.equal(down('Escape'), false);
  assert.equal(up('Escape'), false);
  assert.equal(guard.held.size, 0);
});

test('a held local key cannot activate another dialog or repeat on the canvas after focus moves', () => {
  const guard = new ViewerKeyGuard();
  const header = {}, dialog = {}, pan = {};
  const opener = {closest: () => header}, action = {closest: () => dialog};
  const view = {closest: () => pan}, canvas = {closest: () => pan};
  const key = (target, code, type, repeat = false) => guard.consumes({target, code, type, repeat}, canvas);
  for (const [from, to, code] of [
    [opener, action, 'Enter'], [action, canvas, 'Enter'], [opener, canvas, 'NumpadEnter'],
    [view, canvas, 'ArrowLeft'], [action, opener, 'Escape'],
  ]) {
    assert.equal(key(from, code, 'keydown'), false);
    assert.equal(key(from, code, 'keydown', true), false);
    assert.equal(key(to, code, 'keydown', true), true);
    assert.equal(key(to, code, 'keyup'), true);
    assert.equal(key(to, code, 'keydown'), false);
    assert.equal(key(to, code, 'keydown', true), false);
    assert.equal(key(to, code, 'keyup'), false);
  }
  assert.equal(guard.held.size, 0);
});

test('holding Enter cannot activate the next control in the same toolbar or dialog', () => {
  for (const code of ['Enter', 'NumpadEnter']) {
    const guard = new ViewerKeyGuard();
    const group = {};
    const first = {closest: () => group}, next = {closest: () => group};
    const down = (target, repeat = false) => guard.consumes({type:'keydown', target, code, repeat});
    const up = target => guard.consumes({type:'keyup', target, code});
    assert.equal(down(first), false);
    assert.equal(down(next, true), true);
    assert.equal(down(next, true), true);
    assert.equal(up(next), true);
    assert.equal(down(next), false);
    assert.equal(down(next, true), false);
    assert.equal(up(next), false);
  }
});

test('held Shift+Tab navigates between local controls and Space still repeats', () => {
  const guard = new ViewerKeyGuard();
  const panel = {};
  const controls = Array.from({length: 5}, () => ({closest: () => panel}));
  const key = (target, code, type, repeat = false) => guard.consumes({target, code, type, repeat});
  assert.equal(key({}, 'Tab', 'keydown'), false);
  assert.equal(key(controls[0], 'Tab', 'keydown', true), false);
  assert.equal(key(controls[1], 'Tab', 'keyup'), false);
  assert.equal(key(controls[4], 'ShiftLeft', 'keydown'), false);
  for (let i = 4; i > 0; i--) assert.equal(key(controls[i], 'Tab', 'keydown', i !== 4), false);
  assert.equal(key(controls[0], 'Tab', 'keyup'), false);
  assert.equal(key(controls[0], 'ShiftLeft', 'keyup'), false);
  assert.equal(key(controls[0], 'Space', 'keydown'), false);
  assert.equal(key(controls[0], 'Space', 'keydown', true), false);
  assert.equal(key(controls[0], 'Space', 'keyup'), false);
  assert.equal(guard.held.size, 0);
});

test('Enter held on the desktop cannot activate retry when the canvas disappears', () => {
  for (const code of ['Enter', 'NumpadEnter']) {
    const guard = new ViewerKeyGuard();
    const canvas = {}, header = {}, retry = {closest: () => header};
    assert.equal(guard.consumes({type:'keydown', code, target:canvas}, canvas), false);
    assert.equal(guard.consumes({type:'keydown', code, target:retry, repeat:true}), true);
    assert.equal(guard.consumes({type:'keyup', code, target:retry}), true);
    assert.equal(guard.consumes({type:'keydown', code, target:retry}), false);
    assert.equal(guard.consumes({type:'keyup', code, target:retry}), false);
  }
});

test('repeats do not cross a foreground refresh or a new desktop connection', () => {
  for (const reuse of [true, false]) {
    const guard = new ViewerKeyGuard();
    let canvas = {};
    const key = (code, type, repeat = false, target = canvas) =>
      guard.consumes({code, type, repeat, target}, canvas);
    assert.equal(key('KeyZ', 'keydown'), false);
    assert.equal(key('KeyZ', 'keydown', true), false);
    assert.equal(key('ArrowDown', 'keydown'), false);
    // A key can also start on the document body while the canvas is inert.
    assert.equal(key('Space', 'keydown', false, {}), false);
    if (!reuse) canvas = {};
    guard.beginCanvas();
    for (const code of ['KeyZ', 'Space']) {
      assert.equal(key(code, 'keydown', true), true);
      assert.equal(key(code, 'keyup'), true);
    }
    // A new physical press must work even if the old release was missed.
    assert.equal(key('ArrowDown', 'keydown'), false);
    assert.equal(key('ArrowDown', 'keydown', true), false);
    assert.equal(key('ArrowDown', 'keyup'), false);
    assert.equal(guard.held.size, 0);
  }
});

test('only Tab can repeat from the inert page into a local control', () => {
  const guard = new ViewerKeyGuard();
  const body = {closest: () => null}, header = {}, retry = {closest: () => header}, canvas = {};
  for (const code of ['Enter', 'NumpadEnter', 'Space', 'ArrowDown', 'Tab']) {
    const key = (target, type, repeat = false) => guard.consumes({target, code, type, repeat}, canvas);
    assert.equal(key(body, 'keydown'), false);
    assert.equal(key(body, 'keydown', true), false);
    assert.equal(key(body, 'keyup'), false);
    assert.equal(key(body, 'keydown'), false);
    assert.equal(key(retry, 'keydown', true), code !== 'Tab');
    assert.equal(key(retry, 'keyup'), code !== 'Tab');
    assert.equal(key(retry, 'keydown'), false);
    assert.equal(key(retry, 'keyup'), false);
    assert.equal(key(body, 'keydown'), false);
    assert.equal(key(canvas, 'keydown', true), true);
    assert.equal(key(canvas, 'keyup'), true);
    assert.equal(key(canvas, 'keydown'), false);
    assert.equal(key(canvas, 'keydown', true), false);
    assert.equal(key(canvas, 'keyup'), false);
  }
  assert.equal(guard.held.size, 0);
});
