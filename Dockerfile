FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    CBGRAM_RUST_CORE=1

WORKDIR /app

# FFmpeg/FFprobe are used for media inspection; certificates enable HTTPS.
RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg \
      ca-certificates \
      tini \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN python -m pip install --upgrade pip setuptools wheel \
    && pip install -r requirements.txt

COPY bot.py .

# Non-root runtime user. Render persistent disk should be mounted at /app/data.
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /app/data/downloads /app/data/sessions /app/data/logs \
    && chown -R appuser:appuser /app

USER appuser

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-u", "bot.py"]
