# Liner Notes: one image with the API, the frontend and the demo data.
#
# Runs in production mode as an unprivileged user. It needs PUBLIC_URL (the address people use, https:// in
# real deployments); trying it on your own machine:
#   docker run -p 8000:8000 -e PUBLIC_URL=http://localhost:8000 ghcr.io/ethanc306/liner-notes-2
#
# The base image is pinned by digest, so a rebuild uses the exact same OS layer; Dependabot proposes updates.
FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    APP_ENV=production \
    DATABASE_URL=sqlite:////data/linernotes.db \
    PORT=8000 \
    WEB_CONCURRENCY=1 \
    FORWARDED_ALLOW_IPS=127.0.0.1

WORKDIR /app

# Exactly the locked, hash-checked dependencies: pip refuses any package whose hash doesn't match.
COPY requirements.txt .
RUN pip install --require-hashes --no-deps -r requirements.txt

# The app runs as its own user, which owns nothing but /data: the code is root's and read-only to it, so a
# compromised process can't rewrite the app.
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /nonexistent --no-create-home --shell /usr/sbin/nologin app \
    && mkdir -p /data && chown app:app /data && chmod 700 /data

COPY backend/ backend/
COPY frontend/ frontend/
COPY scripts/ scripts/
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

# Demo exports are generated at build time so the image works offline.
RUN python scripts/make_sample_export.py && python scripts/make_sample_export.py --friend \
    && chmod 755 /usr/local/bin/docker-entrypoint.sh

ARG VERSION=dev
ENV APP_VERSION=${VERSION}
LABEL org.opencontainers.image.title="Liner Notes" \
      org.opencontainers.image.source="https://github.com/EthanC306/liner-notes-2" \
      org.opencontainers.image.version=${VERSION}

USER app:app
VOLUME /data
EXPOSE 8000
# /healthz answers without touching the database; /readyz also checks it.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/healthz', timeout=4)" || exit 1

ENTRYPOINT ["docker-entrypoint.sh"]
