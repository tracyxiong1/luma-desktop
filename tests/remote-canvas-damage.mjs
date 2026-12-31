import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const source = readFileSync(new URL('../remote/canvas-damage.js', import.meta.url));
const { installCanvasDamage, copyVisibleStrip, largeScrollBand, scrollCopySamples } = await import(`data:text/javascript;base64,${source.toString('base64')}`);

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

test('during HD scrolling, a buffered pair still accepts non-vertical or disjoint sources', () => {
  const rect = {x:320, y:80, width:1024, height:640, rects:2};
  const display = new Display();
  const canvas = {width:2560, height:1600, getContext: () => ({
    getImageData: () => ({data:new Uint8ClampedArray(rect.width * rect.height * 4)})
  })};
  let draws = 0;
  display.blitImage = () => draws++;
  for (const [sx, sy] of [[321,80], [320,80], [330,82], [320,720]]) {
    const packet = Uint8Array.of(sx>>8,sx&255,sy>>8,sy&255, 0,0,0,0, 0,1,0,1, 0,0,0,0);
    const socket = {rQlen:16, rQslice:(a,b) => packet.subarray(a,b),
      rQskipBytes(n) { this.rQlen -= n; }};
    const copy = props => copyVisibleStrip(display, canvas, socket, {...rect,...props}, true, false, true);
    assert.equal(copy(), false);
    packet[15] = 1;
    socket.rQlen = 15;
    assert.equal(copy(), false);
    socket.rQlen = 16;
    assert.equal(copy({rects:1}), false);
    assert.equal(copy({height:1025}), false);
    assert.equal(socket.rQlen, 16);
    assert.ok(copy());
    assert.equal(socket.rQlen, 12);
  }
  assert.equal(draws, 4);
});

test('large scroll readback needs sustained fast copies and retires after an expensive read', () => {
  for (const duration of [0, -1, 1, 6.25, NaN]) assert.equal(scrollCopySamples(1, false, duration), 0);
  let count = scrollCopySamples(0, false, 0.1);
  assert.equal(count, 1);
  assert.equal(scrollCopySamples(count, true, 0.2), 1);
  count = scrollCopySamples(count, false, 0.3);
  assert.equal(count, 2);
  assert.equal(scrollCopySamples(count, true, 5.5), 2);
  count = scrollCopySamples(count, true, 16);
  assert.equal(count, null);
  for (const ms of [0.1, 0.1, 0.1]) {
    count = scrollCopySamples(count, false, ms);
    assert.equal(count, null);
  }
});

test('a split HD copy can switch decoders between frames without consuming the next header', () => {
  const display = new Display();
  installCanvasDamage(display);
  const rect = {x:100, y:0, width:1024, height:512, rects:2};
  const packet = Uint8Array.of(0,100,0,96,0x55);
  let end = 3, offset = 0, reads = 0;
  const socket = {
    get rQlen() { return end - offset; },
    rQslice: (a,b) => packet.subarray(offset+a, offset+b),
    rQskipBytes(n) { assert.equal(n, 4); offset += n; }
  };
  const data = new Uint8ClampedArray(rect.width * rect.height * 4);
  const canvas = {width:2560, height:1600, getContext: () => ({
    getImageData() { reads++; return {data}; }
  })};
  display.blitImage = (x,y,w,h) => display._damage(x,y,w,h);
  const canSample = () => largeScrollBand(display, canvas, socket, rect);
  const copy = scrolling => copyVisibleStrip(display, canvas, socket, rect, true, false, scrolling);
  assert.equal(canSample(), false);
  assert.equal(copy(true), false);
  assert.equal(offset, 0);

  end = packet.length;
  assert.ok(canSample());
  assert.equal(copy(false), false);
  assert.deepEqual(socket.rQslice(0,4), packet.subarray(0,4));
  socket.rQskipBytes(4); // Ordinary decoder consumes the original source.
  display._damage(rect.x, rect.y, rect.width, rect.height);
  for (const sy of [80, 64]) {
    assert.equal(socket.rQslice(0,1)[0], 0x55);
    offset = 0;
    packet[3] = sy;
    assert.equal(canSample(), false);
    display.flip();
    canvas.width--;
    assert.equal(canSample(), false);
    assert.equal(copy(true), false);
    canvas.width++;
    assert.ok(canSample());
    assert.ok(copy(true));
    assert.equal(socket.rQlen, 1);
  }
  assert.equal(reads, 2);
});

