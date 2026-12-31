import { t } from './i18n.js';

const errors = {
  text_input_unavailable: t('当前远端控件不支持本机输入。请选择支持的应用文本框。'),
  text_input_locked: t('远端桌面已锁定。'),
  text_input_busy: t('请先完成或取消远端正在组合的文本。'),
  text_input_changed: t('远端输入框已失效。'),
  stale_connection: t('远端连接已变化。请重新打开。'),
  text_input_invalid: t('请输入字节限额内的纯文本。'),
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

// noVNC 1.3 sends left Command as Alt and right Command as left Super.
// Luma uses the physical Super pair.
export function macCommandKeysym(event) {
  if (!event.isTrusted || event.defaultPrevented || event.isComposing ||
      event.key !== 'Meta' || !event.metaKey) return null;
  if (event.code === 'MetaLeft') return 0xffeb;
  if (event.code === 'MetaRight') return 0xffec;
  return null;
}

const modeSwitch = 0xff7e, leftAlt = 0xffe9;
// Some layouts report the Option glyph even with Command held. Match
// both the physical key and its symbol, leaving other layouts to noVNC.
const optionGlyphs = {KeyD: '∂', KeyF: 'ƒ', KeyL: '¬', KeyO: 'ø', KeyV: '√'};

function swapLeftOption(keyboard, symbol) {
  keyboard._sendKeyEvent(keyboard._keyDownList.AltLeft, 'AltLeft', false);
  keyboard._sendKeyEvent(symbol, 'AltLeft', true);
}

// Also used after a missing Command keyup. Never infer a new press from
// event flags alone, or restore a key that blur/cleanup already released.
export function restoreMacOption(keyboard) {
  const keys = keyboard._keyDownList;
  if (keys.AltLeft === leftAlt && !keys.AltRight && !keys.MetaLeft && !keys.MetaRight) {
    swapLeftOption(keyboard, modeSwitch);
  }
}

// noVNC sends left Option as Mode_switch. In an Option+Command chord
// Qt can then see plain Command+V (copy instead of Move Here). Change
// only a physical left Option held on this canvas, in either press order.
// Use noVNC's own key ledger for keyup, interrupted input and blur.
export function macOptionCommand(event, keyboard, commandKeys) {
  // Firefox on macOS reports AltGraph for either Option. Require the
  // left Alt key itself or its recorded Mode_switch, never ISO_Level3.
  if (!event.isTrusted || event.defaultPrevented || event.isComposing || event.repeat ||
      !event.altKey) return false;
  const keys = keyboard._keyDownList;
  if (event.type === 'keyup') {
    // Command released first: restore normal Option for the next character.
    if (event.metaKey || keys.AltLeft !== leftAlt ||
        !((event.code === 'MetaLeft' && keys.MetaLeft === 0xffeb) ||
          (event.code === 'MetaRight' && keys.MetaRight === 0xffec))) return false;
    keyboard._sendKeyEvent(keys[event.code], event.code, false);
    restoreMacOption(keyboard);
    return true;
  }
  if (!event.metaKey || event.ctrlKey || event.shiftKey) return false;
  if (event.type === 'keydown' && keys.AltLeft === leftAlt && !keys.AltRight &&
      (keys.MetaLeft === 0xffeb || keys.MetaRight === 0xffec) &&
      Object.hasOwn(optionGlyphs, event.code) && optionGlyphs[event.code] === event.key) {
    keyboard._sendKeyEvent(event.code.toLowerCase().charCodeAt(3), event.code, true);
    return true;
  }
  // macOS may omit C-up between ⌘C and ⌥⌘V while Command stays down.
  // Leave those companions under the existing keyup guard. A key held
  // before Command, or another physical modifier, still blocks remapping.
  if (Object.keys(keys).filter(code => !commandKeys.has(code)).length !== 1) return false;
  if (event.code === 'AltLeft' && event.key === 'Alt' &&
      (keys.MetaLeft === 0xffeb || keys.MetaRight === 0xffec)) {
    keyboard._sendKeyEvent(leftAlt, 'AltLeft', true);
    return true;
  }
  if (keys.AltLeft === modeSwitch && macCommandKeysym(event)) swapLeftOption(keyboard, leftAlt);
  return false;  // the ordinary Command handler still owns its press
}

// Focus can move between the viewer and the desktop before a physical
// key is released. Keep repeats and the release in the original context.
export class ViewerKeyGuard {
  held = new Map();
  canvasScope = Symbol();
  commandKeys = new Set();

  // A foreground refresh can reuse the same canvas after releasing all keys.
  beginCanvas() {
    this.canvasScope = Symbol();
    this.commandKeys.clear();
  }

  // Some Mac browsers omit keyup for keys pressed while Command is down.
  // Retire just those keys before forwarding the final Command release.
  // A key held before the chord, another modifier or a fresh press survives.
  missingCommandUps(event, canvas, down, modifier) {
    const press = event.type === 'keydown' && !event.repeat;
    if (press || event.type === 'keyup') this.commandKeys.delete(event.code);
    if (event.metaKey) {
      if (press && event.target === canvas && event.code && !modifier &&
          (down.MetaLeft === 0xffeb || down.MetaRight === 0xffec)) this.commandKeys.add(event.code);
      return [];
    }
    const missing = [];
    for (const code of this.commandKeys) {
      if (code in down) {
        missing.push(code);
        // Discard late repeats and the matching physical release as well.
        this.takeLocal(code);
      }
    }
    this.commandKeys.clear();
    return missing;
  }

  // Search, New Window, Open, the switcher and overview need a normal release.
  // Recover it at a real Command-up, or between two physical Tab or
  // backquote presses while cycling. Ambiguous or stale input cancels.
  completesMacShortcut(event, canvas, down, missing, wasCompanion) {
    if (missing.length !== 1 || !event.isTrusted || event.ctrlKey || event.altKey ||
        event.defaultPrevented || event.isComposing || event.repeat ||
        event.target !== canvas || canvas.ownerDocument.activeElement !== canvas ||
        !canvas.ownerDocument.hasFocus()) return false;
    const [code] = missing;
    if (!(code in down)) return false;
    const command = down.MetaLeft === 0xffeb ? 'MetaLeft' : down.MetaRight === 0xffec ? 'MetaRight' : null;
    if (!command) return false;
    const switcher = code === 'Tab' || code === 'Backquote';
    const released = event.type === 'keyup' && event.key === 'Meta' && event.code === command && !event.metaKey;
    const cycle = switcher && wasCompanion && event.type === 'keydown' && event.metaKey && event.code === code;
    if (!released && !cycle) return false;
    // Terminal matches the layout's N, which need not be the physical KeyN.
    const newWindow = /^Key[A-Z]$/.test(code) && (down[code] === 0x6e || down[code] === 0x4e);
    if (!switcher && (event.shiftKey || !(newWindow || ['Space', 'KeyO', 'ArrowDown', 'F9', 'F10'].includes(code)))) return false;
    return Object.keys(down).every(key => key === code || key === command ||
      (switcher && event.shiftKey && (key === 'ShiftLeft' || key === 'ShiftRight')));
  }

  // Keep repeats and keyup local even if modifiers are released first.
  takeLocal(code) {
    this.held.set(code, Symbol());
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
      this.result.textContent = t('草稿已保留。选好远端输入框后，再打开「本机输入」。');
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
    this.count.textContent = t('{bytes} / {limit} 字节', {bytes, limit: this.limit});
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
    this.status.textContent = t('正在确认远端输入框…');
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
      this.showError(edit, error.message, t('无法打开远端输入框。'));
    }
  }

  async commit() {
    const edit = this.edit;
    if (!edit || this.submit.disabled || !this.healthy()) return;
    edit.submitting = true;
    this.render();
    this.status.textContent = t('正在插入…');
    try {
      await this.request(edit, 'commit', this.field.value);
    } catch (error) {
      if (this.edit !== edit) return;
      const known = errors[error.message];
      let confirmed = false;
      if (!known) {
        this.status.textContent = t('正在核对插入结果…');
        confirmed = await this.request(edit, 'receipt').then(result => result?.committed === true, () => false);
        if (this.edit !== edit) return;
      }
      if (!confirmed) {
        if (error.message !== 'text_input_invalid') edit.ticket = null;
        edit.submitting = false;
        this.showError(edit, error.message, t('无法确认是否已插入，请核对远端文本。'));
        return;
      }
    }
    if (this.edit !== edit) return;
    edit.ticket = null;
    this.close({ refocus: true });
    this.result.textContent = t('已插入远端输入框。');
  }

  cancelTicket(edit) {
    if (edit?.ticket) {
      void fetch('/text-input', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ lease: edit.lease, operation: 'cancel', ticket: edit.ticket }),
        signal: AbortSignal.timeout(1500), keepalive: true,
      }).catch(() => {});
      edit.ticket = null;
    }
  }

  close({ refocus = false, keepDraft = false } = {}) {
    const edit = this.edit;
    this.edit = null;
    edit?.controller.abort();
    this.cancelTicket(edit);
    this.composing = false;
    if (this.confirm.open) this.confirm.close();
    if (!keepDraft) this.field.value = '';
    if (this.dialog.open) this.dialog.close();
    if (refocus) this.refocus();
  }
}
