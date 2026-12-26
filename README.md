# Stem Splitter

A free, self-hosted stem splitter for DJs. Drop in a track and get **vocals,
drums, bass, the rest** and an **instrumental** as separate files. It runs on a
Raspberry Pi 5 (8 GB); your music never leaves your own network, and **the server
keeps nothing**: download your stems, close the page, and they are gone.

## What it does

- **Two qualities.** A quick split (Spleeter) to get going, and "Improve" to
  redo a track with Hybrid Transformer Demucs while the quick stems stay
  playable. Quick tracks jump the queue, so a whole crate becomes usable first.
- **DJ-ready files.** 24-bit WAV, AIFF or FLAC, or 320k MP3. Stems are
  sample-aligned, keep the original tags and artwork, and are never rescaled one
  by one, so they add back up to the track. Names like
  `Artist - Title (Vocals).wav`.
- **BPM and key** (with Camelot code), estimated from the separated stems.
- **Listen before you download.** The four stems play together with mute, solo
  and one-tap Acapella and Instrumental, on a laptop or a phone, light or dark.
- **A queue** with progress, time left, retry and cancel. The same file added
  twice is only split once.
- **Nothing saved.** Tracks are held in memory only, and wiped when you close or
  refresh the page. Music files only: video is refused.
- No accounts, no upload caps beyond the safety limits you set.

## Quick start

Any 64-bit Linux, Mac or Windows machine with Docker:

```bash
cp .env.example .env && chmod 600 .env    # set APP_PASSWORD
docker compose up -d --build
```

Open <http://127.0.0.1:8080/>. The first build downloads about 330 MB of models.
On a machine with fewer than 3 cores, lower `WORKER_CPUS` in `.env` first.

For the Pi, with rootless Docker and nginx in front:
[docs/raspberry-pi.md](docs/raspberry-pi.md). To serve it at
`domain.com/something`, set `BASE_PATH=/something` and use
[host_nginx.conf.example](host_nginx.conf.example).

## Speed and memory

The best quality is slow on a Pi: expect minutes per track. Reports from other
projects using the same model on a Pi 5 are around 9 to 10 minutes for a
4 minute song; **this project has not been timed on a Pi yet**. Measure yours:

```bash
docker compose run --rm worker python -m app.benchmark
```

The best-quality split needs about 1.4 GB of RAM at its peak.

## Settings

See [.env.example](.env.example). The main ones: `APP_PASSWORD`, `BASE_PATH`,
`MAX_DURATION_MIN` (15), `MAX_UPLOAD_MB` (300), `SCRATCH_SIZE` (3g of memory
for tracks), `IDLE_MINUTES` (30), `WORKER_CPUS` (3).

## How it works

Two containers from one image share a volume held in memory:

- `web` takes uploads and serves results. It never opens an uploaded file, and
  wipes a page's tracks when it says goodbye or falls silent.
- `worker` reads uploads and splits them, one at a time. It has no network.

The queue is a folder per track, no database. Details of what is kept and for
how long: [docs/security.md](docs/security.md#what-the-server-keeps). More:
[docs/api.md](docs/api.md), [docs/security.md](docs/security.md).

## Development

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt    # ffmpeg must be installed
pytest
python3 scripts/smoke_test.py http://127.0.0.1:8080        # against a running install
```

## Models and licences

The code here is MIT. It builds on:

- [Demucs](https://github.com/adefossez/demucs) (Meta), code MIT, through the
  ONNX export [StemSplitio/htdemucs-onnx](https://huggingface.co/StemSplitio/htdemucs-onnx).
  The Demucs project says the licence of the trained weights is unclear (they
  were trained on research-only data). Fine for personal use; get advice before
  selling anything built on it.
- [Spleeter](https://github.com/deezer/spleeter) (Deezer), MIT, through
  [Best-Practice/spleeter-4stems-onnx](https://huggingface.co/Best-Practice/spleeter-4stems-onnx),
  Apache-2.0.

Only split music you have the right to use.
