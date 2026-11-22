// A probe travels on the RFB WebSocket, not a separate HTTP connection.
// Its nonce proves a JS-visible round trip. A forced 1-pixel framebuffer
// update separately checks that the exporter and decoder still make progress.
export class ConnectionHealth {
  constructor(socket, limits, lost, measuredRoundTrip = () => {}) {
    this.socket = socket;
    this.limits = limits;
    this.lost = lost;
    this.stopped = false;
    this.pending = null;
    this.framePending = null;
    this.sentBytes = 0;
    this.sendQueue = [];
    this.nextProbe = 0;
    this.connectStarted = performance.now();
    this.lastCheck = this.connectStarted;
    this.timer = setInterval(() => this.tick(), 100);
    const send = socket.send.bind(socket);
    socket.send = data => {
      if (!this.check()) return;
      if (socket.readyState !== WebSocket.OPEN) {
        this.fail('transport_closed');
        return;
      }
      const size = typeof data === 'string' ? new TextEncoder().encode(data).byteLength : data.size ?? data.byteLength;
      if (!Number.isFinite(size) || socket.bufferedAmount + size > limits.send_bytes) {
        this.fail('send_limit');
        return;
      }
      const started = performance.now();
      send(data);
      if (size) {
        this.sentBytes += size;
        this.sendQueue.push({ end: this.sentBytes, started, size,
          kind: typeof data === 'string' ? 'probe' : 'rfb' });
      }
      this.check();
    };
    socket.addEventListener('message', event => {
      if (typeof event.data !== 'string') return;
      // noVNC only sees its binary RFB stream.
      event.stopImmediatePropagation();
      if (!this.check()) return;
      if (this.pending && event.data === this.pending.nonce) {
        const roundTripMs = performance.now() - this.pending.started;
        this.pending = null;
        measuredRoundTrip(roundTripMs);
      }
    });
  }

  start(requestFrame) {
    if (!this.check()) return;
    this.requestFrame = requestFrame;
    this.tick();
  }

  frameDecoded() {
    if (!this.check()) return;
    this.framePending = null;
  }

  check() {
    if (this.stopped) return false;
    const now = performance.now();
    const sinceLastCheck = now - this.lastCheck;
    this.lastCheck = now;
    if (!this.requestFrame && now - this.connectStarted >= this.limits.connect_timeout_s * 1000) {
      this.fail('connect_timeout');
      return false;
    }
    const buffered = this.socket.bufferedAmount;
    if (buffered) {
      // The aggregate can stay nonzero while previous writes drain and new
      // writes arrive. Expire the oldest write with bytes still buffered.
      const drained = this.sentBytes - buffered;
      let complete = 0;
      while (complete < this.sendQueue.length && this.sendQueue[complete].end <= drained) complete++;
      if (complete) this.sendQueue.splice(0, complete);
      const oldest = this.sendQueue[0];
      const oldestAge = now - (oldest?.started ?? this.connectStarted);
      if (buffered > this.limits.send_bytes || oldestAge >= this.limits.send_age_s * 1000) {
        this.fail('send_timeout', {
          bufferedBytes: buffered,
          pendingWrites: this.sendQueue.length,
          oldestWrite: oldest ? { kind: oldest.kind, size: oldest.size,
            remainingBytes: Math.min(oldest.size, oldest.end - drained), ageMs: Math.round(oldestAge) } : null,
          sinceLastCheckMs: Math.round(sinceLastCheck),
          socketState: this.socket.readyState,
          pendingProbeAgeMs: this.pending ? Math.round(now - this.pending.started) : null,
          pendingFrameAgeMs: this.framePending === null ? null : Math.round(now - this.framePending),
        });
        return false;
      }
    } else {
      this.sentBytes = 0;
      this.sendQueue.length = 0;
    }
    if (this.pending && now - this.pending.started >= this.limits.probe_timeout_s * 1000) {
      this.fail('probe_timeout');
      return false;
    }
    if (this.framePending !== null && now - this.framePending >= this.limits.graphics_timeout_s * 1000) {
      this.fail('graphics_timeout');
      return false;
    }
    return true;
  }

  tick() {
    if (!this.check()) return;
    if (!this.requestFrame) return;
    const now = performance.now();
    if (this.pending || now < this.nextProbe || this.socket.readyState !== WebSocket.OPEN) return;
    this.nextProbe = now + this.limits.probe_interval_s * 1000;
    this.pending = { nonce: 'luma-health:' + crypto.randomUUID().replaceAll('-', ''), started: now };
    this.socket.send(this.pending.nonce);
    if (!this.stopped && this.framePending === null) {
      this.framePending = now;
      this.requestFrame();
    }
  }

  fail(reason, details) {
    if (this.stopped) return;
    this.stop();
    this.lost(reason, details);
  }

  stop() {
    this.stopped = true;
    clearInterval(this.timer);
  }
}
