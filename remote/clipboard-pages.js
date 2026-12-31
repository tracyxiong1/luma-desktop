import { t } from './i18n.js';

// Chromium can issue two input events per line for one insertText operation.
// Keep ordinary typing native, but handle large batches in a single edit.
const BULK_LINE_BREAKS = 128;

// Chromium lays out every line of a textarea synchronously. Split from the
// end so a final newline or a single extra byte never gets a page of its own.
export function textPages(text) {
  if (text.length < 32768) return null;
  const pages = [];
  let lines = 0, end = text.length;
  for (let i = end - 1; i >= 0; i--) {
    if (text[i] !== '\n') continue;
    if (lines && lines % 4096 === 0) {
      pages.push(text.slice(i + 1, end));
      end = i + 1;
    }
    lines++;
  }
  if (lines < 32768) return null;
  pages.push(text.slice(0, end));
  return pages.reverse();
}

export class ClipboardPages {
  constructor(field, getText, replaceDraft) {
    this.field = field;
    this.undoText = null;
    this.getText = getText;
    this.enabled = /\b(?:Chrome|Chromium)\//.test(globalThis.navigator?.userAgent);
    this.bar = document.querySelector('#clipboard-pages');
    this.previous = document.querySelector('#clipboard-previous');
    this.next = document.querySelector('#clipboard-next');
    this.position = document.querySelector('#clipboard-page-position');
    this.previous.onclick = () => this.turn(-1);
    this.next.onclick = () => this.turn(1);
    const undo = event => {
      if (field.readOnly || this.undoText === null) return;
      event.preventDefault();
      replaceDraft(this.undoText);
    };
    field.addEventListener('beforeinput', event => {
      if (!this.wholeSelection() || event.inputType.startsWith('history')) this.clearSelection();
      if (event.inputType === 'historyUndo') undo(event);
      if (!this.enabled || field.readOnly || !event.cancelable || event.defaultPrevented || event.isComposing ||
          event.inputType !== 'insertText' || !event.data || event.data.length < BULK_LINE_BREAKS) return;
      const text = event.data.replace(/\r\n?/g, '\n');
      if (text.split('\n', BULK_LINE_BREAKS + 1).length <= BULK_LINE_BREAKS) return;
      const previous = getText();
      if (previous == null) return;
      event.preventDefault();
      const draft = this.wholeSelection() ? {text, caret: text.length} : this.insert(text);
      replaceDraft(draft.text, draft.caret);
      // Replacing the textarea value also clears Chromium's native undo history.
      this.undoText = previous;
    });
    field.addEventListener('keydown', event => {
      const shortcut = (event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey;
      if (shortcut && event.key.toLowerCase() === 'z') {
        this.clearSelection();
        undo(event);
      } else if (this.parts && shortcut && event.key.toLowerCase() === 'a') {
        event.preventDefault();
        this.selectAll();
      } else if (event.key.startsWith('Arrow') || ['Home', 'End', 'PageUp', 'PageDown', 'Tab'].includes(event.key)) {
        this.clearSelection();
      }
    });
    field.addEventListener('pointerdown', event => {
      if (event.button === 0) this.clearSelection();
    });
    for (const type of ['copy', 'cut']) field.addEventListener(type, event => {
      if (!this.parts || !this.wholeSelection()) return;
      event.preventDefault();
      event.clipboardData.setData('text/plain', getText());
      if (type === 'cut' && !field.readOnly) {
        field.value = '';
        field.dispatchEvent(new Event('input', {bubbles: true}));
      }
    });
  }

  clearSelection() {
    if (!this.all) return;
    this.all = false;
    this.update();
  }

  wholeSelection() {
    const field = this.field;
    return (!this.parts || this.all) && field.selectionStart === 0 && field.selectionEnd === field.value.length;
  }

  selectAll() {
    this.field.select();
    if (this.parts) {
      this.all = true;
      this.update();
    }
  }

  update(busy = this.busy) {
    this.busy = busy;
    this.bar.hidden = !this.parts;
    if (!this.parts) {
      this.position.textContent = '';
      return;
    }
    const total = this.parts.length;
    this.previous.disabled = busy || !this.index;
    this.next.disabled = busy || this.index === total - 1;
    this.position.textContent = this.all ? t('已全选 {total} 页', {total}) :
      t('第 {page} / {total} 页 · 发送和复制按钮使用全文', {page: this.index + 1, total});
  }

  // Chromium keeps native undo entries even after value is cleared.
  // Detach the editor when discarding its history. Reuse the same node
  // so its listeners, accessibility attributes and resize state survive.
  write(value) {
    const field = this.field;
    if (this.enabled && field.parentNode) {
      const focused = document.activeElement === field;
      const parent = field.parentNode, next = field.nextSibling;
      field.remove();
      field.value = value;
      parent.insertBefore(field, next);
      if (focused) field.focus({preventScroll: true});
    } else {
      field.value = value;
    }
  }

  turn(delta) {
    if (this.busy || !this.parts || this.index + delta < 0 || this.index + delta >= this.parts.length) return;
    this.index += delta;
    this.all = false;
    this.write(this.parts[this.index]);
    this.field.focus({preventScroll: true});
    this.update();
  }

  needsPages(text) {
    return this.enabled && text.length >= 32768 && textPages(text.replace(/\r\n?/g, '\n')) !== null;
  }

  insert(text) {
    const prefix = this.parts?.slice(0, this.index).join('') ?? '';
    const suffix = this.parts?.slice(this.index + 1).join('') ?? '';
    const before = prefix + this.field.value.slice(0, this.field.selectionStart);
    const after = this.field.value.slice(this.field.selectionEnd) + suffix;
    const pasted = text.replace(/\r\n?/g, '\n');
    return {text: before + pasted + after, caret: before.length + pasted.length};
  }

  load(text, previous = null, caret = null) {
    // Keep the original line endings in the draft until the first edit.
    const parts = this.enabled ? textPages(text.replace(/\r\n?/g, '\n')) : null;
    // The browser's undo buffer only knows one page. Keep one whole
    // replacement within this draft, never across transfers or close.
    this.undoText = this.parts || parts ? previous : null;
    this.parts = parts;
    this.all = false;
    this.index = 0;
    if (parts) {
      while (this.index < parts.length - 1 && (caret === null || caret > parts[this.index].length)) {
        if (caret !== null) caret -= parts[this.index].length;
        this.index++;
      }
    }
    this.write(parts ? parts[this.index] : text);
    if (caret !== null) this.field.setSelectionRange(caret, caret);
    this.update();
  }

  input() {
    const value = this.field.value;
    this.undoText = null;
    if (this.all || this.needsPages(value)) {
      const text = this.all || !this.parts ? value : this.parts.with(this.index, value).join('');
      this.load(text, this.getText());
      return text;
    }
    if (!this.parts) return value;
    this.parts[this.index] = value;
    return this.parts.join('');
  }
}
