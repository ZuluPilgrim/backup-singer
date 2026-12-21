FROM python:3.11-slim

LABEL org.opencontainers.image.title="Backup Singer" \
      org.opencontainers.image.description="Guide-vocal sidecar for PiKaraoke" \
      org.opencontainers.image.licenses="MIT"

# ffmpeg for audio work, libsamplerate for audio-separator, build tools for one
# package that has no prebuilt wheel (diffq). The build tools are removed again.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg libsamplerate0 build-essential \
 && pip install --no-cache-dir torch torchvision --index-url https://download.pytorch.org/whl/cpu \
 && pip install --no-cache-dir "audio-separator[cpu]==0.49.1" audioread flask waitress \
 && apt-get purge -y build-essential && apt-get autoremove -y \
 && rm -rf /var/lib/apt/lists/*

# Run as uid 1000, the same as PiKaraoke, so both can read and write the songs folder
RUN useradd -u 1000 -m backupsinger \
 && mkdir -p /work /state /cache \
 && chown 1000:1000 /work /state /cache

COPY backup_singer.py /app/backup_singer.py
COPY static /app/static

USER 1000
ENV PYTHONUNBUFFERED=1 \
    MODEL_DIR=/cache/models

EXPOSE 8080
CMD ["python", "/app/backup_singer.py"]
