#!/usr/bin/env python3
"""On-demand karaoke service: serves a Maidong KTV catalog for a music library and makes the instrumentals on demand.

  Android app --catalog.json--> this service --push song + job--> worker (ondemand/worker)
  tap song = GET /song/<id>/main (paced while the split runs), then /accompany and /lyric

What it does
  * scans MUSIC_DIR (Artist/Album/NN Title.ext or "Artist - Title.ext"), pairs files that are already
    instrumentals ("(伴奏)", "(Instrumental)", "(Karaoke Version)") with their vocal version, finds .lrc sidecars
  * GET /catalog.json lists every song in the app's network-library format
  * the first request for a song's main file starts the split on the worker and sends the file slowly
    (a few KB every few seconds) until the instrumental is ready, so the app's 30 s read timeout never fires
  * instrumentals are cached under CACHE_DIR, mirroring the library layout (<name>.accompany.mp3)
  * the worker is given as one or more addresses (IP, hostname, Tailscale name), tried in that order

Standard library only. Python 3.9+.
"""
import argparse
import hashlib
import hmac
import html
import http.client
import json
import logging
import os
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VERSION = "0.1.0"
log = logging.getLogger("service")

AUDIO_EXT = {".flac", ".mp3", ".m4a", ".aac", ".wav", ".ogg", ".opus", ".wma", ".ape"}
VIDEO_EXT = {".mp4", ".mkv", ".avi", ".mov", ".mpg", ".mpeg", ".ts", ".webm"}
MEDIA_EXT = AUDIO_EXT | VIDEO_EXT
CTYPES = {".flac": "audio/flac", ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac", ".wav": "audio/wav",
          ".ogg": "audio/ogg", ".opus": "audio/ogg", ".mp4": "video/mp4", ".mkv": "video/x-matroska", ".lrc": "text/plain; charset=utf-8"}

# a file whose title carries one of these markers is already an instrumental
INSTR_RE = re.compile(r"[(（\[【]\s*(?:纯?伴奏|純?伴奏|instrumental|karaoke(?:\s+version)?|off\s*vocal|backing\s*track|inst\.?)\s*[)）\]】]", re.I)
TRACK_NO_RE = re.compile(r"^\s*(?:\d{1,2}[-.]\s*)?\d{1,3}[\s._-]+")
FINISHED = ("done", "failed")


# ---------------------------------------------------------------- library
def norm_key(text):
    """Comparison key for titles: lower case, no spaces or punctuation."""
    return re.sub(r"[\W_]+", "", text.lower())


def guess_language(text):
    if re.search(r"[぀-ヿ]", text):
        return "日语"
    if re.search(r"[가-힯]", text):
        return "韩语"
    if re.search(r"[一-鿿]", text):
        return "国语"
    return "英语"


def parse_meta(rel):
    """(singer, title, album) from a path relative to the library root."""
    parts = Path(rel).parts
    stem = Path(rel).stem
    title = TRACK_NO_RE.sub("", stem).strip() or stem
    singer = album = ""
    if len(parts) >= 3:
        singer, album = parts[-3], parts[-2]
    elif len(parts) == 2:
        album = parts[0]
    if not singer and " - " in title:
        singer, title = [x.strip() for x in title.split(" - ", 1)]
    elif singer and title.startswith(singer + " - "):
        title = title[len(singer) + 3:]
    return singer, title, album


class Song:
    __slots__ = ("id", "rel", "path", "title", "singer", "album", "lyric", "instrumental_src", "is_instrumental")

    def __init__(self, **kw):
        for k in self.__slots__:
            setattr(self, k, kw.get(k))

    @property
    def video(self):
        return self.path.suffix.lower() in VIDEO_EXT


