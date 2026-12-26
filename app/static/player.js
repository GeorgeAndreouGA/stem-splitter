// Plays the four stem previews together. They are decoded into memory and started
// on the same clock, so they stay sample-aligned and mute and solo are instant.

export class Player {
  context = null;
  buffers = null;
  key = null; // which set of stems is loaded or loading
  duration = 0;
  playing = false;
  #offset = 0;
  #startedAt = 0;
  #sources = [];
  #gains = {};
  #levels = {};
  #loading = null;

  /** Call from a tap or click: browsers only allow audio to start from one. */
  unlock() {
    if (!this.context) {
      this.context = new AudioContext();
      // Without this an iPhone with its ring switch off plays nothing.
      if (navigator.audioSession) navigator.audioSession.type = "playback";
    }
    return this.context.resume();
  }

  get position() {
    if (!this.playing) return this.#offset;
    const elapsed = Math.max(0, this.context.currentTime - this.#startedAt);
    return Math.min(this.duration, this.#offset + elapsed);
  }

  get loading() {
    return this.#loading !== null;
  }

  /** Fetch and decode `stems` ([{name, url}]). Resolves false if overtaken. */
  async load(key, stems, seconds) {
    this.unload();
    const request = new AbortController();
    this.#loading = request;
    this.key = key;
    // Long tracks are decoded at a lower rate so phones don't run out of memory.
    const rate = seconds > 600 ? 22050 : seconds > 360 ? 32000 : 44100;
    try {
      const files = await Promise.all(stems.map(async ({ name, url }) => {
        const response = await fetch(url, { signal: request.signal });
        if (!response.ok) throw new Error(`Couldn't load ${name} (${response.status})`);
        return [name, await response.arrayBuffer()];
      }));
      const buffers = {};
      for (const [name, data] of files) { // one at a time keeps peak memory down
        if (request.signal.aborted) return false;
        buffers[name] = await new OfflineAudioContext(2, 1, rate).decodeAudioData(data);
      }
      if (request.signal.aborted) return false;
      this.buffers = buffers;
      this.duration = Math.max(...Object.values(buffers).map((b) => b.duration));
      return true;
    } catch (error) {
      if (request.signal.aborted) return false;
      this.key = null;
      throw error;
    } finally {
      if (this.#loading === request) this.#loading = null;
    }
  }

  play() {
    if (!this.buffers) return;
    this.#stop();
    if (this.#offset >= this.duration - 0.05) this.#offset = 0;
    const when = this.context.currentTime + 0.05;
    for (const [name, buffer] of Object.entries(this.buffers)) {
      const source = this.context.createBufferSource();
      const gain = this.context.createGain();
      source.buffer = buffer;
      gain.gain.value = this.#levels[name] ?? 1;
      source.connect(gain).connect(this.context.destination);
      source.start(when, Math.min(this.#offset, buffer.duration));
      this.#sources.push(source);
      this.#gains[name] = gain;
    }
    this.#startedAt = when;
    this.playing = true;
  }

  pause() {
    this.#offset = this.position;
    this.#stop();
  }

  seek(seconds) {
    const resume = this.playing;
    if (resume) this.#stop();
    this.#offset = Math.max(0, seconds);
    if (resume) this.play();
  }

  setAudible(name, audible) {
    this.#levels[name] = audible ? 1 : 0;
    const gain = this.#gains[name];
    if (gain) gain.gain.setTargetAtTime(this.#levels[name], this.context.currentTime, 0.012);
  }

  /** Forget the audio but keep the position, for when the stems are replaced. */
  unload() {
    this.pause();
    this.#loading?.abort();
    this.#loading = null;
    this.buffers = null;
    this.key = null;
    this.duration = 0;
  }

  reset() {
    this.unload();
    this.#offset = 0;
  }

  #stop() {
    for (const source of this.#sources) {
      source.stop();
      source.disconnect();
    }
    this.#sources = [];
    this.#gains = {};
    this.playing = false;
  }
}
