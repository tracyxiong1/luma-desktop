// Only the final physical key belongs to the viewer. Keep the modifiers
// with noVNC so a subsequent Ctrl+V with Control still held works normally.
export function clipboardShortcut(event) {
  if (!event.isTrusted || event.defaultPrevented || event.isComposing || event.keyCode === 229 ||
      event.repeat || event.ctrlKey === event.metaKey || !event.altKey || !event.shiftKey ||
      (event.ctrlKey && event.getModifierState('AltGraph'))) return null;
  if (event.code === 'KeyV') return 'send';
  if (event.code === 'KeyC') return 'receive';
  return null;
}

const errors = {
  clipboard_locked: '远端桌面已锁定。',
  text_input_locked: '远端桌面已锁定。',
  clipboard_unavailable: '没有可传输的文本，请先在远端复制。',
  clipboard_read_expired: '读取未完成，请在远端重新复制。',
  text_input_changed: '远端输入框已变化，请重新选择。',
  stale_connection: '连接已变化，请重新操作。',
  browser: '浏览器未允许访问本机剪贴板，请改用「剪贴板」面板。',
  invalid: '请使用限额内的非空纯文本。',
};

function size(text, limit) {
  if (typeof text !== 'string' || !text ||
      /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]/.test(text)) throw new Error('invalid');
  if (text.length > limit) throw new Error('clipboard_text_size');
  const bytes = new TextEncoder().encode(text).length;
  if (bytes > limit) throw new Error('clipboard_text_size');
  return bytes;
}

async function browserClipboard(operation, text) {
  try {
    return await (operation === 'send' ? navigator.clipboard.readText() : navigator.clipboard.writeText(text));
  } catch {
    throw new Error('browser');
  }
}

export class QuickClipboard {
  constructor(textInput, nextSequence, focusDesktop) {
    this.textInput = textInput;
    this.nextSequence = nextSequence;
    this.status = document.querySelector('#clipboard-quick-status');
    this.buttons = {};
    for (const operation of ['send', 'receive']) {
      const button = document.querySelector('#clipboard-quick-' + operation);
      button.addEventListener('click', event => {
        if (!event.isTrusted || button.disabled || event.detail > 1) return;
        focusDesktop();
        this.start(operation);
      });
      this.buttons[operation] = button;
    }
  }

  allowed(operation) {
    // Older sessions advertise a byte limit without directional flags.
    const caps = this.capability;
    return this.limit > 0 && (caps[operation] === true || !('send' in caps || 'receive' in caps));
  }

  update(client, lease, capability) {
    if (this.client !== client || this.lease !== lease || this.capability !== capability) {
      this.cancel();
      this.notice('');
    }
    this.client = client;
    this.lease = lease;
    this.capability = capability;
    this.limit = capability?.max_bytes || 0;
    for (const [operation, button] of Object.entries(this.buttons)) {
      const allowed = this.allowed(operation);
      button.hidden = !allowed;
      document.querySelector('#clipboard-quick-' + operation + '-hint').hidden = !allowed;
      button.disabled = !allowed || !lease || !client?.inputConnected();
    }
  }

  notice(message) {
    clearTimeout(this.timer);
    this.status.textContent = message;
    if (message) this.timer = setTimeout(() => { this.status.textContent = ''; }, 5000);
  }

  cancel() {
    if (!this.pending) return;
    this.pending.controller.abort();
    this.textInput.cancelTicket(this.pending);
    this.pending = null;
    this.notice('传输已中断，请核对结果。');
  }

  ready(operation) {
    return this.allowed(operation) && this.lease && this.client?.inputConnected() && !document.hidden &&
      document.hasFocus() && document.activeElement === this.client._canvas &&
      !document.querySelector('dialog[open]') && this.client.health.check();
  }

  async start(operation) {
    if (this.pending || !this.ready(operation)) return;
    if (!(operation === 'send' ? navigator.clipboard?.readText : navigator.clipboard?.writeText)) {
      this.notice(errors.browser);
      return;
    }
    const controller = new AbortController();
    const edit = this.pending = {controller, lease: this.lease};
    // A permission prompt can outlive a focus round trip or even a new lease.
    // Stop waiting for it on further input. Never replay on focus recovery.
    const current = () => this.pending === edit && this.ready(operation);
    for (const type of ['blur', 'visibilitychange', 'pagehide', 'pointerdown', 'wheel', 'keydown']) {
      window.addEventListener(type, event => {
        if (!event.repeat) this.cancel();
      }, { capture: true, signal: controller.signal });
    }
    // Bound an unanswered browser permission prompt as well as the HTTP request.
    const timeout = setTimeout(() => this.cancel(), 30000);
    controller.signal.addEventListener('abort', () => clearTimeout(timeout));
    this.notice('正在传输纯文本…');
    try {
      if (operation === 'receive') {
        const {text} = await this.transfer(edit, operation);
        if (!current()) return;
        size(text, this.limit);
        await browserClipboard('receive', text);
        if (current()) this.notice('远端纯文本已复制到本机。');
      } else {
        await this.send(edit, current);
      }
    } catch (error) {
      if (current()) {
        this.notice(error.message === 'clipboard_text_size' ? `文本超出 ${this.limit} 字节限额。` :
          errors[error.message] ?? '无法确认传输结果，请核对后再试。');
      }
    } finally {
      if (this.pending === edit) this.pending = null;
      controller.abort();
      this.textInput.cancelTicket(edit);
    }
  }

  async send(edit, current) {
    // Capture the destination at the gesture, before waiting for browser
    // permission. Only a known unsupported target may use the clipboard.
    const read = browserClipboard('send').catch(() => null);
    if (this.textInput.ready) {
      try {
        const result = await this.textInput.request(edit, 'prepare');
        if (!result.ticket) throw new Error();
        edit.ticket = result.ticket;
      } catch (error) {
        if (!['text_input_disabled', 'text_input_unavailable', 'text_input_busy'].includes(error.message)) throw error;
      }
    }
    if (!current()) return;
    const text = await read;
    if (text === null) throw new Error('browser');
    if (!current()) return;
    const bytes = size(text, this.limit);
    // A text-input target can also be a terminal. Let the app confirm
    // line breaks and tabs through its own paste command.
    if (edit.ticket && bytes <= this.textInput.limit && !/[\r\n\t]/.test(text)) {
      // Commit is single-use. A lost response must never cause a second
      // delivery, even via a clipboard fallback.
      await this.textInput.request(edit, 'commit', text);
      edit.ticket = null;
      if (current()) this.notice('已插入远端输入框。');
    } else {
      await this.transfer(edit, 'send', text);
      if (current()) this.notice('已发送到远端剪贴板，请在目标应用中粘贴。');
    }
  }

  async transfer(edit, operation, text) {
    const response = await fetch('/clipboard', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({lease: edit.lease, sequence: this.nextSequence(), operation, text}),
      signal: AbortSignal.any([edit.controller.signal, AbortSignal.timeout(12000)]),
    });
    if (response.status === 413) throw new Error('clipboard_text_size');
    const result = await response.json();
    if (!response.ok) throw new Error(result.error);
    return result;
  }
}
