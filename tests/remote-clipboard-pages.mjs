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

test('narrowing a whole-draft selection edits just the visible page', t => {
  const handlers = {};
  const field = {
    value: '', readOnly: false,
    addEventListener(name, fn) { handlers[name] = fn; },
    select() { this.selectionStart = 0; this.selectionEnd = this.value.length; },
    focus() {},
  };
  const previous = globalThis.document;
  t.after(() => { globalThis.document = previous; });
  globalThis.document = {querySelector: () => ({})};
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
