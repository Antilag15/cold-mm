# Cold MM - one image for both processes:
#   web     python run.py              (waitress, serves the site and API)
#   worker  python -m app.worker       (payment watcher + payout executor)
# docker-compose.yml runs both against the same /data volume.
FROM python:3.13-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    APP_ENV=production \
    HOST=0.0.0.0 \
    PORT=8000 \
    DATA_DIR=/data \
    RUN_WORKER_IN_PROCESS=false

WORKDIR /app

# Dependencies first so code changes do not reinstall them. Every package has
# wheels for linux/amd64 and linux/arm64, so no compiler is needed.
COPY requirements.txt ./
RUN pip install -r requirements.txt

COPY app ./app
COPY config ./config
COPY web ./web
COPY tools ./tools
COPY run.py ./

# An unprivileged user that can write only /data (database, uploads, secret
# key, backups). The wallet seeds come in through the environment or
# mounted secret files - never baked into the image.
RUN useradd --system --uid 10001 --home-dir /app --shell /usr/sbin/nologin coldmm \
 && mkdir -p /data && chown coldmm:coldmm /data
USER coldmm
VOLUME ["/data"]
EXPOSE 8000

# Liveness of this web process only; the worker container has its own check.
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz?live=1', timeout=4).status == 200 else 1)"]

CMD ["python", "run.py"]
