import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const source = readFileSync(new URL('../remote/connection-health.js', import.meta.url));
const { ConnectionHealth } = await import(`data:text/javascript;base64,${source.toString('base64')}`);
const limits = { connect_timeout_s: 8, send_bytes: 64 * 1024, send_age_s: 1,
  probe_interval_s: 1, probe_timeout_s: 3, graphics_timeout_s: 3, graphics_progress_limit_s: 12 };

function withSocket(run) {
  const realPerformance = globalThis.performance;
  const realWebSocket = globalThis.WebSocket;
  const realSetTimeout = globalThis.setTimeout;
  const realClearTimeout = globalThis.clearTimeout;
  const rechecks = new Map();
  let nextTimer = 0;
  globalThis.setTimeout = callback => {
    rechecks.set(++nextTimer, callback);
    return nextTimer;
  };
  globalThis.clearTimeout = id => rechecks.delete(id);
  let clock = 0;
  globalThis.performance = { now: () => clock };
  globalThis.WebSocket = { OPEN: 1 };
  const handlers = new Map();
  const socket = {
    readyState: WebSocket.OPEN,
    bufferedAmount: 0,
    addEventListener(name, handler) { handlers.set(name, handler); },
    listenTo(target) { target.addEventListener('message', handlers.get('message')); },
    receive(data) { handlers.get('message')({ data, stopImmediatePropagation() {} }); },
    send(data) {
      this.bufferedAmount += typeof data === 'string' ? new TextEncoder().encode(data).length : data.byteLength;
    },
  };
  const lost = [];
  const details = [];
  const roundTrips = [];
  const health = new ConnectionHealth(socket, limits, (reason, snapshot) => {
    lost.push(reason);
    details.push(snapshot);
  }, roundTrip => roundTrips.push(roundTrip));
  try {
    run({ socket, health, lost, details, roundTrips, rechecks, at: milliseconds => { clock = milliseconds; },
      nextTask: () => {
        const [id, callback] = rechecks.entries().next().value;
        rechecks.delete(id);
        callback();
      } });
  } finally {
    health.stop();
    globalThis.performance = realPerformance;
    globalThis.WebSocket = realWebSocket;
    globalThis.setTimeout = realSetTimeout;
    globalThis.clearTimeout = realClearTimeout;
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
    at(999);
    assert.equal(health.check(), true);
    at(1000);
    assert.equal(health.check(), false);
    assert.deepEqual(lost, ['send_timeout']);
    assert.deepEqual(details[0].oldestWrite, { kind: 'probe', size: 13, remainingBytes: 13, ageMs: 1000 });
    assert.ok(!JSON.stringify(details).includes('fixture-probe'));
  });
});

const probeFormats = [
  [{}, /^luma-health:[0-9a-f]{32}$/, 44],
  [{short_probe_prefix:true}, /^luma-health:[0-9a-f]{32}$/, 44],
  [{base64_probes:true}, /^luma-health:[A-Za-z0-9+/]{21}[AQgw]$/, 34],
  [{base64_probes:true, short_probe_prefix:true}, /^h:[A-Za-z0-9+/]{21}[AQgw]$/, 24],
];

test('a binary echo reaches only the original probe comparison, never the RFB stream', async () => {
  const viewer = readFileSync(new URL('../remote/viewer.js', import.meta.url), 'utf8');
  const start = viewer.indexOf('function installImageCache(');
  const decoder = 'export ' + viewer.slice(start, viewer.indexOf('\n}', start) + 2);
  const {installImageCache} = await import('data:text/javascript;base64,' + Buffer.from(decoder).toString('base64'));
  withSocket(({socket, health, lost, roundTrips, at}) => {
    const wire = new EventTarget(), frames = [];
    const cache = installImageCache(wire, 3, 2, true);
    socket.listenTo(wire);
    wire.addEventListener('message', event => frames.push(event.data));
    health.limits = {...limits, base64_probes:true, short_probe_prefix:true, receipt_window_bytes:65536};
    health.start(() => {});
    const pending = health.pending;
    const bytes = Uint8Array.of(0x42, ...Buffer.from(pending.nonce.slice(2), 'base64'));
    bytes[16] ^= 1;
    at(10);
    wire.dispatchEvent(new MessageEvent('message', {data:bytes.buffer}));
    assert.equal(health.pending, pending);
    bytes[16] ^= 1;
    at(30);
    wire.dispatchEvent(new MessageEvent('message', {data:bytes.buffer}));
    assert.equal(health.pending, null);
    assert.deepEqual(roundTrips, [30]);
    assert.equal(cache.wireBytes, 0);
    assert.equal(health.receivedBytes, 0);
    assert.equal(health.acknowledgedBytes, 0);
    assert.deepEqual(frames, []);
    assert.deepEqual(lost, []);
  });
});

