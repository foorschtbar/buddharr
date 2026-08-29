FROM python:3.13-slim

WORKDIR /app

# ffmpeg: yt-dlp needs it to merge the best video+audio streams into the
# local <name>-trailer.mp4 files.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app /app/app

# Run as a non-root user. uid/gid 1000 matches the media (CIFS) mount
# options and the host bind mount for /data, so trailer files and the
# SQLite DB stay writable without running as root.
RUN groupadd -g 1000 app \
    && useradd -u 1000 -g 1000 -m -s /usr/sbin/nologin app \
    && mkdir -p /data \
    && chown -R app:app /data /app

USER app

EXPOSE 8080

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
