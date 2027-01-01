// A probe travels on the RFB WebSocket, not a separate HTTP connection.
// Its nonce proves a JS-visible round trip. A forced 1-pixel framebuffer
// update separately checks that the exporter and decoder still make progress.
const CHECK_INTERVAL_MS = 100;

export class ConnectionHealth {
  constructor(socket, limits, lost, measuredRoundTrip = () => {}, prepareSend = data => data) {
    this.socket = socket;
    this.limits = limits;
    this.lost = lost;
    this.stopped = false;
    this.pending = null;
    this.framePending = null;
    this.frameProgressAt = null;
    this.frameProgressBytes = 0;
    this.layoutFrameDeadline = null;
    this.receivedBytes = 0;
    this.decodedUpdates = 0;
    this.roundTripMs = null;
    this.roundTrips = [];
    this.acknowledgedBytes = 0;
    this.sentBytes = 0;
    this.confirmedSentBytes = 0;
    this.sendQueue = [];
    this.sendAgeRecheck = null;
    this.responseRecheck = null;
    this.nextProbe = 0;
    this.extraSent = false;
    this.inputProbeDue = false;
    this.nextFrameProbe = 0;
    this.lastScrollPull = -Infinity;
    this.scrollProbeDeferred = false;
    this.connectStarted = performance.now();
    this.lastCheck = this.connectStarted;
    this.timer = setInterval(() => this.tick(), CHECK_INTERVAL_MS);
    const send = socket.send.bind(socket);
    socket.send = data => {
      // noVNC can immediately pull the next frame after decoding a queued
      // update. Permit just this standalone request and our own nonce
      // during confirmation. Never defer input or restart the timer.
      const followUp = (this.responseRecheck !== null || this.sendAgeRecheck !== null) &&
        data instanceof Uint8Array &&
        data.byteLength === 10 && data[0] === 3 && data[1] === 1;
      const confirming = this.sendAgeRecheck !== null && typeof data === 'string' && data === this.pending?.nonce;
      const purpose = followUp || confirming ? 'response' : null;
      if (!this.check(null, purpose)) return;
      if (socket.readyState !== WebSocket.OPEN) {
        this.fail('transport_closed');
        return;
      }
      data = prepareSend(data);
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
          kind: typeof data !== 'string' ? 'rfb' : data.startsWith('luma-received:') ? 'receipt' : 'probe' });
        if (data === this.pending?.nonce) this.pending.sentThrough = this.sentBytes;
      }
      this.check(null, purpose);
    };
    socket.addEventListener('message', event => {
      if (typeof event.data !== 'string') {
        this.receivedBytes += event.data.byteLength ?? event.data.size;
        if (this.pending?.notified && this.receivedBytes > this.pending.received) this.clearNotice();
        if (limits.receipt_window_bytes && this.receivedBytes - this.acknowledgedBytes >= 32 * 1024) {
          // Let noVNC consume this event before another health check.
          queueMicrotask(() => this.acknowledgeReceived());
        }
        return;
      }
      // noVNC only sees its binary RFB stream.
      event.stopImmediatePropagation();
      const pending = this.pending;
      if (event.data !== pending?.nonce) return;
      // The echo proves the FIFO prefix reached the gateway even if the
      // browser's bufferedAmount still includes part of that prefix.
      this.confirmedSentBytes = Math.max(this.confirmedSentBytes, pending.sentThrough ?? 0);
      if (!this.check(null, 'response')) return;
      const roundTripMs = performance.now() - pending.started;
      this.clearNotice();
      this.pending = null;
      // The browser can dispatch a queued echo late after a local long task.
      if (!pending.extra && roundTripMs < limits.probe_timeout_s * 1000) {
        this.roundTripMs = roundTripMs;
        this.roundTrips.push({time: performance.now(), value: roundTripMs});
        if (this.roundTrips.length > 32) this.roundTrips.shift();
        measuredRoundTrip(roundTripMs);
      }
    });
  }

  clearNotice() {
    if (!this.pending?.notified) return;
    this.pending.notified = false;
    this.onDelay(false);
  }

  start(requestFrame, onDelay) {
    if (!this.check()) return;
    this.onDelay = onDelay;
    this.requestFrame = requestFrame;
    this.tick();
  }

  startLayoutFrame(startedAt) {
    const limit = this.limits.layout_frame_limit_s ?? this.limits.graphics_progress_limit_s ?? this.limits.graphics_timeout_s;
    this.layoutFrameDeadline = startedAt + limit * 1000;
    return this.layoutFrameDeadline;
  }

  frameDecoded(fullFrame = false) {
    if (!this.check(null, 'response')) return;
    this.decodedUpdates++;
    this.clearNotice();
    this.framePending = null;
    this.frameProgressAt = null;
    // A decoded update proves graphics progress. A forced one-pixel
    // request during motion can invalidate the exporter's pending CopyRect.
    this.scrollProbeDeferred = false;
    this.nextFrameProbe = performance.now() + this.limits.probe_interval_s * 1000;
    if (fullFrame) this.layoutFrameDeadline = null;
  }

  frameFragment() {
    if (this.framePending !== null && this.receivedBytes > this.frameProgressBytes) {
      this.frameProgressBytes = this.receivedBytes;
      this.frameProgressAt = performance.now();
    }
  }

  acknowledgeReceived() {
    if (this.stopped || this.responseRecheck !== null || !this.limits.receipt_window_bytes ||
        this.receivedBytes === this.acknowledgedBytes ||
        this.socket.readyState !== WebSocket.OPEN) return;
    // A receipt microtask may run before a queued echo after a long task.
    // Defer the receipt like a timer check, without relaxing input writes.
    if (!this.check(null, 'timer')) return;
    this.acknowledgedBytes = this.receivedBytes;
    this.socket.send(`luma-received:${this.receivedBytes.toString(16).padStart(16, '0')}`);
  }

  check(recheckGap = null, responseCheck = null) {
    if (this.stopped) return false;
    const now = performance.now();
    const previousCheck = this.lastCheck;
    const sinceLastCheck = now - previousCheck;
    this.lastCheck = now;
    if (!this.requestFrame && now - this.connectStarted >= this.limits.connect_timeout_s * 1000) {
      this.fail('connect_timeout');
      return false;
    }
    let confirmSend = false;
    const buffered = this.socket.bufferedAmount;
    const drained = Math.max(this.confirmedSentBytes, this.sentBytes - buffered);
    // A timer for an acknowledged prefix must not expire a later write.
    if (this.sendAgeRecheck && drained >= this.sendAgeRecheck.through) this.clearSendAgeRecheck();
    if (buffered) {
      // The aggregate can stay nonzero while previous writes drain and new
      // writes arrive. Expire the oldest write with bytes still buffered.
      let complete = 0;
      while (complete < this.sendQueue.length && this.sendQueue[complete].end <= drained) complete++;
      if (complete) this.sendQueue.splice(0, complete);
      const oldest = this.sendQueue[0];
      const bytesConfirmed = this.confirmedSentBytes > 0 && this.confirmedSentBytes === this.sentBytes;
      const oldestStarted = oldest?.started ?? (bytesConfirmed ? now : this.connectStarted);
      const oldestAge = now - oldestStarted;
      const sendAgeLimit = this.limits.send_age_s * 1000;
      // Several layout tasks can span the oldest write's deadline even
      // when none lasts a full send interval. As with queued echoes, only
      // a delayed timer or response may initiate this shorter-gap recheck.
      const crossedDeadline = previousCheck < oldestStarted + sendAgeLimit &&
        sinceLastCheck >= 2 * CHECK_INTERVAL_MS;
      const passive = responseCheck !== null;
      const expired = oldestAge >= sendAgeLimit;
      if (buffered <= this.limits.send_bytes && expired && this.sendAgeRecheck === null &&
          recheckGap === null && (sinceLastCheck >= sendAgeLimit || (passive && crossedDeadline))) {
        const timer = setTimeout(() => {
          this.sendAgeRecheck = null;
          this.check(sinceLastCheck);
        }, CHECK_INTERVAL_MS);
        this.sendAgeRecheck = {timer, passive, through: this.sentBytes};
        confirmSend = passive;
      }
      // A pending passive sample must never admit input. A real write
      // still has its original deadline, even if the queue partially drains.
      if (buffered > this.limits.send_bytes || (expired &&
          (this.sendAgeRecheck === null || (this.sendAgeRecheck.passive && !passive)))) {
        this.fail('send_timeout', {
          bufferedBytes: buffered,
          pendingWrites: this.sendQueue.length,
          oldestWrite: oldest ? { kind: oldest.kind, size: oldest.size,
            remainingBytes: Math.min(oldest.size, oldest.end - drained), ageMs: Math.round(oldestAge) } : null,
          sinceLastCheckMs: Math.round(recheckGap ?? sinceLastCheck),
          socketState: this.socket.readyState,
          pendingProbeAgeMs: this.pending ? Math.round(now - this.pending.started) : null,
          pendingFrameAgeMs: this.framePending === null ? null : Math.round(now - this.framePending),
        });
        return false;
      }
    } else {
      this.confirmedSentBytes = this.sentBytes;
      this.sendQueue.length = 0;
    }
    const probeTimeout = this.limits.probe_timeout_s * 1000;
    const frameTimeout = this.limits.graphics_timeout_s * 1000;
    const probeExpired = this.pending && now - this.pending.started >= probeTimeout;
    const frameAge = now - this.framePending;
    const lastProgressAge = this.frameProgressAt === null ? null : now - this.frameProgressAt;
    const frameDeadline = this.layoutFrameDeadline ?? this.framePending + this.limits.graphics_progress_limit_s * 1000;
    // Use the same inactivity deadline for expiry and for deciding whether
    // a long browser task crossed it. A fragment can advance this deadline
    // past the original request timeout, but never past the hard limit.
    const lastActivity = this.limits.receipt_window_bytes && this.frameProgressAt !== null
      ? this.frameProgressAt : this.framePending;
    const idleDeadline = lastActivity + frameTimeout;
    const graphicsExpired = this.framePending !== null && frameAge >= frameTimeout &&
      (now >= idleDeadline || now >= frameDeadline);
    if (!probeExpired && !graphicsExpired) {
      // Firefox may still report old bytes on the next timer after a
      // second layout stall. A matching echo proves that FIFO prefix was
      // sent. Keep the original sample deadline and any outstanding probe.
      if (confirmSend && !this.pending && this.requestFrame && this.socket.readyState === WebSocket.OPEN)
        this.sendProbe(true);
      return responseCheck !== 'timer' || this.sendAgeRecheck === null;
    }

    // A paused browser can wake with both a watchdog timer and real socket
    // responses already queued. Confirm once, keeping input checks strict.
    const withinFrameBudget = !graphicsExpired || now < frameDeadline;
    if (responseCheck !== null && withinFrameBudget) {
      const responseDeadline = probeExpired ? this.pending.started + probeTimeout : idleDeadline;
      if (this.responseRecheck === null && recheckGap === null &&
          previousCheck < responseDeadline && sinceLastCheck >= 2 * CHECK_INTERVAL_MS) {
        this.responseRecheck = setTimeout(() => {
          this.responseRecheck = null;
          this.check(sinceLastCheck);
        }, CHECK_INTERVAL_MS);
      }
      if (this.responseRecheck !== null) return responseCheck === 'response';
    }
    if (probeExpired) this.fail('probe_timeout');
    else this.fail('graphics_timeout', {pendingFrameAgeMs: Math.round(frameAge),
      lastFrameProgressAgeMs: lastProgressAge === null ? null : Math.round(lastProgressAge)});
    return false;
  }

  clearSendAgeRecheck() {
    clearTimeout(this.sendAgeRecheck?.timer);
    this.sendAgeRecheck = null;
  }

  noteScrollPull() {
    this.lastScrollPull = performance.now();
  }

  noteInput() {
    if (!this.pending && !this.stopped) this.inputProbeDue = true;
  }

  tick() {
    if (!this.check(null, 'timer')) return;
    this.acknowledgeReceived();
    if (!this.requestFrame) return;
    const now = performance.now();
    if (this.socket.readyState !== WebSocket.OPEN) return;
    if (this.framePending === null && now >= this.nextFrameProbe) {
      // A forced pixel can consume the incremental request before the
      // first scroll frame arrives. Yield once, even under continuous input.
      if (!this.scrollProbeDeferred && now - this.lastScrollPull < 32) {
        this.scrollProbeDeferred = true;
      } else {
        this.framePending = now;
        this.frameProgressBytes = this.receivedBytes;
        this.requestFrame();
      }
    }
    if (this.stopped) return;
    if (this.pending) {
      const probe = this.pending;
      if (!this.onDelay || probe.notified || this.framePending === null ||
          this.receivedBytes !== probe.received || this.frameProgressAt !== null) return;
      // Feedback only in the last half interval with both replies overdue.
      // Let queued messages run on the first timer after a long task.
      const gap = now - (probe.checkedAt ?? probe.started);
      probe.checkedAt = now;
      const interval = this.limits.probe_interval_s * 1000;
      const deadline = Math.min(probe.started + this.limits.probe_timeout_s * 1000,
        this.framePending + this.limits.graphics_timeout_s * 1000);
      if (gap < 2 * CHECK_INTERVAL_MS && now >= deadline - interval / 2 &&
          now - Math.max(probe.started, this.framePending) >= interval) {
        probe.notified = true;
        this.onDelay(true);
      }
      return;
    }
    // While interacting, check the input path halfway between periodic
    // echoes. Never force another framebuffer update or reset a deadline.
    const interval = this.limits.probe_interval_s * 1000;
    const extra = now < this.nextProbe;
    if (extra) {
      // Firefox may keep reporting a delivered write as buffered after a
      // layout stall. Confirm the prefix before its original deadline,
      // even if this is the last tick before the next regular probe.
      const oldest = this.sendQueue[0];
      const age = oldest ? now - oldest.started : 0;
      const limit = this.limits.send_age_s * 1000;
      const confirm = oldest && oldest.kind !== 'probe' && age >= limit / 2 && age < limit;
      const input = this.inputProbeDue && !this.extraSent && this.nextProbe - now <= interval / 2 &&
        this.nextProbe - now >= 2 * CHECK_INTERVAL_MS;
      if (!confirm && !input) return;
      this.extraSent = true;
    } else {
      this.nextProbe = now + interval;
      this.extraSent = false;
    }
    this.inputProbeDue = false;
    this.sendProbe(extra);
  }

  sendProbe(extra) {
    // The echo acknowledges every write before the probe, including the
    // framebuffer request if the browser still reports it as buffered.
    // Older gateways accept only the original prefix or a hex UUID.
    const compact = this.limits.base64_probes === true;
    const token = compact
      ? btoa(String.fromCharCode(...crypto.getRandomValues(new Uint8Array(16)))).slice(0, 22)
      : crypto.randomUUID().replaceAll('-', '');
    const prefix = 'luma-health:';
    // Keep the previous headroom for optional probes even with a shorter wire prefix.
    if (extra && this.socket.bufferedAmount + prefix.length + token.length > this.limits.send_bytes) return;
    const nonce = (compact && this.limits.short_probe_prefix === true ? 'h:' : prefix) + token;
    this.pending = { nonce,
      started: performance.now(), extra, received: this.receivedBytes };
    this.socket.send(this.pending.nonce);
  }

  fail(reason, details) {
    if (this.stopped) return;
    this.stop();
    this.lost(reason, details);
  }

  stop() {
    this.stopped = true;
    this.clearNotice();
    clearInterval(this.timer);
    this.clearSendAgeRecheck();
    clearTimeout(this.responseRecheck);
    this.responseRecheck = null;
  }
}
