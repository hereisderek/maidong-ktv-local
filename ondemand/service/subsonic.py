"""Subsonic / OpenSubsonic source (Navidrome, Airsonic, octo-fiesta ...).

Two modes
  * synced (default): the library is read into the index by a scan, so it is searchable at once and survives the server
    being down. A cheap scan asks getScanStatus and only re-reads everything when its song count or last-scan time changed.
  * search_only: nothing is synced (octo-fiesta would have to download the whole world). live_search() asks the server for
    matches; the service adds them to the index so they show up in the catalog.

A song's audio is downloaded to a staging folder (a split needs a local file). Standard library only."""
import hashlib
import http.client
import json
import logging
import os
import secrets
import threading
import time
import urllib.parse
from pathlib import Path

from sources import AUDIO_EXT, INSTR_RE, Source, guess_language, song_id

log = logging.getLogger("service.subsonic")
API = "1.16.1"
PAGE = 500
# The Android app plays through a trimmed ijk ffmpeg with mp3/aac(m4a) audio only: no FLAC, WAV or OGG. Songs in any other
# format are fetched through Subsonic's own transcoder (stream?format=mp3), so the server does the work, not this service.
APP_FORMATS = {"mp3", "aac", "m4a"}
FETCH_TIMEOUT = 180.0          # octo-fiesta downloads an external track upstream before the first byte (about 60 s seen)
MIME_EXT = {"audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/flac": "flac", "audio/x-flac": "flac", "audio/mp4": "m4a",
            "audio/x-m4a": "m4a", "audio/aac": "aac", "audio/ogg": "ogg", "audio/opus": "opus", "audio/wav": "wav",
            "audio/x-wav": "wav"}


def audio_suffix(s):
    """File extension of a Subsonic song. External tracks from octo-fiesta report their provider as the suffix
    ("AppleMusic", "GDStudio-Apple"), which is no extension at all: then use the content type, else mp3."""
    suffix = (s.get("suffix") or "").lower().lstrip(".")
    if "." + suffix in AUDIO_EXT:
        return suffix
    return MIME_EXT.get((s.get("contentType") or "").split(";")[0].strip().lower(), "mp3")


def _norm(text):
    return "".join(ch for ch in (text or "").casefold() if ch.isalnum())


def strip_query_artist(artist, query, pinyin=None):
    """octo-fiesta appends the search text to the artist of external hits ("Jay Chou, qingtian"). Drop trailing artist
    components that equal the query (case, spaces and punctuation ignored; also when their pinyin spells it). A real
    second artist is kept, and the first component is never dropped."""
    q = _norm(query)
    if not q or "," not in (artist or ""):
        return artist
    parts = [p.strip() for p in artist.split(",")]

    def is_query(part):
        if _norm(part) == q:
            return True
        if pinyin is not None and pinyin.available:
            ini, full = pinyin.variants(part)
            return q in (ini.split() + full.split()) and not part.isascii()
        return False
    while len(parts) > 1 and is_query(parts[-1]):
        parts.pop()
    return ", ".join(parts)


def safe_part(text, default):
    """One path component built from tags: no separators, no dots-only name (it would climb out of the cache folder)."""
    text = (text or "").replace("/", "_").replace("\\", "_").strip()
    return default if not text or set(text) == {"."} else text


class SubsonicError(Exception):
    pass


