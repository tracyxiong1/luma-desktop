import { t } from './i18n.js';

const START_DELAY = 0.06;
const MAX_SCHEDULED = 0.18;
const DELIVERY_WINDOW_MS = 1000;
const MIN_STEREO_DELIVERY = 0.8;

export class RemoteAudio {
  constructor(button, status, voice, preferVoice) {
    this.button = button;
    this.status = status;
    this.voice = voice;
    this.preferVoice = preferVoice;
    this.voicePreference = null;
    this.voiceDescription = voice.parentElement.title;
    this.lease = null;
    this.format = null;
    this.voiceFormat = null;
    this.handoff = false;
    this.playback = null;
    this.render();
    window.addEventListener('pagehide', () => {
      if (this.playback) this.stop();
      this.releaseOutput?.();
    });
    voice.addEventListener('change', () => {
      this.voicePreference = voice.checked;
      this.renderVoice();
    });
    button.addEventListener('click', () => {
      if (this.playback) this.stop(t('声音已停止。'));
      else if (this.lease && this.format) void this.start();
    });
  }

  update(lease, format, voiceFormat, handoff) {
    format = window.AudioContext ? format : null;
    voiceFormat = format ? voiceFormat : null;
    if (lease === this.lease && format === this.format && voiceFormat === this.voiceFormat && handoff === this.handoff) return;
    if (lease !== this.lease) this.stop();
    this.lease = lease;
    this.format = format;
    this.voiceFormat = voiceFormat;
    this.handoff = handoff;
    this.render();
  }

  renderVoice() {
    const automatic = this.voicePreference === null;
    this.voice.checked = Boolean(this.voiceFormat && (this.voicePreference ?? this.preferVoice));
    this.voice.dataset.mode = automatic ? 'automatic' : 'manual';
    this.voice.parentElement.hidden = !this.voiceFormat;
    this.voice.parentElement.title = automatic && this.voice.checked
      ? t('已根据连接速度启用语音省流。播放前可取消勾选。') : this.voiceDescription;
    this.voice.disabled = this.button.disabled || !this.voiceFormat || Boolean(this.playback);
  }

  render(message = '', retry = false) {
    this.button.disabled = !this.lease || !this.format;
    this.renderVoice();
    this.button.textContent = this.playback ? t('停止声音') : retry ? t('重试声音') : t('播放声音');
    this.button.setAttribute('aria-pressed', String(Boolean(this.playback)));
    this.button.title = message || (this.format ? t('播放远端桌面声音') : t('此会话未启用声音或浏览器不支持播放'));
    this.status.textContent = message;
  }

  stop(message, retry = false) {
    const previous = this.playback;
    this.playback = null;
    if (previous) {
      previous.controller.abort();
      previous.draining?.abort();
      clearTimeout(previous.timer);
      // Drop queued audio before closing the browser context asynchronously.
      previous.output.disconnect();
      this.closeOutput(previous);
    }
    this.render(message, retry);
  }

  closeOutput({context, next}) {
    const close = () => void context.close().catch(() => {});
    if (!next || context.state !== 'running') return close();
    // A browser may pause and reuse its output stream, including the
    // resampler's last samples. Leave the disconnected graph silent
    // for three 20 ms frames without delaying a new playback gesture.
    this.releaseOutput?.();
    const release = () => {
      if (this.releaseOutput !== release) return;
      this.releaseOutput = null;
      clearTimeout(timer);
      close();
    };
    const timer = setTimeout(release, 60);
    this.releaseOutput = release;
  }

  async start() {
    const lease = this.lease;
    const voice = this.voice.checked && this.voiceFormat;
    const playback = {controller: new AbortController(), next: 0, id: crypto.randomUUID()};
    try {
      playback.context = new AudioContext();
      playback.output = playback.context.createGain();
      playback.output.connect(playback.context.destination);
    } catch {
      void playback.context?.close().catch(() => {});
      this.render(t('浏览器无法启动声音，请重试。'), true);
      return;
    }
    this.playback = playback;
    try {
      this.connecting(playback, t('正在连接声音…'));
      await playback.context.resume();
      const response = await this.openStream(playback, lease, voice, false);
      clearTimeout(playback.timer);
      const switched = await this.stream(playback, lease, voice, response);
      if (switched) await this.stream(playback, lease, this.voiceFormat, switched);
      if (this.playback === playback) this.stop(t('远端声音已停止，可手动重试。'), true);
    } catch {
      if (this.playback === playback) this.stop(t('声音暂时不可用，请重试。'), true);
    }
  }