class Library:
    def __init__(self, music_dir, cache_dir, fmt="mp3"):
        self.music, self.cache, self.fmt = Path(music_dir).resolve(), Path(cache_dir).resolve(), fmt
        self.songs = {}
        self.scanned_at = 0.0
        self.lock = threading.Lock()

    def song_id(self, rel):
        return hashlib.sha1(rel.encode("utf-8")).hexdigest()[:16]

    def cache_path(self, song):
        return self.cache / (str(Path(song.rel).with_suffix("")) + ".accompany." + self.fmt)

    def ready_path(self, song):
        """The instrumental file when it exists: the paired standalone file or the cached split."""
        if song.instrumental_src:
            return song.instrumental_src
        p = self.cache_path(song)
        return p if p.is_file() and p.stat().st_size > 0 else None

    def scan(self):
        found, instr = {}, []
        for root, dirs, files in os.walk(self.music):
            rootp = Path(root).resolve()
            dirs[:] = sorted(d for d in dirs if not d.startswith(".") and (rootp / d).resolve() != self.cache)
            for name in sorted(files):
                p = Path(root) / name
                if p.suffix.lower() not in MEDIA_EXT or name.startswith("."):
                    continue
                rel = p.relative_to(self.music).as_posix()
                singer, title, album = parse_meta(rel)
                lrc = p.with_suffix(".lrc")
                song = Song(id=self.song_id(rel), rel=rel, path=p, title=title, singer=singer, album=album,
                            lyric=lrc if lrc.is_file() else None, instrumental_src=None, is_instrumental=bool(INSTR_RE.search(title)))
                (instr if song.is_instrumental else []).append(song)
                found[song.id] = song
        # pair each standalone instrumental with the vocal version in the same folder, drop it from the catalog
        by_key = {}
        for s in found.values():
            if not s.is_instrumental:
                by_key.setdefault((Path(s.rel).parent.as_posix(), norm_key(s.title)), []).append(s)
        paired = 0
        for ins in instr:
            key = (Path(ins.rel).parent.as_posix(), norm_key(INSTR_RE.sub("", ins.title)))
            targets = by_key.get(key)
            if targets:
                for t in targets:
                    t.instrumental_src = ins.path
                    t.lyric = t.lyric or ins.lyric
                del found[ins.id]
                paired += 1
            else:
                ins.instrumental_src = ins.path          # unpaired: sing along to it as it is, never split it
        with self.lock:
            self.songs, self.scanned_at = found, time.time()
        log.info("library: %d songs, %d paired with a standalone instrumental", len(found), paired)
        return len(found)

    def get(self, sid):
        with self.lock:
            return self.songs.get(sid)

    def all(self):
        with self.lock:
            return list(self.songs.values())


# ---------------------------------------------------------------- worker client
class WorkerError(Exception):
    pass


class Worker:
    """HTTP client for ondemand/worker. `urls` are tried in order (IP, hostname, Tailscale); the first that
    answers /health is used and remembered for a while."""

    def __init__(self, urls, token="", timeout=15.0):
        self.urls = [u.strip().rstrip("/") for u in urls if u.strip()]
        self.urls = [u if "://" in u else "http://" + u for u in self.urls]
        self.token, self.timeout = token, timeout
        self.current, self.checked = None, 0.0
        self.lock = threading.Lock()

    def _conn(self, base, timeout=None):
        u = urllib.parse.urlsplit(base)
        cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
        return cls(u.hostname, u.port or (443 if u.scheme == "https" else 80), timeout=timeout or self.timeout)

    def _headers(self, extra=None):
        h = {"Authorization": "Bearer " + self.token} if self.token else {}
        h.update(extra or {})
        return h

    def resolve(self, force=False):
        with self.lock:
            if self.current and not force and time.time() - self.checked < 30:
                return self.current
            for base in self.urls:
                try:
                    c = self._conn(base, 4)
                    c.request("GET", "/health")
                    r = c.getresponse()
                    r.read()
                    c.close()
                    if r.status == 200:
                        self.current, self.checked = base, time.time()
                        return base
                except (OSError, http.client.HTTPException):
                    continue
            self.current = None
            raise WorkerError("no worker answered at %s" % ", ".join(self.urls))

    def request(self, method, path, body=None, headers=None, stream_to=None):
        """JSON request (or a download into `stream_to`). Re-resolves the address once on a connection error."""
        last = None
        for attempt in (0, 1):
            base = self.resolve(force=bool(attempt))
            try:
                c = self._conn(base)
                c.request(method, path, body=body, headers=self._headers(headers))
                r = c.getresponse()
                if stream_to is not None and r.status == 200:
                    with open(stream_to, "wb") as f:
                        while True:
                            block = r.read(1 << 20)
                            if not block:
                                break
                            f.write(block)
                    c.close()
                    return 200, {}
                data = r.read()
                c.close()
                try:
                    return r.status, json.loads(data) if data else {}
                except ValueError:
                    return r.status, {"error": data[:200].decode("utf-8", "replace")}
            except (OSError, http.client.HTTPException) as e:
                last = e
                with self.lock:
                    self.current = None
        raise WorkerError("worker request failed: %s" % last)

    def health(self):
        try:
            return self.request("GET", "/health")[1]
        except WorkerError as e:
            return {"ok": False, "error": str(e)}


