// AudioWorklet receives 48 kHz float PCM and sends fixed 20 ms int16 chunks.
class MicrophonePcm extends AudioWorkletProcessor {
  #buffer = new Int16Array(960);
  #offset = 0;

  process(inputs) {
    for (const sample of inputs[0]?.[0] || []) {
      this.#buffer[this.#offset++] = Math.max(-32768, Math.min(32767, Math.round(sample * 32768)));
      if (this.#offset === this.#buffer.length) {
        this.port.postMessage(this.#buffer.buffer, [this.#buffer.buffer]);
        this.#buffer = new Int16Array(960);
        this.#offset = 0;
      }
    }
    return true;
  }
}
registerProcessor('microphone-pcm', MicrophonePcm);
