# Split worker image. Build one of three targets from this folder:
#   docker build --target cpu      -t maidong-worker:cpu .       # any machine, CPU only
#   docker build --target cuda     -t maidong-worker:cuda .      # NVIDIA GPU (needs the NVIDIA container toolkit)
#   docker build --target openvino -t maidong-worker:openvino .  # Intel CPU/iGPU for the ONNX models
# Run:  docker run -d -p 8780:8780 -e WORKER_TOKEN=secret -v worker-data:/data maidong-worker:cpu

# ---------------------------------------------------------------- cpu
FROM python:3.12-slim AS cpu
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONUTF8=1
# torch, torchvision and torchaudio must come from the same index
# gcc only for the pip step: the demucs dependency diffq has no wheel and compiles
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev \
 && pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch torchvision torchaudio \
 && pip install --no-cache-dir "audio-separator[cpu]" demucs audioread \
 && apt-get purge -y gcc libc6-dev && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*
COPY worker.py bench.py sdr.py /app/
COPY docker/worker.docker.json /app/worker.docker.json
COPY docker/entrypoint.sh /app/entrypoint.sh
ENV WORKER_DATA=/data HF_HOME=/data/hf XDG_CACHE_HOME=/data/cache
VOLUME /data
EXPOSE 8780
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD python -c "import urllib.request as u;u.urlopen('http://127.0.0.1:8780/health',timeout=4)"
ENTRYPOINT ["/app/entrypoint.sh"]

# ---------------------------------------------------------------- cuda
# onnxruntime-gpu needs the CUDA and cuDNN libraries, so this uses NVIDIA's runtime image.
FROM nvidia/cuda:12.8.1-cudnn-runtime-ubuntu24.04 AS cuda
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-venv ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONUTF8=1 NVIDIA_VISIBLE_DEVICES=all NVIDIA_DRIVER_CAPABILITIES=compute,utility
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev python3-dev \
 && pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cu128 torch torchvision torchaudio \
 && pip install --no-cache-dir "audio-separator[gpu]" demucs audioread \
 && apt-get purge -y gcc libc6-dev python3-dev && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*
COPY worker.py bench.py sdr.py /app/
COPY docker/worker.docker.json /app/worker.docker.json
COPY docker/entrypoint.sh /app/entrypoint.sh
ENV WORKER_DATA=/data HF_HOME=/data/hf XDG_CACHE_HOME=/data/cache
VOLUME /data
EXPOSE 8780
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD python -c "import urllib.request as u;u.urlopen('http://127.0.0.1:8780/health',timeout=4)"
ENTRYPOINT ["/app/entrypoint.sh"]

# ---------------------------------------------------------------- openvino
# MDX (.onnx) models on Intel CPU or iGPU. Pass the GPU in with --device /dev/dri.
FROM ubuntu:24.04 AS openvino
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-venv ffmpeg ca-certificates intel-opencl-icd \
 && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONUTF8=1
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev python3-dev \
 && pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch torchvision torchaudio \
 && pip install --no-cache-dir "audio-separator[cpu]" demucs audioread \
 && pip uninstall -y onnxruntime && pip install --no-cache-dir onnxruntime-openvino \
 && apt-get purge -y gcc libc6-dev python3-dev && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*
COPY worker.py bench.py sdr.py /app/
COPY docker/worker.docker.json /app/worker.docker.json
COPY docker/entrypoint.sh /app/entrypoint.sh
ENV WORKER_DATA=/data HF_HOME=/data/hf XDG_CACHE_HOME=/data/cache
VOLUME /data
EXPOSE 8780
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD python -c "import urllib.request as u;u.urlopen('http://127.0.0.1:8780/health',timeout=4)"
ENTRYPOINT ["/app/entrypoint.sh"]
