# Mac worker

Receives an audio file over HTTP, splits vocals from the instrumental, reports
progress, and returns the result. Standard library only, plus ffmpeg and a
separation backend. Built for an Apple Silicon Mac but runs anywhere.

## Run

```bash
brew install ffmpeg
python3 -m venv ~/stems && source ~/stems/bin/activate
pip install "audio-separator[cpu]" onnxruntime-silicon      # backend: audio-separator (default)
# or: pip install demucs                                     # backend: demucs
export WORKER_TOKEN=$(openssl rand -hex 16)                  # the LXC sends this as a bearer token
python3 worker.py --port 8780 --data-dir ~/maidong-worker
```

`./run.sh` does the last two lines. Open `http://<mac>:8780/` for the status page
(add `?token=...` if a token is set). Try the pipeline without any model:
`python3 worker.py --backend fake`.

Backends: `audio-separator` (default model `model_bs_roformer_ep_317_sdr_12.9755.ckpt`,
override with `--model`), `demucs` (`htdemucs`, device `mps` on Apple Silicon),
`fake` (ffmpeg center-channel cancel, for tests only).
The audio-separator and demucs backends are written from their documented
interfaces and **have not been run yet**; test one song first.

## API

| Call | Purpose |
|---|---|
| `GET /health` | Backend, model, queue counts. No auth. |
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
* Set a token. The worker listens on all interfaces by default.

## Tests

```bash
python3 -m unittest -v test_worker     # needs ffmpeg; uses the fake backend
```
