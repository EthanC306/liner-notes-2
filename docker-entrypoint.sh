#!/bin/sh
# Start Liner Notes in the container. Settings come from the environment (see .env.example).
set -eu

# Files the app creates (the SQLite database, its pre-migration backups) are readable by the app user only.
umask 077

# Bring the schema up to date and seed the demo metadata cache (both safe to repeat), before any worker starts.
python -c "import sys; sys.path.insert(0, 'scripts'); import make_sample_export as m; m.seed_db()"

cd backend
# --proxy-headers trusts X-Forwarded-For/-Proto only from FORWARDED_ALLOW_IPS (default: just this container's
# loopback). Behind a reverse proxy, set it to the proxy's address, never to "*" on a port the internet can reach,
# or anyone could claim any IP and dodge the rate limits.
exec uvicorn main:app --host 0.0.0.0 --port "${PORT:-8000}" --workers "${WEB_CONCURRENCY:-1}" \
  --proxy-headers --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-127.0.0.1}" --no-server-header
