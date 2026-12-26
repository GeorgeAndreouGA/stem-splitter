# syntax=docker/dockerfile:1.10
# One image for both services. Builds for linux/arm64 (Raspberry Pi 5) and linux/amd64.

# Pinned by digest so a rebuild gets exactly this base; Dependabot proposes updates.
ARG PYTHON_IMAGE=python:3.13-slim-trixie@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f

FROM ${PYTHON_IMAGE} AS deps
COPY requirements.txt /tmp/requirements.txt
# Every package and its hash is locked; nothing is compiled.
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir --require-hashes --only-binary=:all: -r /tmp/requirements.txt \
 && /opt/venv/bin/pip uninstall -y pip

# The models are baked into the image, each pinned to a revision and checksum,
# so the running containers never need to download anything. Use the full
# precision Spleeter files: the fp16 ones overflow to NaN on some audio.
FROM ${PYTHON_IMAGE} AS models
ADD --checksum=sha256:d05c269d0178d2a72ad484b10b11dd370193fc923201c3b27a99f848745db70a \
    https://huggingface.co/StemSplitio/htdemucs-onnx/resolve/d54ed9eb60e258ea82131c6ee14578628816456a/htdemucs_fp16weights.onnx \
    /models/htdemucs.onnx
ADD --checksum=sha256:dc1964f146b3e3293c7c14ddb87032467218af3469a5621e9106a8b21032d8ab \
    https://huggingface.co/Best-Practice/spleeter-4stems-onnx/resolve/486643021f18a4d057d282fff1d11b89a30e9887/vocals.wide.onnx \
    /models/spleeter/vocals.onnx
ADD --checksum=sha256:fe76859df85b28f2d0e26c68790957994763db64dc18fd2883550c1a4dab2bac \
    https://huggingface.co/Best-Practice/spleeter-4stems-onnx/resolve/486643021f18a4d057d282fff1d11b89a30e9887/drums.wide.onnx \
    /models/spleeter/drums.onnx
ADD --checksum=sha256:d5f579b8bb9e0b1d1c758e5c903a6cc2850c0b99189b854b83978b370dbe959b \
    https://huggingface.co/Best-Practice/spleeter-4stems-onnx/resolve/486643021f18a4d057d282fff1d11b89a30e9887/bass.wide.onnx \
    /models/spleeter/bass.onnx
ADD --checksum=sha256:e097cb54e54989fa530cb290a75897888393aa7f41eab8203e357ce6400dd90e \
    https://huggingface.co/Best-Practice/spleeter-4stems-onnx/resolve/486643021f18a4d057d282fff1d11b89a30e9887/other.wide.onnx \
    /models/spleeter/other.onnx
# Downloads arrive readable by root only; open them for reading, nothing more.
RUN chmod 0755 /models /models/spleeter && chmod 0444 /models/*.onnx /models/spleeter/*.onnx

FROM ${PYTHON_IMAGE} AS runtime
# The purge drops the graphics stack that only ffplay would load (about 190 MB of
# code, and its security advisories). ffmpeg and ffprobe run without it.
RUN apt-get update \
 && apt-get upgrade -y \
 && apt-get install -y --no-install-recommends ffmpeg \
 && dpkg --purge --force-depends libgl1-mesa-dri mesa-libgallium libllvm19 libz3-4 \
 && ffmpeg -version > /dev/null && ffprobe -version > /dev/null \
 && rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/* \
 && python -m pip uninstall -y pip \
 && find / -xdev -type f -perm /6000 -exec chmod a-s {} + \
 && groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --no-create-home --home-dir /nonexistent \
            --shell /usr/sbin/nologin app \
 && install -d -o app -g app -m 0700 /data

# Code, libraries and models belong to root: the service user can read, not change.
COPY --from=deps /opt/venv /opt/venv
COPY --from=models /models /models
COPY app /srv/app
# A checkout made under a strict umask would otherwise be unreadable to the app.
RUN chmod -R u=rwX,go=rX /srv/app

ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    MODELS_DIR=/models \
    HOME=/tmp
WORKDIR /srv
USER 10001:10001
EXPOSE 8080
CMD ["python", "-m", "app.web"]
