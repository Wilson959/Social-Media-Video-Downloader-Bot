FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    CBGRAM_RUST_CORE=1 \
    CBGRAM_UVLOOP=0 \
    CBCRYPTO_DEBUG=0 \
    LOG_LEVEL=INFO

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin botuser

WORKDIR /app

COPY requirements.txt ./
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY --chown=botuser:botuser bot.py ./

RUN mkdir -p \
    /app/data/sessions \
    /app/data/database \
    /app/data/downloads \
    /app/data/thumbnails \
    /app/data/temp \
    /app/data/logs \
    && chown -R botuser:botuser /app/data

USER botuser

STOPSIGNAL SIGTERM

CMD ["python", "-u", "bot.py"]
