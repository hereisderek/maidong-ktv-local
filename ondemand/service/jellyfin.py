"""Jellyfin / Emby source (one class, the API is nearly the same; `flavor` picks the differences).

  * Library read: GET /Items?Recursive=true&IncludeItemTypes=Audio[,MusicVideo] paged with StartIndex/Limit. The cheap scan asks
    for the total count and for how many items changed since the last scan (MinDateLastSaved, the time taken from the server's
    own Date header so clock skew does not matter); only a difference makes it re-read everything.
  * Audio the Android app cannot play (anything but mp3/aac/m4a) is fetched through the server's transcoder
    (/Audio/{id}/stream?audioCodec=mp3), the same idea as the Subsonic source.
  * Videos (MusicVideo, or any Video item when "video" is on) are fetched as the original container file. When the app's ffmpeg
    cannot play its codecs (it plays h264/hevc video with aac/mp3 audio in mp4/mov/mkv/ts/avi) the local ffmpeg converts it; with
    no ffmpeg installed the fetch fails with a clear message.
  * Lyrics: GET /Audio/{id}/Lyrics (Jellyfin 10.9+), written as LRC.

Auth: an API key, or user + password (POST /Users/AuthenticateByName, the token is kept in memory and renewed on a 401).
The token only travels in a header, never in a URL, so it cannot end up in a log line. Standard library only."""
import email.utils
import http.client
import json
import logging
import os
import shutil
import subprocess
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

from sources import INSTR_RE, VIDEO_EXT, Source, guess_language, song_id
from subsonic import (APP_FORMATS, FETCH_TIMEOUT, structured_to_lrc, safe_part, subsonic_lyric_path)

log = logging.getLogger("service.jellyfin")
PAGE = 500
TICKS_PER_S = 10_000_000
CLIENT = "maidong-service"
APP_VIDEO_CONTAINERS = {"mp4", "mov", "mkv", "ts", "avi"}       # served as they are when the codecs are fine
APP_VIDEO_CODECS = {"h264", "hevc"}
APP_AUDIO_CODECS = {"aac", "mp3"}
FFMPEG_MUXER = {"mp4": "mp4", "mov": "mov", "mkv": "matroska", "ts": "mpegts", "avi": "avi"}
CONTAINER_ALIAS = {"m4v": "mp4", "matroska": "mkv", "mpegts": "ts", "m2ts": "ts", "mov,mp4,m4a,3gp,3g2,mj2": "mp4", "m4b": "m4a",
                   "mp2": "mp3", "adts": "aac"}
CONVERT_TIMEOUT = 3600.0


class JellyfinError(Exception):
    pass


def container_of(item):
    """Lower-case container/extension of an item: its file's extension, else the first name of the server's Container."""
    suffix = Path(item.get("Path") or "").suffix.lower().lstrip(".")
    raw = suffix or str(item.get("Container") or "").lower().split(",")[0].strip()
    return CONTAINER_ALIAS.get(raw, raw)


def is_video_item(item):
    return item.get("Type") in ("MusicVideo", "Video") or item.get("MediaType") == "Video"


