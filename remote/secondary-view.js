import RFB from '/novnc/core/rfb.js';
import { SecondaryWindow } from '/secondary-window.js';
import { secondaryWheel } from '/wheel-input.js';

const CHECK_INTERVAL_MS = 400;
const VALID_FOR_MS = 2000;

// The owner can still use the original viewer to unlock the desktop. Only
// mirror an unlocked, settled output from the lease that opened this window.
export class SecondaryView {
  constructor(client, lease, keys, closed) {
    this.client = client;
    this.lease = lease;
    this.keys = keys;
    this.window = new SecondaryWindow({
      closed: () => {
        this.pause();
        client.secondaryView = null;
        closed();
      },
      ready: () => this.ready() && client.health.check() && !document.querySelector('dialog[open]'),
      bind: canvas => {
        canvas.ownerDocument.documentElement.lang = document.documentElement.lang;
        const unbind = this.bindKeyboard(canvas);
        const warning = this.mirrorIdleWarning(canvas.ownerDocument);
        return () => { unbind(); warning?.disconnect(); };
      },
      pointer: (x, y, mask, event) => {
        if (this.reconcile(event)) this.pointer(x, y, mask);
      },
      wheel: (x, y, event) => this.wheel(x, y, event),
      release: () => {
        this.wheelCarry = null;
        if (client.secondaryInput) client.releaseInput();
      },
    });
  }

  ready() {
    const client = this.client;
    return client.secondaryView === this && client.inputConnected() &&
      this.configuration === client.outputConfigurationId && performance.now() < this.expires;
  }

  pause() {
    this.configuration = null;
    this.controller?.abort();
    this.cancelCheck?.();
    this.cancelExpiry?.();
    this.window.clear();
  }

  // Either tab can be throttled in the background. Run a single check
  // from whichever window wakes first, including after visibility changes.
  schedule(callback, delay) {
    const popup = this.window.popup;
    let pending = true;
    const run = () => {
      if (!pending) return;
      cancel();
      callback();
    };
    const primaryTimer = setTimeout(run, delay);
    const secondaryTimer = popup.setTimeout(run, delay);
    const cancel = () => {
      pending = false;
      clearTimeout(primaryTimer);
      if (this.window.active) popup.clearTimeout(secondaryTimer);
    };
    return cancel;
  }

  resume() {
    this.pause();
    const controller = this.controller = new AbortController();
    const unavailable = () => {
      if (controller.signal.aborted) return;
      this.unavailable = true;
      this.window.close();
    };
    const check = async () => {
      const started = performance.now();
      try {
        const response = await fetch('/output/secondary/window', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ lease: this.lease }),
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(VALID_FOR_MS)]),
        });
        if (!response.ok) throw new Error();
        const {lock_generation, configuration_id} = await response.json();
        if (controller.signal.aborted) return;
        if (!Number.isSafeInteger(lock_generation) || configuration_id !== this.client.outputConfigurationId ||
            (this.lock !== undefined && lock_generation !== this.lock)) throw new Error();
        this.lock = lock_generation;
        const initial = this.configuration === null;
        this.configuration = configuration_id;
        this.expires = started + VALID_FOR_MS;
        if (!this.ready()) throw new Error();
        this.cancelExpiry?.();
        this.cancelExpiry = this.schedule(unavailable, this.expires - performance.now());
        if (initial) this.draw();
        this.cancelCheck = this.schedule(check, CHECK_INTERVAL_MS);
        if (document.hidden) this.client.health.tick();
      } catch {
        unavailable();
      }
    };
    void check();
  }

  draw() {
    if (this.ready()) this.window.draw(this.client._canvas, this.client.previewRegions.secondary);
  }

  // noVNC flushes each key and pointer message separately. The private
  // capture adapter strips this envelope before dispatch to the shared seat.
  // Even input already in flight must never type into the lock screen.
  guard(data) {
    if (!(data instanceof Uint8Array) || ![4, 5, 255].includes(data[0])) return data;
    const guarded = new Uint8Array(9 + data.length);
    guarded[0] = 253;
    new DataView(guarded.buffer).setBigUint64(1, BigInt(this.lock));
    guarded.set(data, 9);
    return guarded;
  }

  // The main tab can be hidden while this window is in use. Mirror only
  // the translated warning and timer, with no additional lease or polling.
  mirrorIdleWarning(doc) {
    if (!this.client.idleWarning) return;
    const {panel, countdown} = this.client.idleWarning;
    const warning = doc.createElement('aside');
    warning.style.cssText = 'position:fixed;top:8px;max-width:85vw;padding:8px 12px;border-radius:8px;' +
      'background:#fff2cc;color:#422b00;font:16px system-ui';
    warning.addEventListener('pointerdown', event => event.preventDefault());
    const label = doc.createElement('span');
    label.setAttribute('role', 'alert');
    label.textContent = panel.querySelector('[role=alert]').textContent;
    const timer = doc.createElement('span');
    timer.setAttribute('role', 'timer');
    warning.append(label, ' ', timer);
    const sync = () => {
      warning.hidden = panel.hidden;
      timer.textContent = countdown.textContent;
    };
    const observer = new MutationObserver(sync);
    observer.observe(panel, {attributes: true, attributeFilter: ['hidden'], childList: true, subtree: true});
    sync();
    doc.body.append(warning);
    return observer;
  }

  reconcile(event) {
    if (event.type.startsWith('pointer') || event.type === 'wheel') this.client.pad.hide();
    this.client.secondaryInput = true;
    this.client.reconcileInput(event, this.window.canvas);
    return this.ready();
  }

  bindKeyboard(canvas) {
    const client = this.client;
    const key = event => {
      if (!event.isTrusted || !this.window.canInput() || this.keys.consumes(event, canvas) ||
          (event.repeat && !Object.hasOwn(client._keyboard._keyDownList, event.code))) {
        event.preventDefault();
        return;
      }
      if (this.reconcile(event) && !client.normalizeCanvasKey(event)) client._keyboard._eventHandlers[event.type](event);
      event.preventDefault();
    };
    canvas.addEventListener('keydown', key);
    canvas.addEventListener('keyup', key);
    return () => {
      canvas.removeEventListener('keydown', key);
      canvas.removeEventListener('keyup', key);
    };
  }

  pointer(x, y, mask) {
    const client = this.client;
    if (this.wheelCarry && (x !== this.wheelCarry.x || y !== this.wheelCarry.y ||
        (mask & 7) !== (client._mouseButtonMask & 7))) this.wheelCarry = null;
    const changed = mask !== client._mouseButtonMask;
    client.clearPendingMouseMove();
    client.lastPointer = [x, y];
    client._mouseButtonMask = mask;
    RFB.messages.pointerEvent(client._sock, x, y, mask);
    if (changed) {
      client.requestInputFrame();
      client.resumeViewportResize();
    }
  }

  wheel(x, y, event) {
    if (!this.reconcile(event)) return;
    this.wheelCarry = secondaryWheel(this.wheelCarry, x, y, event);
    const mask = this.client._mouseButtonMask;
    for (const bit of this.wheelCarry.steps) {
      if (!this.ready()) return;
      this.pointer(x, y, mask | bit);
      if (this.ready()) this.pointer(x, y, mask);
    }
  }
}
