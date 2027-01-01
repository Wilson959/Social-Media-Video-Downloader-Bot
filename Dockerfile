# Dockerfile
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    RENDER_DISK_PATH=/var/data/prime_bot

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    libarchive-tools \
    unar \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py .

RUN mkdir -p /var/data/prime_bot/Cookies /var/data/prime_bot/hits /var/data/prime_bot/extracted

CMD ["python", "bot.py"]
