FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SPX_HOST=0.0.0.0 \
    SPX_PORT=8000

WORKDIR /app
COPY server.py index.html README.md history_snapshot.json ./

RUN useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin app \
    && chown -R root:root /app \
    && chmod 0444 /app/index.html /app/README.md /app/history_snapshot.json \
    && chmod 0555 /app/server.py

USER app
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD ["python3", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4).status == 200 else 1)"]

CMD ["python3", "/app/server.py"]