# ---------------------------------------------------------------- jobs
class Job:
    def __init__(self, song, priority):
        self.song, self.priority = song, priority
        self.state, self.stage, self.progress, self.eta_s = "queued", "Waiting", 0, None
        self.error, self.model_used = "", ""
        self.started, self.updated = time.time(), time.time()
        self.done = threading.Event()

    def set(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)
        self.updated = time.time()

    def view(self):
        return {"id": self.song.id, "title": self.song.title, "singer": self.song.singer, "state": self.state,
                "stage": self.stage, "progress": self.progress, "eta_s": self.eta_s, "error": self.error,
                "model_used": self.model_used, "priority": self.priority, "age_s": round(time.time() - self.started)}


class Jobs:
    """One job per song at a time. A thread per job pushes the file to the worker, follows its progress and
    fetches the result into the cache."""

    def __init__(self, library, worker, settings):
        self.lib, self.worker, self.s = library, worker, settings
        self.jobs = {}
        self.lock = threading.Lock()
        self.uploads = threading.Semaphore(int(settings["max_uploads"]))

    def ensure(self, song, priority=5):
        """Start the split for `song` unless it is done or running. Returns the Job, or None when the song
        already has an instrumental. A failed job is retried after `retry_s`."""
        if self.lib.ready_path(song):
            return None
        with self.lock:
            job = self.jobs.get(song.id)
            if job and (job.state not in FINISHED or (job.state == "failed" and time.time() - job.updated < self.s["retry_s"])):
                if priority < job.priority and job.state == "queued":
                    job.priority = priority
                return job
            job = self.jobs[song.id] = Job(song, priority)
        threading.Thread(target=self._run, args=(job,), daemon=True, name="job-" + song.id).start()
        return job

    def _run(self, job):
        song, s = job.song, self.s
        tmp = None
        try:
            with self.uploads:
                job.set(state="uploading", stage="Sending to the worker")
                params = {"id": song.id, "name": song.path.name, "format": self.lib.fmt, "bitrate": s["bitrate"],
                          "stems": "instrumental", "priority": job.priority}
                if s["model"]:
                    params["model"] = s["model"]                 # else the worker's default model or chain
                q = urllib.parse.urlencode(params)
                size = song.path.stat().st_size
                with open(song.path, "rb") as f:
                    code, body = self.worker.request("POST", "/jobs?" + q, body=f, headers={"Content-Length": str(size)})
            if code not in (200, 202):
                raise WorkerError("worker refused the job (%s): %s" % (code, body.get("error", body)))
            job.set(state="processing", stage="Queued on the worker")
            deadline = time.time() + s["job_timeout_s"]
            while True:
                code, st = self.worker.request("GET", "/jobs/" + song.id)
                st = st.get("job", st)                           # the worker answers {"ok": true, "job": {...}}
                if code == 404:
                    raise WorkerError("the worker lost the job")
                job.set(stage=st.get("stage", ""), progress=st.get("progress", 0), eta_s=st.get("eta_s"),
                        model_used=st.get("model_used", job.model_used))
                if st.get("state") == "done":
                    break
                if st.get("state") in ("failed", "cancelled"):
                    raise WorkerError("worker job %s: %s" % (st["state"], st.get("error", "")))
                if time.time() > deadline:
                    raise WorkerError("gave up after %d s" % s["job_timeout_s"])
                time.sleep(s["poll_s"])
            job.set(state="fetching", stage="Downloading the instrumental", progress=99)
            dest = self.lib.cache_path(song)
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".part")
            code, _ = self.worker.request("GET", "/jobs/%s/result?stem=instrumental" % song.id, stream_to=str(tmp))
            if code != 200 or not tmp.is_file() or tmp.stat().st_size == 0:
                raise WorkerError("could not download the result (%s)" % code)
            os.replace(tmp, dest)
            try:
                self.worker.request("DELETE", "/jobs/" + song.id)          # the cache is now the only copy we need
            except WorkerError:
                pass
            job.set(state="done", stage="Ready", progress=100, eta_s=0)
            log.info("instrumental ready: %s (%s)", song.rel, job.model_used)
        except Exception as e:                                   # noqa: BLE001 - a failed job must never kill the service
            log.warning("job %s failed: %s", song.rel, e)
            job.set(state="failed", stage="Failed", error=str(e))
            if tmp:
                try:
                    tmp.unlink()
                except OSError:
                    pass
        finally:
            job.done.set()

    def views(self):
        with self.lock:
            return [j.view() for j in sorted(self.jobs.values(), key=lambda j: j.started, reverse=True)]


