# Dockerfile
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    RENDER_DISK_PATH=/var/data/media_bot \
    WEBHOOK_PATH=webhook \
    PORT=10000

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    libarchive-tools \
    unar \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py .

RUN mkdir -p \
    /var/data/media_bot/prime \
    /var/data/media_bot/netflix/mobile \
    /var/data/media_bot/netflix/standard_with_ads \
    /var/data/media_bot/netflix/standard \
    /var/data/media_bot/netflix/premium \
    /var/data/media_bot/uploads \
    /var/data/media_bot/extracted

EXPOSE 10000

CMD ["python", "bot.py"]
