import { t } from './i18n.js';

// A link pause can deliver an entire window at once. When its ACKs arrive
// together, return those credits within the gateway's rate budget. Never queue speech.
export class MicrophoneWindow {
  constructor(limit, frameMs) {
    this.limit = limit;
    this.frameMs = frameMs;
    // Match the gateway's charged time for a frame. The ACK is an
    // upper bound on arrival; keep charging unacknowledged frames too.
    this.frameCostMs = frameMs * 0.95;
    this.inFlight = 0;
    this.ackTail = 0;
  }

  acknowledge(now) {
    if (!this.inFlight) return false;
    this.inFlight--;
    this.ackTail = Math.max(now, this.ackTail) + this.frameCostMs;
    return true;
  }

  take(now) {
    if (this.inFlight >= this.limit) return false;
    const burst = this.limit * this.frameMs;
    const pending = (this.inFlight + 1) * this.frameCostMs;
    // A legacy one-frame peer already runs in lockstep with each ACK.
    if (this.limit > 1 && this.ackTail + pending > now + burst) return false;
    this.inFlight++;
    return true;
  }
}

export class RemoteMicrophone {
  constructor(button, status) {
    this.button = button;
    this.status = status;
    this.lease = null;
    this.format = null;
    this.capture = null;
    button.addEventListener('click', () => {
      if (this.capture) this.stop();
      else void this.start();
    });
    document.addEventListener('visibilitychange', () => {
      if (document.hidden && this.capture) this.stop(t('切到后台后麦克风已关闭，请重新开启。'));
    });
    window.addEventListener('pagehide', () => this.stop());
  }

  update(lease, format) {
    if (lease !== this.lease && this.capture) this.stop();
    this.lease = lease;
    this.format = format;
    this.button.hidden = !format;
    const supported = !!(navigator.mediaDevices?.getUserMedia && window.AudioContext && window.AudioWorkletNode);
    this.button.disabled = !lease || !format || !supported;
    this.button.title = supported ? '' : t('此浏览器无法共享麦克风');
    if (!lease) this.setStatus('');
  }

  setStatus(message) {
    this.status.textContent = message;
    this.status.hidden = !message;
  }

  stop(message = '') {
    const capture = this.capture;
    this.capture = null;
    if (capture) {
      clearTimeout(capture.timer);
      capture.node?.port.close();
      capture.stream?.getTracks().forEach(track => track.stop());
      capture.socket?.close(1000);
      if (capture.context) void capture.context.close().catch(() => {});
    }
    this.button.textContent = t('开启麦克风');
    this.button.setAttribute('aria-pressed', 'false');
    this.setStatus(message);
  }

  async start() {
    if (this.button.disabled || document.hidden || this.capture) return;
    const capture = {};
    this.capture = capture;
    const lease = this.lease;
    const {rate, frame_samples: frameSamples, window_frames: windowFrames = 1} = this.format;
    const failed = t('麦克风共享中断，请重试。');
    this.button.textContent = t('取消麦克风');
    this.setStatus(t('等待浏览器麦克风授权…'));
    try {
      capture.context = new AudioContext({sampleRate: rate});
      const resumed = capture.context.resume().then(() => true, () => false);
      const stream = await navigator.mediaDevices.getUserMedia({audio: true});
      if (this.capture !== capture) {
        stream.getTracks().forEach(track => track.stop());
        return;
      }
      capture.stream = stream;
      for (const track of stream.getAudioTracks()) {
        track.addEventListener('ended', () => {
          if (this.capture === capture) this.stop(t('浏览器已停止共享麦克风。'));
        }, {once: true});
      }
      this.setStatus(t('正在连接远端麦克风…'));
      const timeout = () => {
        clearTimeout(capture.timer);
        capture.timer = setTimeout(() => { if (this.capture === capture) this.stop(failed); }, 2500);
      };
      timeout();
      if (!await resumed || capture.context.sampleRate !== rate) throw new Error('microphone_context');
      if (this.capture !== capture) return;
      await capture.context.audioWorklet.addModule('/microphone-processor.js');
      if (this.capture !== capture) return;
      const source = capture.context.createMediaStreamSource(stream);
      const node = new AudioWorkletNode(capture.context, 'luma-microphone', {
        channelCount: 1, channelCountMode: 'explicit', outputChannelCount: [1],
        processorOptions: { frameSamples },
      });
      capture.node = node;
      const url = new URL('/microphone', location.href);
      url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
      url.searchParams.set('lease', lease);
      const socket = new WebSocket(url);
      capture.socket = socket;
      socket.binaryType = 'arraybuffer';
      const credits = new MicrophoneWindow(windowFrames, 1000 * frameSamples / rate);
      let ready = false;
      socket.addEventListener('message', event => {
        if (this.capture !== capture) return;
        const data = new Uint8Array(event.data);
        if (data.length !== 1 || data[0] !== 1) return this.stop(failed);
        timeout();
        if (ready) {
          if (!credits.acknowledge(performance.now())) return this.stop(failed);
        } else {
          ready = true;
          // The worklet consumes the source and leaves its output silent.
          node.connect(capture.context.destination);
          source.connect(node);
          this.button.textContent = t('关闭麦克风');
          this.button.setAttribute('aria-pressed', 'true');
          this.setStatus(t('正在共享麦克风'));
        }
      });
      socket.addEventListener('close', event => {
        if (this.capture === capture) {
          this.stop(event.reason === 'microphone_locked' ? t('桌面已锁定，请解锁后重新开启麦克风。') : failed);
        }
      });
      node.addEventListener('processorerror', () => {
        if (this.capture === capture) this.stop(failed);
      });
      node.port.onmessage = ({data}) => {
        if (this.capture !== capture) return;
        // Keep a bounded window across the round trip. A full window
        // drops new capture instead of queueing speech for later playback.
        if (ready && socket.readyState === WebSocket.OPEN && credits.take(performance.now())) {
          try {
            socket.send(data);
          } catch {
            this.stop(failed);
            return;
          }
        }
        node.port.postMessage(1);
      };
    } catch (error) {
      if (this.capture === capture) {
        this.stop(error.name === 'NotAllowedError' ? t('浏览器未授权麦克风。') : failed);
      }
    }
  }
}
