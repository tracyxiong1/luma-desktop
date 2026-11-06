// A probe travels on the RFB WebSocket, not a separate HTTP connection.
// Its nonce proves a JS-visible round trip. A forced 1-pixel framebuffer
// update separately checks that the exporter and decoder still make progress.
export class ConnectionHealth {
  constructor(socket, limits, lost) {
    this.socket = socket;
    this.limits = limits;
    this.lost = lost;
    this.stopped = false;
    this.pending = null;
    this.framePending = null;
    this.bufferStarted = null;
    this.nextProbe = 0;
    this.connectStarted = performance.now();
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
      send(data);
      this.check();
    };
    socket.addEventListener('message', event => {
      if (typeof event.data !== 'string') return;
      // noVNC only sees its binary RFB stream.
      event.stopImmediatePropagation();
      if (!this.check()) return;
      if (this.pending && event.data === this.pending.nonce) this.pending = null;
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
    if (!this.requestFrame && now - this.connectStarted >= this.limits.connect_timeout_s * 1000) {
      this.fail('connect_timeout');
      return false;
    }
    if (this.socket.bufferedAmount) {
      this.bufferStarted ??= now;
      if (this.socket.bufferedAmount > this.limits.send_bytes ||
          now - this.bufferStarted >= this.limits.send_age_s * 1000) {
        this.fail('send_timeout');
        return false;
      }
    } else {
      this.bufferStarted = null;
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

  fail(reason) {
    if (this.stopped) return;
    this.stop();
    this.lost(reason);
  }

  stop() {
    this.stopped = true;
    clearInterval(this.timer);
  }
}
