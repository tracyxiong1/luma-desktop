// Optional display plane. The original canvas remains the input target.
const VIDEO_STALL_MS = 850;
const VIDEO_RECOVERY_MS = 2200;
const VIDEO_PACKET_SAMPLE_MS = 200;
const VIDEO_PACKET_FRESH_MS = 450;

export class RemoteVideo {
  constructor(desktop, button, status) {
    this.desktop = desktop;
    this.button = button;
    this.status = status;
    this.sequence = 0;
    this.session = null;
    this.attempt = null;
    this.pendingResume = null;
    button.addEventListener('click', () => this.attempt || this.pendingResume ? this.stop() : void this.start());
  }

  update(config, lease, revision) {
    const resume = this.attempt?.resume ?? this.pendingResume;
    const available = config?.address && typeof RTCPeerConnection === 'function' &&
      typeof HTMLVideoElement.prototype.requestVideoFrameCallback === 'function';
    this.session = available && lease && Number.isSafeInteger(revision) && { config, lease, revision };
    this.stop();
    this.button.hidden = !available;
    if (!available || !lease || resume?.lease !== lease) return;
    if (this.session) {
      void this.start(resume.lockGeneration);
    } else {
      this.pendingResume = resume;
      this.button.disabled = false;
      this.button.textContent = '停止实时画面';
      this.status.textContent = '桌面调整完成后恢复实时画面。';
    }
  }

  stop(message = '') {
    const attempt = this.attempt;
    this.attempt = null;
    this.pendingResume = null;
    this.button.disabled = !this.session;
    this.button.setAttribute('aria-pressed', 'false');
    this.button.textContent = '实时画面';
    this.button.title = message;
    this.status.textContent = message;
    if (!attempt) return;
    attempt.controller.abort();
    clearInterval(attempt.timer);
    attempt.geometry?.disconnect();
    attempt.peer?.close();
    attempt.video.srcObject = null;
    attempt.video.remove();
    if (attempt.sent) {
      void fetch('/video/stop', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, keepalive: true,
        body: JSON.stringify(attempt.identity),
      }).catch(() => {});
    }
  }

  async start(lockGeneration) {
    const session = this.session;
    const canvas = this.desktop.querySelector('canvas');
    if (!session || !canvas || this.desktop.inert) return;
    const controller = new AbortController();
    const video = document.createElement('video');
    video.muted = true;
    video.autoplay = true;
    video.playsInline = true;
    video.setAttribute('aria-hidden', 'true');
    const container = canvas.parentElement;
    container.style.position = 'relative';
    Object.assign(video.style, {
      position: 'absolute', opacity: '0', pointerEvents: 'none', zIndex: '1',
    });
    container.append(video);

    const attempt = {
      peer: null, video, controller,
      identity: { lease: session.lease, id: crypto.randomUUID(), sequence: ++this.sequence },
      sent: false, lastFrame: null,
      resume: lockGeneration === undefined ? null : { lease: session.lease, lockGeneration },
    };
    this.attempt = attempt;
    const active = () => this.attempt === attempt && canvas.isConnected && !this.desktop.inert;
    this.button.textContent = '返回无损画面';
    this.status.textContent = '正在连接实时画面…';

    const align = () => {
      const bounds = canvas.getBoundingClientRect();
      const parent = container.getBoundingClientRect();
      Object.assign(video.style, {
        left: `${bounds.left - parent.left + container.scrollLeft}px`,
        top: `${bounds.top - parent.top + container.scrollTop}px`,
        width: `${bounds.width}px`, height: `${bounds.height}px`,
      });
    };
    attempt.geometry = new ResizeObserver(align);
    attempt.geometry.observe(canvas);
    attempt.geometry.observe(container);
    align();
    const matchingSize = () => video.videoWidth === canvas.width && video.videoHeight === canvas.height;
    const present = (now) => {
      if (!active()) return;
      if (attempt.peer?.connectionState === 'connected' && matchingSize()) {
        attempt.lastFrame = now;
        if (video.style.opacity !== '1') {
          align();
          video.style.opacity = '1';
          this.button.setAttribute('aria-pressed', 'true');
          this.button.textContent = '返回无损画面';
          this.status.textContent = '正在显示实时画面';
        }
      }
      video.requestVideoFrameCallback(present);
    };
    video.requestVideoFrameCallback(present);

    try {
      const { config } = session;
      const request = { ...attempt.identity, configuration_id: session.revision };
      if (lockGeneration !== undefined) request.lock_generation = lockGeneration;
      const options = { iceServers: [] };
      if (config.turn) {
        const response = await fetch('/video/prepare', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(request),
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(5000)]),
        });
        if (!response.ok) throw new Error('TURN credentials unavailable');
        options.iceServers.push((await response.json()).ice_server);
        options.iceTransportPolicy = 'relay';
        if (!active()) return;
      }
      const peer = attempt.peer = new RTCPeerConnection(options);
      peer.onconnectionstatechange = () => {
        if (active() && ['failed', 'disconnected', 'closed'].includes(peer.connectionState)) {
          this.stop('实时画面已断开，继续显示无损画面。');
        }
      };
      peer.ontrack = ({ track }) => {
        if (!active()) return;
        video.srcObject = new MediaStream([track]);
        void video.play().catch(() => {
          if (active()) this.stop('实时画面无法播放，继续显示无损画面。');
        });
      };
      const offer = await localOffer(peer, config.client_address ?? config.address, config.turn, controller.signal);
      if (!active()) return;
      attempt.sent = true;
      const response = await fetch('/video/offer', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...request, offer }),
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]),
      });
      if (!response.ok) throw new Error('Video negotiation rejected');
      const reply = await response.json();
      if (!active()) return;
      if (reply.configuration_id !== session.revision) throw new Error('Superseded video configuration');
      if (Number.isSafeInteger(reply.lock_generation)) {
        attempt.resume = { lease: session.lease, lockGeneration: reply.lock_generation };
      }
      await peer.setRemoteDescription({ type: 'answer', sdp: reply.answer });
      if (!active()) return;
      const ended = () => {
        if (active()) this.stop('实时画面已结束，继续显示无损画面。');
      };
      void fetch('/video/watch', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(attempt.identity), signal: controller.signal,
      }).then(ended, ended);
      const started = performance.now();
      let lastSample = -Infinity;
      let pendingStats = false;
      let rtp = null;
      const sampleRtp = (now, frame) => {
        if (pendingStats || now - lastSample < VIDEO_PACKET_SAMPLE_MS) return;
        lastSample = now;
        pendingStats = true;
        void peer.getStats().then(reports => {
          if (!active() || attempt.lastFrame !== frame) return;
          const stream = [...reports.values()].find(report => report.type === 'inbound-rtp' && report.kind === 'video');
          if (!Number.isFinite(stream?.packetsReceived)) return;
          const previous = rtp?.frame === frame && rtp.id === stream.id ? rtp : null;
          const advanced = previous && stream.packetsReceived > previous.packets;
          rtp = { frame, id: stream.id, packets: stream.packetsReceived,
            lastProgress: advanced ? now : previous?.lastProgress ?? -Infinity };
        }).catch(() => {}).finally(() => { pendingStats = false; });
      };
      const stopStalled = () => this.stop('实时画面已停更，继续显示无损画面。');
      attempt.timer = setInterval(() => {
        if (!active()) return;
        const now = performance.now();
        const frame = attempt.lastFrame;
        if (frame === null) {
          if (now - started >= 5000) stopStalled();
          return;
        }
        if (!matchingSize()) {
          stopStalled();
          return;
        }
        const age = now - frame;
        // Begin sampling before the first stall deadline so a packet delta
        // can distinguish a presentation gap from a dead media link.
        if (age >= VIDEO_STALL_MS - 2 * VIDEO_PACKET_SAMPLE_MS) sampleRtp(now, frame);
        if (age < VIDEO_STALL_MS) return;
        const receiving = rtp?.frame === frame && now - rtp.lastProgress < VIDEO_PACKET_FRESH_MS;
        if (!receiving || age >= VIDEO_RECOVERY_MS) {
          stopStalled();
        } else if (video.style.opacity !== '0') {
          video.style.opacity = '0';
          this.button.setAttribute('aria-pressed', 'false');
          this.button.textContent = '停止实时画面';
          this.status.textContent = '正在恢复实时画面，暂时显示无损画面。';
        }
      }, 50);
    } catch {
      if (active()) this.stop('实时画面不可用，继续显示无损画面。');
    }
  }
}