test('compact and legacy probes require an exact echo on the same schedule', () => {
  for (const [options, pattern, length] of probeFormats) {
    withSocket(({ socket, health, lost, at, roundTrips }) => {
      health.limits = { ...limits, ...options };
      let requests = 0;
      health.start(() => { ++requests; });
      const { nonce } = health.pending;
      assert.match(nonce, pattern);
      assert.equal(socket.bufferedAmount, length);
      socket.bufferedAmount = 0;
      at(50);
      socket.receive(nonce.slice(0, -1) + (nonce.endsWith('A') ? 'Q' : 'A'));
      assert.equal(health.pending.nonce, nonce);
      at(90);
      socket.receive(nonce);
      assert.deepEqual(roundTrips, [90]);
      assert.equal(health.pending, null);
      assert.equal(requests, 1);
      at(999);
      health.tick();
      assert.equal(health.pending, null);
      at(1000);
      health.tick();
      assert.notEqual(health.pending.nonce, nonce);
      socket.bufferedAmount = 0;
      at(3000);
      assert.equal(health.check(), false);
      assert.deepEqual(lost, ['graphics_timeout']);
    });
  }
});

test('an echoed probe cannot expire from a stale browser send count', () => {
  withSocket(({ socket, health, lost, at }) => {
    health.start(() => {});
    const { nonce } = health.pending;
    socket.bufferedAmount = 12;
    at(940);
    socket.receive(nonce);
    assert.equal(health.pending, null);
    at(1040);
    assert.equal(health.check(), true);
    at(2900);
    assert.equal(health.check(), true);
    at(3000);
    assert.equal(health.check(), false);
    assert.deepEqual(lost, ['graphics_timeout']);
  });
});

test('the probe echo covers its framebuffer request before the graphics deadline', () => {
  withSocket(({ socket, health, lost, at }) => {
    health.start(() => socket.send(new Uint8Array(10)));
    const { nonce } = health.pending;

    // Firefox can keep reporting the last request in bufferedAmount after
    // the gateway has received it. The echo can only confirm earlier writes.
    socket.bufferedAmount = 12;
    at(900);
    socket.receive(nonce);
    at(1000);
    assert.equal(health.check(), true);
    at(2900);
    assert.equal(health.check(), true);
    at(3000);
    assert.equal(health.check(), false);
    assert.deepEqual(lost, ['graphics_timeout']);
  });
});

test('a matching echo retires only writes through its probe', () => {
  withSocket(({ socket, health, lost, details, at }) => {
    health.start(() => {});
    const { nonce } = health.pending;
    at(300);
    socket.send(new Uint8Array(8));
    socket.bufferedAmount = 16;
    at(900);
    socket.receive(nonce);
    at(1000);
    assert.equal(health.check(), true);
    at(1300);
    assert.equal(health.check(), false);
    assert.deepEqual(lost, ['send_timeout']);
    assert.deepEqual(details[0].oldestWrite, { kind: 'rfb', size: 8, remainingBytes: 8, ageMs: 1000 });
  });
});

test('a buffered write gets one early echo without moving the regular probe', () => {
  for (const firstTick of [500, 999]) {
    withSocket(({socket, health, lost, roundTrips, at}) => {
      health.start(() => {});
      socket.bufferedAmount = 0;
      socket.receive(health.pending.nonce);
      socket.send(new Uint8Array(10));
      at(499);
      health.tick();
      assert.equal(health.pending, null);
      at(firstTick);
      health.tick();
      const probe = health.pending;
      assert.equal(probe.extra, true);
      assert.equal(probe.started, firstTick);
      health.tick();
      assert.equal(health.pending, probe);
      assert.equal(socket.bufferedAmount, 10 + probe.nonce.length);
      socket.receive(probe.nonce);
      assert.equal(health.sendQueue.length, 0);
      assert.deepEqual(roundTrips, [0]);
      at(1000);
      health.tick();
      assert.equal(health.pending.extra, false);
      assert.equal(health.pending.started, 1000);
      assert.deepEqual(lost, []);
    });
  }
});

