import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const source = readFileSync(new URL('../remote/canvas-damage.js', import.meta.url));
const { installCanvasDamage, copyVisibleStrip } = await import(`data:text/javascript;base64,${source.toString('base64')}`);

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

test('a small disjoint copy uses the last flip and consumes exactly its coordinates', () => {
  const display = new Display();
  const data = new Uint8ClampedArray(80 * 24 * 4);
  const canvas = {width:2560, height:1600, getContext: () => ({
    getImageData(...args) {
      assert.deepEqual(args, [300, 512, 80, 24]);
      return {data};
    }
  })};
  const socket = {rQlen: 6, rQslice: () => [1,44,2,0], rQskipBytes(n) { this.rQlen -= n; }};
  const rect = {x:300, y:508, width:80, height:24};
  display._damageBounds = {left:300, right:380, top:0, bottom:512};
  display.blitImage = (...args) => assert.deepEqual(args, [300,508,80,24,data,0]);
  assert.equal(copyVisibleStrip(display, canvas, socket, rect), true);
  assert.equal(socket.rQlen, 2);
  assert.equal(copyVisibleStrip(display, canvas, socket, rect), false);
  socket.rQlen = 4;
  display._damageBounds.bottom++;
  assert.equal(copyVisibleStrip(display, canvas, socket, rect), false);
  display._damageBounds.bottom--;
  display.waiting = true;
  assert.equal(copyVisibleStrip(display, canvas, socket, rect), false);
  display.waiting = false;
  assert.equal(copyVisibleStrip(display, canvas, socket, {...rect, width:2000, height:100}), false);
  display._viewportLoc.x = 1;
  assert.equal(copyVisibleStrip(display, canvas, socket, rect), false);
  assert.equal(socket.rQlen, 4);
});

test('a leading HD strip requires a buffered second CopyRect in the same update', () => {
  const display = new Display();
  const rect = {x:0, y:0, width:1024, height:384, rects:2};
  const packet = Uint8Array.of(0,0,0,5, 0,0,1,128, 4,0,1,128, 0,0,0,1);
  const socket = {rQlen:15, rQslice: (a,b) => packet.subarray(a,b),
    rQskipBytes(n) { this.rQlen -= n; }};
  const data = new Uint8ClampedArray(rect.width * rect.height * 4);
  const canvas = {width:2560, height:1600, getContext: () => ({
    getImageData(...args) {
      assert.deepEqual(args, [0,5,1024,384]);
      return {data};
    }
  })};
  const copy = overrides => copyVisibleStrip(display, canvas, socket, {...rect,...overrides}, true);
  let writes = 0;
  display.blitImage = (x,y,w,h,pixels,offset) => {
    assert.deepEqual([x,y,w,h,offset], [0,0,1024,384,0]);
    assert.equal(pixels, data);
    writes++;
  };
  assert.equal(copy(), false);
  socket.rQlen = packet.length;
  assert.equal(copy({rects:1}), false);
  assert.equal(copy({height:383}), false);
  assert.equal(copy({height:1025}), false);
  packet[15] = 7;
  assert.equal(copy(), false);
  packet[15] = 1;
  assert.equal(writes, 0);
  assert.equal(socket.rQlen, 16);
  assert.equal(copy(), true);
  assert.equal(writes, 1);
  assert.equal(socket.rQlen, 12);
});

test('side strips reuse only the untouched gap before another draw or flip', () => {
  for (const change of ['none', 'prior', 'strip', 'draw', 'flip']) {
    const display = new Display();
    installCanvasDamage(display);
    display._damage(0, 0, 2200, 500);
    display.blitImage = (x,y,w,h) => display._damage(x,y,w,h);
    const canvas = {width:2560, height:1600, getContext: () => ({
      getImageData: () => ({data:new Uint8ClampedArray(100*40*4)})
    })};
    const copy = (x,y) => {
      const socket = {rQlen:4, rQslice: () => [x>>8,x&255,y>>8,y&255],
        rQskipBytes(n) { this.rQlen -= n; }};
      const copied = copyVisibleStrip(display, canvas, socket, {x,y:y-5,width:100,height:40});
      assert.equal(socket.rQlen, copied ? 0 : 4);
      return copied;
    };
    assert.ok(copy(100,520));
    if (change === 'draw') display._damage(850,530,1,1);
    if (change === 'flip') {
      display.flip();
      Object.assign(display._damageBounds, {left:0, top:0, right:2200, bottom:555});
    }
    assert.equal(copy(change === 'strip' ? 199 : 800, change === 'prior' ? 499 : 520),
                 change === 'none');
  }
});
