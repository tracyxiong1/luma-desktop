import assert from 'node:assert/strict';
import test from 'node:test';
import { macCommandKeysym, macOptionCommand, needsPeriodFallback, restoreMacOption, TextInputPanel, ViewerKeyGuard } from '../remote/text-input.js';

test('only physical Command keys receive a Super keysym on Mac', () => {
  const event = {code: 'MetaLeft', key: 'Meta', isTrusted: true, metaKey: true};
  assert.equal(macCommandKeysym(event), 0xffeb);
  assert.equal(macCommandKeysym({...event, code: 'MetaRight'}), 0xffec);
  for (const change of [{key: 'Alt'}, {code: 'AltLeft'}, {code: 'AltRight'}, {code: 'KeyF'},
                         {metaKey: false}, {isTrusted: false}, {isComposing: true}, {defaultPrevented: true}]) {
    assert.equal(macCommandKeysym({...event, ...change}), null);
  }
});

test('Mac left Option follows an actual Command on the same canvas, in either press order', () => {
  const edges = [];
  const keyboard = {
    _keyDownList: {},
    _sendKeyEvent(sym, code, down) {
      edges.push([sym, down]);
      if (down) this._keyDownList[code] = sym;
      else delete this._keyDownList[code];
    },
  };
  const option = {type: 'keydown', code: 'AltLeft', key: 'Alt', altKey: true, metaKey: true,
                  isTrusted: true, getModifierState: () => false};
  const command = {...option, key: 'Meta', code: 'MetaRight'};
  const keys = keyboard._keyDownList;
  const companions = new Set();
  const handle = event => macOptionCommand(event, keyboard, companions);
  assert.equal(handle(option), false);
  keys.MetaRight = 0xffec;
  for (const change of [{code: 'AltRight'}, {repeat: true}, {isTrusted: false}, {altKey: false},
                         {ctrlKey: true}, {metaKey: false}, {isComposing: true}, {shiftKey: true},
                         {defaultPrevented: true}, {key: 'AltGraph'}]) {
    assert.equal(handle({...option, ...change}), false);
  }
  assert.deepEqual(edges, []);
  keys.KeyC = 99;
  assert.equal(handle(option), false);
  companions.add('KeyC');
  assert.equal(handle({...option, getModifierState: () => true}), true);
  assert.equal(keys.KeyC, 99);
  delete keys.KeyC;
  companions.clear();
  assert.deepEqual(keys, {MetaRight: 0xffec, AltLeft: 0xffe9});
  assert.equal(handle({...command, type: 'keyup', metaKey: false}), true);
  assert.deepEqual(keys, {AltLeft: 0xff7e});
  assert.deepEqual(edges, [[0xffe9, true], [0xffec, false], [0xffe9, false], [0xff7e, true]]);
  edges.length = 0;
  keys.KeyB = 98;
  assert.equal(handle(command), false);
  delete keys.KeyB;
  assert.deepEqual(edges, []);
  assert.equal(handle(command), false);
  assert.deepEqual(keys, {AltLeft: 0xffe9});
  assert.deepEqual(edges, [[0xff7e, false], [0xffe9, true]]);
  keys.MetaRight = 0xffec;
  restoreMacOption(keyboard);
  assert.equal(keys.AltLeft, 0xffe9);
  delete keys.MetaRight;  // lost release retired by input cleanup
  restoreMacOption(keyboard);
  assert.deepEqual(keys, {AltLeft: 0xff7e});
  delete keys.AltLeft;
  restoreMacOption(keyboard);
  assert.deepEqual(keys, {});
});

test('left Option glyphs resolve only for the corresponding physical Command shortcut', () => {
  const sent = [];
  const keys = {MetaLeft: 0xffeb, AltLeft: 0xffe9};
  const keyboard = {_keyDownList: keys, _sendKeyEvent(...edge) { sent.push(edge); }};
  const base = {type: 'keydown', isTrusted: true, metaKey: true, altKey: true};
  for (const [code, key] of [['KeyD', '∂'], ['KeyF', 'ƒ'], ['KeyL', '¬'], ['KeyO', 'ø'], ['KeyV', '√']]) {
    assert.equal(macOptionCommand({...base, code, key}, keyboard, new Set()), true);
    assert.deepEqual(sent.pop(), [code.at(-1).toLowerCase().charCodeAt(0), code, true]);
  }
  const move = {...base, code: 'KeyV', key: '√'};
  for (const change of [{isComposing: true}, {isTrusted: false}, {metaKey: false}, {altKey: false},
                         {repeat: true}, {ctrlKey: true}, {shiftKey: true}, {code: 'KeyD'}, {key: 'v'}]) {
    assert.equal(macOptionCommand({...move, ...change}, keyboard, new Set()), false);
  }
  keys.AltRight = 0xfe03;
  assert.equal(macOptionCommand(move, keyboard, new Set()), false);
  delete keys.AltRight;
  delete keys.MetaLeft;
  assert.equal(macOptionCommand(move, keyboard, new Set()), false);
  assert.deepEqual(sent, []);
});

