# Telegram helper bot (webhook mode) for Render Web Service, free plan.
FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY bot.py /app/bot.py

ENV PYTHONUNBUFFERED=1 \
    DATA_DIR=/tmp/tgbot-data \
    MAX_MB=49

CMD ["python3", "/app/bot.py"]
