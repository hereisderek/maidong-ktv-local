# Compose examples

Images: `ghcr.io/hereisderek/maidong-worker:{cpu,cuda,openvino}`, built by the GitHub Action on every
change to `ondemand/worker/`. Each file also has a `build:` block when you would rather build locally
(`docker compose up -d --build`). Change `WORKER_TOKEN` in every file.

| File | Use |
|---|---|
| `compose.cpu.yml` | worker only, any machine, CPU |
| `compose.nvidia.yml` | worker only, NVIDIA GPU (Linux, or Windows with Docker Desktop) |
| `compose.intel-igpu.yml` | worker only, Intel iGPU through OpenVINO (Linux host) |
| `compose.windows-all-in-one.yml` | service and worker on one Windows PC with an NVIDIA GPU |
| `compose.linux-all-in-one.yml` | service and worker on one Linux host, CPU |
| `compose.remote-worker.yml` | service on an always-on box, worker on another machine |

The catalog `service` is not written yet (`ondemand/service/`); the files that include it will not start
until it exists. The worker-only files work now.
