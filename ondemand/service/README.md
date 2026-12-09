# On-demand service

Serves a Maidong KTV network catalog for a music library and makes instrumentals on demand through
the worker (`../worker`). Standard library only, Python 3.9+.

```bash
python3 service.py --music-dir /srv/music --cache-dir /srv/music-instrumentals \
    --worker-url 127.0.0.1:8780 --worker-token <worker token> --token <service token>
```

Then give the app the catalog URL in its network-library setting: `http://<this host>:8080/catalog.json`.
Open `http://<this host>:8080/` for a status page (library counts, worker state, job progress).

## How a song gets its instrumental

1. The scan lists every audio/video file under the library. Names come from the path: `Artist/Album/03 Title.ext`
   or `Artist - Title.ext`. A `.lrc` next to a song becomes its lyrics.
2. Files already named as instrumentals (`(伴奏)`, `(Instrumental)`, `(Karaoke Version)`, `(Off Vocal)`) are paired
   with the vocal version in the same folder and used as its accompaniment. They are not listed twice and never split.
3. The app taps a song and downloads `/song/<id>/main`. If no instrumental exists, the service sends the job and the
   song to the worker and **sends the main file slowly** (1 KB every 5 s) until the worker is done, so the app's 30 s
   read timeout never fires. It then sends the rest at full speed.
4. The app asks for `/song/<id>/accompany`: answered from the cache folder. If the split is still running the service
   waits up to 20 s and then answers 503 with `Retry-After`. If the split failed it answers 404 and the song plays
   with its original track.
5. Results are saved as `<cache dir>/<library path>.accompany.mp3`, mirroring the library, so they survive restarts and
   can be reused by other tools.

## Worker address

`--worker-url` takes one or more addresses separated by commas, tried in order: IP, hostname, Tailscale name
(`192.168.1.50:8780,pc.lan:8780,pc.tailnet.ts.net:8780`). The first one that answers `/health` is used and rechecked
every 30 s or after an error. Switching the worker to another machine is a change to this setting.

## Settings

Command line > environment > `--config` JSON file (same key names, lower case).

| Option / env | Default | Meaning |
|---|---|---|
| `--music-dir` / `MUSIC_DIR` | required | The library. |
| `--cache-dir` / `CACHE_DIR` | `<music dir>-instrumentals` beside it | Where instrumentals are saved. May be inside the library; it is skipped when scanning. |
| `--worker-url` / `WORKER_URL` | `127.0.0.1:8780` | Worker address(es). |
| `--worker-token` / `WORKER_TOKEN` | | Worker bearer token. |
| `--token` / `SERVICE_TOKEN` | | Needed for `/api/*`. The catalog and song files stay open on the LAN because the app cannot send a token. |
| `--public-url` / `PUBLIC_URL` | from the request | Base URL written into `catalog.json`. Set it behind a reverse proxy. |
| `--model` / `WORKER_MODEL` | worker default | A worker profile, chain (`best`, `fast`) or `auto`. |
| `--format` / `CACHE_FORMAT` | `mp3` | `mp3` or `m4a`. The app recognises both as sidecars. |
| `CACHE_BITRATE`, `MAX_UPLOADS` (2), `POLL_S`, `RETRY_S` (60), `JOB_TIMEOUT_S`, `PACE_BYTES` (1024), `PACE_INTERVAL` (5), `PACE_MAX_S`, `ACCOMPANY_WAIT_S` (20), `RESCAN_MINUTES` (30) | | Tuning. |
| `--original-url` / `ORIGINAL_URL` | off | Also add `originalUrl` to each entry. Whether the app needs it for audio-only songs is not verified. |

## API

| Call | Purpose |
|---|---|
| `GET /catalog.json` | The app's network library: `id, title, singer, album, category, language, pinyin, url, accompanyUrl, lyricUrl`. |
| `GET /song/<id>/main`, `/original`, `/accompany`, `/lyric` | Song files; Range supported except on the paced `main`. |
| `GET /api/status` | Counts, worker health, jobs (token). |
| `POST /api/prefetch?ids=a,b` or `?all=1&limit=50` | Split songs ahead of time at low priority (token). |
| `POST /api/rescan` | Rescan the library (token). It is also rescanned every 30 minutes. |

## Not done yet

* `pinyin` is empty, so the app's pinyin search does not work on these entries (needs a pinyin library or a lookup).
* Singer, album and title come from the path, not from tags. `category` is always `全部`; `language` is guessed from the script.
* No automatic prefetch of the app's queue (the app only asks for a song when it is tapped).
* Not tested with the app on a device.

## Tests

```bash
python3 -m unittest -v test_service     # needs ffmpeg; starts a real worker with the fake backend
```