# ---------------------------------------------------------------- HTTP
def catalog_entry(song, base, library, with_original):
    q = "/song/" + song.id
    entry = {"id": song.id, "title": song.title, "singer": song.singer or "未知", "album": song.album,
             "category": "全部", "language": guess_language(song.title + song.singer), "pinyin": "",
             "url": base + q + "/main", "accompanyUrl": base + q + "/accompany"}
    if with_original:
        entry["originalUrl"] = base + q + "/original"
    if song.lyric:
        entry["lyricUrl"] = base + q + "/lyric"
    return entry


def make_handler(lib, jobs, worker, settings):
    token = settings["token"]

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "maidong-service/" + VERSION

        def log_message(self, fmt, *args):
            log.debug("%s %s", self.address_string(), fmt % args)

        # -- helpers
        def base_url(self):
            if settings["public_url"]:
                return settings["public_url"].rstrip("/")
            return "http://" + (self.headers.get("Host") or "localhost:%d" % settings["port"])

        def send_json(self, code, obj, extra=None):
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def fail(self, code, msg, extra=None):
            self.send_json(code, {"ok": False, "error": msg}, extra)

        def authorized(self, query):
            if not token:
                return True
            given = self.headers.get("Authorization", "")
            given = given[7:] if given.startswith("Bearer ") else query.get("token", [""])[0]
            return hmac.compare_digest(given.encode(), token.encode())

        def send_file(self, path, ctype=None):
            """Whole file or one Range, with Content-Length."""
            size = path.stat().st_size
            start, end, code = 0, size - 1, 200
            m = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range", ""))
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
                else:
                    start = max(0, size - int(m.group(2)))
                if start > end or start >= size:
                    return self.fail(416, "range not satisfiable", {"Content-Range": "bytes */%d" % size})
                code = 206
            self.send_response(code)
            self.send_header("Content-Type", ctype or CTYPES.get(path.suffix.lower(), "application/octet-stream"))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if code == 206:
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
            self.end_headers()
            try:
                with open(path, "rb") as f:
                    f.seek(start)
                    left = end - start + 1
                    while left > 0:
                        block = f.read(min(1 << 18, left))
                        if not block:
                            break
                        self.wfile.write(block)
                        left -= len(block)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def send_paced(self, song, job):
            """Send the original while `job` runs: a small chunk every `pace_interval` seconds, so the app's
            read timeout never fires, then the rest at full speed once the instrumental exists."""
            path = song.path
            size = path.stat().st_size
            chunk, interval = settings["pace_bytes"], settings["pace_interval"]
            give_up = time.time() + settings["pace_max_s"]
            self.send_response(200)
            self.send_header("Content-Type", CTYPES.get(path.suffix.lower(), "application/octet-stream"))
            self.send_header("Content-Length", str(size))
            self.end_headers()
            sent = 0
            try:
                with open(path, "rb") as f:
                    while sent < size:
                        pacing = job is not None and not job.done.is_set() and time.time() < give_up and size - sent > chunk
                        block = f.read(chunk if pacing else 1 << 18)
                        self.wfile.write(block)
                        self.wfile.flush()
                        sent += len(block)
                        if pacing:
                            job.done.wait(interval)
            except (BrokenPipeError, ConnectionResetError):
                log.info("client left during %s (the split goes on)", song.rel)

        # -- routes
        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            query = urllib.parse.parse_qs(u.query)
            parts = [urllib.parse.unquote(p) for p in u.path.strip("/").split("/")]
            try:
                if u.path in ("/health", "/health/"):
                    return self.send_json(200, {"ok": True, "version": VERSION, "songs": len(lib.songs)})
                if u.path in ("/catalog.json", "/catalog"):
                    base = self.base_url()
                    return self.send_json(200, [catalog_entry(s, base, lib, settings["original_url"])
                                                for s in sorted(lib.all(), key=lambda s: (s.singer, s.album, s.title))])
                if len(parts) == 3 and parts[0] == "song":
                    return self.song(parts[1], parts[2])
                if u.path == "/api/status":
                    if not self.authorized(query):
                        return self.fail(401, "bad or missing token")
                    return self.send_json(200, self.status())
                if u.path == "/":
                    return self.page()
                self.fail(404, "not found")
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:                                # noqa: BLE001
                log.exception("GET %s", self.path)
                try:
                    self.fail(500, str(e))
                except OSError:
                    pass

        def do_POST(self):
            u = urllib.parse.urlsplit(self.path)
            query = urllib.parse.parse_qs(u.query)
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                self.rfile.read(n)
            if not self.authorized(query):
                return self.fail(401, "bad or missing token")
            if u.path == "/api/rescan":
                return self.send_json(200, {"ok": True, "songs": lib.scan()})
            if u.path == "/api/prefetch":
                ids = [i for v in query.get("ids", []) for i in v.split(",") if i]
                if query.get("all"):
                    ids = [s.id for s in lib.all()]
                limit = int(query.get("limit", ["0"])[0] or 0)
                started = 0
                for sid in ids:
                    song = lib.get(sid)
                    if song and not lib.ready_path(song) and jobs.ensure(song, priority=50):
                        started += 1
                        if limit and started >= limit:
                            break
                return self.send_json(200, {"ok": True, "queued": started})
            self.fail(404, "not found")

        def song(self, sid, what):
            song = lib.get(sid)
            if not song:
                return self.fail(404, "unknown song")
            if what == "main":
                if song.instrumental_src:
                    return self.send_paced(song, None)
                job = jobs.ensure(song, priority=5)
                return self.send_paced(song, job)
            if what == "original":
                return self.send_file(song.path)
            if what == "lyric":
                return self.send_file(song.lyric) if song.lyric else self.fail(404, "no lyrics")
            if what == "accompany":
                path = lib.ready_path(song)
                if not path:
                    job = jobs.ensure(song, priority=5)
                    if job and job.done.wait(settings["accompany_wait_s"]):
                        path = lib.ready_path(song)
                if path:
                    return self.send_file(path)
                job = jobs.jobs.get(song.id)
                return self.fail(503 if job and job.state not in FINISHED else 404,
                                 "instrumental not ready" if job and job.state not in FINISHED else "no instrumental (%s)" % (job.error if job else "not started"),
                                 {"Retry-After": "10"})
            self.fail(404, "not found")

        def status(self):
            cached = sum(1 for s in lib.all() if not s.instrumental_src and lib.cache_path(s).is_file())
            return {"ok": True, "version": VERSION, "songs": len(lib.all()), "paired_instrumentals": sum(1 for s in lib.all() if s.instrumental_src),
                    "cached": cached, "scanned_at": lib.scanned_at, "worker": worker.health(), "jobs": jobs.views()[:50]}

        def page(self):
            st = self.status()
            rows = "".join("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s%%</td><td>%s</td></tr>" % tuple(
                html.escape(str(x)) for x in (j["singer"] + " - " + j["title"], j["state"], j["stage"], j["progress"], j["error"] or j["model_used"])) for j in st["jobs"])
            w = st["worker"]
            body = ("<!doctype html><meta charset=utf-8><title>Maidong service</title><style>body{font:14px sans-serif;margin:2em}td,th{padding:2px 10px;text-align:left}</style>"
                    "<h2>Maidong on-demand service %s</h2><p>%d songs, %d with a standalone instrumental, %d cached. Worker: %s</p>"
                    "<p>Catalog URL for the app: <code>%s/catalog.json</code></p><table><tr><th>Song<th>State<th>Stage<th>Progress<th>Detail</tr>%s</table>"
                    % (VERSION, st["songs"], st["paired_instrumentals"], st["cached"],
                       html.escape("%s, %s running, %s queued" % ("ok", w.get("running", "?"), w.get("counts", {}).get("queued", 0)) if w.get("ok") else "DOWN: " + str(w.get("error", ""))),
                       html.escape(self.base_url()), rows)).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return H


