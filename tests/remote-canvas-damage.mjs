import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const source = readFileSync(new URL('../remote/canvas-damage.js', import.meta.url));
const { installCanvasDamage } = await import(`data:text/javascript;base64,${source.toString('base64')}`);

class Display {
  constructor() {
    this._viewportLoc = {x: 0, y: 0, w: 2560, h: 1600};
    this._damageBounds = {left: 65535, top: 65535, right: 0, bottom: 0};
    this.waiting = false;
    this.copies = [];
  }

  _damage(x, y, w, h) {
    this._damageBounds.left = Math.min(this._damageBounds.left, x);
    this._damageBounds.top = Math.min(this._damageBounds.top, y);
    this._damageBounds.right = Math.max(this._damageBounds.right, x + w);
    this._damageBounds.bottom = Math.max(this._damageBounds.bottom, y + h);
  }

  pending() { return this.waiting; }

  flip(fromQueue) {
    if (this.waiting && !fromQueue) return 'queued';
    const {left, top, right, bottom} = this._damageBounds;
    this.copies.push([left, top, right, bottom]);
    Object.assign(this._damageBounds, {left: 65535, top: 65535, right: 0, bottom: 0});
  }
}

test('disjoint damage is copied separately and updates inside a tile coalesce', () => {
  const display = new Display();
  installCanvasDamage(display);
  display._damage(16, 32, 32, 16);
  display._damage(32, 40, 32, 16);
  display._damage(2048, 768, 32, 32);
  display.flip();
  assert.deepEqual(display.copies, [[16, 32, 64, 56], [2048, 768, 2080, 800]]);
});

test('a queued flip keeps damage and subsequent frames start empty', () => {
  const display = new Display();
  installCanvasDamage(display);
  display._damage(16, 32, 32, 16);
  display.waiting = true;
  assert.equal(display.flip(), 'queued');
  assert.deepEqual(display.copies, []);
  display._damage(2048, 768, 32, 32);
  display.flip(true);
  display.waiting = false;
  display._damage(240, 32, 32, 16);
  display.flip();
  assert.deepEqual(display.copies, [[16, 32, 48, 48], [2048, 768, 2080, 800], [240, 32, 272, 48]]);
});

test('damage from before installation and full-viewport changes use the normal flip', () => {
  const display = new Display();
  display._damage(1024, 16, 64, 64);
  installCanvasDamage(display);
  display._damage(16, 32, 32, 16);
  display._damage(2048, 768, 32, 32);
  display.flip();
  display._damage(0, 0, 2560, 1600);
  display._damage(32, 64, 16, 16);
  display.flip();
  assert.deepEqual(display.copies, [[16, 16, 2080, 800], [0, 0, 2560, 1600]]);
});
