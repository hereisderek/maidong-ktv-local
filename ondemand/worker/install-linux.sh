#!/usr/bin/env bash
# Install the worker as a systemd service on Debian/Ubuntu (a VM or an LXC). Run as root.
#
#   sudo ./install-linux.sh                 # CPU only
#   sudo ./install-linux.sh --gpu           # NVIDIA GPU build (needs the driver and /dev/nvidia* in the container)
#   sudo ./install-linux.sh --threads 4     # leave cores for the server that shares this machine
#
# Writes /etc/maidong-worker.env (token generated once) and starts maidong-worker.service,
# listening on 127.0.0.1:8780. Edit the env file and `systemctl restart maidong-worker` to change it.
set -euo pipefail

PREFIX=/opt/maidong-worker
DATA=/var/lib/maidong-worker
ENVFILE=/etc/maidong-worker.env
USER_NAME=maidong-worker
EXTRA=cpu
THREADS=0
BACKEND=audio-separator

while [ $# -gt 0 ]; do
  case "$1" in
    --gpu) EXTRA=gpu ;;
    --threads) THREADS="${2:?--threads needs a number}"; shift ;;
    --backend) BACKEND="${2:?--backend needs audio-separator or demucs}"; shift ;;
    --prefix) PREFIX="${2:?}"; shift ;;
    -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }
HERE="$(cd "$(dirname "$0")" && pwd)"

echo ">> packages"
need=()
command -v ffmpeg >/dev/null || need+=(ffmpeg)
python3 -m venv --help >/dev/null 2>&1 || need+=(python3-venv)
python3 -c 'import ensurepip' 2>/dev/null || need+=(python3-pip)
[ ${#need[@]} -eq 0 ] || { apt-get update && apt-get install -y "${need[@]}"; }

echo ">> user and folders"
id "$USER_NAME" >/dev/null 2>&1 || useradd --system --home "$DATA" --shell /usr/sbin/nologin "$USER_NAME"
install -d -o "$USER_NAME" -g "$USER_NAME" "$DATA"
install -d "$PREFIX"
install -m 0644 "$HERE/worker.py" "$PREFIX/worker.py"

echo ">> python environment ($BACKEND, $EXTRA)"
[ -d "$PREFIX/venv" ] || python3 -m venv "$PREFIX/venv"
"$PREFIX/venv/bin/pip" install --upgrade pip
if [ "$BACKEND" = demucs ]; then
  "$PREFIX/venv/bin/pip" install demucs
else
  "$PREFIX/venv/bin/pip" install "audio-separator[$EXTRA]"
fi

echo ">> settings"
if [ ! -f "$ENVFILE" ]; then
  umask 077
  cat > "$ENVFILE" <<ENV
WORKER_HOST=127.0.0.1
WORKER_PORT=8780
WORKER_TOKEN=$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')
WORKER_BACKEND=$BACKEND
WORKER_DEVICE=$([ "$EXTRA" = gpu ] && echo cuda || echo cpu)
WORKER_THREADS=$THREADS
ENV
  echo "created $ENVFILE"
else
  echo "kept existing $ENVFILE"
fi
chgrp "$USER_NAME" "$ENVFILE"; chmod 0640 "$ENVFILE"

echo ">> service"
sed -e "s|/opt/maidong-worker|$PREFIX|g" -e "s|^User=.*|User=$USER_NAME|" \
  "$HERE/deploy/maidong-worker.service" > /etc/systemd/system/maidong-worker.service
systemctl daemon-reload
systemctl enable --now maidong-worker.service
sleep 2
systemctl --no-pager --lines=5 status maidong-worker.service || true
echo
echo "Server setting: worker address 127.0.0.1:8780, token from $ENVFILE (WORKER_TOKEN)"
