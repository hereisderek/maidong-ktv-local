# On-demand karaoke service

Makes any song in a music library singable: when a song is requested, split the
vocals off the original and serve the instrumental to the Maidong KTV Android
app, caching the result so each song is converted once.

```
Android TV app --(network catalog URL)--> LXC service  --push file + job-->  worker
  tap song = download                      catalog.json                       HTTP, stdlib Python
                                           song files, lyrics (.lrc)          audio-separator / demucs
                                           cache folder next to the library   progress + status page
```

## Parts

| Folder | Status | What |
|---|---|---|
| `worker/` | built, tested with a fake backend | HTTP worker that runs the split on a Mac, or on Linux/an LXC (CPU or NVIDIA). See its README. |
| `service/` | built, tested against a real worker (fake backend); not tried with the app | Serves `catalog.json`, the songs, lyrics and cached instrumentals; sends jobs to the worker; paces the main download; shows status. See its README. |

## Worker placement

For now the worker runs in the same LXC as the server, on CPU (or a GPU if one is
passed through): `worker/install-linux.sh`. The server needs one setting, the
worker address as `ip:port` (`127.0.0.1:8780`) plus the token. Moving the worker to
another machine (the Mac, a GPU box) later is only a change to that address.

## How the app is wired in (no APK change)

The app has a "network catalog source" setting (`网络曲库源`). Give it the
service's `catalog.json` URL. Each entry may carry `url`, `originalUrl`,
`accompanyUrl` and `lyricUrl`. Tapping a song downloads these in order (main
file, original, accompaniment, lyrics) with a 10 s connect and 30 s read
timeout, then queues the song.

To avoid the 30 s limit, the service starts the split when the main file is
requested and **paces that download** (sends bytes slowly, so the connection
never goes quiet) until the instrumental is ready. The accompaniment request
that follows is then answered from the cache at once.

Unverified until tested on a device: no other overall download deadline in the
app, how the app plays and switches a FLAC main file, and whether it displays
`.lrc` lyrics (Subsonic sources: converted from the server's lyrics on request).

## Library facts (Saltbox, 2026-12-09)

* Music: `/mnt/remote/media/Media/Music/library/apple/...`, about 5,500 FLAC/M4A/MP3 tracks.
* About 113 tracks are already standalone instrumentals (`(伴奏)`, `(Instrumental)`, `(Karaoke Version)`). Pair them with their vocal version by title and album folder and skip the split.
* 5,087 `.lrc` files sit next to the tracks.
* Converted files go in a new folder next to `library`, written by the LXC.