test('large first HD scroll band reuses only valid, unchanged visible pixels', () => {
  const display = new Display();
  const socket = {rQlen: 4, rQslice: () => [0, 100, 0, 96], rQskipBytes(n) { this.rQlen -= n; }};
  const rect = {x:100, y:0, width:1530, height:880, rects:2};
  let draws = 0;
  const data = new Uint8ClampedArray(1530 * 880 * 4);
  const canvas = {width:2560, height:1600, getContext: () => ({
    getImageData(...values) {
      assert.deepEqual(values, [100,96,1530,880]);
      return {data};
    }
  })};
  display.blitImage = (x,y,w,h,pixels,offset) => {
    assert.deepEqual([x,y,w,h,offset], [100,0,1530,880,0]);
    assert.equal(pixels, data);
    draws++;
  };
  const copy = (props, opts = [true,false,true]) =>
    copyVisibleStrip(display, canvas, socket, {...rect,...props}, ...opts);
  for (const change of [{x:101}, {y:96}, {y:976}, {width:160}, {width:2000}, {rects:1}])
    assert.equal(copy(change), false);
  for (const flags of [[false,false,true],[true,true,true],[true,false,false]])
    assert.equal(copy({}, flags), false);
  socket.rQlen = 3;
  assert.equal(copy({}), false);
  socket.rQlen = 4;
  display.waiting = true;
  assert.equal(copy({}), false);
  display.waiting = false;
  display._damage(34,57,20,6);
  assert.equal(copy({}), false);
  display.flip();
  assert.equal(socket.rQlen, 4);
  assert.equal(draws, 0);
  assert.equal(copy({}), true);
  assert.equal(socket.rQlen, 0);
  assert.equal(draws, 1);
});

test('a direct HD scroll copy clips alpha writes and consumes the source only once', () => {
  const previous = globalThis.Path2D;
  globalThis.Path2D = class { rect(...coords) { this.coords = coords; } };
  try {
    const display = new Display();
    const presentations = [];
    installCanvasDamage(display, right => presentations.push(right));
    const canvas = display._target = {width:2560, height:1600};
    display._targetCtx = {};
    const dst = display._backbuffer = {width:2560, height:1600};
    const rect = {x:100, y:0, width:1530, height:880, rects:2};
    const socket = {rQlen:5, rQslice:() => [0,100,0,96], rQskipBytes(n) { this.rQlen -= n; }};
    const calls = [];
    display._drawCtx = {
      canvas:dst,
      save() { calls.push('save'); },
      restore() { calls.push('restore'); },
      clip(area) { calls.push(area.coords); },
      drawImage(source, ...args) {
        assert.equal(source, canvas);
        assert.equal(this.globalCompositeOperation, 'copy');
        calls.push(args);
      },
    };
    const copy = () => copyVisibleStrip(display, canvas, socket, rect, true, false, true);
    // A resized or detached target must not receive a direct copy. This
    // fixture has no readable source, so the regular decoder keeps the bytes.
    dst.width--;
    assert.equal(copy(), null);
    dst.width++;
    delete display._drawCtx.canvas;
    assert.equal(copy(), null);
    display._drawCtx.canvas = dst;
    display._targetCtx.isContextLost = () => true;
    assert.equal(copy(), null);
    delete display._targetCtx.isContextLost;
    display.waiting = true;
    assert.equal(copy(), false);
    display.waiting = false;
    assert.equal(socket.rQlen, 5);
    assert.deepEqual(calls, []);
    const draw = display._drawCtx.drawImage;
    display._drawCtx.drawImage = () => { throw Error('write failed'); };
    assert.throws(copy, /write failed/);
    assert.deepEqual(calls.splice(0), ['save', [100,0,1530,880], 'restore']);
    assert.equal(socket.rQlen, 5);
    display._drawCtx.drawImage = draw;
    assert.equal(copy(), true);
    assert.deepEqual(calls, ['save', [100,0,1530,880], [100,96,1530,880,100,0,1530,880], 'restore']);
    assert.deepEqual(display._damageBounds, {left:100, top:0, right:1630, bottom:880});
    assert.equal(socket.rQlen, 1);
    // Secondary presentation is notified by the flip, once per update.
    assert.deepEqual(presentations, []);
    display.flip();
    assert.deepEqual(presentations, [1630]);
  } finally {
    if (previous === undefined) delete globalThis.Path2D;
    else globalThis.Path2D = previous;
  }
});

