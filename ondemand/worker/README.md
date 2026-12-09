# Split worker

Receives an audio file over HTTP, splits vocals from the instrumental, reports
progress, and returns the result. Standard library only, plus ffmpeg and a
separation backend. Runs on a Mac, or on Linux (a VM or an LXC) on CPU or an
NVIDIA GPU.

## Devices

`--device auto` (default, or `WORKER_DEVICE`) picks:

| Where | Device | Default model (audio-separator) |
|---|---|---|
| Apple Silicon Mac | `mps` | `model_bs_roformer_ep_317_sdr_12.9755.ckpt` |
| Linux with `/dev/nvidia*` or `nvidia-smi` | `cuda` | same Roformer |
| anything else | `cpu` | `UVR-MDX-NET-Inst_HQ_3.onnx` (faster; the Roformer is too slow on a CPU) |

Override with `--device` and `--model`. On `cpu` the worker hides GPUs from the
libraries. `--threads N` (`WORKER_THREADS`) caps CPU threads, which matters when
the worker shares a machine with the server. Expect a CPU split to take minutes
per song; the first speed estimate is 2x the audio length and then adapts to real jobs.

## Run on Linux or in an LXC (systemd)

```bash
sudo ./install-linux.sh --threads 4          # CPU
sudo ./install-linux.sh --gpu --threads 4    # NVIDIA GPU build
```

It installs ffmpeg and a venv under `/opt/maidong-worker`, creates
`/etc/maidong-worker.env` (a token is generated once), and starts
`maidong-worker.service` on `127.0.0.1:8780` at `Nice=10`. The server setting is
then just the address `127.0.0.1:8780` plus that token. To serve another machine,
set `WORKER_HOST=0.0.0.0` in the env file and keep the token.

GPU in an LXC: the host needs the NVIDIA driver, and the container needs the
`/dev/nvidia*` device nodes passed in and the same driver version in userland.
`audio-separator[gpu]` and a CUDA build of torch (for demucs) then use it.
That path is described from the docs and **has not been run**; AMD/ROCm is not supported here.

## Run by hand (Mac or anywhere)

```bash
brew install ffmpeg                                    # Linux: apt install ffmpeg
python3 -m venv ~/stems && source ~/stems/bin/activate
pip install "audio-separator[cpu]" onnxruntime-silicon # Mac. Linux CPU: "audio-separator[cpu]"; NVIDIA: "audio-separator[gpu]"
# or: pip install demucs
export WORKER_TOKEN=$(openssl rand -hex 16)
python3 worker.py --port 8780 --data-dir ~/maidong-worker
```

`./run.sh` does the last two lines. Open `http://<host>:8780/` for the status page
(add `?token=...` if a token is set). Try the pipeline without any model:
`python3 worker.py --backend fake`.

Backends: `audio-separator` (default), `demucs` (`htdemucs`), `fake` (ffmpeg
center-channel cancel, for tests only). The audio-separator and demucs backends
are written from their documented interfaces and **have not been run yet**; test
one song first.

## API

| Call | Purpose |
|---|---|
| `GET /health` | Backend, model, device, queue counts. No auth. |
| `POST /jobs?id=<id>&name=<file name>&format=mp3\|m4a&bitrate=256k&stems=instrumental[,vocals]&priority=10` | Body is the raw audio file with `Content-Length`. Returns `202` and the job. Posting an existing live id returns `200` with `existing: true`. Lower `priority` runs first. |
| `GET /jobs`, `GET /jobs/<id>` | Job state. |
| `GET /jobs/<id>/result?stem=instrumental` | The finished file. Supports `Range`. |
| `POST /jobs/<id>/priority?value=N` | Move a queued job. |
| `DELETE /jobs/<id>` | Cancel a queued or running job, or delete a finished one. |

Job fields: `state` (`queued`, `loading`, `separating`, `encoding`, `done`,
`failed`, `cancelled`), `stage`, `progress` (0 to 100), `position` and `eta_s`
(queued), `eta_s` (running), `duration_s`, `error`, `results`.

Notes:
* One job runs at a time (the GPU is the bottleneck); the rest queue by priority.
* `audio-separator` reports no progress, so progress while separating is estimated from a running average of past speed. Demucs and encoding report real progress.
* The input file is deleted once the split finishes. Finished jobs and their files are removed after `--retain-hours` (default 24); the LXC is expected to copy the result into its own cache.
* Jobs survive a restart: queued ones are re-queued, finished ones stay.
* Set a token. The worker listens on all interfaces by default (it warns if there is no token); bind `127.0.0.1` when the server is on the same machine.

## Tests

```bash
python3 -m unittest -v test_worker     # needs ffmpeg; uses the fake backend
```