# ---------------------------------------------------------------- settings and main
def load_settings(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", default=os.environ.get("SERVICE_CONFIG", ""), help="JSON file; keys are the option names below")
    ap.add_argument("--music-dir", help="the music library (env MUSIC_DIR)")
    ap.add_argument("--cache-dir", help="where instrumentals are saved, e.g. next to the library (env CACHE_DIR)")
    ap.add_argument("--worker-url", help="worker address(es), comma separated, tried in order: IP:port, hostname:port, Tailscale name (env WORKER_URL)")
    ap.add_argument("--worker-token", help="worker bearer token (env WORKER_TOKEN)")
    ap.add_argument("--host")
    ap.add_argument("--port", type=int)
    ap.add_argument("--token", help="require this token for /api/* (env SERVICE_TOKEN)")
    ap.add_argument("--public-url", help="base URL written into catalog.json; default is taken from each request (env PUBLIC_URL)")
    ap.add_argument("--model", help="worker model, profile or chain name (env WORKER_MODEL, default: the worker's default)")
    ap.add_argument("--format", choices=("mp3", "m4a"), help="cache format (env CACHE_FORMAT, default mp3)")
    ap.add_argument("--original-url", action="store_true", default=None, help="also give each song an originalUrl")
    args = ap.parse_args(argv)
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8")) if args.config else {}

    def pick(cli, env, key, default, cast=lambda v: v):
        if cli is not None:
            return cast(cli)
        if os.environ.get(env):
            return cast(os.environ[env])
        return cast(cfg[key]) if key in cfg else default

    s = {
        "music_dir": pick(args.music_dir, "MUSIC_DIR", "music_dir", ""),
        "cache_dir": pick(args.cache_dir, "CACHE_DIR", "cache_dir", ""),
        "worker_urls": pick(args.worker_url, "WORKER_URL", "worker_url", "127.0.0.1:8780", lambda v: v if isinstance(v, list) else str(v).split(",")),
        "worker_token": pick(args.worker_token, "WORKER_TOKEN", "worker_token", ""),
        "host": pick(args.host, "SERVICE_HOST", "host", "0.0.0.0"),
        "port": pick(args.port, "SERVICE_PORT", "port", 8080, int),
        "token": pick(args.token, "SERVICE_TOKEN", "token", ""),
        "public_url": pick(args.public_url, "PUBLIC_URL", "public_url", ""),
        "model": pick(args.model, "WORKER_MODEL", "model", ""),
        "format": pick(args.format, "CACHE_FORMAT", "format", "mp3"),
        "bitrate": pick(None, "CACHE_BITRATE", "bitrate", "256k"),
        "original_url": bool(args.original_url or os.environ.get("ORIGINAL_URL") in ("1", "true") or cfg.get("original_url", False)),
        "max_uploads": pick(None, "MAX_UPLOADS", "max_uploads", 2, int),
        "poll_s": pick(None, "POLL_S", "poll_s", 2.0, float),
        "retry_s": pick(None, "RETRY_S", "retry_s", 60.0, float),
        "job_timeout_s": pick(None, "JOB_TIMEOUT_S", "job_timeout_s", 7200, int),
        "pace_bytes": pick(None, "PACE_BYTES", "pace_bytes", 1024, int),
        "pace_interval": pick(None, "PACE_INTERVAL", "pace_interval", 5.0, float),
        "pace_max_s": pick(None, "PACE_MAX_S", "pace_max_s", 3600, int),
        "accompany_wait_s": pick(None, "ACCOMPANY_WAIT_S", "accompany_wait_s", 20.0, float),
        "rescan_minutes": pick(None, "RESCAN_MINUTES", "rescan_minutes", 30, float),
    }
    if not s["music_dir"]:
        ap.error("set --music-dir or MUSIC_DIR")
    if not s["cache_dir"]:
        s["cache_dir"] = str(Path(s["music_dir"]).resolve().parent / (Path(s["music_dir"]).resolve().name + "-instrumentals"))
    return s


def build(settings):
    lib = Library(settings["music_dir"], settings["cache_dir"], settings["format"])
    Path(settings["cache_dir"]).mkdir(parents=True, exist_ok=True)
    worker = Worker(settings["worker_urls"], settings["worker_token"])
    jobs = Jobs(lib, worker, settings)
    return lib, jobs, worker


def main(argv=None):
    settings = load_settings(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    lib, jobs, worker = build(settings)
    lib.scan()

    def rescan_loop():
        while settings["rescan_minutes"] > 0:
            time.sleep(settings["rescan_minutes"] * 60)
            try:
                lib.scan()
            except Exception:                                     # noqa: BLE001
                log.exception("rescan failed")
    threading.Thread(target=rescan_loop, daemon=True).start()
    server = ThreadingHTTPServer((settings["host"], settings["port"]), make_handler(lib, jobs, worker, settings))
    server.daemon_threads = True
    log.info("service %s on %s:%d, library %s, cache %s, worker %s", VERSION, settings["host"], settings["port"],
             settings["music_dir"], settings["cache_dir"], ",".join(worker.urls))
    if not settings["token"]:
        log.warning("SERVICE_TOKEN is not set: anyone on the network can queue jobs through /api/prefetch")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
