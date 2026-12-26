# HTTP API

All URLs are relative to the app's address (including `BASE_PATH`). Requests
that change something (`POST`, `DELETE`) must send the header
`X-Requested-With: stem-splitter` (`api/goodbye` excepted). Errors are
`{"error": "plain sentence"}`.

Tracks belong to the page that uploaded them. A page makes up 32 random hex
characters, keeps them in memory only, and sends them as `X-Visit` when it
lists or uploads. A job's own address needs no `X-Visit`: its id is a random
secret that only that page was told.

| Request | Result |
|---|---|
| `GET api/health` | `{"ok": true, "worker": "ok" \| "down"}` (no password needed) |
| `GET api/session` | `{"auth_required": bool, "authenticated": bool}` |
| `POST api/login` `{"password": "…"}` | 204 and a session cookie; 401 wrong; 429 too many tries |
| `POST api/logout` | 204 |
| `GET api/config` | limits, `formats`, `stems`, `upload_extensions` |
| `GET api/jobs` (`X-Visit`) | `{"jobs": [job, …]}`, this page's, oldest first. Also tells the server the page is still there |
| `POST api/jobs?quality=quick\|best` (`X-Visit`, `X-File-Name`) | body is the raw file; the name is percent-encoded in the header, so it is in no access log. 201 `{"job", "duplicate": false}`; 200 with `duplicate: true` if this page already added this exact file |
| `POST api/goodbye` | body is the visit id. 204; everything that page uploaded is wiped. Meant for `navigator.sendBeacon` |
| `GET api/jobs/{id}` | job |
| `DELETE api/jobs/{id}` | 204. Also cancels a running split |
| `POST api/jobs/{id}/improve` | job, queued for the best quality |
| `POST api/jobs/{id}/cancel` | job. Calls off an "improve" and keeps the quick stems |
| `POST api/jobs/{id}/retry` | job, queued again |
| `GET api/jobs/{id}/peaks` | `{"input": [800 numbers 0..1], "vocals": […], …}`; only `input` while the first split runs, 409 before the file is decoded |
| `GET api/jobs/{id}/preview/{stem}` | 160 kbit MP3 for playback; supports ranges |
| `GET api/jobs/{id}/download?stems=a,b&format=…` | one file; several stems are mixed (the "current mix") |
| `GET api/jobs/{id}/zip?format=…&stems=…` | ZIP, all stems by default |

Stems: `vocals` (acapella), `drums`, `bass`, `other`, `instrumental` (the
original minus vocals). Formats: `wav`, `aiff`, `flac` (24-bit), `mp3` (320k).

## The job object

```json
{
  "id": "32 hex characters",
  "name": "uploaded file name",
  "waiting_for_space": false,
  "title": "Artist - Title, or the file name without extension",
  "status": "queued | processing | done | failed",
  "stage": "decoding | splitting | saving | null",
  "progress": 0.42,
  "eta_seconds": 95,
  "queue_position": 1,
  "requested": "quick | best",
  "quality": "null until stems exist, then quick | best",
  "duration": 241.3,
  "bpm": 128.0,
  "key": "Am",
  "camelot": "8A",
  "gain_db": 0.0,
  "error": null,
  "created_at": 1798243667.0,
  "finished_at": null,
  "can_improve": false,
  "can_retry": false,
  "can_cancel": false,
  "stems": [{"name": "vocals", "preview": "api/jobs/…/preview/vocals?v=…", "flac_bytes": 1429050}]
}
```

Music files only (`upload_extensions` in `api/config`); a file with a video
stream is refused and deleted, whatever its name. `waiting_for_space` is true
for a queued track that will start once something has been deleted.

While a track is being improved, `quality` stays `quick` and `stems` stay
playable; they are replaced when the best split finishes. A running "improve"
stops at the next piece of audio after `cancel`, so it can take a few seconds. `eta_seconds` covers
the splitting stage and is `null` for the first few percent. `bpm` and `key` are
estimates and can be `null`. `gain_db` is below zero when all stems were turned
down together to avoid clipping.