class JellyfinSource(Source):
    type = "jellyfin"

    def __init__(self, name, url, api_key="", user="", password="", flavor="jellyfin", video=True, search_only=False, staging="",
                 timeout=15.0, transcode="mp3", transcode_bitrate=256, item_types=None, exclude_paths=None):
        super().__init__(name)
        flavor = (flavor or "jellyfin").lower()
        if flavor not in ("jellyfin", "emby"):
            raise ValueError("source %r: flavor must be jellyfin or emby" % name)
        self.flavor, self.video, self.search_only, self.timeout = flavor, bool(video), bool(search_only), timeout
        self.transcode, self.transcode_bitrate = (transcode or "").lower().lstrip("."), int(transcode_bitrate)
        # item_types: Emby/Jellyfin item types to list (default Audio[,MusicVideo]); a library of downloaded videos is often
        # typed Episode or Video. exclude_paths: items whose server-side Path contains one of these strings are skipped
        # (stale folders whose files no longer exist answer 404/500 on every fetch).
        self.item_types = [t.strip() for t in ([item_types] if isinstance(item_types, str) else (item_types or [])) if t.strip()]
        self.exclude_paths = [p for p in ([exclude_paths] if isinstance(exclude_paths, str) else (exclude_paths or [])) if p]
        base = url.rstrip("/")
        if flavor == "emby" and not base.endswith("/emby"):
            base += "/emby"                                   # Emby serves its API below /emby
        self.base = base
        self.api_key, self.user, self.password = api_key, user, password
        self.token = api_key
        self.user_id = ""
        self.staging = Path(staging or "staging")
        self.fetch_lock, self.guard, self.auth_lock = {}, threading.Lock(), threading.Lock()

    # -- protocol
    @property
    def types(self):
        if self.item_types:
            return ",".join(self.item_types)
        return "Audio,MusicVideo" if self.video else "Audio"

    def _kept(self, it):
        path = it.get("Path") or ""
        return not any(p in path for p in self.exclude_paths)

    def _ident(self):
        return 'Client="%s", Device="service", DeviceId="%s-%s", Version="1"' % (CLIENT, CLIENT, self.name)

    def _headers(self, token=True):
        h = {"User-Agent": CLIENT, "Accept": "application/json"}
        if self.flavor == "emby":
            h["X-Emby-Token" if token else "X-Emby-Authorization"] = self.token if token else "MediaBrowser " + self._ident()
        else:
            h["Authorization"] = "MediaBrowser " + self._ident() + (', Token="%s"' % self.token if token else "")
        return h

    def _raw(self, method, path, params=None, body=None, timeout=None, token=True):
        u = urllib.parse.urlsplit(self.base + path)
        cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
        conn = cls(u.hostname, u.port or (443 if u.scheme == "https" else 80), timeout=timeout or self.timeout)
        headers = self._headers(token)
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        target = u.path + (("?" + urllib.parse.urlencode(params)) if params else "")
        conn.request(method, target, body=data, headers=headers)
        return conn, conn.getresponse()

    def _login(self):
        if not (self.user and self.password):
            raise JellyfinError("no api_key and no user/password configured")
        try:
            conn, r = self._raw("POST", "/Users/AuthenticateByName", body={"Username": self.user, "Pw": self.password}, token=False)
            data = r.read()
            conn.close()
        except (OSError, http.client.HTTPException) as e:
            raise JellyfinError("%s: %s" % (self.base, e)) from e
        if r.status != 200:
            raise JellyfinError("login failed: HTTP %d" % r.status)
        try:
            res = json.loads(data)
            self.token, self.user_id = res["AccessToken"], (res.get("User") or {}).get("Id", "")
        except (ValueError, KeyError, TypeError) as e:
            raise JellyfinError("login answer has no AccessToken") from e

    def _open(self, path, params=None, timeout=None):
        """Authenticated GET; (connection, response). A 401 on a user/password login logs in again once."""
        with self.auth_lock:
            if not self.token:
                self._login()
        for attempt in (0, 1):
            try:
                conn, r = self._raw("GET", path, params, timeout=timeout)
            except (OSError, http.client.HTTPException) as e:
                raise JellyfinError("%s: %s" % (self.base, e)) from e
            if r.status == 401 and attempt == 0 and not self.api_key and self.user:
                r.read()
                conn.close()
                with self.auth_lock:
                    self._login()
                continue
            return conn, r

    def call(self, path, **params):
        """JSON answer of a GET; (body, response headers)."""
        try:
            conn, r = self._open(path, params)
            data = r.read()
            conn.close()
        except (OSError, http.client.HTTPException) as e:
            raise JellyfinError("%s: %s" % (self.base, e)) from e
        if r.status in (401, 403):
            raise JellyfinError("HTTP %d from %s: wrong or unauthorised key/user" % (r.status, path))
        if r.status != 200:
            raise JellyfinError("HTTP %d from %s" % (r.status, path))
        try:
            return json.loads(data), r
        except ValueError as e:
            raise JellyfinError("not a JSON answer from %s" % path) from e

    def _items(self, **extra):
        params = {"Recursive": "true", "IncludeItemTypes": self.types, "Fields": "Path"}
        params.update(extra)
        body, r = self.call("/Items", **params)
        if not isinstance(body, dict):
            raise JellyfinError("unexpected /Items answer")
        return body, r

    # -- source interface
    def check(self):
        t0 = time.perf_counter()
        ms = lambda: round((time.perf_counter() - t0) * 1000)
        try:
            try:
                conn, r = self._raw("GET", "/System/Info/Public", token=False)
                info = json.loads(r.read() or b"{}")
                conn.close()
            except (OSError, http.client.HTTPException, ValueError) as e:
                raise JellyfinError("%s: %s" % (self.base, e)) from e
            body, _ = self._items(Limit=0)               # needs a valid key: the public endpoint answers without one
        except JellyfinError as e:
            return {"ok": False, "latency_ms": ms(), "detail": str(e)}
        extra = ", search only" if self.search_only else ""
        return {"ok": True, "latency_ms": ms(), "detail": "%s %s, %s items%s" % (
            info.get("ProductName") or self.flavor, info.get("Version", ""), body.get("TotalRecordCount", "?"), extra)}

    def _row(self, it, old=None):
        title = it.get("Name") or ""
        artists = [a for a in (it.get("Artists") or []) if a]
        singer = ", ".join(artists) or it.get("AlbumArtist") or ""
        album = it.get("Album") or ""
        video = is_video_item(it)
        ext = container_of(it) or ("mp4" if video else "mp3")
        if video and ext not in APP_VIDEO_CONTAINERS:
            ext = "mp4"                                   # remuxed to mp4 on fetch
        elif not video and ext not in ("mp3", "aac", "m4a", "flac", "wav", "ogg", "opus", "wma", "ape"):
            ext = "mp3"
        track = it.get("IndexNumber") or 0
        rel = "%s/%s/%s - %s.%s" % (safe_part(singer, "Unknown"), safe_part(album or ("MV" if video else ""), "Unknown"), track,
                                   safe_part(title, "Unknown"), ext)
        pin, pin_full = self.pinyin.variants(title + " " + singer)
        ticks = it.get("RunTimeTicks")
        row = dict(old) if old else {}
        row.update(id=song_id(self.name, str(it["Id"])), source=self.name, rel=rel, dir=os.path.dirname(rel), ref=str(it["Id"]),
                   title=title, singer=singer, album=album, track=track or None, year=it.get("ProductionYear"),
                   duration=round(ticks / TICKS_PER_S, 1) if ticks else None, size=0, mtime=0, lyric="", instr="",
                   is_instr=1 if INSTR_RE.search(title) else 0, hidden=0, tags=1, language=guess_language(title + singer),
                   pinyin=pin, pinyin_full=pin_full)
        row.setdefault("added", time.time())
        return row

    def scan(self, full=False):
        if self.search_only:
            return {"skipped": "search only"}
        head, resp = self._items(Limit=0)
        total = head.get("TotalRecordCount", 0)
        server_time = email.utils.parsedate_to_datetime(resp.getheader("Date")) if resp.getheader("Date") else datetime.now(timezone.utc)
        stamp = server_time.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        key = "marker:" + self.name
        old = json.loads(self.index.get_meta(key) or "null")
        if not full and old and old.get("types") == self.types and old.get("count") == total and self.index.count(self.name):
            changed, _ = self._items(Limit=0, MinDateLastSaved=old["ts"])
            if not changed.get("TotalRecordCount"):
                return {"changed": False}
        seen, rows, start = set(), [], 0
        while True:
            body, _ = self._items(StartIndex=start, Limit=PAGE, SortBy="SortName,Id", EnableTotalRecordCount="false")
            page = body.get("Items", [])
            for it in page:
                if not self._kept(it):
                    continue
                row = self._row(it, self.index.get(song_id(self.name, str(it["Id"]))))
                rows.append(row)
                seen.add(row["id"])
            if len(page) < PAGE:
                break
            start += PAGE
        if not rows and self.index.count(self.name):
            raise JellyfinError("the server returned no items; keeping the %d already indexed" % self.index.count(self.name))
        self.index.upsert_many(rows)
        gone = [r["id"] for r in self.index.songs_of(self.name) if r["id"] not in seen]
        self.index.delete(gone)
        self.index.bump()
        self.index.set_meta(key, json.dumps({"types": self.types, "count": total, "ts": stamp}))
        return {"songs": len(rows), "removed": len(gone), "changed": True}

    def live_search(self, query, limit=20):
        body, _ = self._items(SearchTerm=query, Limit=limit)
        return [self._row(it, self.index.get(song_id(self.name, str(it["Id"])))) for it in body.get("Items", []) if self._kept(it)]

    # -- files
    def _video_of(self, song):
        return Path(song["rel"]).suffix.lower() in VIDEO_EXT

    def served_suffix(self, song):
        orig = (Path(song["rel"]).suffix.lstrip(".") or "mp3").lower()
        if self._video_of(song):
            return orig
        return self.transcode if self.transcode and orig not in APP_FORMATS else orig

    def path_of(self, song):
        return self.staging / self.name / (song["id"] + "." + self.served_suffix(song))

    def _download(self, song, tmp):
        """The bytes of a song into tmp: original file (Download, else the static stream) or the server's audio transcode."""
        ref, video = song["ref"], self._video_of(song)
        orig = (Path(song["rel"]).suffix.lstrip(".") or "mp3").lower()
        if not video and self.transcode and orig not in APP_FORMATS:
            attempts = [("/Audio/%s/stream" % ref, {"Container": self.transcode, "AudioCodec": self.transcode, "Static": "false",
                                                    "AudioBitRate": self.transcode_bitrate * 1000})]
        else:
            attempts = [("/Items/%s/Download" % ref, None),
                        (("/Videos/%s/stream" if video else "/Audio/%s/stream") % ref, {"Static": "true"})]
        last = ""
        for path, params in attempts:
            try:
                conn, r = self._open(path, params, timeout=FETCH_TIMEOUT)
            except (OSError, http.client.HTTPException) as e:
                raise JellyfinError("download of %s failed: %s" % (ref, e)) from e
            if r.status != 200 or "json" in (r.getheader("Content-Type") or ""):
                last = "HTTP %d %s" % (r.status, r.read(200)[:200])
                conn.close()
                if r.status in (403, 404) and len(attempts) > 1:        # download not permitted: try the static stream
                    continue
                raise JellyfinError("download of %s failed: %s" % (ref, last))
            want, got = r.getheader("Content-Length"), 0
            with open(tmp, "wb") as f:
                while True:
                    block = r.read(1 << 20)
                    if not block:
                        break
                    f.write(block)
                    got += len(block)
            conn.close()
            if (want and want.isdigit() and got != int(want)) or got == 0:
                raise JellyfinError("download of %s was cut: %d of %s bytes" % (ref, got, want or "?"))
            return
        raise JellyfinError("download of %s failed: %s" % (ref, last))

    def _streams(self, ref):
        """(video codec, audio codec, set of container names) of an item from the server's MediaSources."""
        body, _ = self.call("/Items", Ids=ref, Fields="MediaSources")
        items = body.get("Items") or []
        src = ((items[0].get("MediaSources") or [None])[0] if items else None) or {}
        codec = {s.get("Type"): str(s.get("Codec") or "").lower() for s in reversed(src.get("MediaStreams") or [])}
        return codec.get("Video", ""), codec.get("Audio", ""), {CONTAINER_ALIAS.get(c.strip(), c.strip()) for c in str(src.get("Container") or "").lower().split(",") if c.strip()}

    def _finish_video(self, song, tmp, dest):
        """Make tmp a file the app plays: as is when container and codecs fit, else remux / transcode with ffmpeg."""
        want = dest.suffix.lstrip(".")
        vcodec, acodec, cont = self._streams(song["ref"])
        v_ok = vcodec in APP_VIDEO_CODECS
        a_ok = acodec in APP_AUDIO_CODECS or not acodec
        if v_ok and a_ok and want in cont:              # a Container like "mov,mp4,m4a,3gp" lists several names
            return tmp
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise JellyfinError("%s needs converting (%s/%s in %s) and ffmpeg is not installed" % (
                song["ref"], vcodec or "?", acodec or "?", ",".join(sorted(cont)) or "?"))
        out = dest.with_name(dest.stem + ".conv" + dest.suffix)
        cmd = [ffmpeg, "-nostdin", "-y", "-loglevel", "error", "-i", str(tmp), "-map", "0:v:0", "-map", "0:a:0?"]
        cmd += (["-c:v", "copy"] if v_ok else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p"])
        cmd += (["-c:a", "copy"] if a_ok else ["-c:a", "aac", "-b:a", "192k"])
        if want == "mp4":
            cmd += ["-movflags", "+faststart"]
        cmd += ["-f", FFMPEG_MUXER[want], str(out)]
        log.info("converting %s (%s/%s in %s) for the app", song["rel"], vcodec, acodec, ",".join(sorted(cont)))
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=CONVERT_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise JellyfinError("ffmpeg failed for %s: %s" % (song["ref"], e)) from e
        if res.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
            out.unlink(missing_ok=True)
            raise JellyfinError("ffmpeg failed for %s: %s" % (song["ref"], res.stderr.decode("utf-8", "replace")[-300:]))
        return out

    def fetch(self, song):
        """Stage the song's file once (concurrent callers wait for the same download)."""
        dest = self.path_of(song)
        if dest.is_file() and dest.stat().st_size > 0:
            return dest
        with self.guard:
            lock = self.fetch_lock.setdefault(song["id"], threading.Lock())
        with lock:
            if dest.is_file() and dest.stat().st_size > 0:
                return dest
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.stem + ".part" + dest.suffix)
            made, t0 = [tmp], time.time()
            try:
                self._download(song, tmp)
                final = self._finish_video(song, tmp, dest) if self._video_of(song) else tmp
                made.append(final)
                os.replace(final, dest)
            except OSError as e:
                raise JellyfinError("download of %s failed: %s" % (song["ref"], e)) from e
            finally:
                for p in made:
                    p.unlink(missing_ok=True)
            log.info("fetched %s from %s: %d bytes in %.1fs", song["rel"], self.name, dest.stat().st_size, time.time() - t0)
            return dest


