// Microphone capture for dictation: hands each block of samples to the page, which downsamples it to 16 kHz.
// The same capture processor as the author's earlier streaming dictation hook.
class DictationCaptureProcessor extends AudioWorkletProcessor {
  process(inputs) {
    const ch = inputs[0]?.[0];
    if (ch) this.port.postMessage(ch.slice(0));
    return true;
  }
}

registerProcessor("dictation-capture", DictationCaptureProcessor);
