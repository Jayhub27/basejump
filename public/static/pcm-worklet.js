// Captures mono PCM in 20 ms chunks at the AudioContext sample rate (16 kHz in Skydive Linux).
// Posts transferable Int16 chunks + RMS so the main thread can run low-latency VAD and build a WAV.
class PcmCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.buf = new Int16Array(320);
    this.n = 0;
    this.sum = 0;
  }
  process(inputs) {
    const input = inputs[0];
    const ch = input && input[0];
    if (!ch) return true;
    for (let i = 0; i < ch.length; i++) {
      let v = ch[i];
      if (v > 1) v = 1; else if (v < -1) v = -1;
      this.buf[this.n] = v < 0 ? v * 0x8000 : v * 0x7fff;
      this.sum += v * v;
      this.n++;
      if (this.n === 320) {
        const ab = this.buf.buffer;
        this.port.postMessage({ pcm: ab, rms: Math.sqrt(this.sum / 320), sr: sampleRate }, [ab]);
        this.buf = new Int16Array(320);
        this.n = 0;
        this.sum = 0;
      }
    }
    return true;
  }
}
registerProcessor('pcm-capture', PcmCapture);
