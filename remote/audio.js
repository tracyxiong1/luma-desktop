const START_DELAY = 0.06;
const MAX_SCHEDULED = 0.18;
const DELIVERY_SAMPLE_SECONDS = 0.2;
const MIN_STEREO_DELIVERY = 0.9;
const STEREO_CREDIT_SECONDS = 0.04;
const STEREO_DEFICIT_SECONDS = 0.34;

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
    this.playback = null;
    this.render();
    voice.addEventListener('change', () => {
      this.voicePreference = voice.checked;
      this.renderVoice();
    });
    button.addEventListener('click', () => {
      if (this.playback) this.stop('声音已停止。');
      else if (this.lease && this.format) void this.start();
    });
  }

  update(lease, format, voiceFormat) {
    format = window.AudioContext ? format : null;
    voiceFormat = format ? voiceFormat : null;
    if (lease === this.lease && format === this.format && voiceFormat === this.voiceFormat) return;
    if (lease !== this.lease) this.stop();
    this.lease = lease;
    this.format = format;
    this.voiceFormat = voiceFormat;
    this.render();
  }

  renderVoice() {
    const automatic = this.voicePreference === null;
    this.voice.checked = Boolean(this.voiceFormat && (this.voicePreference ?? this.preferVoice));
    this.voice.dataset.mode = automatic ? 'automatic' : 'manual';
    this.voice.parentElement.hidden = !this.voiceFormat;
    this.voice.parentElement.title = automatic && this.voice.checked
      ? '已根据连接速度启用语音省流。播放前可取消勾选。' : this.voiceDescription;
    this.voice.disabled = this.button.disabled || !this.voiceFormat || Boolean(this.playback);
  }

  render(message = '', retry = false) {
    this.button.disabled = !this.lease || !this.format;
    this.renderVoice();
    this.button.textContent = this.playback ? '停止声音' : retry ? '重试声音' : '播放声音';
    this.button.setAttribute('aria-pressed', String(Boolean(this.playback)));
    this.button.title = message || (this.format ? '播放远端桌面声音' : '此会话未启用声音或浏览器不支持播放');
    this.status.textContent = message;
  }

  stop(message, retry = false) {
    const previous = this.playback;
    this.playback = null;
    if (previous) {
      previous.controller.abort();
      clearTimeout(previous.timer);
      // Drop queued audio before closing the browser context asynchronously.
      previous.output.disconnect();
      void previous.context.close().catch(() => {});
    }
    this.render(message, retry);
  }

  async start() {
    const lease = this.lease;
    let voice = this.voice.checked && this.voiceFormat;
    const playback = {controller: new AbortController(), next: 0};
    try {
      playback.context = new AudioContext();
      playback.output = playback.context.createGain();
      playback.output.connect(playback.context.destination);
    } catch {
      void playback.context?.close().catch(() => {});
      this.render('浏览器无法启动声音，请重试。', true);
      return;
    }
    this.playback = playback;
    try {
      let switching = false;
      while (this.playback === playback) {
        this.render(switching ? '连接变慢，正在切换语音省流…' : '正在连接声音…');
        playback.timer = setTimeout(() => {
          if (this.playback === playback) this.stop('声音连接超时，请重试。', true);
        }, 3500);
        if (!switching) await playback.context.resume();
        if (this.playback !== playback) return;
        const switchToVoice = await this.stream(playback, lease, voice, switching);
        if (!switchToVoice || this.playback !== playback) return;

        playback.controller.abort();
        playback.controller = new AbortController();
        this.preferVoice = true;
        voice = this.voiceFormat;
        switching = true;
      }
    } catch {
      if (this.playback === playback) this.stop('声音暂时不可用，请重试。', true);
    }
  }

  async openStream(playback, lease, voice, switching) {
    for (let attempt = 0; this.playback === playback; attempt++) {
      const response = await fetch('/audio', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({lease, profile: voice ? 'voice' : undefined}), signal: playback.controller.signal,
      });
      if (this.playback !== playback) return null;
      if (response.ok) return response;
      const {error} = await response.json();
      if (this.playback !== playback) return null;
      // The aborted stereo request may still be releasing the recorder.
      if (switching && error === 'audio_busy' && attempt < 2) {
        await new Promise(resolve => setTimeout(resolve, 120));
        continue;
      }
      this.stop(error === 'audio_locked' ?
        '桌面已锁定，解锁后可开启声音。' : '声音暂时不可用，请重试。', true);
      return null;
    }
    return null;
  }

  async stream(playback, lease, voice, switching) {
    const response = await this.openStream(playback, lease, voice, switching);
    clearTimeout(playback.timer);
    if (!response || this.playback !== playback) return false;
    if (!response.body || response.headers.get('Content-Type') !== 'application/octet-stream') {
      throw new Error('Invalid audio stream');
    }
    this.render(voice ? '正在播放远端桌面声音（语音省流）。' : '正在播放远端桌面声音。');
    const {rate, channels, frame_samples: samples} = voice || this.format;
    const reader = response.body.getReader();
    const frame = new Uint8Array(samples * channels * 2);
    const monitor = this.voiceFormat && !voice && this.voicePreference === null;
    let windowStarted = playback.context.currentTime;
    let windowBytes = 0;
    let stereoBalance = 0;
    let filled = 0;
    try {
      while (this.playback === playback) {
        const {done, value} = await reader.read();
        if (done || this.playback !== playback) break;
        if (monitor) {
          windowBytes += value.byteLength;
          const now = playback.context.currentTime;
          const elapsed = now - windowStarted;
          if (elapsed >= DELIVERY_SAMPLE_SECONDS) {
            // Account for bursts in media seconds and bound the credit a fast
            // link can accumulate before conditions change.
            const delivered = windowBytes / (rate * channels * 2);
            stereoBalance = Math.min(STEREO_CREDIT_SECONDS,
              stereoBalance + delivered - elapsed * MIN_STEREO_DELIVERY);
            if (stereoBalance <= -STEREO_DEFICIT_SECONDS) return true;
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
    } finally {
      reader.releaseLock();
    }
    if (this.playback === playback) this.stop('远端声音已停止，可手动重试。', true);
    return false;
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
