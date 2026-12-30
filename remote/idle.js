import { t } from './i18n.js';

// The gateway owns the deadline. Reading it never counts as user activity.
export async function readIdle(lease, signal, continueViewer = null) {
  const response = await fetch('/idle', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(continueViewer ? {lease, viewer: continueViewer, continue: true} : {lease}),
    signal: AbortSignal.any([signal, AbortSignal.timeout(3000)]),
  });
  const result = await response.json();
  if (response.status === 409 && result.error) return result;
  if (!response.ok || !Number.isFinite(result.remaining_ms) || !Number.isFinite(result.warning)) {
    throw new Error('Idle state unavailable');
  }
  return result;
}

export class IdleWarning {
  lifetime = new AbortController();
  panel = document.querySelector('#idle-warning');
  countdown = document.querySelector('#idle-countdown');
  button = document.querySelector('#idle-continue');

  constructor(lease, viewer, expired, refocus) {
    this.lease = lease;
    this.viewer = viewer;
    this.expired = expired;
    this.refocus = refocus;
    const {signal} = this.lifetime;
    this.button.addEventListener('focus', event => { this.previous = event.relatedTarget; }, {signal});
    this.button.addEventListener('click', event => {
      if (event.isTrusted && !this.panel.hidden && !this.sending && !document.hidden) void this.check(true);
    }, {signal});
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden && !this.sending) void this.check();
    }, {signal});
    document.addEventListener('toggle', event => {
      if (event.target.matches('dialog') && !this.panel.hidden) this.place();
    }, {capture: true, signal});
  }

  // Outside an open modal, a visible button would still be inert.
  place() {
    const host = document.activeElement?.closest('dialog[open]') ?? document.querySelector('dialog[open]') ?? document.body;
    if (this.panel.parentElement !== host) host.append(this.panel);
    this.panel.hidden = false;
  }

  hide() {
    const focused = document.activeElement === this.button;
    this.panel.hidden = true;
    if (!focused) return;
    if (this.previous?.closest('dialog[open]')) this.previous.focus();
    else this.refocus();
  }

  async check(resume = false) {
    clearTimeout(this.timer);
    this.request?.abort();
    const request = this.request = new AbortController();
    this.sending = resume;
    const start = performance.now();
    let result;
    try {
      result = await readIdle(this.lease, request.signal, resume ? this.viewer : null);
    } catch {
      if (request.signal.aborted) return;
      // Never replay a Continue whose outcome is unknown.
      this.sending = false;
      if (!this.panel.hidden) this.countdown.textContent = t('正在确认…');
      this.timer = setTimeout(() => this.check(), 1000);
      return;
    }
    if (request.signal.aborted) return;
    this.sending = false;
    if (result.error === 'idle_timeout') return this.expired();
    if (result.error) return this.stop();
    // Sleep until the warning window, then refresh once per second. A
    // keyboard or pointer event may have moved the server deadline.
    const remaining = result.remaining_ms - (performance.now() - start);
    const delay = remaining - result.warning * 1000;
    if (delay > 0) this.hide();
    else {
      this.countdown.textContent = remaining > 0 ?
        t('{seconds} 秒', {seconds: Math.ceil(remaining / 1000)}) : t('正在确认…');
      this.place();
    }
    this.timer = setTimeout(() => this.check(), delay > 0 ? Math.min(2147483647, delay) : 1000);
  }

  stop() {
    this.lifetime.abort();
    this.request?.abort();
    clearTimeout(this.timer);
    this.panel.hidden = true;
  }
}
