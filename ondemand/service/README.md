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

## Sources

`MUSIC_DIR` is the one-line setup (one local source). A complete sample file with every key is `service.example.json`; point `SERVICE_CONFIG` (or `--config`) at your copy. For more, give `sources` in the `--config` JSON file:

```json
{"sources": [
  {"name": "local",  "type": "local",    "path": "/music"},
  {"name": "navi",   "type": "subsonic", "url": "http://saltbox:4533", "user": "me", "password": "..."},
  {"name": "octo",   "type": "subsonic", "url": "https://octo.example.org", "api_key": "...", "search_only": true},
  {"name": "jf",     "type": "jellyfin", "url": "http://jellyfin:8096", "api_key": "${JF_API_KEY}", "flavor": "jellyfin", "video": true},
  {"name": "yt",     "type": "youtube",  "ytdlp": "/opt/tools/yt-dlp/yt-dlp", "max_height": 720, "search_limit": 10, "cache_days": 7,
   "js_runtime": "node:/usr/bin/node", "cookies_file": ""}
]}
```

* **local**: a folder, scanned as described above.
* **subsonic** (Navidrome, Airsonic, ...): synced into the index by paging `search3`. The cheap scan only asks `getScanStatus`
  and re-reads everything when its song count or last-scan time changed. If the server is down or returns no songs, the songs
  already indexed stay. Auth is token + salt (`password`) or `api_key` (OpenSubsonic). The audio is downloaded to
  `<data dir>/staging` when a song is played or split.
  Formats: the Android app plays mp3/aac/m4a only (its bundled ffmpeg has no FLAC, WAV or OGG demuxer). A song in any other format
  is fetched through the server's own transcoder (`stream?format=mp3&maxBitRate=256`) and served as `.mp3`; the split gets that
  MP3 too. Per source: `"transcode": "mp3"` (default; `""` turns it off) and `"transcode_bitrate": 256`.
  `HEAD /song/<id>/<kind>` answers headers only (the app's downloader sends it first) and never starts a fetch or a job.
  Lyrics: every Subsonic song has a `lyricUrl`; the first `/song/<id>/lyric` request asks `getLyricsBySongId` (synced lines
  become `[mm:ss.xx]text`, the entry in the song's language first, then any synced, then unsynced) and then the legacy
  `getLyrics`. The result is cached as `<cache dir>/<source>/_lyrics/<id>.lrc`; no lyrics gives 404 (remembered for 1 h, a
  failed request for 30 s only). A server without the endpoint is skipped quietly. The scan makes no lyrics requests.
* **jellyfin** (Jellyfin 10.8+, also Emby 4.x with `"flavor": "emby"`; one source type): `GET /Items?Recursive=true&IncludeItemTypes=Audio,MusicVideo`
  paged with `StartIndex`/`Limit`. Auth is an `api_key`, or `user` + `password` (`/Users/AuthenticateByName`, renewed on a 401);
  the token is sent in a header (`Authorization: MediaBrowser ... Token=` for Jellyfin, `X-Emby-Token` for Emby, which also lives
  under `/emby`), never in a URL. Options: `"video": true` (default; `false` = music only), `"search_only"`, `"transcode"`
  (default `mp3`, `""` = off) and `"transcode_bitrate"` (kbit/s, default 256).
  The cheap scan compares the total count and the number of items saved since the last scan (`MinDateLastSaved`, time taken from
  the server's `Date` header); a difference re-reads everything.
  Audio other than mp3/aac/m4a is fetched through the server's transcoder (`/Audio/<id>/stream?audioCodec=mp3`) and served as `.mp3`.
  Videos (MusicVideo; a `.mp4/.mkv/.mov/.ts/.avi` file, anything else becomes `.mp4`) are downloaded as the original
  (`/Items/<id>/Download`, else the static stream). If the server reports codecs the app cannot play (not h264/hevc with aac/mp3) or
  the container must change, the local ffmpeg converts the file; without ffmpeg that song fails with a clear message.
  Lyrics: `GET /Audio/<id>/Lyrics` (Jellyfin 10.9+) becomes LRC (`[mm:ss.xx]` when synced), cached like Subsonic lyrics; 404 = none.
  Tested against a real Emby 4.10 server (7,202 audio items; scan 2.6 s; FLAC fetched as a server-side MP3 transcode; an mp4 h264+aac
  fetched as is). Two options came out of that: `"item_types": ["Audio","Episode"]` (a library of downloaded videos is typed
  Episode or Video, not MusicVideo) and `"exclude_paths": ["/library.old/"]` (items whose server-side Path contains one of these
  strings are skipped; a folder whose files are gone answers 404/500 on every fetch). Excluded items do not force a full rescan.
* **search_only** (octo-fiesta): nothing is synced. `GET /api/search?q=` asks the server and adds the matches to the index, so
  they appear in the catalog and can be played.
  octo appends the search text to the artist of external hits (`Jay Chou, qingtian`); trailing artist parts equal to the
  query are dropped before indexing. Rows polluted earlier are fixed when a search returns the same song again.

* **youtube** (spike, search only): `GET /api/search?q=` runs `yt-dlp -J --flat-playlist ytsearchN:<q>` and adds the matches
  (video id as remote id; title and artist parsed from names like `Artist - Title (Official MV)`, noise words removed; album
  `YouTube MV`; mixes over 15 min, live streams and channels skipped) to the index. The same query is answered from memory for
  10 min. A played song is downloaded as H.264/AAC mp4 into `<data dir>/staging/<name>/<id>.mp4` (up to `max_height`, default 720;
  format `bv*[vcodec^=avc1][height<=H]+ba[ext=m4a]/b[ext=mp4][height<=H]`, merged by ffmpeg), once per video id, and served as
  `video/mp4` with the real Content-Length. The app plays the video with its original audio; the split worker takes the audio
  and `/accompany` is made as for any song. Files unused for `cache_days` (default 7) are deleted. Options: `ytdlp` (path),
  `max_height`, `search_limit`, `cache_days`, `cookies_file`, `js_runtime` (e.g. `node:/usr/bin/node`), `player_client`
  (passed as `--extractor-args youtube:player_client=`), `proxy`. Failures reach the app as the usual 502: sign-in/bot check,
  HTTP 403, no JavaScript runtime, missing ffmpeg, format not available, rate limit. `GET /api/sources` shows the yt-dlp version,
  the JS runtime and whether ffmpeg is there.
  Needs outside the standard library: the official `yt-dlp` single-file binary (it bundles the EJS solver scripts), **ffmpeg**
  (merging), and since yt-dlp 2025.11.12 a **JavaScript runtime** (Deno 2.3+ is the default; Node 22+ needs `js_runtime`). Update
  it often (`yt-dlp -U`): YouTube changes break it every few weeks.
  **Legal and use:** YouTube's Terms of Service forbid downloading videos, and the videos are usually copyrighted. This source is
  a personal-use experiment for your own home setup. Do not expose the service to others, do not share the downloaded files and
  do not keep them longer than needed (`cache_days`). It can stop working at any time (PO tokens, sign-in checks, IP blocks).

Sources are scanned and checked in parallel and their songs share one catalog. Keep passwords in the config file, not in the
command line.

## Secrets

Keep passwords and tokens out of git. Every string in the `--config` JSON can reference them:

- `"${VAR}"` takes the value from the environment; `"${VAR:-default}"` falls back to `default`. A missing variable with no default stops startup with an error naming the config path (for example `sources[1].password`), never a value.
- `"K_file": "/run/secrets/navi"` next to (instead of) a key `K` reads the value from that file, stripped (Docker/Kubernetes secrets). Example: `"password_file": "/run/secrets/navi"`. `pinyin_file` is a normal option, not a secret file.
- `secrets.env` (`KEY=VALUE` lines, `#` comments) is loaded from the config file's directory, or from `SERVICE_SECRETS_FILE`. It never overrides variables already set in the environment. See `secrets.env.example`.

`service.json`, `secrets.env` and `*.secrets.env` are in `.gitignore`. Request lines in the debug log have `token`, `password`, `api_key` query values masked.

### Committing secrets encrypted (sops + age)

To keep the secrets in git anyway, encrypt `secrets.env` with [sops](https://github.com/getsops/sops) and an [age](https://github.com/FiloSottile/age) key. Neither is installed by this project.

```sh
age-keygen -o ~/.config/sops/age/keys.txt       # once per machine; keep it private, copy it to every clone
```

`.sops.yaml` in the repo root (use the public key printed by age-keygen):

```yaml
creation_rules:
  - path_regex: .*\.secrets\.env$
    age: age1xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

```sh
sops --encrypt --input-type dotenv --output-type dotenv secrets.env > prod.secrets.env.sops   # commit the .sops file
```

Decrypt at start (the plaintext never touches disk):

```sh
export SOPS_AGE_KEY_FILE=~/.config/sops/age/keys.txt
sops exec-env prod.secrets.env.sops 'python3 service.py --config service.json'
```

Or decrypt to a file for `SERVICE_SECRETS_FILE`: `sops --decrypt --input-type dotenv --output-type dotenv prod.secrets.env.sops > secrets.env`. Note `*.secrets.env` is ignored, so the committed file uses the `.sops` suffix.

## Workers

`WORKER_URL` is the one-line setup: one worker, with one or more addresses separated by commas, tried in order (IP, hostname,
Tailscale name). The first that answers `/health` is used and rechecked every 30 s or after an error.

For several workers, give `workers` in the config file:

```json
{"workers": [
  {"name": "pc",  "urls": ["192.168.1.50:8780", "pc.tailnet.ts.net:8780"], "token": "..."},
  {"name": "mac", "urls": ["mac.lan:8780"], "token": "..."}
]}
```

Each job goes to the worker that will finish it soonest: queued + running work on that worker, divided by how many jobs it runs
at once, plus this job's length, all multiplied by the worker's **measured** speed for the model (`rtf`, from its own stats).
A worker that is down or refuses the job is skipped and the next is tried. Real requests are uploaded before prefetches.

## Slow sources

`/original` and `/main` with `hold_mode=off` start the download of the file from a Subsonic/octo source in a thread. If it is not
done after 1 s (`keepalive_grace_s`), the response starts at once as chunked and the first chunk's size line is padded with
leading zeros, one every 5 s (`keepalive_s`). Leading zeros are valid hex digits, so the body is exact, but the app's read
timeout (30 s) is reset by the bytes. A Range request is answered in full (200) in that case. A source that fails after the
response started drops the connection (the app sees an error); the staged file is only ever a complete download.

## Hold mode

What the app's download does while a song is being split (`HOLD_MODE` or `hold_mode`, default `pace`). The app plays what it
downloaded, and you do not want vocals during karaoke, so by default the download waits for the instrumental.

| Mode | Behaviour |
|---|---|
| `pace` | The file is sent slowly; the share sent follows the worker's reported progress, so the app's download bar shows the real conversion progress. The last bytes arrive when the instrumental is ready. |
| `eta` | Same, but the bar follows elapsed time against an estimate (the worker's measured speed and queue ahead, refined by its own ETA), so it moves smoothly. Never above 95% until ready. |
| `off` | The original is sent at once (with vocals); the split still runs and `/accompany` answers when it is ready. |

## Settings

Command line > environment > `--config` JSON file (same key names, lower case).

| Option / env | Default | Meaning |
|---|---|---|
| `--music-dir` / `MUSIC_DIR` | required | The library. |
| `--data-dir` / `DATA_DIR` | `./data` (`/data` in Docker) | The index database. |
| `SERVICE_LOG`, `SERVICE_LOG_FILE` | off | See Logging. |
| `SCAN_INTERVAL_S` (300), `FULL_SCAN_HOURS` (24), `PINYIN_FILE` | | Scan schedule; another pinyin table. |
| `--cache-dir` / `CACHE_DIR` | `<music dir>-instrumentals` beside it | Where instrumentals are saved. May be inside the library; it is skipped when scanning. |
| `--worker-url` / `WORKER_URL` | `127.0.0.1:8780` | Worker address(es), one worker. Use `workers` in the config for several. |
| `--hold-mode` / `HOLD_MODE` | `pace` | `pace`, `eta` or `off`; see Hold mode. |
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
| `GET /api/status` | Counts, sources, workers, jobs (token). |
| `GET /api/workers` | Each worker's state and queue (token). |
| `GET /api/sources`, `POST /api/sources/check` | Reachability and state of each source (token). |
| `GET /api/search?q=` | Search the index by title, singer, album or pinyin; also asks the search-only sources (token). |
| `POST /api/prefetch?ids=a,b` or `?all=1&limit=50` | Split songs ahead of time at low priority (token). |
| `POST /api/rescan?source=&full=1&wait=1` | Scan now, one source or all (token). |

## Not done yet

* No own Subsonic API yet (planned: `/rest/*` with a virtual "Karaoke" folder), and no automatic prefetch ordered by what you play.
* The Jellyfin/Emby source is tested against a fake server only (no real Jellyfin or Emby yet).
* Subsonic lyrics are tested against a fake server only, not a real Navidrome or octo-fiesta (the sources themselves too).
* `category` is always `全部`; `language` is guessed from the script.
* Not tested with the app on a device. Unknown until then: whether the app's download manager accepts the slow download
  (it has a 25 s stall watchdog), and whether the backing-track sidecar is fetched on that download path.

## Tests

```bash
python3 -m unittest -v test_service     # needs ffmpeg; starts a real worker with the fake backend
```
