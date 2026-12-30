// Distances are in CSS pixels. The viewer owns scaling, the cursor and all
// button cleanup, including cancellation before a drop reaches the desktop.
const SLOP = 5;
const TAP_MS = 300;
const HOLD_MS = 350;
const NOTCH = 40;

function distance(a, b) {
  return Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY);
}

export class Touchpad {
  constructor({move, button, scroll, cancel}) {
    this.move = move;
    this.button = button;
    this.scroll = scroll;
    this.cancel = cancel;
    this.reset();
  }

  reset() {
    this.gesture = null;
    this.lastTap = null;
  }

  handle({type, targetTouches, changedTouches, timeStamp}) {
    const touches = Array.from(targetTouches);
    const g = this.gesture;
    if (type === 'touchcancel' || touches.length > 2 ||
        (type === 'touchstart' && (g?.dragging || g?.lifting))) {
      this.reset();
      if (g?.dragging) this.cancel();
      return;
    }
    if (type === 'touchstart') {
      // Ignore new contacts joining fingers left over from an interruption.
      if (!g && touches.length !== changedTouches.length) return;
      const tap = this.lastTap;
      this.lastTap = null;
      this.gesture = {
        start: g?.start ?? timeStamp,
        origins: new Map(touches.map(t => [t.identifier, t])),
        moved: g?.moved ?? false,
        repeat: tap && timeStamp - tap.time <= TAP_MS && distance(tap.point, touches[0]) <= 32,
        last: touches[0],
        scrollY: touches.length === 2 ? (touches[0].clientY + touches[1].clientY) / 2 : null,
      };
      return;
    }
    if (!g) return;

    // A short stroke can arrive entirely in the final touchend sample.
    const ending = type === 'touchend';
    if (ending) {
      for (const touch of changedTouches) {
        if (g.origins.has(touch.identifier)) touches.push(touch);
      }
    }
    const elapsed = timeStamp - g.start;
    const moved = touches.some(t => distance(t, g.origins.get(t.identifier)) > SLOP);
    if (g.origins.size === 1) {
      const point = touches[0];
      // Never start a drag on release, even if the finger slipped on lift.
      if (!ending && !g.moved && moved && (g.repeat || elapsed >= HOLD_MS)) {
        g.dragging = true;
        this.button(1, true);
      }
      g.moved ||= moved;
      if (g.moved) {
        const dx = point.clientX - g.last.clientX;
        const dy = point.clientY - g.last.clientY;
        g.last = point;
        if (dx || dy) this.move(dx, dy);
      }
    } else {
      g.moved ||= moved;
      // Once a finger lifts, the remaining finger can invalidate a tap,
      // but cannot move the cursor or generate any further scroll steps.
      if (!g.lifting) {
        const y = (touches[0].clientY + touches[1].clientY) / 2;
        const steps = Math.trunc((g.scrollY - y) / NOTCH);
        if (steps) {
          g.scrollY -= steps * NOTCH;
          this.scroll(Math.max(-16, Math.min(16, steps)));
        }
      }
      if (ending) g.lifting = true;
    }

    if (!ending || targetTouches.length) return;
    this.gesture = null;
    if (g.dragging) {
      this.button(1, false);
    } else if (!g.moved && elapsed <= TAP_MS) {
      const mask = g.origins.size === 1 ? 1 : 4;
      if (mask === 1) this.lastTap = {point: touches[0], time: timeStamp};
      this.button(mask, true);
      this.button(mask, false);
    }
  }
}
