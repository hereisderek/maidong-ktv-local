# Split worker

Receives an audio file over HTTP, splits vocals from the instrumental, reports
progress, and returns the result. It runs on Linux (a VM or an LXC), Windows
with an NVIDIA GPU, or a Mac, on CPU, NVIDIA CUDA, Apple MPS or Intel OpenVINO.

The HTTP server uses only the Python standard library. The separation runs in
**runner** subprocesses (this same `worker.py --runner`), one per concurrent
job, each started with the Python of its model profile. That gives parallel jobs,
per-job thread and GPU limits, clean cancellation (the runner is killed) and the
freedom to keep each model in its own virtualenv (`onnxruntime` and
`onnxruntime-openvino` cannot share one).

## Model profiles and chains

A **profile** is one model on one device. Define as many as you like in the JSON
config (`worker.example.json`); a request picks one with `model=<name>`.

```json
"models": {
  "mdx-hq":  {"backend": "audio-separator", "model": "UVR-MDX-NET-Inst_HQ_3.onnx", "device": "cuda", "python": "C:/maidong-worker/venv/Scripts/python.exe"},
  "mdx-cpu": {"backend": "audio-separator", "model": "UVR-MDX-NET-Inst_HQ_3.onnx", "device": "cpu",  "python": "..."}
}
```

