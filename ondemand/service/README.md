# On-demand service

Serves a Maidong KTV network catalog for a music library and makes instrumentals on demand through
the worker (`../worker`). Standard library only, Python 3.9+.

```bash
python3 service.py --music-dir /srv/music --cache-dir /srv/music-instrumentals \
    --worker-url 127.0.0.1:8780 --worker-token <worker token> --token <service token>
```

Then give the app the catalog URL in its network-library setting: `http://<this host>:8080/catalog.json`.
Open `http://<this host>:8080/` for a status page (library counts, worker state, job progress).

## How it works

1. **Sources.** Each source (today a local folder; Subsonic/Navidrome next) is scanned into one SQLite index (`DATA_DIR/index.sqlite`).
   The catalog and every API are served from the index, never from the files directly.
2. **Scans.** A *cheap* scan every 5 minutes lists the folders and looks only into those whose modification time changed.
   A *full* scan every 24 hours checks every file. Both run per source, in parallel. `POST /api/rescan?full=1` starts one on
   demand. Embedded tags are read afterwards in the background (needs the optional `mutagen`; otherwise names come from the path).
   A folder that cannot be listed never deletes its songs from the index.
3. **Names.** `Artist/Album/03 Title.ext` or `Artist - Title.ext`; a `.lrc` next to a song is its lyrics. Files named as
   instrumentals (`(伴奏)`, `(Instrumental)`, `(Karaoke Version)`, `(Off Vocal)`) are paired with the vocal version in the
   same folder and used as its backing track; they are not listed twice and never split.
4. **Search text.** For the app's search box each song gets `pinyin` (initials such as `azxyq`) and `pinyinFull`, built from
   `pinyin.json` (Unicode Unihan data, see `tools/gen_pinyin.py`), no package needed. Characters with several readings give
   a few space-separated variants. Without the file the fields are left out and the app falls back to its own.
5. **Playing a song.** The app downloads `/song/<id>/main`. If no backing track exists the service sends the song to the worker
   and sends the main file **slowly, in step with the conversion progress**: the share of the file sent follows the share
   converted, so the app's download bar shows the real progress, at least 16 KB every 5 s so its stall watchdog (25 s)
   stays quiet, and the last bytes only once the split is done. Then `/accompany` is answered from the cache, and if the
   split failed it answers 404 and the song plays with its original track.
6. **Cache.** Results are saved as `<cache dir>/<source>/<library path>.accompany.mp3`, mirroring the library, and are
   checked before any conversion. They survive restarts and can be reused by other tools.

## Checking the sources

`GET /api/sources` (token) asks every source in parallel whether it is reachable (with latency and a detail line), and
reports its song count, last scan and any scan error. `POST /api/sources/check` does the same. The status page `/` shows
the table, the worker and the running jobs.

## Logging

Off by default. Turn it on with `SERVICE_LOG=info` (or `1`, `debug`, `warning`); `SERVICE_LOG_FILE=/data/service.log` also writes a
rotating file. `info` covers startup, scans (counts and timings), source checks and every job; `debug` adds one line per HTTP
request (`req#12 GET /song/... -> 200 41 ms`), per scanned folder, per database batch and the pacing steps.

## Worker address

`--worker-url` takes one or more addresses separated by commas, tried in order: IP, hostname, Tailscale name
(`192.168.1.50:8780,pc.lan:8780,pc.tailnet.ts.net:8780`). The first one that answers `/health` is used and rechecked
every 30 s or after an error. Switching the worker to another machine is a change to this setting.

## Settings

Command line > environment > `--config` JSON file (same key names, lower case).

| Option / env | Default | Meaning |
|---|---|---|
| `--music-dir` / `MUSIC_DIR` | required | The library. |
| `--data-dir` / `DATA_DIR` | `./data` (`/data` in Docker) | The index database. |
| `SERVICE_LOG`, `SERVICE_LOG_FILE` | off | See Logging. |
| `SCAN_INTERVAL_S` (300), `FULL_SCAN_HOURS` (24), `PINYIN_FILE` | | Scan schedule; another pinyin table. |
| `--cache-dir` / `CACHE_DIR` | `<music dir>-instrumentals` beside it | Where instrumentals are saved. May be inside the library; it is skipped when scanning. |
| `--worker-url` / `WORKER_URL` | `127.0.0.1:8780` | Worker address(es). |
| `--worker-token` / `WORKER_TOKEN` | | Worker bearer token. |
| `--token` / `SERVICE_TOKEN` | | Needed for `/api/*`. The catalog and song files stay open on the LAN because the app cannot send a token. |
| `--public-url` / `PUBLIC_URL` | from the request | Base URL written into `catalog.json`. Set it behind a reverse proxy. |
| `--model` / `WORKER_MODEL` | worker default | A worker profile, chain (`best`, `fast`) or `auto`. |
| `--format` / `CACHE_FORMAT` | `mp3` | `mp3` or `m4a`. The app recognises both as sidecars. |
| `CACHE_BITRATE`, `MAX_UPLOADS` (2), `POLL_S`, `RETRY_S` (60), `JOB_TIMEOUT_S`, `PACE_BYTES` (16384), `PACE_INTERVAL` (5), `PACE_MAX_S`, `ACCOMPANY_WAIT_S` (20) | | Tuning. |
| `--original-url` / `ORIGINAL_URL` | off | Also add `originalUrl` to each entry. Whether the app needs it for audio-only songs is not verified. |

## API

| Call | Purpose |
|---|---|
| `GET /catalog.json` | The app's network library: `id, title, singer, album, category, language, pinyin, url, accompanyUrl, lyricUrl`. |
| `GET /song/<id>/main`, `/original`, `/accompany`, `/lyric` | Song files; Range supported except on the paced `main`. |
| `GET /api/status` | Counts, sources, worker health, jobs (token). |
| `GET /api/sources`, `POST /api/sources/check` | Reachability and state of each source (token). |
| `GET /api/search?q=` | Search the index by title, singer, album or pinyin (token). |
| `POST /api/prefetch?ids=a,b` or `?all=1&limit=50` | Split songs ahead of time at low priority (token). |
| `POST /api/rescan?source=&full=1&wait=1` | Scan now, one source or all (token). |

## Not done yet

* Only local folders are a source so far. Next: Subsonic/Navidrome (synced) and octo-fiesta (search only), then several workers.
* No own Subsonic API yet, and no automatic prefetch ordered by what you play.
* `category` is always `全部`; `language` is guessed from the script.
* Not tested with the app on a device. Unknown until then: whether the app's download manager accepts the slow download
  (it has a 25 s stall watchdog), and whether the backing-track sidecar is fetched on that download path.

## Tests

```bash
python3 -m unittest -v test_service     # needs ffmpeg; starts a real worker with the fake backend
```