test('a late echo for an earlier probe leaves the next write eligible for confirmation', () => {
  withSocket(({socket, health, lost, at}) => {
    health.start(() => {});
    const first = health.pending;
    at(100);
    socket.send('luma-received:0000000000008000');
    at(700);
    health.tick();
    assert.equal(health.pending, first);
    socket.receive(first.nonce);
    assert.equal(health.sendQueue[0].kind, 'receipt');
    at(900);
    health.tick();
    const second = health.pending;
    assert.equal(second.extra, true);
    socket.receive(first.nonce);
    assert.equal(health.pending, second);
    socket.receive(second.nonce);
    assert.equal(health.sendQueue.length, 0);
    assert.deepEqual(lost, []);
  });
});

test('early echoes respect the byte cap and cannot renew expired writes or allow input', () => {
  for (const [options] of probeFormats) for (const space of [23,24,33,34,43,44,128]) {
    withSocket(({socket, health, lost, details, at, rechecks}) => {
      health.limits = { ...limits, ...options };
      health.start(() => {});
      socket.bufferedAmount = 0;
      socket.receive(health.pending.nonce);
      socket.send(new Uint8Array(limits.send_bytes - space));
      at(900);
      health.tick();
      const probe = health.pending;
      assert.equal(Boolean(probe), space >= (options.base64_probes ? 34 : 44));
      assert.deepEqual(lost, []);
      const before = socket.bufferedAmount;
      at(1000);
      if (space === 128) socket.send(new Uint8Array(8));
      else health.tick();
      if (probe) socket.receive(probe.nonce);
      assert.equal(socket.bufferedAmount, before);
      assert.equal(details[0].oldestWrite.ageMs, 1000);
      assert.equal(rechecks.size, 0);
      assert.deepEqual(lost, ['send_timeout']);
    });
  }
});

test('a delayed timer confirms a write that aged across multiple layout tasks', () => {
  withSocket(({ socket, health, lost, rechecks, at, nextTask }) => {
    socket.send(new Uint8Array(10));
    at(340);
    socket.bufferedAmount = 2;
    socket.send(new Uint8Array(30));
    at(1043);
    health.requestFrame = () => assert.fail('no fresh pull while confirming the write');
    health.tick();
    health.tick();
    const {nonce} = health.pending;
    assert.equal(socket.bufferedAmount, 32 + nonce.length);
    assert.equal(rechecks.size, 1);
    assert.deepEqual(lost, []);
    socket.receive('unrelated');
    assert.equal(health.sendQueue[0].started, 0);
    socket.receive(nonce);
    assert.equal(health.sendQueue.length, 0);
    assert.equal(health.roundTripMs, null);
    assert.equal(rechecks.size, 0);
    at(1090);
    socket.send(new Uint8Array(8));
    at(2210);
    health.tick();
    assert.equal(rechecks.size, 1);
    assert.equal(health.sendQueue[0].started, 1090);
    socket.bufferedAmount = 0;
    nextTask();
    assert.deepEqual(lost, []);
  });
});

test('a missing confirmation echo leaves the original blocked prefix expired', () => {
  for (const bytes of [8, limits.send_bytes]) {
    withSocket(({ socket, health, lost, rechecks, at, nextTask }) => {
      health.requestFrame = () => assert.fail('no new frame request');
      socket.send(new Uint8Array(bytes));
      at(340);
      assert.equal(health.check(), true);
      at(1043);
      health.tick();
      assert.equal(rechecks.size, 1);
      assert.equal(health.pending !== null, bytes < limits.send_bytes);
      assert.ok(socket.bufferedAmount <= limits.send_bytes);
      nextTask();
      assert.deepEqual(lost, ['send_timeout']);
      assert.equal(rechecks.size, 0);
    });
  }
});

