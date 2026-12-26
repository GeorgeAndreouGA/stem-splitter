// The Stem Splitter page. Every address is relative, so it works under any
// BASE_PATH, and text from files is only ever written with textContent.

import { Player } from "./player.js";
import { demoPeaks, drawWave } from "./waveform.js";

const STEMS = ["vocals", "drums", "bass", "other"];
const NAMES = { vocals: "Vocals", drums: "Drums", bass: "Bass", other: "Other" };
const HEADERS = { "X-Requested-With": "stem-splitter" };
const APP_TITLE = "Stem Splitter";
const VIDEO = /\.(mp4|m4v|mov|mkv|webm|avi)$/i;

// The server holds tracks only for as long as the page that added them. The
// page's id lives in memory alone, so a refresh starts again with nothing.
const newVisit = () => Array.from(crypto.getRandomValues(new Uint8Array(16)),
  (byte) => byte.toString(16).padStart(2, "0")).join("");
let visit = newVisit();

const $ = (id) => document.getElementById(id);
const narrow = matchMedia("(max-width: 760px)");
const darkDevice = matchMedia("(prefers-color-scheme: dark)");
const lanes = [...document.querySelectorAll(".lane")];
const player = new Player();

const state = {
  config: null,
  signedIn: false,
  authRequired: false,
  loaded: false, // the first track list has arrived
  jobs: [], // newest first
  selected: null, // job id
  follow: false, // show the next upload once it arrives
  uploads: [], // {key, file, name, status: waiting|sending|failed, progress, error, final, xhr}
  muted: new Set(),
  solo: new Set(),
  format: stored("format", "wav"),
  confirming: null, // id of the job asking "Delete this track?"
  cancelling: new Set(),
  taken: new Set(), // stems that have been downloaded, so leaving loses nothing
  peaks: new Map(), // job id -> {of, data, loading}
  offline: false,
  workerDown: false,
  message: null, // {text, error}
};

function stored(key, fallback) {
  try {
    return localStorage.getItem(key) || fallback;
  } catch {
    return fallback;
  }
}

function store(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // Private windows may refuse; the choice just isn't remembered.
  }
}

// -- wording -----------------------------------------------------------------

const clock = (seconds) =>
  `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, "0")}`;
const percent = (fraction) => `${Math.round(fraction * 100)}%`;
const capital = (text) => text.charAt(0).toUpperCase() + text.slice(1);
const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;

function remaining(seconds) {
  if (seconds === null || seconds === undefined) return "";
  if (seconds < 60) return `about ${Math.max(5, Math.round(seconds / 5) * 5)} sec left`;
  return `about ${Math.round(seconds / 60)} min left`;
}

function keyName(key) {
  const minor = key.endsWith("m");
  const tonic = minor ? key.slice(0, -1) : key;
  const accidental = { b: "♭", "#": "♯" }[tonic.charAt(1)] ?? "";
  return `${tonic.charAt(0)}${accidental} ${minor ? "minor" : "major"}`;
}

/** "Artist - Title" as two parts, for display. */
function titleParts(title) {
  const cut = title.indexOf(" - ");
  return cut > 0
    ? { artist: title.slice(0, cut), name: title.slice(cut + 3) }
    : { artist: "", name: title };
}

