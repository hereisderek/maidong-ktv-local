#!/bin/sh
# Config: /config/worker.json if you mount one, else the built-in default (profiles that need hardware the
# container does not have are marked unavailable and skipped by the chains).
set -e
CONF=/config/worker.json
[ -f "$CONF" ] || CONF=/app/worker.docker.json
if [ -z "$WORKER_TOKEN" ]; then
  echo "WARNING: WORKER_TOKEN is not set: anyone who can reach port ${WORKER_PORT:-8780} can queue jobs." >&2
fi
exec python /app/worker.py --config "$CONF" "$@"