function scrollCopy(display, {x, y, width, height, sy}, leading = true) {
  const packet = Uint8Array.of(x >> 8, x & 255, sy >> 8, sy & 255, 0x55);
  const socket = {rQlen:packet.length, rQslice:(a,b) => packet.subarray(a,b),
    rQskipBytes(n) { assert.equal(n, 4); this.rQlen -= n; }};
  let data;
  let reads = 0, draws = 0;
  const canvas = {width:2560, height:1600, getContext: () => ({
    getImageData(...args) {
      assert.deepEqual(args, [x, sy, width, height]);
      reads++;
      data = new Uint8ClampedArray(width * height * 4);
      return {data};
    }
  })};
  display.blitImage = (dx,dy,w,h,pixels,offset) => {
    assert.deepEqual([dx,dy,w,h,offset], [x,y,width,height,0]);
    assert.equal(pixels, data);
    draws++;
    display._damage(dx,dy,w,h);
  };
  const copied = copyVisibleStrip(display, canvas, socket,
    {x,y,width,height,rects:2}, leading, false, true);
  assert.deepEqual([reads,draws,socket.rQlen], copied ? [1,1,1] : [0,0,5]);
  return copied;
}

test('large HD scroll bands respect both viewport edges and inclusive area limits', () => {
  const min = {x:1536, y:1088, width:1024, height:512, sy:1087};
  const max = {x:1024, y:544, width:1536, height:1024, sy:576};
  for (const rect of [min, max]) {
    assert.ok(scrollCopy(new Display(), rect));
    assert.ok(scrollCopy(new Display(), {...rect, y:rect.sy, sy:rect.y}));
  }
  for (const props of [{x:1537}, {y:1089}, {sy:1089}, {width:1023}])
    assert.equal(scrollCopy(new Display(), {...min, ...props}), false);
  assert.equal(scrollCopy(new Display(), {...max, x:1000, width:1537}), false);
  for (const crop of [{x:1}, {y:1}, {w:2559}, {h:1599}]) {
    const display = new Display();
    Object.assign(display._viewportLoc, crop);
    assert.equal(scrollCopy(display, {...min, x:512, y:80, sy:96}), false);
  }
});

test('after a large scroll, only the exact untouched gap on the same display is safe', () => {
  for (const x of [1535, 1536, 1537]) {
    const display = new Display();
    installCanvasDamage(display);
    assert.ok(scrollCopy(display, {x:512, y:64, width:1024, height:768, sy:96}));
    assert.ok(scrollCopy(display, {x:1640, y:96, width:96, height:80, sy:128}, false));
    const gap = {x, y:96, width:104, height:80, sy:128};
    const other = new Display();
    installCanvasDamage(other);
    Object.assign(other._damageBounds, display._damageBounds);
    assert.equal(scrollCopy(other, gap, false), false);
    assert.equal(scrollCopy(display, gap, false), x === 1536);
  }
});

test('unavailable visible pixels leave a complete CopyRect for the normal decoder', () => {
  const display = new Display();
  const rect = {x:100, y:0, width:1024, height:512, rects:2};
  const packet = Uint8Array.of(0,100,0,96,0x55);
  const socket = {rQlen:packet.length, rQslice:(a,b) => packet.subarray(a,b),
    rQskipBytes() { assert.fail('only the decoder may consume the coordinates'); }};
  const canvas = {width:2560, height:1600};
  const copy = () => copyVisibleStrip(display, canvas, socket, rect, true, false, true);
  display.blitImage = () => assert.fail('missing pixels must not reach the display');
  for (const context of [null, {isContextLost:() => true},
      {getImageData() { throw new Error('readback unavailable'); }},
      {getImageData:() => null}, {getImageData:() => ({data:new Uint8ClampedArray(4)})}]) {
    canvas.getContext = () => context;
    const result = copy();
    assert.equal(result, null);
    assert.equal(scrollCopySamples(2, result, 0.1), null);
    assert.equal(socket.rQlen, packet.length);
  }

  // A failed write can already have modified the buffer. Never replay it.
  const data = new Uint8ClampedArray(rect.width * rect.height * 4);
  canvas.getContext = () => ({getImageData:() => ({data})});
  display.blitImage = () => { throw new Error('write failed'); };
  assert.throws(copy, /write failed/);
  assert.equal(socket.rQlen, packet.length);
});
