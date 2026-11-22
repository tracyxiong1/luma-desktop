class MicrophoneProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    this.frameSamples = options.processorOptions.frameSamples;
    this.offset = 0;
    this.writable = true;
    this.allocate();
    this.port.onmessage = () => { this.writable = true; };
  }

  allocate() {
    this.frame = new DataView(new ArrayBuffer(this.frameSamples * 2));
  }

  process(inputs) {
    const input = inputs[0][0];
    if (!input) return true;
    for (const value of input) {
      const sample = Math.max(-1, Math.min(1, value));
      this.frame.setInt16(this.offset * 2, sample * (sample < 0 ? 32768 : 32767), true);
      if (++this.offset !== this.frameSamples) continue;
      this.offset = 0;
      // Hold at most one frame between the audio thread and the page.
      if (this.writable) {
        this.writable = false;
        this.port.postMessage(this.frame.buffer, [this.frame.buffer]);
        this.allocate();
      }
    }
    return true;
  }
}

registerProcessor('luma-microphone', MicrophoneProcessor);