test('input arriving before the confirmation echo immediately retires the socket', () => {
  withSocket(({ socket, health, lost, rechecks, at }) => {
    health.requestFrame = () => {};
    socket.send(new Uint8Array(8));
    at(1050);
    health.tick();
    const {nonce} = health.pending;
    socket.send(new Uint8Array(8));
    socket.receive(nonce);
    assert.equal(socket.bufferedAmount, 8 + nonce.length);
    assert.deepEqual(lost, ['send_timeout']);
    assert.equal(rechecks.size, 0);
  });
});

test('a pending probe keeps its deadline and cannot confirm later writes', () => {
  withSocket(({ socket, health, lost, rechecks, at, nextTask }) => {
    health.start(() => {});
    const original = health.pending;
    at(20);
    socket.send(new Uint8Array(8));
    at(340);
    assert.equal(health.check(), true);
    at(1043);
    health.tick();
    assert.equal(health.pending, original);
    assert.equal(rechecks.size, 1);
    socket.receive(original.nonce);
    nextTask();
    assert.deepEqual(lost, ['send_timeout']);
  });
});

test('a delayed frame and its successor cannot give a stalled write a second sample', () => {
  withSocket(({ socket, health, lost, details, rechecks, at, nextTask }) => {
    socket.send(new Uint8Array(8));
    at(108);
    socket.bufferedAmount = 4;
    socket.send(new Uint8Array(8));
    at(1012);
    health.frameDecoded();
    socket.send(Uint8Array.of(3, 1, 0, 0, 0, 0, 5, 0, 3, 32));
    assert.equal(socket.bufferedAmount, 22);
    assert.equal(rechecks.size, 1);
    at(1400);
    nextTask();
    assert.deepEqual(lost, ['send_timeout']);
    assert.equal(details[0].oldestWrite.ageMs, 1400);
    assert.equal(details[0].sinceLastCheckMs, 904);
    assert.equal(rechecks.size, 0);
  });
});

test('a split stall never excuses input, with or without a pending timer check', () => {
  for (const timer of [false, true]) {
    withSocket(({ socket, health, lost, rechecks, at }) => {
      socket.send(new Uint8Array(8));
      at(340);
      assert.equal(health.check(), true);
      at(1043);
      if (timer) health.tick();
      assert.equal(rechecks.size, Number(timer));
      socket.send(Uint8Array.of(3, 1, 0, 0, 0, 0, 5, 0, 3, 32, 4, 1, 0, 0, 0, 0, 0, 65));
      assert.deepEqual(lost, ['send_timeout']);
      assert.equal(socket.bufferedAmount, 8);
      assert.equal(rechecks.size, 0);
    });
  }
});

test('a normally scheduled check still expires a blocked write at its deadline', () => {
  withSocket(({ socket, health, lost, rechecks, at }) => {
    socket.send(new Uint8Array(8));
    at(900);
    health.tick();
    at(1000);
    health.tick();
    assert.deepEqual(lost, ['send_timeout']);
    assert.equal(rechecks.size, 0);
  });
});

test('a late check confirms stale buffered bytes in the next task', () => {
  withSocket(({ socket, health, lost, rechecks, at, nextTask }) => {
    socket.send(new Uint8Array(8));
    at(1050);
    assert.equal(health.check(), true);
    assert.equal(health.check(), true);
    assert.equal(rechecks.size, 1);
    socket.bufferedAmount = 0;
    nextTask();
    assert.deepEqual(lost, []);
    assert.equal(health.sendQueue.length, 0);
  });
});

test('a late check still expires the same blocked write at the first resample', () => {
  withSocket(({ socket, health, lost, details, rechecks, at, nextTask }) => {
    socket.send(new Uint8Array(8));
    at(1050);
    assert.equal(health.check(), true);
    socket.bufferedAmount = 4;
    at(1052);
    nextTask();
    assert.deepEqual(lost, ['send_timeout']);
    assert.equal(details[0].oldestWrite.remainingBytes, 4);
    assert.equal(details[0].sinceLastCheckMs, 1050);
    assert.equal(rechecks.size, 0);
  });
});

