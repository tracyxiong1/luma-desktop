import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const source = readFileSync(new URL('../remote/connection-health.js', import.meta.url));
const { ConnectionHealth } = await import(`data:text/javascript;base64,${source.toString('base64')}`);
const limits = { connect_timeout_s: 8, send_bytes: 64 * 1024, send_age_s: 1 };

function withSocket(run) {
  const realPerformance = globalThis.performance;
  const realWebSocket = globalThis.WebSocket;
  let clock = 0;
  globalThis.performance = { now: () => clock };
  globalThis.WebSocket = { OPEN: 1 };
  const socket = {
    readyState: WebSocket.OPEN,
    bufferedAmount: 0,
    addEventListener() {},
    send(data) {
      this.bufferedAmount += typeof data === 'string' ? new TextEncoder().encode(data).length : data.byteLength;
    },
  };
  const lost = [];
  const details = [];
  const health = new ConnectionHealth(socket, limits, (reason, snapshot) => {
    lost.push(reason);
    details.push(snapshot);
  });
  try {
    run({ socket, health, lost, details, at: milliseconds => { clock = milliseconds; } });
  } finally {
    health.stop();
    globalThis.performance = realPerformance;
    globalThis.WebSocket = realWebSocket;
  }
}

test('a continuously nonempty send buffer stays healthy when old bytes drain', () => {
  withSocket(({ socket, health, lost, at }) => {
    socket.send(new Uint8Array(8));
    for (let step = 1; step <= 20; step++) {
      at(step * 100);
      socket.bufferedAmount -= 4;
      socket.send(new Uint8Array(4));
      assert.equal(socket.bufferedAmount, 8);
      assert.equal(health.check(), true);
    }
    assert.deepEqual(lost, []);
  });
});

test('partially draining a write leaves its original expiry in force', () => {
  withSocket(({ socket, health, lost, details, at }) => {
    socket.send(new Uint8Array(8));
    at(999);
    socket.bufferedAmount -= 4;
    socket.send(new Uint8Array(4));
    assert.equal(health.check(), true);
    at(1000);
    assert.equal(health.check(), false);
    assert.deepEqual(lost, ['send_timeout']);
    assert.deepEqual(details, [{
      bufferedBytes: 8, pendingWrites: 2,
      oldestWrite: { kind: 'rfb', size: 8, remainingBytes: 4, ageMs: 1000 },
      sinceLastCheckMs: 1, socketState: 1, pendingProbeAgeMs: null, pendingFrameAgeMs: null,
    }]);
  });
});

test('the failure snapshot identifies a waiting probe without including its contents', () => {
  withSocket(({ socket, health, lost, details, at }) => {
    socket.send('fixture-probe');
    at(1000);
    assert.equal(health.check(), false);
    assert.deepEqual(lost, ['send_timeout']);
    assert.deepEqual(details[0].oldestWrite, { kind: 'probe', size: 13, remainingBytes: 13, ageMs: 1000 });
    assert.ok(!JSON.stringify(details).includes('fixture-probe'));
  });
});

test('pending bytes and a new write still share the same size limit', () => {
  withSocket(({ socket, lost }) => {
    socket.send(new Uint8Array(limits.send_bytes - 4));
    socket.send(new Uint8Array(5));
    assert.equal(socket.bufferedAmount, limits.send_bytes - 4);
    assert.deepEqual(lost, ['send_limit']);
  });
});
