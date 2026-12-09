#!/usr/bin/env bash
# Install the worker as a systemd service on Debian/Ubuntu (a VM or an LXC). Run as root.
#
#   sudo ./install-linux.sh                       # CPU: onnxruntime profiles + demucs
#   sudo ./install-linux.sh --openvino            # also the Intel OpenVINO profiles (CPU; GPU if /dev/dri is passed in)
#   sudo ./install-linux.sh --nvidia              # also an NVIDIA CUDA profile (needs the driver and /dev/nvidia*)
#   sudo ./install-linux.sh --reserve-cores 1     # leave a core for the server that shares this machine
#
# Creates /etc/maidong-worker.json (profiles; edit it) and /etc/maidong-worker.env (token, host, port),
# then starts maidong-worker.service on 127.0.0.1:8780. Re-running keeps both files.
set -euo pipefail

PREFIX=/opt/maidong-worker
DATA=/var/lib/maidong-worker
CONF=/etc/maidong-worker.json
ENVFILE=/etc/maidong-worker.env
USER_NAME=maidong-worker
OPENVINO=0
NVIDIA=0
RESERVE=0

while [ $# -gt 0 ]; do
  case "$1" in
    --openvino) OPENVINO=1 ;;
    --nvidia) NVIDIA=1 ;;
    --reserve-cores) RESERVE="${2:?--reserve-cores needs a number}"; shift ;;
    --prefix) PREFIX="${2:?}"; shift ;;
    -h|--help) sed -n '2,11p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }
HERE="$(cd "$(dirname "$0")" && pwd)"
CPU_INDEX=https://download.pytorch.org/whl/cpu

echo ">> packages"
need=()
command -v ffmpeg >/dev/null || need+=(ffmpeg)
python3 -m venv --help >/dev/null 2>&1 || need+=(python3-venv)
python3 -c 'import ensurepip' 2>/dev/null || need+=(python3-pip)
# diffq (a dependency of audio-separator) compiles from source on newer Pythons
[ -f "$(python3 -c 'import sysconfig;print(sysconfig.get_paths()["include"])')/Python.h" ] || need+=(python3-dev)
command -v gcc >/dev/null || need+=(gcc)
if [ "$OPENVINO" -eq 1 ] && ls /dev/dri/renderD* >/dev/null 2>&1; then
  need+=(intel-opencl-icd ocl-icd-libopencl1)      # compute runtime for the Intel GPU
fi
[ ${#need[@]} -eq 0 ] || { apt-get update && apt-get install -y "${need[@]}"; }

echo ">> user and folders"
id "$USER_NAME" >/dev/null 2>&1 || useradd --system --home "$DATA" --shell /usr/sbin/nologin "$USER_NAME"
for g in render video; do getent group "$g" >/dev/null && usermod -aG "$g" "$USER_NAME" || true; done
install -d -o "$USER_NAME" -g "$USER_NAME" "$DATA" "$DATA/models"
install -d "$PREFIX"
install -m 0644 "$HERE/worker.py" "$PREFIX/worker.py"
install -m 0644 "$HERE/bench.py" "$PREFIX/bench.py"
install -m 0644 "$HERE/sdr.py" "$PREFIX/sdr.py"

mkvenv() {   # mkvenv <name> <torch index or ''> <packages...>
  local name="$1" index="$2"; shift 2
  [ -d "$PREFIX/$name" ] || python3 -m venv "$PREFIX/$name"
  "$PREFIX/$name/bin/pip" install --upgrade pip
  # torch, torchvision and torchaudio must come from the same index: a CUDA torchvision next to a CPU torch
  # fails with "operator torchvision::nms does not exist"
  if [ -n "$index" ]; then "$PREFIX/$name/bin/pip" install --index-url "$index" torch torchvision torchaudio
  else "$PREFIX/$name/bin/pip" install torch torchvision torchaudio; fi
  "$PREFIX/$name/bin/pip" install "$@" audioread     # audioread is imported by audio-separator but not declared
}

echo ">> python environment: venv-ort (onnxruntime CPU, demucs)"
mkvenv venv-ort "$CPU_INDEX" "audio-separator[cpu]" demucs
if [ "$OPENVINO" -eq 1 ]; then
  echo ">> python environment: venv-ov (onnxruntime-openvino; replaces onnxruntime, so it needs its own venv)"
  mkvenv venv-ov "$CPU_INDEX" audio-separator onnxruntime-openvino
fi
if [ "$NVIDIA" -eq 1 ]; then
  echo ">> python environment: venv-cuda"
  mkvenv venv-cuda "" "audio-separator[gpu]"
fi

echo ">> settings"
if [ ! -f "$CONF" ]; then
  python3 - "$CONF" "$PREFIX" "$OPENVINO" "$NVIDIA" "$RESERVE" <<'PY'
import json, sys
conf, prefix, ov, nv, reserve = sys.argv[1], sys.argv[2], sys.argv[3] == "1", sys.argv[4] == "1", int(sys.argv[5])
py = lambda venv: "%s/%s/bin/python" % (prefix, venv)
models = {"mdx-hq": {"backend": "audio-separator", "model": "UVR-MDX-NET-Inst_HQ_3.onnx", "device": "cpu", "python": py("venv-ort")},
          "karaoke": {"backend": "audio-separator", "model": "UVR_MDXNET_KARA_2.onnx", "device": "cpu", "python": py("venv-ort")},
          "demucs": {"backend": "demucs", "model": "htdemucs", "device": "cpu", "python": py("venv-ort")}}
if ov:
    models["mdx-hq-ov"] = {"backend": "audio-separator", "model": "UVR-MDX-NET-Inst_HQ_3.onnx", "device": "openvino-cpu", "python": py("venv-ov")}
    models["mdx-hq-igpu"] = {"backend": "audio-separator", "model": "UVR-MDX-NET-Inst_HQ_3.onnx", "device": "openvino-gpu", "python": py("venv-ov")}
if nv:
    models["roformer-cuda"] = {"backend": "audio-separator", "device": "cuda", "python": py("venv-cuda")}
json.dump({"model_dir": "/var/lib/maidong-worker/models", "parallel": "auto", "reserve_cores": reserve, "reserve_mem_mb": 768,
           "default_model": "mdx-hq", "auto_order": ["mdx-hq"], "models": models}, open(conf, "w"), indent=2)
PY
  echo "created $CONF"
else
  echo "kept existing $CONF"
fi
if [ ! -f "$ENVFILE" ]; then
  umask 077
  cat > "$ENVFILE" <<ENV
WORKER_HOST=127.0.0.1
WORKER_PORT=8780
WORKER_TOKEN=$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')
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
echo "Profiles: $CONF. Run bench.py (see README) to measure them and write tuning.json into $DATA."