| Field | Meaning |
|---|---|
| `backend` | `audio-separator` (UVR MDX-Net and Roformer models), `demucs`, or `fake` (tests) |
| `model` | model file or name. Defaults: `UVR-MDX-NET-Inst_HQ_3.onnx` on cpu/openvino, the BS-Roformer on cuda/mps, `htdemucs` for demucs |
| `device` | `cpu`, `cuda`, `mps`, `openvino-cpu`, `openvino-gpu` |
| `gpu_id` | `auto` (default: the GPU with the most free VRAM) or a number in nvidia-smi order |
| `python` | interpreter that has this backend installed (default: the worker's own) |
| `threads` | CPU threads for this profile (0 = automatic) |
| `mem_mb`, `vram_mb` | memory estimates for scheduling (0 = measured or default; `bench.py` measures them) |
| `slots` | max concurrent jobs of this profile (0 = unlimited) |
| `separator_args` | extra arguments for audio-separator's `Separator(...)`, e.g. `{"mdx_params": {"overlap": 0.1}}` |
| `enabled` | `false` takes it out without deleting it |

A **chain** is a named fallback order. A request for `model=best` tries the
profiles of that chain in order and uses the first one that can start now, so a
free GPU is used when there is one and the CPU otherwise:

```json
"chains": {"best": ["roformer", "mdx-hq", "mdx-cpu"], "fast": ["mdx-hq", "mdx-cpu"]},
"default_model": "best"
```

`auto` is always a chain (`auto_order`, default: all profiles). `GET /models` lists
profiles and chains.

**Profiles that cannot run here are skipped, not fatal.** A `cuda` profile on a
machine with no NVIDIA GPU, a `python` path that does not exist, `mps` off a Mac,
`openvino-gpu` without `/dev/dri` are marked unavailable (reason in `/models`,
`/health` and the startup log), dropped from chains, and refused with `409` if
requested directly. So one config file can be shared between a GPU PC and a CPU-only LXC.

Without a config file the worker builds a single profile `default` from the flags
`--backend --model --device --threads` (device `auto`: Apple Silicon is `mps`, an
NVIDIA GPU is `cuda`, anything else `cpu`).

## Scheduling: parallel jobs

`parallel` is `auto` or a number (the cap on concurrent jobs). A queued job starts when:

* **CPU:** the CPU thread budget (`cpu_threads`, default all cores, minus `reserve_cores`) has room for its threads. Threads per job come from `tuning.json` (written by `bench.py`), else two jobs on 4+ cores.
* **GPU:** the chosen GPU has a free slot (`gpu_slots`, default 1 per GPU) and enough free VRAM. Free VRAM is read from `nvidia-smi`, so other programs' use counts, and `reserve_vram_mb` is kept free. Each CUDA runner is pinned to its GPU through `CUDA_VISIBLE_DEVICES`.
* **Memory:** free RAM minus `reserve_mem_mb` covers the model, using the memory measured on earlier jobs. Idle models of other profiles are unloaded to make room. A job is never starved: with nothing running it starts regardless.

A blocked job does not stop a later one that can run, so a GPU job and a CPU job
overlap. Models stay loaded for `idle_unload_s` (300) after use. With a number
instead of `auto`, `parallel` caps concurrency and splits the CPU budget evenly.

## Install

### Windows with an NVIDIA GPU

```powershell
winget install Gyan.FFmpeg            # then open a new PowerShell
.\install-windows.ps1                 # C:\maidong-worker, torch with CUDA 12.8, GPU profiles
C:\maidong-worker\run.ps1
```

It needs Python 3.11/3.12 (py launcher) and the NVIDIA driver. Options: `-Prefix`,
`-CudaIndex` (another torch CUDA build), `-Listen -OpenFirewall` (serve other
machines), `-Autostart` (start at logon). The config it writes has the profiles
`roformer`, `mdx-hq`, `karaoke`, `demucs` on `cuda`, CPU fallbacks, and the chains
`best`, `fast`, `karaoke`; model processes run at low priority so the PC stays usable.
**Not yet tested on a real Windows machine.**

### Linux or an LXC (systemd)

```bash
sudo ./install-linux.sh --reserve-cores 1      # CPU profiles
sudo ./install-linux.sh --openvino             # + Intel OpenVINO profiles
sudo ./install-linux.sh --nvidia               # + NVIDIA CUDA profile (driver and /dev/nvidia* needed)
```

It installs ffmpeg and virtualenvs under `/opt/maidong-worker`, writes
`/etc/maidong-worker.json` (profiles) and `/etc/maidong-worker.env` (token), and
starts `maidong-worker.service` on `127.0.0.1:8780` at `Nice=10`. The server setting
is the address `127.0.0.1:8780` plus that token. GPU in an LXC: the host needs the
driver and the container the `/dev/nvidia*` nodes. Described from the docs, not run.

### By hand (any OS)

```bash
python3 -m venv ~/stems && source ~/stems/bin/activate
pip install torch torchvision torchaudio        # use one index for all three, e.g. --index-url .../whl/cpu
pip install "audio-separator[cpu]" demucs audioread       # NVIDIA: audio-separator[gpu]
export WORKER_TOKEN=$(openssl rand -hex 16)
python3 worker.py --config worker.json          # or: python3 worker.py --backend fake   (no models, for a trial)
```

Open `http://<host>:8780/` for the status page (add `?token=...` if a token is set).
Two things the packages do not tell you: install `torch`, `torchvision` and
`torchaudio` from the same index (a CUDA `torchvision` next to a CPU `torch` fails with
`operator torchvision::nms does not exist`), and install `audioread` (imported, not declared).
`diffq`, a dependency, compiles from source on Python 3.13 and needs `python3-dev`; Python 3.12 has the headers in uv's builds.

## Docker

One image, three targets. Build from this folder (the image is not published anywhere):

```bash
docker build --target cpu      -t maidong-worker:cpu .        # any machine
docker build --target cuda     -t maidong-worker:cuda .       # NVIDIA GPU
docker build --target openvino -t maidong-worker:openvino .   # Intel CPU/iGPU
```

Run it with one command. `/data` holds the downloaded models (about 1 GB, so keep it
as a volume) and finished jobs; the token is required by the clients.

```bash
docker run -d --name worker --restart unless-stopped -p 8780:8780 \
  -e WORKER_TOKEN=change-me -v worker-data:/data maidong-worker:cpu
curl http://localhost:8780/health
```

Without a mounted config the image uses `docker/worker.docker.json`: profiles `roformer`,
`mdx-hq`, `karaoke` (GPU), `mdx-hq-ov-gpu`, `*-cpu` and `demucs`, and the chains `best`,
`fast`, `karaoke`. Profiles for hardware the container does not have are marked
unavailable and skipped, so the same image and config work everywhere. To use your own
profiles add `-v ./worker.json:/config/worker.json:ro`. Settings can also come from
environment variables: `WORKER_TOKEN`, `WORKER_PORT`, `WORKER_PARALLEL` (`auto` or a number),
`WORKER_RESERVE_CORES`, `WORKER_CPU_THREADS`, `WORKER_RESERVE_MEM_MB`, `WORKER_RESERVE_VRAM_MB`,
`WORKER_IDLE_UNLOAD_S`, `WORKER_RETAIN_HOURS`.

Images are published as `ghcr.io/hereisderek/maidong-worker:{cpu,cuda,openvino}` by `.github/workflows/ondemand-worker-docker.yml`. Examples (compose files in `docker/examples/`, see its README):

| Setup | Command | Notes |
|---|---|---|
| Linux server, NAS or LXC, CPU | `docker run -d -p 8780:8780 -e WORKER_TOKEN=x -e WORKER_RESERVE_CORES=1 --memory 6g --cpus 3 -v worker-data:/data maidong-worker:cpu` | `--memory` and `--cpus` cap the container; the scheduler reads these cgroup limits (CPU quota and memory), so it sizes parallel jobs to the container. |
| Linux with an NVIDIA GPU | `docker run -d --gpus all -p 8780:8780 -e WORKER_TOKEN=x -v worker-data:/data maidong-worker:cuda` | Needs the NVIDIA driver and container toolkit on the host. `--gpus device=1` pins one GPU. |
| Windows PC with an NVIDIA GPU | same command in PowerShell with Docker Desktop (WSL2 backend) | The GPU is visible in WSL2 with a current driver. The native install (`install-windows.ps1`) avoids the VM and is the lighter choice. |
| Intel N100 or Core mini PC | `docker run -d --device /dev/dri --group-add video --group-add render -p 8780:8780 -e WORKER_TOKEN=x -v worker-data:/data maidong-worker:openvino` | MDX models only. Use `--device /dev/dri/renderD129` to pick an SR-IOV function. |
| Mac (Apple Silicon) | `docker run ... maidong-worker:cpu` | Runs CPU in a Linux VM with no MPS. Run `worker.py` natively for the M-series GPU. |
| Next to the catalog service (Windows: `compose.windows-all-in-one.yml`) | `docker/examples/compose.linux-all-in-one.yml` | Same compose network, no published port. |

None of the three images has been built or run yet (no Docker host was available). The `cuda` image uses NVIDIA's cuDNN runtime base because `onnxruntime-gpu`
needs those libraries; the `openvino` image installs `onnxruntime-openvino` over `onnxruntime`.

## Intel iGPU (OpenVINO)

Only the ONNX models (`*.onnx`, the MDX-Net family) can use `openvino-gpu` or
`openvino-cpu`; Roformer and Demucs are PyTorch. It needs `onnxruntime-openvino`
instead of `onnxruntime` (its own virtualenv) and, for the GPU, Intel's compute runtime
(`intel-opencl-icd`) and a `/dev/dri` node in the container. See the benchmark below
for whether it pays off on a given CPU.

## API

| Call | Purpose |
|---|---|
| `GET /health` | Resources, free memory, GPUs, models, unavailable models. No auth. |
| `GET /models` | Profiles (device, measured speed and memory, availability) and chains. |
| `POST /jobs?id=<id>&name=<file name>&model=<profile, chain or auto>&format=mp3\|m4a&bitrate=256k&stems=instrumental[,vocals]&priority=10` | Body is the raw audio file with `Content-Length`. Returns `202` and the job. An existing live id returns `200` with `existing: true`. Lower `priority` runs first. `400` unknown model, `409` model unavailable here. |
| `GET /jobs`, `GET /jobs/<id>` | Job state. |
| `GET /jobs/<id>/result?stem=instrumental` | The finished file. Supports `Range`. |
| `POST /jobs/<id>/priority?value=N` | Move a queued job. |
| `DELETE /jobs/<id>` | Cancel a queued or running job, or delete a finished one. |

Job fields: `state` (`queued`, `loading`, `separating`, `encoding`, `done`, `failed`,
`cancelled`), `stage`, `progress` (0 to 100), `position` and `eta_s` (queued), `eta_s`
(running), `model` (as requested), `model_used`, `device`, `duration_s`, `error`, `results`.

Notes:
* `audio-separator` reports no progress, so progress while separating is estimated from the measured speed of earlier jobs per profile. Demucs and encoding report real progress.
* The input file is deleted once the split finishes. Finished jobs and their files are removed after `retain_hours` (24); the LXC is expected to copy the result into its own cache.
* Jobs survive a restart: queued ones are re-queued, finished ones stay. Changing profiles needs a restart.
* Set a token. With no token and a non-local `host` the worker warns at startup.

## Benchmark

`bench.py` measures every profile of a config on a short clip and recommends scheduler
settings:

```bash
python3 bench.py --config worker.json --input clip.wav --reference clip_ref_inst.wav \
    --metric-python /path/to/python-with-numpy --tuning-out data/tuning.json
```

Per profile: model load time, cold and warm run, **rtf** (seconds of work per second
of audio; below 1 is faster than playback), peak RAM and VRAM, and, if you pass the
official instrumental of the same clip as `--reference`, **SI-SDR** quality in dB
(`sdr.py` aligns the two first). CPU profiles are also run 2 and 4 jobs at a time to
find the best parallelism. `tuning.json` is read by the worker.

### Measured: Intel N100 (4 cores), 40 s clip, CPU only

rtf = seconds of work per second of audio (lower is faster). SI-SDR against the official instrumental.

| Profile | rtf, 4 threads | Peak RAM | SI-SDR | Best parallelism (throughput) |
|---|---|---|---|---|
| `UVR_MDXNET_KARA_2` (onnxruntime) | 1.43 | 2.2 GB | 10.9 dB | 2 jobs x 2 threads (1.18x realtime) |
| `UVR-MDX-NET-Inst_HQ_3` (onnxruntime) | 2.34 | 3.0 GB | 12.4 dB | 2 jobs x 2 threads (0.73x) |
| `UVR-MDX-NET-Inst_HQ_3` (OpenVINO CPU) | 2.39 | 2.9 GB | 12.4 dB | no gain over onnxruntime |
| `htdemucs` | 2.21 | 1.1 GB | 12.0 dB | 4 jobs x 1 thread (0.62x) |

A 4-minute song takes about 9 minutes with HQ_3 or 6 minutes with KARA_2 on this CPU, so a queued
song needs a few songs of lead time. OpenVINO on the CPU gives nothing over onnxruntime; the Intel
iGPU and Roformer on CPU were not measured. Two jobs at once give 1.4 to 1.7x the throughput of one.

## Tests

```bash
python3 -m unittest -v test_worker     # needs ffmpeg; uses the fake backend, no models
```