async function localOffer(peer, address, turn, signal) {
  const transceiver = peer.addTransceiver('video', { direction: 'recvonly' });
  const codecs = RTCRtpReceiver.getCapabilities('video')?.codecs || [];
  transceiver.setCodecPreferences(codecs.filter(({ mimeType }) => ['video/vp8', 'video/rtx'].includes(mimeType.toLowerCase())));
  await peer.setLocalDescription(await peer.createOffer());
  if (peer.iceGatheringState !== 'complete') {
    const deadline = AbortSignal.any([signal, AbortSignal.timeout(6000)]);
    await new Promise((resolve, reject) => {
      const gather = () => {
        if (peer.iceGatheringState === 'complete') resolve();
      };
      deadline.throwIfAborted();
      deadline.addEventListener('abort', () => reject(deadline.reason), { once: true });
      peer.addEventListener('icegatheringstatechange', gather, { signal: deadline });
    });
  }

  const lines = peer.localDescription.sdp.trimEnd().split(/\r?\n/);
  const candidates = new Set(lines.filter(line => {
    if (!line.startsWith('a=candidate:')) return false;
    const fields = line.split(' ');
    return fields[1] === '1' && fields[2].toLowerCase() === 'udp' &&
      (turn ? fields[7] === 'relay' && fields[4] === address :
        fields[7] === 'host' && (fields[4] === address || /^[a-z0-9-]+\.local$/i.test(fields[4])));
  }).map(line => {
    const fields = line.split(' ');
    fields[4] = address;
    return fields.slice(0, 8).join(' ');
  }));
  if (!candidates.size) throw new Error('No local ICE candidate');
  const mediaStart = lines.findIndex(line => line.startsWith('m='));
  // Firefox can include a session default above its explicit receive-only video section.
  const sdp = lines.filter((line, index) => !line.startsWith('a=candidate:') && line !== 'a=end-of-candidates'
      && !(index < mediaStart && line === 'a=sendrecv'))
    .map(line => line.startsWith('c=') ? 'c=IN IP4 0.0.0.0'
      : line.startsWith('a=rtcp:') ? 'a=rtcp:9 IN IP4 0.0.0.0'
      : line.replace(/^m=video [0-9]+ /, 'm=video 9 '));
  return [...sdp, ...candidates, 'a=end-of-candidates', ''].join('\r\n');
}
