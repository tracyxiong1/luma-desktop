const errors = {
  text_input_unavailable: '当前远端控件不支持本机输入。请选择支持的应用文本框。',
  text_input_locked: '远端桌面已锁定。',
  text_input_busy: '请先完成或取消远端正在组合的文本。',
  text_input_changed: '远端输入框已失效。',
  stale_connection: '远端连接已变化。请重新打开。',
  text_input_invalid: '请输入字节限额内的纯文本。',
};

const reselectErrors = new Set(['text_input_changed', 'text_input_unavailable', 'text_input_busy']);

// Direct canvas input uses the guest keyboard layout and IME. A host IME
// can report punctuation outside that layout, or no usable symbol at all.
export function needsPeriodFallback(event) {
  return event.code === 'Period' && !event.defaultPrevented && !event.isComposing &&
    !event.repeat && !event.shiftKey && !event.ctrlKey && !event.altKey && !event.metaKey &&
    !event.getModifierState('AltGraph') &&
    ['。', '．', 'Process', 'Unidentified'].includes(event.key);
}

// Focus can move between the viewer and the desktop before a physical
// key is released. Keep repeats and the release in the original context.
export class ViewerKeyGuard {
  held = new Map();
  canvasScope = Symbol();

  // A foreground refresh can reuse the same canvas after releasing all keys.
  beginCanvas() {
    this.canvasScope = Symbol();
  }

  consumes(event, canvas) {
    const key = event.code || event.key;
    // The canvas is a child of the local panning region.
    let local = event.target !== canvas && event.target.closest?.('dialog, header, .preview-scroll, #owner-panel, #connection-panel');
    // Enter activates on keydown. Disconnect and file selection can focus
    // another button in the same toolbar or dialog before keyup.
    if (local && (key === 'Enter' || key === 'NumpadEnter')) local = event.target;
    const scope = event.target === canvas ? this.canvasScope : local || null;
    if (event.type === 'keydown' && !event.repeat) {
      // A fresh press also recovers from a missing release during focus loss.
      this.held.set(key, scope);
      return false;
    }
    const origin = this.held.get(key);
    if (event.type === 'keyup') this.held.delete(key);
    // Only Tab may navigate from the page to a local control while held.
    // Enter pressed on the inert page must not activate Retry after focus moves.
    if (origin === null && key === 'Tab') return event.target === canvas;
    return origin !== undefined && origin !== scope;
  }
}

export class TextInputPanel {
  constructor(release, refocus, healthy) {
    this.release = release;
    this.refocus = refocus;
    this.healthy = healthy;
    this.button = document.querySelector('#local-text-open');
    this.dialog = document.querySelector('#local-text-panel');
    this.body = this.dialog.querySelector('.dialog-body');
    this.closeButton = document.querySelector('#local-text-close');
    this.field = document.querySelector('#local-text');
    this.count = document.querySelector('#local-text-count');
    this.status = document.querySelector('#local-text-status');
    this.result = document.querySelector('#local-text-result');
    this.submit = document.querySelector('#local-text-submit');
    this.reselect = document.querySelector('#local-text-reselect');
    this.confirm = document.querySelector('#discard-text');
    document.querySelector('#keep-text').addEventListener('click', () => this.confirm.close());
    document.querySelector('#discard-text-confirm').addEventListener('click', () => {
      if (this.confirm.open && !this.edit?.submitting) this.close({ refocus: true });
    });
    this.confirm.addEventListener('close', () => {
      if (this.edit && this.dialog.open && !this.confirm.open) this.field.focus();
    });
    this.lease = null;
    this.limit = 0;
    this.ready = false;
    this.edit = null;
    this.composing = false;
    this.button.addEventListener('click', () => this.open());
    this.closeButton.addEventListener('click', () => this.dismiss());
    this.dialog.addEventListener('cancel', event => {
      event.preventDefault();
      this.dismiss();
    });
    this.field.addEventListener('input', () => this.render());
    this.field.addEventListener('compositionstart', () => {
      this.composing = true;
      this.render();
    });
    this.field.addEventListener('compositionend', () => {
      this.composing = false;
      this.render();
    });
    this.field.addEventListener('keydown', event => {
      // A candidate confirmation must stay local until composition ends.
      if (event.key !== 'Enter' || event.ctrlKey === event.metaKey || event.altKey || event.shiftKey ||
          event.isComposing || this.composing || event.keyCode === 229 || event.defaultPrevented) return;
      event.preventDefault();
      if (!event.repeat && !this.submit.hidden) this.commit();
    });
    this.submit.addEventListener('click', () => this.commit());
    this.reselect.addEventListener('click', () => {
      if (this.reselect.hidden || this.reselect.disabled) return;
      this.close({ refocus: true, keepDraft: true });
      this.result.textContent = '草稿已保留。选好远端输入框后，再打开「本机输入」。';
    });
  }

