# Необязательный образ: ffmpeg и deno (без deno yt-dlp не расшифровывает ссылки YouTube).
# На Render: создай сервис с runtime Docker вместо Python.
FROM python:3.11-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py app.html codex.html panel.html iris.html ./
COPY stickers ./stickers

CMD ["python", "bot.py"]
