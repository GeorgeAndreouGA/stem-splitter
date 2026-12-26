# Security

## What is in place

**Containers** (`compose.yaml`, `Dockerfile`)

- Meant for a rootless Docker daemon, so even a full container escape lands in
  an unprivileged account.
- Both services run as UID 10001 with every Linux capability dropped,
  `no-new-privileges`, and Docker's default seccomp profile.
- Read-only root filesystem. The only writable places are the scratch volume and
  a small `/tmp`, both in memory and mounted `noexec,nosuid,nodev`.
- Code, libraries and models are owned by root; the service user can't change
  them. Set-UID bits are removed from the image.
- Memory, swap, CPU, process and open-file limits; core dumps off; log rotation.
- The scratch volume and everything in it is readable by the service user only
  (mode 0700, umask 077).

## What the server keeps

Nothing that lasts.

- Uploads, stems, previews and track records are held in a memory-backed
  volume. The containers are not allowed to swap, so none of it reaches the SD
  card. That relies on the memory cgroup, which a Raspberry Pi has switched off
  until you turn it on; `scripts/check-host.sh` tells you.
- A page's tracks are wiped when it is closed or refreshed. If the browser just
  disappears, they are wiped `IDLE_MINUTES` (30) after the later of its last
  word and the end of its last split. A split still running is finished first,
  unless the page has been silent for 6 hours.
- A locked phone or a switch to another app is not leaving, so nothing is lost.
- A file that isn't music is deleted as soon as the worker has looked at it.
- `docker compose down` or a reboot empties everything.
- Logs hold job ids, sizes and timings. File names and tags are never written to
  them; the web server keeps no access log, and the nginx example turns its own
  off. The browser sends the name in a header so it isn't part of any address.
- Your own browser keeps your light or dark choice and download format.

**Untrusted audio files**

- The only process that parses uploads (the worker) has **no network**.
- ffmpeg may only open local files, and only audio containers, so a playlist or
  manifest disguised as audio can't make it read other files or call out. A file
  with a video stream is refused.
- Upload size, track length, queue length, free disk space and decode time are
  all limited. Crafted NaN or huge samples are removed before splitting.
- Uploaded file names are never used as paths.

**Web**

- Optional password (`APP_PASSWORD`, or `APP_PASSWORD_FILE` for a mounted
  secret): signed, `HttpOnly`, `SameSite=Strict` cookies, and a limit on wrong
  guesses.
- Changes need a custom header and a same-origin request, so other websites
  can't act through your browser.
- Strict Content-Security-Policy and related headers, no inline script or style,
  no third-party requests, no server version banners.
- Published on 127.0.0.1 only; nginx adds TLS, HSTS and rate limits.
- `ALLOWED_HOSTS` rejects requests for other host names (DNS rebinding).

**Supply chain**

- Base image pinned by digest, Python packages pinned by hash, models pinned by
  revision and SHA-256. Models are ONNX graphs, not Python pickles.
- CI actions pinned by commit; the image is scanned for known vulnerabilities.

## What it does not protect against

- Without a password, anyone who can reach the address can use it, fill the
  temporary space and keep the Pi busy. They can't see your tracks.
- There are no user accounts. Each open page sees only its own tracks, but
  everyone shares one queue and one pool of temporary space.
- Root on the Pi can read the memory while a track is there.
- A kernel vulnerability can defeat container isolation. Keep the Pi updated.
- The models come from third parties on Hugging Face. The checksums stop them
  changing under you; they don't vouch for their authors.