test('a live final Command release finishes only an unambiguous press on its own canvas', () => {
  const guard = new ViewerKeyGuard();
  const canvas = {};
  const doc = canvas.ownerDocument = {activeElement: canvas, hasFocus: () => true};
  const release = {type: 'keyup', isTrusted: true, target: canvas, code: 'MetaRight', key: 'Meta'};
  function finishes(code, change = {}, keys = {}, missing = [code]) {
    return guard.completesMacShortcut({...release, ...change}, canvas, {MetaRight: 0xffec, [code]: code === 'KeyN' ? 0x6e : 1, ...keys}, missing);
  }
  for (const code of ['Tab', 'Space', 'KeyN', 'KeyO', 'ArrowDown', 'F9', 'F10', 'Backquote']) {
    assert.equal(finishes(code), true);
  }
  assert.equal(finishes('KeyL', {}, {KeyL: 0x6e}), true);
  assert.equal(finishes('KeyN', {}, {KeyN: 0x62}), false);
  assert.equal(finishes('Enter', {}, {Enter: 0x6e}), false);
  for (const code of ['KeyW', 'KeyC', 'KeyI', 'Enter', 'Backspace']) assert.equal(finishes(code), false);
  for (const change of [{isTrusted: false}, {target: {}}, {type: 'pointermove'}, {type: 'keydown'},
                         {defaultPrevented: true}, {isComposing: true}, {repeat: true}, {metaKey: true},
                         {code: 'MetaLeft'}, {key: 'Alt'}, {shiftKey: true}, {altKey: true}, {ctrlKey: true}]) {
    assert.equal(finishes('Space', change), false);
    assert.equal(finishes('KeyN', change), false);
  }
  assert.equal(finishes('Tab', {shiftKey: true}, {ShiftLeft: 0xffe1}), true);
  for (const code of ['Tab', 'Backquote', 'Space', 'KeyN', 'KeyO']) {
    const again = {...release, type: 'keydown', key: code, code, metaKey: true};
    const held = {MetaLeft: 0xffeb, [code]: 1};
    const canCycle = (event, wasCompanion) => guard.completesMacShortcut(event, canvas, held, [code], wasCompanion);
    assert.equal(canCycle(again, true), code === 'Tab' || code === 'Backquote');
    assert.equal(canCycle(again, false), false);
    assert.equal(canCycle({...again, repeat: true}, true), false);
    assert.equal(canCycle({...again, metaKey: false}, true), false);
  }
  assert.equal(finishes('Space', {}, {MetaLeft: 0xffeb}), false);
  assert.equal(finishes('Space', {}, {KeyA: 97}), false);
  assert.equal(finishes('Space', {}, {}, ['Space', 'KeyO']), false);
  assert.equal(finishes('Space', {}, {}, []), false);
  doc.activeElement = null;
  assert.equal(finishes('Tab'), false);
  doc.activeElement = canvas;
  doc.hasFocus = () => false;
  assert.equal(finishes('Tab'), false);
});

test('a Mac new-window chord consumes a late release but lets the next N through', () => {
  const guard = new ViewerKeyGuard();
  const canvas = {};
  canvas.ownerDocument = {activeElement: canvas, hasFocus: () => true};
  const down = {MetaRight: 0xffec};
  const press = {target: canvas, type: 'keydown', metaKey: true, code: 'KeyN'};
  assert.equal(guard.consumes(press, canvas), false);
  assert.deepEqual(guard.missingCommandUps(press, canvas, down, false), []);
  down.KeyN = 0x6e;
  const up = {target: canvas, type: 'keyup', isTrusted: true, code: 'MetaRight', key: 'Meta'};
  const missing = guard.missingCommandUps(up, canvas, down, true);
  assert.deepEqual(missing, ['KeyN']);
  assert.equal(guard.completesMacShortcut(up, canvas, down, missing), true);
  assert.equal(guard.consumes({...press, metaKey: false, repeat: true}, canvas), true);
  assert.equal(guard.consumes({...press, metaKey: false, type: 'keyup'}, canvas), true);
  assert.equal(guard.consumes({...press, metaKey: false}, canvas), false);
});

test('a missing Mac keyup is cancelled once, without retiring held modifiers or a key pressed earlier', () => {
  const guard = new ViewerKeyGuard();
  const canvas = {};
  const down = {KeyA: 97, MetaLeft: 0xffeb, MetaRight: 0xffec};
  function input(code, type, metaKey, modifier = false, repeat = false) {
    const event = {target: canvas, type, code, metaKey, repeat};
    assert.equal(guard.consumes(event, canvas), false);
    return guard.missingCommandUps(event, canvas, down, modifier);
  }
  assert.deepEqual(input('KeyA', 'keydown', true, false, true), []);
  assert.deepEqual(input('ShiftLeft', 'keydown', true, true), []);
  down.ShiftLeft = 0xffe1;
  assert.deepEqual(input('KeyF', 'keydown', true), []);
  down.KeyF = 102;
  assert.deepEqual(input('KeyF', 'keyup', true), []);
  delete down.KeyF;
  assert.deepEqual(input('KeyW', 'keydown', true), []);
  down.KeyW = 119;
  assert.deepEqual(input('MetaLeft', 'keyup', true, true), []);
  delete down.MetaLeft;
  assert.deepEqual(input('MetaRight', 'keyup', false, true), ['KeyW']);
  assert.deepEqual(guard.missingCommandUps({type: 'pointerdown'}, canvas, down), []);
  for (const type of ['keydown', 'keyup']) {
    assert.equal(guard.consumes({target: canvas, type, code: 'KeyW', repeat: type === 'keydown'}, canvas), true);
  }
  assert.deepEqual(input('KeyW', 'keydown', false), []);
});

test('Mac cancellation state does not survive a fresh key press or a canvas change', () => {
  const guard = new ViewerKeyGuard();
  const canvas = {}, keys = {MetaLeft: 0xffeb, KeyT: 116};
  const press = {type: 'keydown', target: canvas, code: 'KeyT', metaKey: true};
  guard.missingCommandUps(press, canvas, keys);
  assert.deepEqual(guard.missingCommandUps({...press, metaKey: false}, canvas, keys), []);
  guard.missingCommandUps(press, canvas, keys);
  guard.beginCanvas();
  assert.deepEqual(guard.missingCommandUps({type: 'pointerdown'}, canvas, keys), []);
});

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
