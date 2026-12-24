import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const source = readFileSync(new URL('../remote/text-input.js', import.meta.url));
const { TextInputPanel } = await import(`data:text/javascript;base64,${source.toString('base64')}`);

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
