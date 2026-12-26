// Canvas drawing for the waveforms, and the made-up shapes on the first screen.

const colour = (name) => getComputedStyle(document.documentElement).getPropertyValue(`--${name}`).trim();

/**
 * Draw mirrored peaks (numbers 0..1) across the whole canvas.
 * `color` and `before` are CSS variable names; the part left of `split` (0..1)
 * is painted in `before`.
 */
export function drawWave(canvas, peaks, { color, before, split = 0, scale = 1 }) {
  const box = canvas.getBoundingClientRect();
  if (!box.width || !box.height) return;
  const dpr = window.devicePixelRatio || 1;
  const width = Math.round(box.width * dpr);
  const height = Math.round(box.height * dpr);
  canvas.width = width;
  canvas.height = height;
  const context = canvas.getContext("2d");
  const middle = height / 2;
  const rest = colour(color);
  const first = before ? colour(before) : rest;
  for (let x = 0; x < width; x++) {
    const from = Math.floor((x / width) * peaks.length);
    const to = Math.max(from + 1, Math.floor(((x + 1) / width) * peaks.length));
    let loudest = 0;
    for (let i = from; i < to; i++) loudest = Math.max(loudest, peaks[i] || 0);
    const half = Math.max(dpr * 0.5, Math.min(1, loudest * scale) * middle * 0.92);
    context.fillStyle = x / width < split ? first : rest;
    context.fillRect(x, middle - half, 1, half * 2);
  }
}

// -- decorative waveforms for the empty screen ---------------------------------

// Where each section ends, then loudness for vocals, drums, bass and other.
const SONG = [
  [0.11, 0.0, 0.55, 0.0, 0.3],
  [0.28, 0.66, 0.72, 0.62, 0.42],
  [0.36, 0.5, 0.5, 0.18, 0.66],
  [0.53, 0.4, 0.96, 0.92, 0.8],
  [0.63, 0.8, 0.05, 0.0, 0.56],
  [0.74, 0.7, 0.76, 0.66, 0.46],
  [0.9, 0.46, 0.98, 0.94, 0.82],
  [1.01, 0.0, 0.5, 0.26, 0.24],
];

function random(seed) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = Math.imul(a ^ (a >>> 15), a | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function demoStem(stem) {
  const rnd = random(680 + stem * 13);
  let phraseLeft = 0;
  let singing = false;
  let wobble = 0.5;
  return Array.from({ length: 2400 }, (_, i) => {
    const t = i / 2400;
    const section = SONG.findIndex((row) => t < row[0]);
    const level = SONG[section][stem + 1];
    wobble = Math.min(1, Math.max(0, wobble + (rnd() - 0.5) * 0.14));
    let value;
    if (stem === 0) {
      if (--phraseLeft <= 0) {
        singing = !singing;
        phraseLeft = singing ? 30 + rnd() * 75 : 10 + rnd() * 40;
      }
      value = singing ? level * (0.35 + 0.45 * wobble + 0.28 * rnd()) : level * 0.04;
    } else if (stem === 1) {
      const hit = (i % 11) / 11 < 0.28 ? 1 : 0.38 + 0.22 * rnd();
      value = level * hit * (i % 300 > 286 ? 0.35 : 1) * (0.86 + 0.14 * rnd());
    } else if (stem === 2) {
      value = level * (i % 22 < 17 ? 1 : 0.55) * (0.7 + 0.18 * wobble + 0.1 * rnd());
    } else {
      value = level * (0.45 + 0.5 * wobble + 0.18 * rnd());
    }
    return Math.min(1, Math.max(0.012, value));
  });
}

let demo = null;

export function demoPeaks(name) {
  if (!demo) {
    const stems = [0, 1, 2, 3].map(demoStem);
    const mix = stems[0].map((v, i) =>
      Math.min(1, 0.12 + 0.3 * v + 0.38 * stems[1][i] + 0.22 * stems[2][i] + 0.18 * stems[3][i]));
    demo = { vocals: stems[0], drums: stems[1], bass: stems[2], other: stems[3], mix };
  }
  return demo[name];
}
