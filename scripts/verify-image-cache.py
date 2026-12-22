#!/usr/bin/python3
"""Round-trip synthetic RFB bytes through the gateway encoder and viewer decoder."""
import base64
import json
from pathlib import Path
import random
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
    messages.extend([block(0), block(0), rng.randbytes(16384)])
    frames = [cache.encode(m) for m in messages]
    assert len(frames[2]) == 5 and len(frames[-3]) > 256 and len(frames[-2]) == 5
    assert cache.saved == sum(map(len, messages)) - sum(map(len, frames)) > 0
    viewer = (ROOT/'remote/viewer.js').read_text()
    start = viewer.index('function installImageCache(')
    decoder = viewer[start:viewer.index('\n}', start)+2]
    test = """
const assert = require('node:assert/strict');
const rows = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
function connect() {
  const socket = new EventTarget();
  socket.close = code => socket.closed = code;
  installImageCache(socket);
  socket.received = [];
  socket.addEventListener('message', e => socket.received.push(
    typeof e.data === 'string' ? e.data : Buffer.from(e.data).toString('base64')));
  return socket;
}
function receive(socket, encoded) {
  const data = Uint8Array.from(Buffer.from(encoded, 'base64')).buffer;
  socket.dispatchEvent(new MessageEvent('message', {data}));
}
const socket = connect();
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