const withoutExtension = (name) => name.replace(/\.[^.]*$/, "") || name;
const fileSafe = (title) => title.replace(/[/\\:*?"<>|]/g, "_").replace(/^[ .]+|[ .]+$/g, "");

function setText(element, text) {
  if (element.textContent !== text) element.textContent = text;
}

// -- talking to the server ---------------------------------------------------

class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

async function api(path, options = {}) {
  let response;
  try {
    const headers = { ...HEADERS, "X-Visit": visit, ...options.headers };
    response = await fetch(path, { ...options, headers });
  } catch {
    throw new ApiError("Can't reach the server.", 0);
  }
  if (response.status === 401 && path !== "api/login") showSignIn();
  if (response.status === 204) return null;
  const body = await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiError(body?.error ?? `The request failed (${response.status}).`, response.status);
  }
  return body;
}

/** A request that changes something, then a fresh look at the list. */
async function change(path, method = "POST") {
  try {
    await api(path, { method });
  } catch (error) {
    if (error.status !== 401) say(error.message, true);
  }
  await poll();
}

let pollTimer = 0;
let pollTicket = 0;
let healthCheckedAt = 0;

async function poll() {
  clearTimeout(pollTimer);
  if (!state.signedIn) return;
  const ticket = ++pollTicket;
  let delay = 6000;
  try {
    const { jobs } = await api("api/jobs");
    if (ticket !== pollTicket) return;
    const listed = new Set(jobs.map((job) => job.id));
    if (state.jobs.some((job) => !listed.has(job.id))) {
      say("Tracks were wiped from the server while this page was away. Add them again.", true, 60000);
    }
    state.jobs = jobs.reverse();
    state.offline = false;
    for (const id of state.cancelling) {
      const job = state.jobs.find((j) => j.id === id);
      if (!job || !running(job)) state.cancelling.delete(id);
    }
    if (state.jobs.some(running)) {
      delay = 1500;
      await checkWorker();
    } else {
      state.workerDown = false;
    }
    state.loaded = true;
    render();
  } catch (error) {
    if (error.status === 401) return;
    state.offline = true;
    delay = 4000;
    renderNotice();
  }
  if (ticket === pollTicket && state.signedIn) {
    pollTimer = setTimeout(poll, document.hidden ? Math.max(delay, 15000) : delay);
  }
}

async function checkWorker() {
  if (Date.now() - healthCheckedAt < 10000) return;
  healthCheckedAt = Date.now();
  const health = await api("api/health");
  state.workerDown = health.worker !== "ok";
}

// -- selection and mix -------------------------------------------------------

const running = (job) => job.status === "queued" || job.status === "processing";
const current = () => state.jobs.find((job) => job.id === state.selected);
const stemKey = (job) => `${job.id}:${job.quality}`;
const audible = (stem) => (state.solo.size ? state.solo.has(stem) : !state.muted.has(stem));

function select(id) {
  if (id === state.selected) return;
  player.reset();
  state.selected = id;
  state.muted.clear();
  state.solo.clear();
  applyLevels();
}

function mixName() {
  const on = STEMS.filter(audible).join();
  if (on === STEMS.join()) return "all";
  if (on === "vocals") return "acapella";
  if (on === "drums,bass,other") return "instrumental";
  return on ? "custom" : "none";
}

function setMix(mix) {
  state.solo.clear();
  state.muted.clear();
  if (mix === "acapella") for (const stem of ["drums", "bass", "other"]) state.muted.add(stem);
  if (mix === "instrumental") state.muted.add("vocals");
}

function applyLevels() {
  for (const stem of STEMS) player.setAudible(stem, audible(stem));
}

function placeInLine(job) {
  if (job.waiting_for_space) return "Waiting for room. Delete tracks you've already downloaded";
  return job.queue_position > 1 ? `Number ${job.queue_position} in line` : "Next in line";
}

// -- drawing the page --------------------------------------------------------

function render() {
  if (!state.signedIn || !state.loaded) return;
  if (!current()) {
    const next = state.jobs.find((job) => job.stems.length) ?? state.jobs[0];
    select(next?.id ?? null);
  }
  const empty = !state.jobs.length && !state.uploads.length;
  document.body.classList.toggle("first-run", empty);
  $("add").hidden = empty;
  $("empty").hidden = !empty;
  $("library").hidden = empty;
  renderHeader();
  renderNotice();
  renderRows();
  renderDeck();
  if (empty) drawDemo();
}

function renderHeader() {
  const active = state.jobs.find((job) => job.status === "processing");
  const waiting = state.jobs.filter((job) => job.status === "queued").length;
  let text = waiting ? `${waiting} waiting` : "";
  if (active) {
    text = `${active.stems.length ? "Improving" : "Splitting"} 1 track`;
    if (waiting) text += `, ${waiting} waiting`;
  }
  setText($("machine"), text);
  document.title = active ? `${percent(active.progress)} ${APP_TITLE}` : APP_TITLE;

  setText($("library-count"), plural(state.jobs.length, "track"));
  $("improve-all").hidden = !state.jobs.some((job) => job.can_improve);
  $("signout").hidden = !state.authRequired;
}

let messageTimer = 0;

function say(text, error = false, milliseconds = 8000) {
  state.message = { text, error };
  clearTimeout(messageTimer);
  messageTimer = setTimeout(() => {
    state.message = null;
    renderNotice();
  }, milliseconds);
  renderNotice();
}

function renderNotice() {
  let notice = state.message;
  if (state.workerDown) {
    notice = { text: "The splitter isn't running, so tracks are waiting. Check the worker.", error: true };
  }
  if (state.offline) notice = { text: "Can't reach the server. Retrying.", error: true };
  $("notice").hidden = !notice;
  if (!notice) return;
  setText($("notice"), notice.text);
  $("notice").classList.toggle("error", notice.error);
}

function fact(id, value, extra) {
  const element = $(id);
  element.hidden = !value;
  if (!value) return;
  setText(element.querySelector("b"), String(value));
  if (extra !== undefined) setText(element.querySelector("span"), extra);
}

function renderDeck() {
  const job = current();
  const upload = job ? null : state.uploads.find((u) => u.status !== "failed");
  const ready = Boolean(job?.stems.length);
  $("deck").hidden = !job && !upload;
  document.body.classList.toggle("has-dock", ready);
  if (!job && !upload) return;

  const { artist, name } = titleParts(job ? job.title : withoutExtension(upload.name));
  setText($("d-title"), name);
  setText($("d-artist"), artist);
  $("d-artist").hidden = !artist;
  fact("f-bpm", job?.bpm);
  fact("f-key", job?.camelot, job?.key ? keyName(job.key) : "");
  fact("f-len", job?.duration ? clock(job.duration) : null);

  for (const id of ["downloads", "transport", "presets"]) $(id).hidden = !ready;
  $("progress").hidden = ready;
  $("lanes").classList.toggle("pending", !ready);
  if (ready) {
    // An "improve" has finished: swap the audio, carrying on where we were.
    if (player.key && player.key !== stemKey(job)) {
      const resume = player.playing;
      player.unload();
      if (resume) togglePlay();
    }
    renderQuality(job);
    renderMix(job);
    renderPlayButton();
  } else {
    $("quality").hidden = true;
    renderProgress(job, upload);
  }
  if (job) wantPeaks(job);
  redraw();
}

function renderQuality(job) {
  let view = null;
  if (running(job) && job.requested === "best") {
    const action = state.cancelling.has(job.id) ? "Cancelling…" : "Cancel";
    if (job.status === "processing") {
      const left = remaining(job.eta_seconds);
      view = {
        lead: `Improving quality, ${percent(job.progress)}.`,
        text: `${left ? `${capital(left)}. ` : ""}These stems work meanwhile.`,
        meter: job.progress, action, run: "cancel",
      };
    } else {
      view = { lead: "Waiting to improve.", text: `${placeInLine(job)}.`, action, run: "cancel" };
    }
  } else if (job.status === "failed") {
    view = {
      lead: "Improving didn't work.", text: job.error,
      action: job.can_retry ? "Try again" : "", run: "retry",
    };
  } else if (job.quality === "quick") {
    view = {
      lead: "Quick split.", text: "Some vocal may bleed into the other stems.",
      hint: job.can_improve ? "Takes several minutes" : "",
      action: job.can_improve ? "Improve quality" : "", run: "improve",
    };
  }
  $("quality").hidden = !view;
  if (!view) return;
  setText($("q-lead"), view.lead);
  setText($("q-text"), view.text);
  setText($("q-hint"), view.hint ?? "");
  $("q-hint").hidden = !view.hint;
  $("q-meter").hidden = view.meter === undefined;
  if (view.meter !== undefined) $("q-meter").value = view.meter;
  const button = $("q-action");
  setText(button, view.action);
  button.hidden = !view.action;
  button.disabled = view.action === "Cancelling…";
  button.dataset.run = view.run;
}

function renderMix(job) {
  const url = `api/jobs/${job.id}`;
  for (const lane of lanes) {
    const stem = lane.dataset.stem;
    lane.classList.toggle("off", !audible(stem));
    lane.querySelector("[data-mute]").setAttribute("aria-pressed", state.muted.has(stem));
    lane.querySelector("[data-solo]").setAttribute("aria-pressed", state.solo.has(stem));
    lane.querySelector(".save").setAttribute("href", `${url}/download?stems=${stem}&format=${state.format}`);
  }
  const mix = mixName();
  for (const button of document.querySelectorAll("[data-mix]")) {
    button.setAttribute("aria-pressed", button.dataset.mix === mix);
  }
  for (const button of document.querySelectorAll("[data-format]")) {
    button.setAttribute("aria-pressed", button.dataset.format === state.format);
  }

  const on = STEMS.filter(audible);
  const [label, path, suffix] = {
    all: ["Download all as ZIP", "zip?", "Vocals"],
    acapella: ["Download acapella", "download?stems=vocals&", "Vocals"],
    // The server's instrumental is the original minus the vocals.
    instrumental: ["Download instrumental", "download?stems=instrumental&", "Instrumental"],
    custom: ["Download this mix", `download?stems=${on.join()}&`, on.map((s) => NAMES[s]).join(" + ")],
    none: ["Nothing selected", null, ""],
  }[mix];
  const link = $("dl-main");
  setText(link.querySelector("span"), label);
  if (path) link.setAttribute("href", `${url}/${path}format=${state.format}`);
  else link.removeAttribute("href");
  link.setAttribute("aria-disabled", !path);
  const lead = mix === "all" ? "Files are named like" : "Saved as";
  setText($("dl-name"), path ? `${lead} ${fileSafe(job.title)} (${suffix}).${state.format}` : "");
}

function renderProgress(job, upload) {
  let big;
  let text;
  let note = "Keep this page open: closing or refreshing it wipes the track. Locking your screen is fine.";
  let cancel = "Cancel";
  let retry = false;
  if (upload) {
    big = percent(upload.progress);
    text = upload.status === "waiting" ? "Waiting to upload" : "Uploading";
    note = "Keep this page open until the upload finishes.";
  } else if (job.status === "failed") {
    big = "Couldn't split";
    text = job.error ?? "";
    note = "";
    retry = job.can_retry;
    cancel = "Delete";
  } else if (job.status === "queued") {
    big = "Waiting";
    text = placeInLine(job);
  } else {
    const left = remaining(job.eta_seconds);
    big = percent(job.progress);
    text = { splitting: "Splitting", saving: "Saving the stems" }[job.stage] ?? "Reading the file";
    if (job.stage === "splitting" && left) text += `, ${left}`;
  }
  setText($("p-big"), big);
  setText($("p-text"), text);
  setText($("p-note"), note);
  setText($("p-cancel"), cancel);
  $("p-retry").hidden = !retry;
  $("source").hidden = !job || job.status === "failed";
}

// -- waveforms and playhead --------------------------------------------------

function wantPeaks(job) {
  // The track's own waveform exists once it has been decoded, the stems' once split.
  if (!job.stems.length && !job.duration) return;
  const of = job.stems.length ? job.quality : "input";
  const entry = state.peaks.get(job.id);
  if (entry?.of === of || entry?.loading) return;
  state.peaks.set(job.id, { ...entry, loading: true });
  api(`api/jobs/${job.id}/peaks`).then(
    (data) => {
      // Before the split has finished the server only has the input.
      state.peaks.set(job.id, { of: data.vocals ? of : "input", data });
      redraw();
    },
    () => state.peaks.set(job.id, { ...entry, loading: false }),
  );
}

let drawn = "";

function redraw(force = false) {
  const job = current();
  if ($("deck").hidden) return;
  const entry = job && state.peaks.get(job.id);
  const data = entry?.data;
  const ready = Boolean(job?.stems.length);
  const size = ready ? $("lanes") : $("source");
  const key = [
    job?.id, entry?.of, ready, STEMS.filter(audible), ready ? "" : job?.progress,
    size.clientWidth, size.clientHeight,
  ].join("|");
  if (force || key !== drawn) {
    drawn = key;
    const scale = data ? 0.98 / Math.max(0.05, ...data.input) : 1;
    if (ready) {
      for (const lane of lanes) {
        const stem = lane.dataset.stem;
        drawWave(lane.querySelector("canvas"), data?.[stem] ?? [],
          { color: audible(stem) ? stem : "idle", scale });
      }
      drawScrub();
    } else {
      drawWave($("source").querySelector("canvas"), data?.input ?? [],
        { color: "idle", before: "ink", split: job?.progress ?? 0, scale });
    }
  }
  movePlayhead();
}

function trackLength() {
  return player.duration || current()?.duration || 0;
}

function drawScrub() {
  if (!narrow.matches) return;
  const input = state.peaks.get(state.selected)?.data?.input ?? [];
  drawWave($("scrub").querySelector("canvas"), input, {
    color: "idle", before: "ink", split: trackLength() ? player.position / trackLength() : 0,
    scale: 0.98 / Math.max(0.05, ...input),
  });
}

function movePlayhead() {
  const job = current();
  const length = trackLength();
  if (job?.stems.length) {
    const left = `${length ? (player.position / length) * 100 : 0}%`;
    for (const head of document.querySelectorAll("#lanes .head, #scrub .head")) {
      head.style.left = left;
    }
    setText($("time"), clock(player.position));
    setText($("time-total"), player.loading ? "Loading…" : `of ${clock(length)}`);
  } else {
    const head = $("source").querySelector(".head");
    head.hidden = !job?.progress || job.status !== "processing";
    head.style.left = `${(job?.progress ?? 0) * 100}%`;
  }
}

function drawDemo() {
  for (const canvas of document.querySelectorAll("canvas[data-demo]")) {
    const name = canvas.dataset.demo;
    drawWave(canvas, demoPeaks(name), { color: name === "mix" ? "ink-2" : name });
  }
}

// -- playback ----------------------------------------------------------------

let frame = 0;
let scrubDrawnAt = 0;

function renderPlayButton() {
  const button = $("play");
  button.classList.toggle("on", player.playing);
  button.classList.toggle("loading", player.loading);
  button.setAttribute("aria-label",
    player.loading ? "Loading audio" : player.playing ? "Pause" : "Play");
}

function tick(now) {
  if (!player.playing) return;
  if (player.position >= player.duration - 0.01) {
    player.pause();
    player.seek(0);
    renderPlayButton();
    movePlayhead();
    drawScrub();
    return;
  }
  movePlayhead();
  if (now - scrubDrawnAt > 120) {
    scrubDrawnAt = now;
    drawScrub();
  }
  frame = requestAnimationFrame(tick);
}

async function togglePlay() {
  const job = current();
  if (!job?.stems.length || player.loading) return;
  if (player.playing) {
    player.pause();
    renderPlayButton();
    movePlayhead();
    return;
  }
  player.unlock();
  if (player.key !== stemKey(job)) {
    const stems = STEMS.map((name) => ({
      name, url: job.stems.find((stem) => stem.name === name).preview,
    }));
    const loading = player.load(stemKey(job), stems, job.duration);
    renderPlayButton();
    movePlayhead();
    try {
      if (!(await loading)) return;
    } catch {
      say("Couldn't load the audio. Check the connection and press play again.", true);
      renderPlayButton();
      movePlayhead();
      return;
    }
    applyLevels();
  }
  player.play();
  renderPlayButton();
  movePlayhead();
  cancelAnimationFrame(frame);
  frame = requestAnimationFrame(tick);
}

function seek(seconds) {
  const job = current();
  if (!job?.stems.length) return;
  player.seek(Math.min(Math.max(0, seconds), trackLength()));
  movePlayhead();
  drawScrub();
}

/** Click or drag along a waveform to move through the track. */
function seekable(element) {
  let from = null;
  const go = (event) => {
    const box = element.getBoundingClientRect();
    seek(((event.clientX - box.left) / box.width) * trackLength());
  };
  element.addEventListener("pointerdown", (event) => {
    from = event.clientX;
    element.setPointerCapture(event.pointerId);
  });
  element.addEventListener("pointermove", (event) => {
    if (from !== null && Math.abs(event.clientX - from) > 6) go(event);
  });
  element.addEventListener("pointerup", (event) => {
    if (from !== null) go(event);
    from = null;
  });
  element.addEventListener("pointercancel", () => {
    from = null;
  });
}

// -- the track list ----------------------------------------------------------

const rows = new Map();

function statusOf(job) {
  if (state.confirming === job.id) {
    return { text: "Delete this track?", first: ["Delete", "delete-yes"], second: ["Keep", "delete-no"] };
  }
  const stems = job.stems.length > 0;
  if (job.status === "processing") {
    const doing = stems ? "Improving"
      : ({ splitting: "Splitting", saving: "Saving" }[job.stage] ?? "Reading");
    return { text: `${doing} ${percent(job.progress)}`, meter: job.progress };
  }
  if (job.status === "queued") {
    if (job.waiting_for_space) {
      return { text: stems ? "Ready, needs room to improve" : "Waiting for room", kind: "waiting" };
    }
    if (stems) return { text: "Ready, waiting to improve" };
    const place = job.queue_position > 1 ? `number ${job.queue_position} in line` : "next";
    return { text: `Waiting, ${place}`, kind: "waiting" };
  }
  if (job.status === "failed") {
    if (stems) return { text: "Ready, improving didn't work" };
    return { text: job.error, kind: "failed", first: job.can_retry ? ["Try again", "retry"] : null };
  }
  return { text: job.quality === "quick" ? "Ready, quick split" : "Ready" };
}

function uploadStatus(upload) {
  if (upload.status === "failed") {
    return {
      text: upload.error, kind: "failed",
      first: upload.final ? null : ["Try again", "resend"], second: ["Dismiss", "drop"],
    };
  }
  if (upload.status === "waiting") return { text: "Waiting to upload", kind: "waiting", first: ["Cancel", "drop"] };
  return { text: `Uploading ${percent(upload.progress)}`, meter: upload.progress, first: ["Cancel", "drop"] };
}

function updateRow(row, { job, upload }) {
  const cell = (selector) => row.querySelector(selector);
  const title = job ? job.title : withoutExtension(upload.name);
  const { artist, name } = titleParts(title);
  setText(cell(".t-title"), name);
  setText(cell(".t-artist"), artist);
  const facts = job
    ? [job.bpm && `${job.bpm} BPM`, job.camelot, job.duration && clock(job.duration)]
    : [];
  setText(cell(".t-meta"), facts.filter(Boolean).join(", ") || artist);
  setText(cell(".c-bpm"), job?.bpm ? String(job.bpm) : "");
  setText(cell(".c-key"), job?.camelot ?? "");
  setText(cell(".c-len"), job?.duration ? clock(job.duration) : "");

  const status = job ? statusOf(job) : uploadStatus(upload);
  cell(".status").className = `status ${status.kind ?? ""}`;
  setText(cell(".s-text"), status.text ?? "");
  const meter = cell(".meter");
  meter.hidden = status.meter === undefined;
  if (status.meter !== undefined) meter.value = status.meter;
  for (const slot of ["first", "second"]) {
    const button = cell(`[data-act="${slot}"]`);
    button.hidden = !status[slot];
    if (status[slot]) {
      setText(button, status[slot][0]);
      button.dataset.run = status[slot][1];
    }
  }
  const remove = cell('[data-act="delete"]');
  remove.style.visibility = job && state.confirming !== job.id ? "" : "hidden";
  remove.setAttribute("aria-label", `Delete ${title}`);
  row.setAttribute("aria-selected", Boolean(job) && job.id === state.selected);
}

function renderRows() {
  const items = [
    ...state.uploads.map((upload) => ({ key: `upload-${upload.key}`, upload })),
    ...state.jobs.map((job) => ({ key: job.id, job })),
  ];
  const body = $("rows");
  const keys = new Set(items.map((item) => item.key));
  for (const [key, row] of rows) {
    if (!keys.has(key)) {
      row.remove();
      rows.delete(key);
    }
  }
  items.forEach((item, index) => {
    let row = rows.get(item.key);
    if (!row) {
      row = $("row").content.firstElementChild.cloneNode(true);
      row.dataset.key = item.key;
      rows.set(item.key, row);
    }
    updateRow(row, item);
    // Only move rows that are out of place, so focus stays where it is.
    if (body.children[index] !== row) body.insertBefore(row, body.children[index] ?? null);
  });
}

async function remove(id) {
  state.confirming = null;
  if (id === state.selected) player.reset();
  state.jobs = state.jobs.filter((job) => job.id !== id);
  state.peaks.delete(id);
  pollTicket += 1; // a list fetched before the delete would bring the row back
  render();
  await change(`api/jobs/${id}`, "DELETE");
}

function onRowClick(event) {
  const row = event.target.closest("tr");
  if (!row) return;
  const job = state.jobs.find((j) => j.id === row.dataset.key);
  const upload = state.uploads.find((u) => `upload-${u.key}` === row.dataset.key);
  const button = event.target.closest("[data-act]");
  if (!button) {
    if (!job) return;
    state.confirming = null;
    select(job.id);
    render();
    if (narrow.matches) scrollTo(0, 0);
    return;
  }
  const run = button.dataset.act === "delete" ? "ask" : button.dataset.run;
  if (run === "ask") state.confirming = job.id;
  if (run === "delete-no") state.confirming = null;
  if (run === "delete-yes") remove(job.id);
  if (run === "retry") change(`api/jobs/${job.id}/retry`);
  if (run === "drop") dropUpload(upload);
  if (run === "resend") {
    Object.assign(upload, { status: "waiting", error: "", progress: 0 });
    pump();
  }
  render();
  if (run === "ask") row.querySelector('[data-act="second"]').focus();
}

// -- uploads -----------------------------------------------------------------

let uploadCount = 0;
let retryTimer = 0;

function addFiles(files) {
  const { upload_extensions: extensions, max_upload_mb: limit } = state.config;
  for (const file of files) {
    const upload = { key: ++uploadCount, file, name: file.name, status: "waiting", progress: 0 };
    const extension = (file.name.match(/\.[^.]+$/)?.[0] ?? "").toLowerCase();
    let refused = "";
    if (VIDEO.test(file.name)) refused = "Videos aren't accepted. Add a music file";
    else if (!extensions.includes(extension)) refused = "This isn't an audio file we can read";
    else if (file.size > limit * 1024 * 1024) refused = `Over the ${limit} MB limit`;
    if (refused) Object.assign(upload, { status: "failed", error: refused, final: true });
    else state.follow = true;
    state.uploads.push(upload);
  }
  render();
  pump();
}

function dropUpload(upload) {
  state.uploads = state.uploads.filter((u) => u !== upload);
  upload.xhr?.abort();
  pump();
}

/** Send the next file. One at a time, so a slow link isn't split between them. */
function pump() {
  clearTimeout(retryTimer);
  if (!state.signedIn || state.uploads.some((u) => u.status === "sending")) return;
  const upload = state.uploads.find((u) => u.status === "waiting");
  if (!upload) return;
  upload.status = "sending";
  const request = new XMLHttpRequest(); // unlike fetch, this reports upload progress
  upload.xhr = request;
  request.open("POST", "api/jobs?quality=quick");
  // The name goes in a header so that it doesn't end up in any access log.
  const headers = { ...HEADERS, "X-Visit": visit, "X-File-Name": encodeURIComponent(upload.name) };
  for (const [name, value] of Object.entries(headers)) request.setRequestHeader(name, value);
  request.upload.addEventListener("progress", (event) => {
    if (!event.lengthComputable) return;
    const before = percent(upload.progress);
    upload.progress = event.loaded / event.total;
    if (percent(upload.progress) !== before) render();
  });
  request.addEventListener("load", () => uploaded(upload, request));
  request.addEventListener("error", () => {
    Object.assign(upload, { status: "failed", error: "The connection dropped" });
    render();
    pump();
  });
  request.send(upload.file);
  render();
}

function uploaded(upload, request) {
  let body = null;
  try {
    body = JSON.parse(request.responseText);
  } catch {
    // A proxy in front may answer with an HTML error page.
  }
  if (request.status === 200 || request.status === 201) {
    state.uploads = state.uploads.filter((u) => u !== upload);
    state.jobs = [body.job, ...state.jobs.filter((job) => job.id !== body.job.id)];
    if (body.duplicate) say(`${upload.name} is already in your list.`);
    if (state.follow && !player.playing) {
      select(body.job.id);
      state.follow = false;
    }
  } else if (request.status === 401) {
    upload.status = "waiting";
    showSignIn();
    return;
  } else if (request.status === 429 && request.getResponseHeader("retry-after")) {
    upload.status = "waiting";
    render();
    retryTimer = setTimeout(pump, 5000);
    return;
  } else {
    const fallback = request.status === 413 ? "Too big for the server" : `Upload failed (${request.status})`;
    Object.assign(upload, { status: "failed", error: body?.error ?? fallback });
  }
  render();
  pump();
  poll();
}

// -- leaving -----------------------------------------------------------------

/** Would closing the page now lose anything? */
function unsaved() {
  return state.uploads.some((u) => u.status !== "failed") || state.jobs.some(
    (job) => running(job) || (job.stems.length > 0 && !state.taken.has(stemKey(job))));
}

function noteDownload(event) {
  const job = current();
  if (job && event.currentTarget.hasAttribute("href")) state.taken.add(stemKey(job));
}

/** Stop using this page's id and forget everything that went with it. */
function startOver() {
  for (const upload of state.uploads) upload.xhr?.abort();
  clearTimeout(retryTimer);
  pollTicket += 1;
  player.reset();
  visit = newVisit();
  Object.assign(state, { jobs: [], uploads: [], loaded: false, selected: null });
  state.peaks.clear();
  state.taken.clear();
}

// -- signing in --------------------------------------------------------------

function showSignIn() {
  state.signedIn = false;
  clearTimeout(pollTimer);
  player.reset();
  document.body.classList.remove("booting", "has-dock");
  document.body.classList.add("signing-in");
  for (const id of ["empty", "deck", "library", "notice"]) $(id).hidden = true;
  $("signin").hidden = false;
  $("password").focus();
}

async function enter() {
  state.config = await api("api/config");
  $("file").accept = ["audio/*", ...state.config.upload_extensions].join(",");
  state.signedIn = true;
  document.body.classList.remove("booting", "signing-in");
  $("signin").hidden = true;
  await poll();
  pump();
}

async function boot() {
  try {
    const session = await api("api/session");
    state.authRequired = session.auth_required;
    state.offline = false;
    renderNotice();
    if (session.authenticated) await enter();
    else showSignIn();
  } catch (error) {
    if (error.status === 401) return;
    state.offline = true;
    renderNotice();
    setTimeout(boot, 3000);
  }
}

// -- wiring ------------------------------------------------------------------

const deviceTheme = () => (darkDevice.matches ? "dark" : "light");
const theme = () => document.documentElement.dataset.theme || deviceTheme();

function labelTheme() {
  setText($("theme"), theme() === "dark" ? "Light" : "Dark");
}

function repaint() {
  redraw(true);
  if (!$("empty").hidden) drawDemo();
}

$("theme").addEventListener("click", () => {
  const next = theme() === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  store("theme", next);
  labelTheme();
  repaint();
});
darkDevice.addEventListener("change", () => {
  labelTheme();
  repaint();
});

$("add").addEventListener("click", () => $("file").click());
$("choose").addEventListener("click", () => $("file").click());
$("file").addEventListener("change", () => {
  addFiles($("file").files);
  $("file").value = "";
});

$("play").addEventListener("click", togglePlay);
for (const lane of lanes) {
  const stem = lane.dataset.stem;
  const flip = (set) => {
    if (set.has(stem)) set.delete(stem);
    else set.add(stem);
    applyLevels();
    render();
  };
  lane.querySelector("[data-mute]").addEventListener("click", () => flip(state.muted));
  lane.querySelector("[data-solo]").addEventListener("click", () => flip(state.solo));
  seekable(lane.querySelector(".wave"));
}
seekable($("scrub"));

$("presets").addEventListener("click", (event) => {
  const mix = event.target.closest("[data-mix]")?.dataset.mix;
  if (!mix) return;
  setMix(mix);
  applyLevels();
  render();
});
$("formats").addEventListener("click", (event) => {
  const format = event.target.closest("[data-format]")?.dataset.format;
  if (!format) return;
  state.format = format;
  store("format", format);
  render();
});

$("q-action").addEventListener("click", () => {
  const job = current();
  const run = $("q-action").dataset.run;
  if (run === "cancel") state.cancelling.add(job.id);
  change(`api/jobs/${job.id}/${run}`);
  render();
});
$("p-retry").addEventListener("click", () => change(`api/jobs/${current().id}/retry`));
$("p-cancel").addEventListener("click", () => {
  const job = current();
  if (job) remove(job.id);
  else {
    dropUpload(state.uploads.find((u) => u.status !== "failed"));
    render();
  }
});

$("rows").addEventListener("click", onRowClick);
$("improve-all").addEventListener("click", async () => {
  $("improve-all").disabled = true;
  for (const job of state.jobs.filter((j) => j.can_improve)) {
    await api(`api/jobs/${job.id}/improve`, { method: "POST" }).catch((e) => say(e.message, true));
  }
  $("improve-all").disabled = false;
  await poll();
});

$("signin-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = event.target.querySelector("button");
  button.disabled = true;
  $("signin-error").hidden = true;
  try {
    await api("api/login", { method: "POST", body: JSON.stringify({ password: $("password").value }) });
    $("password").value = "";
    await enter();
  } catch (error) {
    setText($("signin-error"), error.message);
    $("signin-error").hidden = false;
  }
  button.disabled = false;
});

