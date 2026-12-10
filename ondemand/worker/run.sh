#!/usr/bin/env bash
# Start the worker. Settings come from the environment; see README.md.
set -euo pipefail
cd "$(dirname "$0")"
: "${WORKER_TOKEN:?set WORKER_TOKEN first (e.g. export WORKER_TOKEN=\$(openssl rand -hex 16))}"
exec python3 worker.py --data-dir "${WORKER_DATA:-$HOME/maidong-worker}" "$@"
