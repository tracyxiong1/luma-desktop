// Inverse of the rotation already applied to each output in the RFB canvas.
export const previewTransforms = {
  0: [1, 0, 0, 1],
  90: [0, -1, 1, 0],
  180: [-1, 0, 0, -1],
  270: [0, 1, -1, 0],
};

export function rotatedBoundsOrigin([a, b, c, d], x, width, height) {
  return [
    a * x + Math.min(0, a * width) + Math.min(0, c * height),
    b * x + Math.min(0, b * width) + Math.min(0, d * height),
  ];
}

// Use the rendered box, including fractional CSS pixels. Invert the exact
// drawing transform at pixel centres so captured drags end inside this output.
function framebufferPoint(canvas, region, event) {
  const box = canvas.getBoundingClientRect();
  if (!box.width || !box.height) return null;
  const pixel = (p, size) => Math.min(size - 1, Math.max(0, Math.floor(p * size))) + .5;
  const matrix = previewTransforms[region.rotation];
  const [a, b, c, d] = matrix;
  const [left, top] = rotatedBoundsOrigin(matrix, 0, region.width, region.height);
  const u = left + pixel((event.clientX - box.left) / box.width, canvas.width);
  const v = top + pixel((event.clientY - box.top) / box.height, canvas.height);
  return [region.x + Math.floor(a * u + b * v), Math.floor(c * u + d * v)];
}

export class SecondaryWindow {
  constructor(handlers) {
    this.handlers = handlers;
    this.canvas = null;
    this.region = null;
    this.capture = null;
  }

  get active() {
    try {
      return !!this.canvas && !this.popup.closed && this.popup.document === this.canvas.ownerDocument;
    } catch { return false; } // The user navigated away.
  }

  canInput() {
    return !!this.region && this.active && !this.popup.document.hidden &&
      this.popup.document.hasFocus() && this.handlers.ready();
  }

  open(title) {
    if (this.active) {
      this.focus();
      return true;
    }
    this.close();
    let popup;
    try { popup = window.open('about:blank', '_blank', 'popup,width=960,height=720'); }
    catch { return false; }
    if (!popup || popup.closed) return false;
    // Never load a viewer URL or expose its opener to a later navigation.
    popup.opener = null;
    try { popup.sessionStorage.clear(); } catch { /* Storage may be disabled. */ }
    const doc = popup.document;
    doc.title = title;
    doc.body.style.cssText = 'margin:0;display:grid;place-items:center;height:100vh;overflow:hidden;background:#191919';
    const canvas = doc.createElement('canvas');
    canvas.width = canvas.height = 0;
    canvas.tabIndex = 0;
    canvas.setAttribute('aria-label', title);
    doc.body.append(canvas);
    this.canvas = canvas;
    this.popup = popup;
    this.context = canvas.getContext('2d', { alpha: false });
    this.unbind = this.handlers.bind(canvas);

    const closed = () => { if (this.canvas === canvas) this.close(); };
    popup.addEventListener('pagehide', closed);
    window.addEventListener('pagehide', closed);
    this.onExit = closed;
    // Some browsers retire a closed window without dispatching pagehide.
    this.poll = setInterval(() => { if (!this.active) closed(); }, 500);
    const release = () => { if (this.canvas === canvas) this.release(); };
    popup.addEventListener('blur', release);
    canvas.addEventListener('blur', release);
    doc.addEventListener('visibilitychange', () => { if (doc.hidden) release(); });
    canvas.addEventListener('pointercancel', release);
    canvas.addEventListener('lostpointercapture', event => {
      if (event.pointerId === this.capture && !canvas.hasPointerCapture(event.pointerId)) release();
    });
    canvas.addEventListener('contextmenu', event => event.preventDefault());
    for (const type of ['pointerdown', 'pointermove', 'pointerup', 'wheel']) {
      canvas.addEventListener(type, event => {
        event.preventDefault();
        if (this.canvas !== canvas || !event.isTrusted || !this.canInput()) return;
        const point = framebufferPoint(canvas, this.region, event);
        if (!point) return release();
        if (type === 'wheel') return this.handlers.wheel(...point, event);
        if (event.pointerType !== 'mouse') return;
        if (type === 'pointerdown') {
          if (event.button > 2) return;
          canvas.focus();
          try { canvas.setPointerCapture(event.pointerId); }
          catch { return; }
          this.capture = event.pointerId;
        } else if ((event.buttons || type === 'pointerup') && this.capture !== event.pointerId) {
          // A button held across focus changes cannot begin a drag here.
          return;
        }
        if (type === 'pointerup') this.capture = null;
        // DOM orders right before middle. RFB uses the opposite order.
        const mask = (event.buttons & 1) | ((event.buttons & 2) << 1) | ((event.buttons & 4) >> 1);
        this.handlers.pointer(...point, mask, event);
      }, { passive: false });
    }
    this.focus();
    return true;
  }

  focus() {
    if (!this.active) return;
    this.popup.focus();
    this.canvas.focus();
  }

  draw(source, region) {
    if (!this.active) return;
    if (!region || region.x + region.width > source.width || region.height > source.height)
      return this.clear();
    const { x, width, height, rotation, scale } = region;
    const { canvas, context } = this;
    if (region !== this.region) {
      const matrix = previewTransforms[rotation];
      const [left, top] = rotatedBoundsOrigin(matrix, 0, width, height);
      const sideways = matrix[0] === 0;
      canvas.width = sideways ? height : width;
      canvas.height = sideways ? width : height;
      canvas.style.width = `min(${canvas.width / scale}px,100vw,${100 * canvas.width / canvas.height}vh)`;
      context.setTransform(...matrix, -left, -top);
    }
    context.drawImage(source, x, 0, width, height, 0, 0, width, height);
    this.region = region;
    canvas.style.cursor = source.style.getPropertyValue('--luma-cursor');
  }

  release() {
    const id = this.capture;
    this.capture = null;
    if (id !== null && this.canvas.hasPointerCapture(id)) this.canvas.releasePointerCapture(id);
    this.handlers.release();
  }

  clear() {
    if (!this.region) return;
    this.region = null;
    this.canvas.width = this.canvas.height = 0;
    this.release();
  }

  close() {
    if (!this.canvas || this.closing) return;
    // Releasing a held button can itself end the connection.
    this.closing = true;
    const popup = this.active && this.popup;
    window.removeEventListener('pagehide', this.onExit);
    clearInterval(this.poll);
    this.clear();
    this.canvas = this.popup = this.context = this.onExit = null;
    this.unbind?.();
    this.unbind = null;
    if (popup) popup.close();
    this.closing = false;
    this.handlers.closed();
  }
}