class SubsonicSource(Source):
    type = "subsonic"

    def __init__(self, name, url, user="", password="", api_key="", search_only=False, staging="", timeout=15.0, verify=True,
                 transcode="mp3", transcode_bitrate=256):
        super().__init__(name)
        self.transcode, self.transcode_bitrate = (transcode or "").lower().lstrip("."), int(transcode_bitrate)
        self.base = url.rstrip("/")
        self.user, self.password, self.api_key = user, password, api_key
        self.search_only, self.timeout = search_only, timeout
        self.staging = Path(staging or "staging")
        self.fetch_lock = {}
        self.guard = threading.Lock()

    # -- protocol
    def _params(self, extra=None):
        p = {"v": API, "c": "maidong-service", "f": "json"}
        if self.api_key:
            p["apiKey"] = self.api_key
        else:
            salt = secrets.token_hex(6)
            p.update(u=self.user, s=salt, t=hashlib.md5((self.password + salt).encode("utf-8")).hexdigest())
        p.update(extra or {})
        return p

    def _open(self, endpoint, extra=None, timeout=None):
        u = urllib.parse.urlsplit(self.base + "/rest/" + endpoint)
        cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
        conn = cls(u.hostname, u.port or (443 if u.scheme == "https" else 80), timeout=timeout or self.timeout)
        conn.request("GET", u.path + "?" + urllib.parse.urlencode(self._params(extra)), headers={"User-Agent": "maidong-service"})
        return conn, conn.getresponse()

    def call(self, endpoint, **extra):
        try:
            conn, r = self._open(endpoint, extra)
            data = r.read()
            conn.close()
        except (OSError, http.client.HTTPException) as e:
            raise SubsonicError("%s: %s" % (self.base, e)) from e
        if r.status != 200:
            raise SubsonicError("HTTP %d from %s" % (r.status, endpoint))
        try:
            body = json.loads(data)["subsonic-response"]
        except (ValueError, KeyError) as e:
            raise SubsonicError("not a Subsonic answer from %s" % endpoint) from e
        if body.get("status") != "ok":
            err = body.get("error", {})
            raise SubsonicError("%s (code %s)" % (err.get("message", "error"), err.get("code")))
        return body

    # -- source interface
    def check(self):
        t0 = time.perf_counter()
        try:
            body = self.call("ping")
        except SubsonicError as e:
            return {"ok": False, "latency_ms": round((time.perf_counter() - t0) * 1000), "detail": str(e)}
        extra = ", search only" if self.search_only else ""
        return {"ok": True, "latency_ms": round((time.perf_counter() - t0) * 1000),
                "detail": "%s %s, API %s%s" % (body.get("type", "subsonic"), body.get("serverVersion", ""), body.get("version", "?"), extra)}

    def _row(self, s, old=None):
        title, singer, album = s.get("title") or "", s.get("artist") or "", s.get("album") or ""
        suffix = audio_suffix(s)
        rel = s.get("path") or "%s/%s/%s - %s.%s" % (safe_part(singer, "Unknown"), safe_part(album, "Unknown"), s.get("track", 0),
                                                   safe_part(title, "Unknown"), suffix)
        pin, pin_full = self.pinyin.variants(title + " " + singer)
        row = dict(old) if old else {}
        row.update(id=song_id(self.name, str(s["id"])), source=self.name, rel=rel, dir=os.path.dirname(rel), ref=str(s["id"]),
                   title=title, singer=singer, album=album, track=s.get("track"), year=s.get("year"), duration=s.get("duration"),
                   size=s.get("size") or 0, mtime=0, lyric="", instr="", is_instr=1 if INSTR_RE.search(title) else 0, hidden=0,
                   tags=1, language=guess_language(title + singer), pinyin=pin, pinyin_full=pin_full)
        row.setdefault("added", time.time())
        return row

    def scan(self, full=False):
        if self.search_only:
            return {"skipped": "search only"}
        status = self.call("getScanStatus").get("scanStatus", {})
        marker = [status.get("count"), status.get("lastScan")]
        if not full and self.index.get_meta("marker:" + self.name) == json.dumps(marker) and self.index.count(self.name):
            return {"changed": False}
        seen, rows, offset = set(), [], 0
        while True:
            res = self.call("search3", query='""', songCount=PAGE, songOffset=offset, artistCount=0, albumCount=0).get("searchResult3", {})
            page = res.get("song", [])
            for s in page:
                row = self._row(s, self.index.get(song_id(self.name, str(s["id"]))))
                rows.append(row)
                seen.add(row["id"])
            if len(page) < PAGE:
                break
            offset += PAGE
        if not rows and self.index.count(self.name):
            raise SubsonicError("the server returned no songs; keeping the %d already indexed" % self.index.count(self.name))
        self.index.upsert_many(rows)
        gone = [r["id"] for r in self.index.songs_of(self.name) if r["id"] not in seen]
        self.index.delete(gone)
        self.index.bump()
        self.index.set_meta("marker:" + self.name, json.dumps(marker))
        return {"songs": len(rows), "removed": len(gone), "changed": True}

    def live_search(self, query, limit=20):
        res = self.call("search3", query=query, songCount=limit, artistCount=0, albumCount=0).get("searchResult3", {})
        rows = []
        for s in res.get("song", []):
            # Query text octo adds to the artist must not reach singer/path/pinyin (it would match later searches).
            # Rows polluted earlier are repaired when the same song is returned again: the id comes from the remote id.
            s = dict(s, artist=strip_query_artist(s.get("artist") or "", query, self.pinyin))
            if s.get("path"):
                s["path"] = ""
            rows.append(self._row(s, self.index.get(song_id(self.name, str(s["id"])))))
        return rows

    # -- files
    def served_suffix(self, song):
        """File extension of what this service serves: the original's, or the transcode target when the app cannot play it."""
        orig = (Path(song["rel"]).suffix.lstrip(".") or "mp3").lower()
        return self.transcode if self.transcode and orig not in APP_FORMATS else orig

    def path_of(self, song):
        return self.staging / self.name / (song["id"] + "." + self.served_suffix(song))

    def fetch(self, song):
        """Download the original into the staging folder (once; concurrent callers wait for the same download)."""
        dest = self.path_of(song)
        if dest.is_file() and dest.stat().st_size > 0:
            return dest
        with self.guard:
            lock = self.fetch_lock.setdefault(song["id"], threading.Lock())
        with lock:
            if dest.is_file() and dest.stat().st_size > 0:
                return dest
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".part")
            t0 = time.time()
            try:
                orig = (Path(song["rel"]).suffix.lstrip(".") or "mp3").lower()
                if self.transcode and orig not in APP_FORMATS:
                    conn, r = self._open("stream", {"id": song["ref"], "format": self.transcode, "maxBitRate": self.transcode_bitrate},
                                         timeout=FETCH_TIMEOUT)
                else:
                    conn, r = self._open("download", {"id": song["ref"]}, timeout=FETCH_TIMEOUT)
                if r.status != 200 or "json" in (r.getheader("Content-Type") or ""):
                    raise SubsonicError("download of %s failed: HTTP %d %s" % (song["ref"], r.status, r.read(200)[:200]))
                want, got = r.getheader("Content-Length"), 0
                with open(tmp, "wb") as f:
                    while True:
                        block = r.read(1 << 20)
                        if not block:
                            break
                        f.write(block)
                        got += len(block)
                if (want and want.isdigit() and got != int(want)) or got == 0:
                    # a cut connection reads as a clean end with amt reads: never stage a short file as complete
                    raise SubsonicError("download of %s was cut: %d of %s bytes" % (song["ref"], got, want or "?"))
                conn.close()
                os.replace(tmp, dest)
            except (OSError, http.client.HTTPException) as e:
                raise SubsonicError("download of %s failed: %s" % (song["ref"], e)) from e
            finally:
                if tmp.exists():
                    tmp.unlink()
            log.info("fetched %s from %s: %d bytes in %.1fs", song["rel"], self.name, dest.stat().st_size, time.time() - t0)
            return dest