$("signout").addEventListener("click", async () => {
  const leaving = visit;
  startOver();
  await api("api/goodbye", { method: "POST", body: leaving }).catch(() => {});
  await api("api/logout", { method: "POST" }).catch(() => {});
  showSignIn();
});

for (const link of [$("dl-main"), ...document.querySelectorAll(".lane .save")]) {
  link.addEventListener("click", noteDownload);
}

// Files can be dropped anywhere on the page.
let dragDepth = 0;
const draggingFiles = (event) => event.dataTransfer?.types.includes("Files");

addEventListener("dragenter", (event) => {
  if (!draggingFiles(event)) return;
  event.preventDefault();
  dragDepth += 1;
  $("dropping").hidden = !state.signedIn;
});
addEventListener("dragover", (event) => {
  if (draggingFiles(event)) event.preventDefault();
});
addEventListener("dragleave", (event) => {
  if (!draggingFiles(event)) return;
  dragDepth -= 1;
  if (dragDepth <= 0) $("dropping").hidden = true;
});
addEventListener("drop", (event) => {
  if (!draggingFiles(event)) return;
  event.preventDefault();
  dragDepth = 0;
  $("dropping").hidden = true;
  if (state.signedIn) addFiles(event.dataTransfer.files);
});

addEventListener("keydown", (event) => {
  if (event.target.closest("button, a, input") || event.metaKey || event.ctrlKey || event.altKey) return;
  if (!current()?.stems.length) return;
  if (event.code === "Space") togglePlay();
  else if (event.code === "ArrowLeft") seek(player.position - 5);
  else if (event.code === "ArrowRight") seek(player.position + 5);
  else return;
  event.preventDefault();
});

addEventListener("beforeunload", (event) => {
  if (unsaved()) event.preventDefault();
});
// Closing or refreshing wipes this page's tracks. A locked phone or a switch to
// another app doesn't fire this, so nothing is lost then.
addEventListener("pagehide", (event) => {
  if (event.persisted) return; // kept for the Back button, so not gone yet
  if (state.signedIn) navigator.sendBeacon("api/goodbye", visit);
  startOver(); // should the page live on after all, it starts empty
});
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) poll();
});
const resized = new ResizeObserver(repaint);
resized.observe($("deck"));
resized.observe($("empty"));
narrow.addEventListener("change", repaint);
document.fonts.ready.then(repaint);

labelTheme();
boot();
