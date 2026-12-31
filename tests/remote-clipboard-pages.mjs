import assert from 'node:assert/strict';
import test from 'node:test';
import { ClipboardPages, textPages } from '../remote/clipboard-pages.js';

test('dense clipboard pages preserve complete lines and the last editable byte', () => {
  assert.equal(textPages('汉\n'.repeat(32767)), null);
  for (const count of [32768, 32769, 65536, 87381, 131072]) {
    const text = '汉🙂\n'.repeat(count) + 'x';
    const parts = textPages(text);
    assert.equal(parts.length, Math.ceil(count / 4096));
    assert.equal(parts.join(''), text);
    assert.equal(parts.at(-1), '汉🙂\n'.repeat(4096) + 'x');
  }
});

function editor(t) {
  const handlers = {};
  const field = {
    value: '', readOnly: false,
    addEventListener(name, fn) { handlers[name] = fn; },
    select() { this.selectionStart = 0; this.selectionEnd = this.value.length; },
    setSelectionRange(start, end) { this.selectionStart = start; this.selectionEnd = end; },
    focus() {},
  };
  const previous = globalThis.document;
  t.after(() => { globalThis.document = previous; });
  globalThis.document = {querySelector: () => ({})};
  return {field, handlers};
}

test('narrowing a whole-draft selection edits just the visible page', t => {
  const {field, handlers} = editor(t);
  const draft = 'a\n'.repeat(32768) + 'x';
  const pages = new ClipboardPages(field, () => draft);
  pages.enabled = true;
  pages.load(draft);
  pages.update(true);
  pages.selectAll();
  assert.ok(pages.previous.disabled);
  pages.previous.onclick();
  assert.equal(pages.index, 7);
  pages.update(false);
  field.selectionStart = field.selectionEnd - 1;
  handlers.beforeinput({ inputType: 'deleteContentBackward' });
  field.value = field.value.slice(0, -1);
  assert.equal(pages.input(), draft.slice(0, -1));
  pages.turn(-1);
  field.selectionStart = 0;
  field.selectionEnd = 2;
  const insertion = 'b\n'.repeat(32768);
  const {text, caret} = pages.insert(insertion);
  const start = 6 * 4096 * 2;
  assert.equal(text, draft.slice(0, start) + insertion + draft.slice(start + 2, -1));
  assert.equal(caret, start + insertion.length);
  pages.load('');
  assert.equal(pages.parts, null);
  assert.equal(pages.undoText, null);
});

test('one Chromium insertText preserves partial selections, page boundaries and undo', t => {
  const {field, handlers} = editor(t);
  let draft;
  function replace(text, caret = null) {
    draft = text;
    pages.load(text, null, caret);
  }
  const pages = new ClipboardPages(field, () => draft, replace);
  pages.enabled = true;
  const data = '汉\r\n'.repeat(128);
  const normalized = '汉\n'.repeat(128);
  function insert() {
    let prevented = false;
    handlers.beforeinput({data, inputType: 'insertText', cancelable: true, preventDefault() { prevented = true; }});
    assert.ok(prevented);
  }
  replace('a🙂c');
  field.setSelectionRange(1, 3);
  insert();
  assert.equal(draft, 'a' + normalized + 'c');
  assert.equal(field.selectionStart, 1 + normalized.length);
  assert.equal(field.selectionEnd, field.selectionStart);
  handlers.beforeinput({inputType: 'historyUndo', preventDefault() {}});
  assert.equal(draft, 'a🙂c');
  assert.equal(pages.undoText, null);

  const full = 'x\n'.repeat(32768) + 'end';
  replace(full);
  pages.turn(-1);
  field.setSelectionRange(0, 2);
  insert();
  const start = 6 * 4096 * 2;
  const edited = full.slice(0, start) + normalized + full.slice(start + 2);
  assert.equal(draft, edited);
  const offset = pages.parts.slice(0, pages.index).join('').length;
  assert.equal(offset + field.selectionStart, start + normalized.length);
  assert.equal(field.selectionEnd, field.selectionStart);
  pages.selectAll();
  insert();
  assert.equal(draft, normalized);
  assert.equal(pages.parts, null);
  handlers.keydown({key: 'z', ctrlKey: true, preventDefault() {}});
  assert.equal(draft, edited);
  assert.equal(pages.parts.join(''), edited);
  assert.equal(pages.undoText, null);
});

test('bulk editing leaves small, native paste, composing and non-editable input alone', t => {
  const {field, handlers} = editor(t);
  const pages = new ClipboardPages(field, () => '', () => assert.fail('unexpected replacement'));
  const event = {inputType: 'insertText', data: 'x\n'.repeat(128), cancelable: true,
    preventDefault() { assert.fail('intercepted native input'); }};
  pages.enabled = false;
  handlers.beforeinput(event);
  pages.enabled = true;
  for (const changes of [{data: 'x\n'.repeat(127)}, {data: 'x'.repeat(262144)}, {data: null},
    {inputType: 'insertFromPaste'}, {isComposing: true}, {cancelable: false}, {defaultPrevented: true}]) {
    handlers.beforeinput({...event, ...changes});
  }
  field.readOnly = true;
  handlers.beforeinput(event);
});
