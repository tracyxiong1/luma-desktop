#!/usr/bin/python3
"""Round-trip synthetic RFB bytes through the gateway encoder and viewer decoder."""
import base64
import json
from pathlib import Path
import random
import runpy
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'remote'), str(ROOT/'.local/remote/usr/lib/python3/dist-packages')]
from transport import ImageCache


def block(i):
    return b'\xff\xd8\xff' + i.to_bytes(2, 'big') + b'x' * 260 + b'\xff\xd9'


def main():
    cache = ImageCache()
    rng = random.Random(42)
    messages = [b'RFB 003.008\n', block(0), block(0), b'prefix' + block(0) + block(1) + block(0) + b'tail',
                block(2)[:80], block(2)[80:], block(3) * 60, block(4) * 60,
                b'\xff\xd8\xff' + b'a' * 16379 + b'\xff\xd9']
    for i in range(1100):
        messages.append(rng.randbytes(i % 47) + block(i) + block(i) + block(max(0, i-512)))
    header = b'\xff\xd8\xff' + b't' * 600
    first = header + b'\xff\xda' + b'a' * 300 + b'\xff\xd9'
    second = header + b'\xff\xda' + b'b' * 300 + b'\xff\xd9'
    pair = len(messages)
    messages.extend([first, second, first, block(7) * 31 + first, block(8) * 30 + second])
    # A message boundary after the scan marker must not prevent header reuse.
    partial = len(messages)
    messages.extend([first[:-2], first[-2:], second[:len(header)+2], second[len(header)+2:]])
    cuts = len(messages)
    for cut in range(1, len(second)):
        messages.extend([b'prefix' + second[:cut], second[cut:] + b'tail'])
    messages.extend([block(0), block(0), rng.randbytes(16384)])
    frames = [cache.encode(m) for m in messages]
    trace = runpy.run_path(str(ROOT/'scripts/measure-preview-scroll.py'))['ImageTraceDecoder']()
    assert [trace.decode(frame) for frame in frames] == messages
    assert len(frames[2]) == 5 and len(frames[-3]) > 256 and len(frames[-2]) == 5
    assert len(frames[pair+1]) == 9 + len(second) - len(header)
    assert len(frames[pair+2]) == 9
    assert frames[pair+3][0] == frames[pair+4][0] == 32
    assert len(frames[partial]) == 5 + len(first) - 2 - len(header)
    assert len(frames[partial+2]) == 7
    for cut in range(1, len(second)):
        encoded = frames[cuts + 2 * (cut - 1)]
        # A truncated scan marker must remain literal.
        assert encoded[0] == int(cut >= len(header) + 2)
    assert cache.saved == sum(map(len, messages)) - sum(map(len, frames)) > 0
    viewer = (ROOT/'remote/viewer.js').read_text()
    start = viewer.index('function installImageCache(')
    decoder = viewer[start:viewer.index('\n}', start)+2]
    start = viewer.index('  trackHDScroll(')
    decoder += '\nconst wheel = {\n' + viewer[start:viewer.index('  previewMotion(', start)] + '};\n'
    test = """
let now = 1000;
const performance = {now: () => now};
const hd = {checked:true}, SLOW_SCROLL_QUALITY = 3, MEDIUM_SCROLL_QUALITY = 6;
const assert = require('node:assert/strict');
const rows = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
function connect() {
  const socket = new EventTarget();
  socket.close = code => socket.closed = code;
  socket.reuse = installImageCache(socket);
  socket.received = [];
  socket.addEventListener('message', e => socket.received.push(
    typeof e.data === 'string' ? e.data : Buffer.from(e.data).toString('base64')));
  return socket;
}
function receive(socket, encoded) {
  const data = Uint8Array.from(Buffer.from(encoded, 'base64')).buffer;
  socket.dispatchEvent(new MessageEvent('message', {data}));
}
const probe = connect();
receive(probe, rows[1][1]);
for (let i = 0; i < 62; i++) receive(probe, rows[2][1]);
assert.equal(probe.reuse.until, 0);
receive(probe, rows[2][1]);
assert.equal(probe.reuse.until, 1180);
let pulls = 0;
Object.assign(wheel, {imageReuse:probe.reuse, fullFrameReady:true, hdScrollQuality:3,
  _fbWidth:2240, _fbHeight:1408, previewMotion() {}, requestInputFrame() {pulls++; return true;}});
for (const t of [1000, 1020]) wheel.trackHDScroll(t, 60);
assert.equal(pulls, 0);
for (const t of [1040, 1050, 1071]) wheel.trackHDScroll(t, 60);
assert.equal(pulls, 1);
wheel.trackHDScroll(1072, 60);
assert.equal(pulls, 2);
for (const key of ['frameStart','initialPullDeferred','continuousUpdatesSupported','waitingForOutputBoundary']) {
  wheel[key] = true;
  wheel.trackHDScroll(1110, 60);
  wheel[key] = false;
}
wheel.trackHDScroll(1180, 60);
assert.equal(pulls, 2);
const socket = connect();
assert.equal(socket.reuse.until, 0);
for (const [original, encoded] of rows) {
  receive(socket, encoded);
  assert.deepEqual(socket.received.splice(0), [original]);
}
assert.equal(socket.closed, undefined);
socket.dispatchEvent(new MessageEvent('message', {data:'probe'}));
assert.deepEqual(socket.received, ['probe']);
for (const invalid of [rows[2][1], '', 'AQ==', 'IQ==']) {
  const fresh = connect();
  receive(fresh, invalid);
  assert.equal(fresh.closed, 4002);
  receive(fresh, rows[0][1]);
  assert.deepEqual(fresh.received, []);
}
"""
    rows = [[base64.b64encode(b).decode() for b in row] for row in zip(messages, frames)]
    subprocess.run(['node', '-e', decoder + test], input=json.dumps(rows).encode(), check=True)
    print(f'{len(rows)} image cache frames passed')


if __name__ == '__main__':
    main()