# ---- lyrics: GET /Audio/{id}/Lyrics -> {"Metadata": {...}, "Lyrics": [{"Text": ..., "Start": ticks}]} (Start only when synced) ----
def jellyfin_lyrics_text(self, song):
    """(LRC text, definite). 404 is a definite "none" (also for videos and for Emby servers without the endpoint)."""
    song = dict(song)
    try:
        body, _ = self.call("/Audio/%s/Lyrics" % song["ref"])
    except JellyfinError as e:
        definite = "HTTP 404" in str(e)
        if not definite:
            log.debug("lyrics %s: %s", song["ref"], e)
        return "", definite
    lines = [ln for ln in (body.get("Lyrics") or []) if isinstance(ln, dict)]
    synced = bool(lines) and all(ln.get("Start") is not None for ln in lines)
    entry = {"synced": synced, "offset": 0, "line": [{"start": (ln.get("Start") or 0) / 10000.0, "value": ln.get("Text") or ""} for ln in lines]}
    return structured_to_lrc(entry), True


def jellyfin_lyric_path(self, song):
    return subsonic_lyric_path(self, song, jellyfin_lyrics_text)


JellyfinSource.lazy_lyrics = True
JellyfinSource.lyrics_dir = None
JellyfinSource.lyric_path = jellyfin_lyric_path
