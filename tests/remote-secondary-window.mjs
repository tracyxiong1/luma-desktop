import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const source = readFileSync(new URL('../remote/secondary-window.js', import.meta.url));
const { SecondaryWindow } = await import(`data:text/javascript;base64,${source.toString('base64')}`);

const region = { x: 1200, width: 800, height: 400, rotation: 0, scale: 2 };
const desktop = { width: 2000, height: 400, style: { getPropertyValue: () => 'default' } };

function events(props = {}) {
  const listeners = new Map();
  return Object.assign(props, {
    addEventListener(type, handler) { listeners.set(type, handler); },
    removeEventListener(type) { listeners.delete(type); },
    emit(type, props) {
      listeners.get(type)?.({ preventDefault() {}, isTrusted: true, pointerType: 'mouse', pointerId: 2,
        clientX: 35.25, clientY: 70.5, button: 0, buttons: 0, ...props });
    },
  });
}

function fixture(t) {
  const calls = [];
  const popup = () => {
    const doc = events({
      body: { style: {}, append() {} },
      hasFocus: () => doc.focused,
      createElement: () => events({
        ownerDocument: doc, style: {}, setAttribute() {},
        getContext: () => ({
          setTransform(...matrix) { calls.push(['transform', ...matrix]); },
          drawImage(src, ...args) { assert.equal(src, desktop); calls.push(['draw', ...args]); },
        }),
        getBoundingClientRect: () => ({ left: 10.25, top: 20.5, width: 100, height: 100 }),
        focus() { doc.focused = true; },
        setPointerCapture(id) { this.capture = id; },
        hasPointerCapture(id) { return this.capture === id; },
        releasePointerCapture() { this.capture = null; },
      }),
    });
    return events({ document: doc, focus() {}, close() { this.closed = true; } });
  };
  global.window = events({
    open(url, target) {
      assert.deepEqual([url, target], ['about:blank', '_blank']);
      if (window.blocked === 'policy') throw new Error('blocked');
      if (window.blocked) return null;
      return window.child = popup();
    },
    ready: true,
  });
  const view = new SecondaryWindow({
    ready: () => window.ready,
    bind: () => () => calls.push('unbind'),
    release: () => calls.push('release'),
    closed: () => calls.push('closed'),
    pointer: (x, y, mask) => calls.push([x, y, mask]),
    wheel: (x, y) => calls.push([x, y, 'wheel']),
  });
  t.after(() => { view.close(); delete global.window; });
  return { calls, view };
}

test('a blocked popup can be retried without leaving a second viewer', t => {
  const { view, calls } = fixture(t);
  window.blocked = 'policy';
  assert.equal(view.open('Secondary'), false);
  window.blocked = true;
  assert.equal(view.open('Secondary'), false);
  assert.equal(view.active, false);
  assert.deepEqual(calls, []);
  window.blocked = false;
  assert.equal(view.open('Secondary'), true);
  const child = window.child;
  assert.equal(child.opener, null);
  assert.equal(view.open('Secondary'), true);
  assert.equal(window.child, child);
  assert.equal(view.canInput(), false);
});

test('drawing and input use the same crop through every rotation and fractional CSS offsets', t => {
  const { view, calls } = fixture(t);
  view.open('Secondary');
  for (const [rotation, x, y] of [[0, 1400, 200], [90, 1599, 100], [180, 1799, 199], [270, 1600, 299]]) {
    const crop = { ...region, rotation };
    view.draw(desktop, crop);
    const { canvas } = view;
    assert.deepEqual([canvas.width, canvas.height], rotation % 180 ? [400, 800] : [800, 400]);
    assert.deepEqual(calls.at(-1), ['draw', 1200, 0, 800, 400, 0, 0, 800, 400]);
    calls.length = 0;
    view.draw(desktop, crop);
    assert.equal(calls.length, 1, 'the backing store is reused');
    canvas.emit('pointermove');
    canvas.emit('wheel');
    assert.deepEqual(calls.slice(-2), [[x, y, 0], [x, y, 'wheel']]);
  }
});

test('capture clamps chords and outside releases, and a lost capture cannot resume a drag', t => {
  const { view, calls } = fixture(t);
  view.open('Secondary');
  view.draw(desktop, region);
  const { canvas } = view;
  canvas.emit('pointerdown', { buttons: 1 });
  canvas.emit('pointermove', { buttons: 3, clientX: -10 });
  canvas.emit('pointermove', { buttons: 5, clientY: 999 });
  canvas.emit('pointerup', { clientX: 999, clientY: -5 });
  assert.deepEqual(calls.slice(-4), [[1400, 200, 1], [1200, 200, 5], [1400, 399, 3], [1999, 0, 0]]);
  canvas.emit('pointerdown', { buttons: 1 });
  canvas.releasePointerCapture();
  canvas.emit('lostpointercapture');
  canvas.emit('pointermove', { buttons: 1 });
  canvas.emit('pointerup');
  assert.equal(calls.at(-1), 'release');
});

test('a revoked, blurred, hidden, or cleared surface cannot forward input', t => {
  const { view, calls } = fixture(t);
  view.open('Secondary');
  view.draw(desktop, region);
  const { canvas } = view;
  const doc = canvas.ownerDocument;
  const blocked = () => {
    const count = calls.length;
    canvas.emit('pointerdown', { buttons: 1 });
    canvas.emit('wheel');
    assert.equal(calls.length, count);
  };
  window.ready = false;
  blocked();
  window.ready = true;
  canvas.emit('pointerdown', { buttons: 1 });
  doc.focused = false;
  window.child.emit('blur');
  assert.equal(canvas.capture, null);
  assert.equal(calls.at(-1), 'release');
  blocked();
  doc.focused = true;
  doc.hidden = true;
  doc.emit('visibilitychange');
  blocked();
  doc.hidden = false;
  view.clear();
  assert.deepEqual([canvas.width, canvas.height], [0, 0]);
  blocked();
  view.draw(desktop, region);
  assert.equal(view.canInput(), true);
  view.draw({ ...desktop, width: 1200 }, region);
  blocked();
});

test('page exit clears the bitmap, and old callbacks cannot affect a reopened window', t => {
  const { view, calls } = fixture(t);
  view.open('Secondary');
  view.draw(desktop, region);
  const { canvas } = view;
  const first = window.child;
  first.emit('pagehide');
  assert.deepEqual(calls.slice(-3), ['release', 'unbind', 'closed']);
  assert.equal(canvas.width, 0);
  view.open('Secondary');
  view.draw(desktop, region);
  calls.length = 0;
  canvas.emit('pointerdown', { buttons: 1 });
  first.emit('pagehide');
  assert.equal(view.active, true);
  assert.deepEqual(calls, []);
  window.emit('pagehide');
  assert.equal(window.child.closed, true);
  assert.equal(view.active, false);
});

test('navigation and a nested disconnect cannot close another page or retire the same window twice', t => {
  const { view, calls } = fixture(t);
  view.open('Secondary');
  view.draw(desktop, region);
  Object.defineProperty(window.child, 'document', { get() { throw new Error('navigated'); } });
  assert.equal(view.canInput(), false);
  view.handlers.release = () => view.close();
  view.close();
  assert.equal(window.child.closed, undefined);
  assert.deepEqual(calls.slice(-2), ['unbind', 'closed']);
  assert.equal(calls.filter(call => call === 'closed').length, 1);
});