# ---- lyrics (served as .lrc; fetched lazily on the first /song/<id>/lyric request, never during a scan) ----
LYRICS_NONE_TTL = 3600.0       # a definite "this song has no lyrics" answer is remembered this long
LYRICS_ERROR_TTL = 30.0        # a failed request (server down, timeout) is only remembered briefly
LYRICS_ENDPOINT_TTL = 600.0    # a server without getLyricsBySongId is not asked again for this long
LANG_PREFIX = {"国语": ("zh-hans", "zh-cn", "zh", "cmn", "zho", "chi", "zh-hant"), "日语": ("ja", "jpn"),
               "韩语": ("ko", "kor"), "英语": ("en", "eng")}


def lrc_stamp(ms):
    cs = max(0, int(round(ms / 10.0)))
    return "[%02d:%02d.%02d]" % (cs // 6000, cs // 100 % 60, cs % 100)


def pick_structured(entries, language=""):
    """The best entry of getLyricsBySongId's structuredLyrics: a synced one in the song's language, else the first
    synced one, else the first with any text."""
    entries = [e for e in entries or [] if isinstance(e, dict) and e.get("line")]
    prefixes = LANG_PREFIX.get(language, ())

    def rank(e):
        lang = str(e.get("lang") or "").lower()
        hit = [i for i, p in enumerate(prefixes) if lang == p or lang.startswith(p + "-")]
        return hit[0] if hit else len(prefixes)
    for want_synced in (True, False):
        pool = [e for e in entries if bool(e.get("synced")) == want_synced]
        if pool:
            return min(pool, key=rank)          # min keeps the first of equals
    return None


def structured_to_lrc(entry):
    """OpenSubsonic structured lyrics -> LRC text. Synced: [mm:ss.xx]text sorted by start, with the entry's offset (ms)
    added; empty lines are dropped. Unsynced: the plain lines. Returns "" when nothing is left."""
    lines = entry.get("line") or []
    if entry.get("synced"):
        offset = entry.get("offset") or 0
        timed = []
        for n, ln in enumerate(lines):
            try:
                start = float(ln.get("start")) + float(offset)
            except (TypeError, ValueError):
                continue
            for part in str(ln.get("value") or "").splitlines():
                if part.strip():
                    timed.append((start, n, part.strip()))
        timed.sort(key=lambda t: (t[0], t[1]))
        return "\n".join(lrc_stamp(s) + v for s, _, v in timed)
    out = [str(ln.get("value") or "").rstrip() for ln in lines]
    return "\n".join(out).strip()


def _error_code(e):
    text = str(e)
    if "(code 70)" in text or "HTTP 404" in text:
        return 70
    return None


def _lyrics_state(self):
    if not hasattr(self, "_lyr"):
        self._lyr = {"memo": {}, "endpoint_down": 0.0, "lock": threading.Lock(), "locks": {}}
    return self._lyr


def fetch_lyrics_text(self, song):
    """LRC text for a song: getLyricsBySongId first, then the legacy getLyrics. Returns (text, definite) where
    definite is False when a request failed, so the caller does not remember "none" for long.
    A server without the endpoint (error 70 / HTTP 404) is skipped quietly."""
    st = _lyrics_state(self)
    song = dict(song)                    # an index row (sqlite3.Row) has no .get
    failed = False
    if time.time() >= st["endpoint_down"]:
        try:
            body = self.call("getLyricsBySongId", id=song["ref"])
            entry = pick_structured((body.get("lyricsList") or {}).get("structuredLyrics"), song.get("language") or "")
            text = structured_to_lrc(entry) if entry else ""
            if text:
                return text, True
        except SubsonicError as e:
            if _error_code(e) == 70:
                st["endpoint_down"] = time.time() + LYRICS_ENDPOINT_TTL
                log.debug("%s has no getLyricsBySongId", self.name)
            else:
                failed = True
                log.debug("getLyricsBySongId %s: %s", song["ref"], e)
    if not song.get("singer") or not song.get("title"):
        return "", not failed
    try:
        body = self.call("getLyrics", artist=song["singer"], title=song["title"])
        text = str((body.get("lyrics") or {}).get("value") or "").strip()
        return text, not failed
    except SubsonicError as e:
        if _error_code(e) != 70:
            failed = True
            log.debug("getLyrics %s: %s", song["ref"], e)
        return "", not failed


def lyric_cache_file(self, song):
    base = Path(self.lyrics_dir) if getattr(self, "lyrics_dir", None) else self.staging / self.name / "lyrics"
    return base / (song["id"] + ".lrc")


def subsonic_lyric_path(self, song, fetcher=None):
    """Path of the cached .lrc for a song, fetching it first when needed; None when the server has no lyrics for it.
    `fetcher(source, song) -> (text, definite)` replaces the Subsonic request (the Jellyfin source reuses this cache logic)."""
    dest = lyric_cache_file(self, song)
    if dest.is_file() and dest.stat().st_size > 0:
        return dest
    st = _lyrics_state(self)
    with st["lock"]:
        lock = st["locks"].setdefault(song["id"], threading.Lock())
    with lock:
        if dest.is_file() and dest.stat().st_size > 0:
            return dest
        until = st["memo"].get(song["id"], 0.0)
        if time.time() < until:
            return None
        text, definite = (fetcher or fetch_lyrics_text)(self, song)
        if text:
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".part")
            tmp.write_text(text + "\n", encoding="utf-8")
            os.replace(tmp, dest)
            st["memo"].pop(song["id"], None)
            return dest
        st["memo"][song["id"]] = time.time() + (LYRICS_NONE_TTL if definite else LYRICS_ERROR_TTL)
        return None


SubsonicSource.lazy_lyrics = True       # the catalog lists a lyricUrl without asking the server
SubsonicSource.lyrics_dir = None
SubsonicSource.lyric_path = subsonic_lyric_path