  get isOpen() {
    return this.dialog.open;
  }

  update(lease, capability, ready) {
    if (lease !== this.lease) {
      this.close();
      this.result.textContent = '';
    }
    this.lease = lease;
    this.limit = capability?.max_bytes || 0;
    this.ready = Boolean(lease && this.limit && ready);
    this.button.hidden = !this.limit;
    this.button.disabled = !this.ready;
    this.render();
  }

  render() {
    const bytes = new TextEncoder().encode(this.field.value).byteLength;
    const submitting = this.edit?.submitting === true;
    this.count.textContent = `${bytes} / ${this.limit} 字节`;
    this.field.disabled = !this.edit?.ticket && !this.field.value;
    this.field.readOnly = submitting;
    this.closeButton.disabled = submitting;
    this.submit.disabled = !this.ready || !this.edit?.ticket || submitting || this.composing ||
      bytes === 0 || bytes > this.limit;
    this.reselect.hidden = !this.edit?.canReselect || bytes === 0;
    this.reselect.disabled = !this.ready || this.composing;
    this.submit.hidden = !this.reselect.hidden;
  }

  dismiss() {
    if (this.edit?.submitting || this.composing || this.confirm.open) return;
    if (this.field.value) this.confirm.showModal();
    else this.close({ refocus: true });
  }

  showError(edit, message, fallback) {
    edit.canReselect = reselectErrors.has(message);
    this.status.textContent = errors[message] ?? fallback;
    this.render();
    this.body.scrollTop = this.body.scrollHeight;
  }

  async request(edit, operation, text) {
    const timeout = operation === 'receipt' ? 1500 : 3500;
    const response = await fetch('/text-input', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ lease: edit.lease, operation, ticket: edit.ticket, text }),
      signal: AbortSignal.any([edit.controller.signal, AbortSignal.timeout(timeout)]),
    });
    const body = await response.json();
    if (!response.ok) throw new Error(response.status < 500 ? body.error : undefined);
    return body;
  }

  async open() {
    if (!this.ready || this.edit || !this.healthy() || !this.release()) return;
    const edit = { lease: this.lease, controller: new AbortController(), ticket: null,
      submitting: false, canReselect: false };
    this.edit = edit;
    this.result.textContent = '';
    this.status.textContent = '正在确认远端输入框…';
    this.render();
    this.dialog.showModal();
    try {
      const result = await this.request(edit, 'prepare');
      if (this.edit !== edit) return;
      edit.ticket = result.ticket;
      this.status.textContent = '';
      this.render();
      this.field.focus();
    } catch (error) {
      if (this.edit !== edit) return;
      this.showError(edit, error.message, '无法打开远端输入框。');
    }
  }

  async commit() {
    const edit = this.edit;
    if (!edit || this.submit.disabled || !this.healthy()) return;
    edit.submitting = true;
    this.render();
    this.status.textContent = '正在插入…';
    try {
      await this.request(edit, 'commit', this.field.value);
    } catch (error) {
      if (this.edit !== edit) return;
      const known = errors[error.message];
      let confirmed = false;
      if (!known) {
        this.status.textContent = '正在核对插入结果…';
        confirmed = await this.request(edit, 'receipt').then(result => result?.committed === true, () => false);
        if (this.edit !== edit) return;
      }
      if (!confirmed) {
        if (error.message !== 'text_input_invalid') edit.ticket = null;
        edit.submitting = false;
        this.showError(edit, error.message, '无法确认是否已插入，请核对远端文本。');
        return;
      }
    }
    if (this.edit !== edit) return;
    edit.ticket = null;
    this.close({ refocus: true });
    this.result.textContent = '已插入远端输入框。';
  }

  close({ refocus = false, keepDraft = false } = {}) {
    const edit = this.edit;
    this.edit = null;
    edit?.controller.abort();
    if (edit?.ticket) {
      void fetch('/text-input', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ lease: edit.lease, operation: 'cancel', ticket: edit.ticket }),
        signal: AbortSignal.timeout(1500), keepalive: true,
      }).catch(() => {});
    }
    this.composing = false;
    if (this.confirm.open) this.confirm.close();
    if (!keepDraft) this.field.value = '';
    if (this.dialog.open) this.dialog.close();
    if (refocus) this.refocus();
  }
}
