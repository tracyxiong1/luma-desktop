const errors = {
  text_input_unavailable: '当前远端控件不支持本机输入。请选择支持的应用文本框。',
  text_input_locked: '远端桌面已锁定。',
  text_input_busy: '请先完成或取消远端正在组合的文本。',
  text_input_changed: '远端输入框已变化。请选择输入框后重新打开。',
  stale_connection: '远端连接已变化。请重新打开。',
  text_input_invalid: '请输入字节限额内的纯文本。',
};

export class TextInputPanel {
  constructor(release, refocus, healthy) {
    this.release = release;
    this.refocus = refocus;
    this.healthy = healthy;
    this.button = document.querySelector('#local-text-open');
    this.dialog = document.querySelector('#local-text-panel');
    this.field = document.querySelector('#local-text');
    this.count = document.querySelector('#local-text-count');
    this.status = document.querySelector('#local-text-status');
    this.result = document.querySelector('#local-text-result');
    this.submit = document.querySelector('#local-text-submit');
    this.lease = null;
    this.limit = 0;
    this.ready = false;
    this.edit = null;
    this.composing = false;
    this.button.addEventListener('click', () => this.open());
    document.querySelector('#local-text-close').addEventListener('click', () => this.close(true));
    this.dialog.addEventListener('cancel', event => {
      event.preventDefault();
      this.close(true);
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
    this.submit.addEventListener('click', () => this.commit());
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
    this.count.textContent = `${bytes} / ${this.limit} 字节`;
    this.field.disabled = !this.edit?.ticket && !this.field.value;
    this.field.readOnly = this.edit?.submitting === true;
    this.submit.disabled = !this.ready || !this.edit?.ticket || this.edit.submitting || this.composing ||
      bytes === 0 || bytes > this.limit;
  }

  async request(edit, operation, text) {
    const response = await fetch('/text-input', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ lease: edit.lease, operation, ticket: edit.ticket, text }),
      signal: AbortSignal.any([edit.controller.signal, AbortSignal.timeout(3500)]),
    });
    const body = await response.json();
    if (!response.ok) throw new Error(body.error);
    return body;
  }

  async open() {
    if (!this.ready || this.edit || !this.healthy()) return;
    this.release();
    const edit = { lease: this.lease, controller: new AbortController(), ticket: null, submitting: false };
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
      if (this.edit === edit) this.status.textContent = errors[error.message] ?? '无法打开远端输入框。';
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
      if (this.edit !== edit) return;
      edit.ticket = null;
      this.close(true);
      this.result.textContent = '已插入远端输入框。';
    } catch (error) {
      if (this.edit !== edit) return;
      const known = errors[error.message];
      if (error.message !== 'text_input_invalid') edit.ticket = null;
      edit.submitting = false;
      this.status.textContent = known ?? '无法确认是否已插入，请核对远端文本。';
      this.render();
    }
  }

  close(refocus = false) {
    const edit = this.edit;
    if (!edit) return;
    this.edit = null;
    edit.controller.abort();
    if (edit.ticket) {
      void fetch('/text-input', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ lease: edit.lease, operation: 'cancel', ticket: edit.ticket }),
        signal: AbortSignal.timeout(1500), keepalive: true,
      }).catch(() => {});
    }
    this.composing = false;
    this.field.value = '';
    this.dialog.close();
    if (refocus) this.refocus();
  }
}