test('the hard buffer cap still fails before resampling a late check', () => {
  withSocket(({ socket, health, lost, rechecks, at }) => {
    socket.send(new Uint8Array(8));
    at(1050);
    socket.bufferedAmount = limits.send_bytes + 1;
    assert.equal(health.check(), false);
    assert.deepEqual(lost, ['send_timeout']);
    assert.equal(rechecks.size, 0);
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

test('a delayed browser task can consume its pending probe and frame before expiring', () => {
  withSocket(({ socket, health, lost, roundTrips, rechecks, at, nextTask }) => {
    health.pending = { nonce: 'luma-health:original', started: 0 };
    health.framePending = 0;
    at(150);
    assert.equal(health.check(), true);
    at(3050);
    health.tick();
    assert.deepEqual(lost, []);
    assert.equal(rechecks.size, 1);

    socket.receive('luma-health:unrelated');
    assert.equal(health.pending.nonce, 'luma-health:original');
    health.frameDecoded();
    socket.receive('luma-health:original');
    assert.equal(health.pending, null);
    assert.equal(health.framePending, null);
    assert.deepEqual(roundTrips, []);
    nextTask();
    assert.equal(health.check(), true);
    assert.deepEqual(lost, []);
  });
});

test('a missing response still expires on confirmation after a delayed browser task', () => {
  withSocket(({ health, lost, rechecks, at, nextTask }) => {
    health.pending = { nonce: 'luma-health:missing', started: 0 };
    at(150);
    assert.equal(health.check(), true);
    at(3050);
    health.tick();
    assert.deepEqual(lost, []);
    nextTask();
    assert.deepEqual(lost, ['probe_timeout']);
    assert.equal(rechecks.size, 0);
  });
});

test('input writes still expire a timed-out response before any bytes are sent', () => {
  withSocket(({ socket, health, lost, rechecks, at }) => {
    health.pending = { nonce: 'luma-health:missing', started: 0 };
    at(3050);
    health.tick();
    assert.deepEqual(lost, []);
    socket.send(new Uint8Array(8));
    assert.equal(socket.bufferedAmount, 0);
    assert.deepEqual(lost, ['probe_timeout']);
    assert.equal(rechecks.size, 0);
  });
});

test('a delayed timer does not extend the hard graphics progress limit', () => {
  withSocket(({ health, lost, rechecks, at }) => {
    health.requestFrame = () => {};
    health.framePending = 0;
    at(12000);
    health.tick();
    assert.deepEqual(lost, ['graphics_timeout']);
    assert.equal(rechecks.size, 0);
  });
});

test('layout frames can progress past 12 seconds and still honor both graphics deadlines', () => {
  for (const [fragmentAt, expiresAt] of [[12001, 15001], [23999, 24000]]) {
    withSocket(({ socket, health, lost, at }) => {
      health.limits = { ...limits, receipt_window_bytes: 256 * 1024, layout_frame_limit_s: 24 };
      health.requestFrame = () => {};
      health.framePending = 0;
      assert.equal(health.startLayoutFrame(0), 24000);

      at(fragmentAt);
      socket.receive(new Uint8Array(1));
      health.frameFragment();
      assert.equal(health.check(), true);

      at(expiresAt);
      assert.equal(health.check(), false);
      assert.deepEqual(lost, ['graphics_timeout']);
    });
  }
});

test('regular checks still enforce the ordinary probe and graphics deadlines', () => {
  for (const [pending, value, reason] of [
    ['pending', { nonce: 'luma-health:missing', started: 0 }, 'probe_timeout'],
    ['framePending', 0, 'graphics_timeout'],
  ]) {
    withSocket(({ health, lost, rechecks, at }) => {
      health[pending] = value;
      at(2900);
      assert.equal(health.check(), true);
      at(3000);
      assert.equal(health.check(), false);
      assert.deepEqual(lost, [reason]);
      assert.equal(rechecks.size, 0);
    });
  }
});

test('decoded motion keeps the graphics watchdog live without interrupting scroll copies', () => {
  withSocket(({ socket, health, lost, at }) => {
    let requests = 0;
    health.start(() => requests++);
    assert.equal(requests, 1);
    for (let second = 1; second <= 4; second++) {
      socket.bufferedAmount = 0;
      socket.receive(health.pending.nonce);
      at(second * 1000 - 20);
      health.frameDecoded();
      at(second * 1000);
      health.tick();
      assert.ok(health.pending, 'WebSocket probe must still run');
      assert.equal(requests, 1);
    }
    socket.bufferedAmount = 0;
    socket.receive(health.pending.nonce);
    at(4980);
    health.tick();
    assert.equal(requests, 2);
    assert.equal(health.framePending, 4980);
    for (const time of [5000, 6000, 7000]) {
      at(time);
      health.tick();
      socket.bufferedAmount = 0;
      socket.receive(health.pending.nonce);
    }
    assert.equal(requests, 2);
    at(7980);
    assert.equal(health.check(), false);
    assert.deepEqual(lost, ['graphics_timeout']);
  });
});

test('partial updates cannot suppress a due graphics check or extend the layout deadline', () => {
  withSocket(({ socket, health, at }) => {
    let requests = 0;
    health.start(() => requests++);
    socket.bufferedAmount = 0;
    socket.receive(health.pending.nonce);
    const deadline = health.startLayoutFrame(0);
    at(100);
    health.frameDecoded(false);
    at(1000);
    health.tick();
    assert.equal(requests, 1);
    at(1090);
    socket.receive(new Uint8Array(128));
    health.frameFragment();
    at(1100);
    health.tick();
    assert.equal(requests, 2);
    assert.equal(health.layoutFrameDeadline, deadline);
    health.frameDecoded(true);
    assert.equal(health.layoutFrameDeadline, null);
  });
});

test('a queued frame receipt after a browser stall lets an already queued echo run', () => {
  withSocket(({ socket, health, lost, rechecks, at, nextTask }) => {
    health.limits = { ...limits, receipt_window_bytes: 256 * 1024 };
    health.pending = { nonce: 'luma-health:delayed', started: 0 };
    at(3050);
    // A partial frame can reach the receipt threshold before the next
    // timer, echo or completed frame gets dispatched.
    health.receivedBytes = 32768;
    health.acknowledgeReceived();
    assert.deepEqual(lost, []);
    assert.equal(rechecks.size, 1);
    assert.equal(health.acknowledgedBytes, 0);
    assert.equal(socket.bufferedAmount, 0);
    socket.receive('luma-health:delayed');
    nextTask();
    health.tick();
    assert.equal(health.acknowledgedBytes, 32768);
    assert.ok(socket.bufferedAmount > 0);
    assert.deepEqual(lost, []);
  });
});

test('repeated receipts cannot extend the confirmation window for a missing echo', () => {
  withSocket(({ socket, health, lost, rechecks, at, nextTask }) => {
    health.limits = { ...limits, receipt_window_bytes: 256 * 1024 };
    health.pending = { nonce: 'luma-health:missing', started: 0 };
    for (const time of [3050, 3080, 3149]) {
      at(time);
      health.receivedBytes += 32768;
      health.acknowledgeReceived();
      assert.equal(rechecks.size, 1);
      assert.equal(health.acknowledgedBytes, 0);
    }
    at(3150);
    nextTask();
    assert.deepEqual(lost, ['probe_timeout']);
    assert.equal(socket.bufferedAmount, 0);
    assert.equal(rechecks.size, 0);
  });
});

test('a stalled browser can finish a fragmented frame after its last progress deadline', () => {
  for (const outcome of ['decoded', 'decoder-first', 'missing', 'input']) {
    withSocket(({ socket, health, lost, rechecks, at, nextTask }) => {
      health.limits = { ...limits, receipt_window_bytes: 65536 };
      health.requestFrame = () => {};
      health.framePending = 0;
      at(2600);
      socket.receive(new Uint8Array(32));
      health.frameFragment();
      at(4000);
      assert.equal(health.check(), true);
      // The timer wakes after the 5600 ms inactivity deadline. A queued
      // decoder callback can still run before the single confirmation.
      at(5650);
      if (outcome === 'decoder-first') health.frameDecoded();
      else health.tick();
      assert.deepEqual(lost, []);
      assert.equal(rechecks.size, 1);
      if (outcome === 'input') {
        socket.send(new Uint8Array(8));
        assert.equal(socket.bufferedAmount, 0);
      } else {
        if (outcome === 'decoded') health.frameDecoded();
        at(5750);
        nextTask();
      }
      assert.deepEqual(lost, ['decoded', 'decoder-first'].includes(outcome) ? [] : ['graphics_timeout']);
      assert.equal(rechecks.size, 0);
    });
  }
});

test('the wait notice is advisory and cannot extend the outstanding probe', () => {
  withSocket(({socket, health, at, lost, roundTrips, rechecks}) => {
    const changes = [];
    let frames = 0;
    health.start(() => frames++, value => changes.push(value));
    const probe = health.pending;
    const sent = health.sentBytes;
    socket.bufferedAmount = 0;
    for (let t = 100; t < 3000; t += 100) {
      at(t);
      health.noteInput();
      health.tick();
      assert.equal(health.pending, probe);
      assert.deepEqual(changes, t < 2500 ? [] : [true]);
    }
    socket.receive('unrelated');
    socket.receive(new Uint8Array(0));
    assert.deepEqual(changes, [true]);
    assert.equal(frames, 1);
    assert.equal(health.sentBytes, sent);
    assert.equal(rechecks.size, 0);
    at(3000);
    socket.send(new Uint8Array(8));
    assert.equal(health.sentBytes, sent);
    assert.deepEqual(lost, ['probe_timeout']);
    assert.deepEqual(changes, [true, false]);
    assert.deepEqual(roundTrips, []);
  });
});

test('acknowledgement, display progress and stop each clear the notice once', () => {
  for (const cause of ['reply', 'bytes', 'decoded', 'stop']) {
    withSocket(({socket, health, at, lost}) => {
      const changes = [];
      health.start(() => {}, value => changes.push(value));
      socket.bufferedAmount = 0;
      const probe = health.pending;
      for (const t of [2400, 2500]) {
        at(t);
        health.tick();
      }
      assert.deepEqual(changes, [true]);
      if (cause === 'reply') socket.receive(probe.nonce);
      if (cause === 'bytes') socket.receive(new Uint8Array(1));
      if (cause === 'decoded') health.frameDecoded();
      if (cause === 'stop') health.stop();
      assert.deepEqual(changes, [true, false]);
      at(2600);
      health.tick();
      health.stop();
      socket.receive(probe.nonce);
      assert.deepEqual(changes, [true, false]);
      assert.deepEqual(lost, []);
    });
  }
});

test('brief stalls, partial frames and queued replies do not announce a silent desktop', () => {
  for (const cause of ['brief', 'fragment', 'task']) {
    withSocket(({socket, health, at, lost}) => {
      const changes = [];
      health.start(() => {}, value => changes.push(value));
      socket.bufferedAmount = 0;
      const probe = health.pending;
      for (let t = 100; t <= 2100; t += 100) {
        at(t);
        health.tick();
      }
      if (cause === 'fragment') {
        socket.receive(new Uint8Array(1));
        health.frameFragment();
        at(2400);
        health.tick();
      }
      if (cause !== 'brief') {
        at(2600);
        health.tick();
      }
      socket.receive(probe.nonce);
      health.frameDecoded();
      assert.deepEqual(changes, []);
      assert.deepEqual(lost, []);
    });
  }
});

test('a silent display can expire first without changing the mid-interval input probe', () => {
  withSocket(({socket, health, at, lost}) => {
    const changes = [];
    health.start(() => {}, value => changes.push(value));
    at(90);
    socket.bufferedAmount = 0;
    socket.receive(health.pending.nonce);
    health.noteInput();
    at(500);
    health.tick();
    assert.equal(health.pending.extra, true);
    socket.bufferedAmount = 0;
    for (let t = 600; t < 3000; t += 100) {
      at(t);
      health.tick();
      assert.deepEqual(changes, t < 2500 ? [] : [true]);
    }
    at(3000);
    health.tick();
    assert.deepEqual(lost, ['graphics_timeout']);
    assert.deepEqual(changes, [true, false]);
  });
});

test('interaction adds at most one echo without extra pixels or bandwidth samples', () => {
  withSocket(({socket, health, at, roundTrips, lost}) => {
    let frames = 0;
    health.start(() => frames++);
    function reply(time) {
      at(time);
      socket.bufferedAmount = 0;
      socket.receive(health.pending.nonce);
    }
    reply(90);
    assert.deepEqual(health.roundTrips, [{time: 90, value: 90}]);
    health.frameDecoded();
    at(499);
    health.noteInput();
    health.tick();
    assert.equal(health.pending, null);
    at(500);
    health.tick();
    assert.equal(health.pending.extra, true);
    reply(610);
    for (let ms = 620; ms < 1000; ms += 20) {
      at(ms);
      health.noteInput();
      health.tick();
      assert.equal(health.pending, null);
    }
    at(1000);
    health.tick();
    assert.equal(frames, 1);
    reply(1090);
    assert.deepEqual(roundTrips, [90, 90]);
    health.frameDecoded();
    at(1500);
    health.tick();
    assert.equal(health.pending, null);
    at(1850);
    health.noteInput();
    health.tick();
    assert.equal(health.pending, null);
    assert.deepEqual(lost, []);
  });
});

test('input cannot restart an unanswered mid-interval echo or shorten its timeout', () => {
  withSocket(({socket, health, at, lost}) => {
    health.start(() => {});
    at(90);
    socket.bufferedAmount = 0;
    socket.receive(health.pending.nonce);
    health.frameDecoded();
    health.noteInput();
    at(500);
    health.tick();
    const probe = health.pending;
    assert.equal(probe.started, 500);
    socket.bufferedAmount = 0;
    for (let time = 600; time < 3500; time += 100) {
      at(time);
      health.noteInput();
      health.tick();
      assert.equal(health.pending, probe);
      assert.deepEqual(lost, []);
    }
    at(3500);
    health.tick();
    assert.deepEqual(lost, ['probe_timeout']);
  });
});

test('a scroll pull can skip one idle pixel probe without postponing transport checks', () => {
  withSocket(({socket, health, at}) => {
    let frames = 0;
    health.start(() => frames++);
    socket.bufferedAmount = 0;
    socket.receive(health.pending.nonce);
    health.frameDecoded();
    at(990);
    health.noteScrollPull();
    at(1000);
    health.tick();
    assert.equal(frames, 1);
    assert.equal(health.pending.started, 1000);
    at(1099);
    health.noteScrollPull();
    at(1100);
    health.tick();
    assert.equal(frames, 2);
    assert.equal(health.framePending, 1100);
    at(1200);
    health.noteScrollPull();
    health.tick();
    assert.equal(health.framePending, 1100);
  });
});

test('an old scroll pull does not defer an idle graphics check', () => {
  withSocket(({socket, health, at}) => {
    let frames = 0;
    health.start(() => frames++);
    socket.bufferedAmount = 0;
    socket.receive(health.pending.nonce);
    health.frameDecoded();
    at(968);
    health.noteScrollPull();
    at(1000);
    health.tick();
    assert.equal(frames, 2);
  });
});

test('a decoded frame may request its successor while a delayed echo is queued', () => {
  withSocket(({ socket, health, lost, rechecks, at, nextTask }) => {
    health.pending = { nonce: 'luma-health:queued', started: 0 };
    health.framePending = 0;
    at(3050);
    health.frameDecoded();
    socket.send(Uint8Array.of(3, 1, 0, 0, 0, 0, 5, 0, 3, 32));
    assert.equal(socket.bufferedAmount, 10);
    assert.equal(rechecks.size, 1);
    socket.receive('luma-health:queued');
    nextTask();
    assert.deepEqual(lost, []);
  });
});

test('a frame pull cannot extend the deadline during confirmation', () => {
  withSocket(({ socket, health, lost, at, nextTask }) => {
    health.pending = { nonce: 'luma-health:missing', started: 0 };
    at(3050);
    health.frameDecoded();
    socket.send(Uint8Array.of(3, 1, 0, 0, 0, 0, 5, 0, 3, 32));
    at(3150);
    nextTask();
    assert.deepEqual(lost, ['probe_timeout']);
  });
});

test('a combined frame request and key press cannot borrow the response recheck', () => {
  withSocket(({ socket, health, lost, at }) => {
    health.pending = { nonce: 'luma-health:missing', started: 0 };
    at(3050);
    health.frameDecoded();
    socket.send(Uint8Array.of(3, 1, 0, 0, 0, 0, 5, 0, 3, 32, 4, 1, 0, 0, 0, 0, 0, 65));
    assert.equal(socket.bufferedAmount, 0);
    assert.deepEqual(lost, ['probe_timeout']);
  });
});
