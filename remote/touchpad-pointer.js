import { Touchpad } from '/touchpad.js';

// The ring lives in the upright preview, outside the canvas copied for
// spectators. Feed noVNC the same canvas-relative CSS coordinates as a mouse.
export class TouchpadPointer {
  constructor(client) {
    this.client = client;
    const overlay = document.createElement('span');
    overlay.className = 'touchpad-overlay';
    overlay.setAttribute('aria-hidden', 'true');
    this.ring = document.createElement('span');
    this.ring.id = 'touchpad-cursor';
    this.ring.hidden = true;
    overlay.append(this.ring);
    client.previewFrame.append(overlay);
    this.gesture = new Touchpad({
      move: (dx, dy) => {
        this.position(dx, dy);
        client._mousePos = {x: this.x, y: this.y};
        client._sendMouse(this.x, this.y, client._mouseButtonMask);
      },
      button: (mask, down) => {
        client.touchButtonMask = down ? mask : 0;
        client._handleMouseButton(this.x, this.y, down, mask);
        if (down) client.requestInputFrame();
      },
      scroll: steps => {
        const mask = steps > 0 ? 16 : 8;
        for (let i = 0; i < Math.abs(steps); i++) {
          client._handleMouseButton(this.x, this.y, true, mask);
          client._handleMouseButton(this.x, this.y, false, mask);
        }
      },
      cancel: () => client.cancelTouchInput(),
    });
  }

  // The compositor fences input immediately at lock/unlock. Also forget
  // local contacts, even if a full lock cycle occurred between two polls.
  syncLock(result) {
    const generation = result.locked ? null : result.lock_generation;
    if (generation === undefined || generation === this.generation) return;
    const unlocking = this.locked;
    if (generation === null || this.generation !== undefined) {
      this.client.cancelTouchInput();
      this.hide();
    }
    this.generation = generation;
    if (unlocking && this.client.inputConnected()) this.client.showTouchpad();
  }

  get locked() { return this.generation === null; }

  hide() {
    if (this.ring.hidden) return;
    this.gesture.reset();
    this.ring.hidden = true;
  }

  // Preserve the last remote pixel across scale changes. The forward
  // transform is the inverse of the conversion in ClearRFB._sendMouse.
  show([a, b, c, d]) {
    const client = this.client;
    const region = client.previewRegions[client.previewView];
    const frame = client.previewFrame.getBoundingClientRect();
    const scale = client._display.scale;
    const [x, y] = client.lastPointer ?? [NaN, NaN];
    const u = (x + .5 - (region?.x ?? 0)) * scale, v = (y + .5) * scale;
    this.left = a * u + c * v + (a + c < 0 ? frame.width : 0);
    this.top = b * u + d * v + (b + d < 0 ? frame.height : 0);
    if (!(this.left >= 0 && this.left < frame.width && this.top >= 0 && this.top < frame.height)) {
      const screen = client._screen.getBoundingClientRect();
      this.left = (Math.max(frame.left, screen.left) + Math.min(frame.right, screen.right)) / 2 - frame.left;
      this.top = (Math.max(frame.top, screen.top) + Math.min(frame.bottom, screen.bottom)) / 2 - frame.top;
    }
    this.ring.hidden = false;
    this.position(0, 0);
  }

  position(dx, dy) {
    const client = this.client;
    const frame = client.previewFrame.getBoundingClientRect();
    const canvas = client._canvas.getBoundingClientRect();
    const edge = client._display.scale / 2;
    this.left = Math.max(edge, Math.min(frame.width - edge, this.left + dx));
    this.top = Math.max(edge, Math.min(frame.height - edge, this.top + dy));
    this.ring.style.left = this.left + 'px';
    this.ring.style.top = this.top + 'px';
    this.x = frame.left - canvas.left + this.left;
    this.y = frame.top - canvas.top + this.top;
    if (client.scaleViewport) return;
    const screen = client._screen;
    const bounds = screen.getBoundingClientRect();
    const offset = (pos, size) => pos - Math.max(16, Math.min(size - 16, pos));
    screen.scrollBy(offset(frame.left + this.left - bounds.left, screen.clientWidth),
                    offset(frame.top + this.top - bounds.top, screen.clientHeight));
  }

  handle(event) {
    const client = this.client;
    if (event.type === 'touchstart' && event.targetTouches.length === event.changedTouches.length) {
      if (client._mouseMoveTimer !== null) {
        client.clearPendingMouseMove();
        client._sendMouse(client._mousePos.x, client._mousePos.y, 0);
      }
      client.pixelCarry = client.wheelAxes = client.wheelBurst = null;
      if (this.ring.hidden) client.showTouchpad();
      else this.position(0, 0);
      client._mousePos = {x: this.x, y: this.y};
    }
    this.gesture.handle(event);
  }
}