  connecting(playback, message) {
    this.render(message);
    playback.timer = setTimeout(() => {
      if (this.playback === playback) this.stop(t('声音连接超时，请重试。'), true);
    }, 3500);
  }

  async switchToVoice(playback, lease) {
    const stereo = playback.controller;
    if (this.handoff) playback.draining = stereo;
    else stereo.abort();
    playback.controller = new AbortController();
    this.preferVoice = true;
    this.connecting(playback, t('连接变慢，正在切换语音省流…'));
    try {
      return await this.openStream(playback, lease, this.voiceFormat, true);
    } catch {
      if (this.playback === playback) this.stop(t('声音暂时不可用，请重试。'), true);
      return null;
    } finally {
      clearTimeout(playback.timer);
      stereo.abort();
      playback.draining = null;
    }
  }

  async openStream(playback, lease, voice, switching) {
    const replace = this.handoff && switching;
    for (let attempt = 0; this.playback === playback; attempt++) {
      const response = await fetch('/audio', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({lease, profile: voice ? 'voice' : undefined,
          playback: this.handoff ? playback.id : undefined, replace: replace || undefined}),
        signal: playback.controller.signal,
      });
      if (this.playback !== playback) return null;
      if (response.ok) return response;
      const {error} = await response.json();
      if (this.playback !== playback) return null;
      // The aborted stereo request may still be releasing the recorder.
      if (switching && !replace && error === 'audio_busy' && attempt < 2) {
        await new Promise(resolve => setTimeout(resolve, 120));
        continue;
      }
      this.stop(error === 'audio_locked' ?
        t('桌面已锁定，解锁后可开启声音。') : t('声音暂时不可用，请重试。'), true);
      return null;
    }
    return null;
  }

  async stream(playback, lease, voice, response) {
    if (!response || this.playback !== playback) return null;
    if (!response.body || response.headers.get('Content-Type') !== 'application/octet-stream') {
      throw new Error('Invalid audio stream');
    }
    this.render(voice ? t('正在播放远端桌面声音（语音省流）。') : t('正在播放远端桌面声音。'));
    const {rate, channels, frame_samples: samples} = voice || this.format;
    const reader = response.body.getReader();
    const frame = new Uint8Array(samples * channels * 2);
    const monitor = this.voiceFormat && !voice && this.voicePreference === null;
    let windowStarted = performance.now();
    let windowBytes = 0;
    let slowWindows = 0;
    let filled = 0;
    let pendingVoice = null;
    try {
      while (this.playback === playback) {
        const {done, value} = await reader.read();
        if (done || this.playback !== playback) break;
        if (monitor && !pendingVoice) {
          windowBytes += value.byteLength;
          const now = performance.now();
          const elapsed = now - windowStarted;
          if (elapsed >= DELIVERY_WINDOW_MS) {
            const expected = elapsed / 1000 * rate * channels * 2;
            slowWindows = windowBytes < expected * MIN_STEREO_DELIVERY ? slowWindows + 1 : 0;
            if (slowWindows >= 2) pendingVoice = this.switchToVoice(playback, lease);
            windowStarted = now;
            windowBytes = 0;
          }
        }
        for (let offset = 0; offset < value.length;) {
          const bytes = Math.min(frame.length - filled, value.length - offset);
          frame.set(value.subarray(offset, offset + bytes), filled);
          offset += bytes;
          filled += bytes;
          if (filled === frame.length) {
            this.playFrame(playback, frame, rate, channels, samples);
            filled = 0;
          }
        }
      }
    } catch (error) {
      // A ready replacement can cancel the reader of the retiring stream.
      if (!pendingVoice) throw error;
    } finally {
      reader.releaseLock();
    }
    return pendingVoice;
  }

  playFrame(playback, frame, rate, channels, samples) {
    const {context, output} = playback;
    if (context.state !== 'running') return;
    const now = context.currentTime;
    if (playback.next < now) playback.next = now + START_DELAY;
    if (playback.next + samples / rate > now + MAX_SCHEDULED) return;
    const audio = context.createBuffer(channels, samples, rate);
    const input = new DataView(frame.buffer);
    for (let channel = 0; channel < channels; channel++) {
      const data = audio.getChannelData(channel);
      for (let i = 0; i < samples; i++) {
        data[i] = input.getInt16((i * channels + channel) * 2, true) / 32768;
      }
    }
    const source = context.createBufferSource();
    source.buffer = audio;
    source.connect(output);
    source.onended = () => source.disconnect();
    source.start(playback.next);
    playback.next += samples / rate;
  }
}
