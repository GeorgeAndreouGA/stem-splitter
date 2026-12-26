// Temporary test page. All URLs are relative so it works under any BASE_PATH.
"use strict";

const $ = (id) => document.getElementById(id);
const HEADERS = { "X-Requested-With": "stem-splitter" };
const rows = new Map();

async function api(path, options = {}) {
  const response = await fetch(path, { ...options, headers: { ...HEADERS, ...options.headers } });
  if (response.status === 401) showLogin();
  const body = response.status === 204 ? null : await response.json().catch(() => null);
  if (!response.ok) throw new Error((body && body.error) || `Request failed (${response.status})`);
  return body;
}

function say(text) { $("message").textContent = text; }

function showLogin() { $("login").hidden = false; $("app").hidden = true; }

function element(tag, text, props = {}) {
  const node = Object.assign(document.createElement(tag), props);
  if (text) node.textContent = text;
  return node;
}

function action(label, path, method) {
  const button = element("button", label, { type: "button" });
  button.addEventListener("click", () => api(path, { method }).then(refresh, (e) => say(e.message)));
  return button;
}

function describe(job) {
  const parts = [job.status];
  if (job.status === "queued" && job.queue_position) parts.push(`#${job.queue_position} in line`);
  if (job.status === "processing") {
    parts.push(`${job.stage || ""} ${Math.round(job.progress * 100)}%`);
    if (job.eta_seconds != null) parts.push(`about ${job.eta_seconds}s left`);
  }
  if (job.quality) parts.push(`${job.quality} split`);
  if (job.bpm) parts.push(`${job.bpm} BPM`);
  if (job.key) parts.push(`${job.key} (${job.camelot})`);
  if (job.error) parts.push(job.error);
  return parts.join(" · ");
}

function render(job) {
  const url = `api/jobs/${job.id}`;
  const item = element("li");
  item.append(element("strong", job.title), element("div", "", { className: "state" }));
  if (job.can_improve) item.append(action("Improve quality", `${url}/improve`, "POST"));
  if (job.can_retry) item.append(action("Retry", `${url}/retry`, "POST"));
  item.append(action("Delete", url, "DELETE"));
  for (const stem of job.stems) {
    const line = element("div");
    line.append(
      element("audio", "", { controls: true, preload: "none", src: stem.preview }),
      element("a", `${stem.name}.wav`, { href: `${url}/download?stems=${stem.name}&format=wav` }),
    );
    item.append(line);
  }
  if (job.stems.length) {
    for (const format of ["wav", "aiff", "flac", "mp3"]) {
      item.append(element("a", `All stems (${format} ZIP)`, { href: `${url}/zip?format=${format}` }));
    }
  }
  return item;
}

async function refresh() {
  const { jobs } = await api("api/jobs");
  const list = $("jobs");
  const seen = new Set();
  for (const job of jobs.reverse()) {
    seen.add(job.id);
    // Rebuild a row only when its controls change, so audio keeps playing.
    const shape = JSON.stringify([job.title, job.can_improve, job.can_retry, job.stems]);
    let row = rows.get(job.id);
    if (!row || row.shape !== shape) {
      const node = render(job);
      if (row) row.node.replaceWith(node); else list.append(node);
      row = { node, shape };
      rows.set(job.id, row);
    }
    row.node.querySelector(".state").textContent = describe(job);
  }
  for (const [id, row] of rows) {
    if (!seen.has(id)) { row.node.remove(); rows.delete(id); }
  }
}

$("file").addEventListener("change", async (event) => {
  const quality = $("best").checked ? "best" : "quick";
  for (const file of event.target.files) {
    say(`Uploading ${file.name}…`);
    try {
      const query = new URLSearchParams({ filename: file.name, quality });
      const result = await api(`api/jobs?${query}`, { method: "POST", body: file });
      say(result.duplicate ? `${file.name} is already in the list.` : "");
      await refresh();
    } catch (error) {
      say(`${file.name}: ${error.message}`);
    }
  }
  event.target.value = "";
});

$("login").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await api("api/login", { method: "POST", body: JSON.stringify({ password: $("password").value }) });
    say("");
    start();
  } catch (error) {
    say(error.message);
  }
});

let timer = null;
async function start() {
  clearTimeout(timer);
  const session = await api("api/session");
  if (!session.authenticated) return showLogin();
  $("login").hidden = true;
  $("app").hidden = false;
  const tick = async () => {
    await refresh().catch((e) => say(e.message));
    if (!$("app").hidden) timer = setTimeout(tick, 2000);
  };
  tick();
}

start().catch((e) => say(e.message));
