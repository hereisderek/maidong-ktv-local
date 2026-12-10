"""Data sources: where songs come from. A source knows how to check that it is reachable, scan itself into the index,
and give access to a song's file, lyrics and (later) cover art. LocalSource reads a folder.

SourceManager runs every source's scans in parallel: a cheap scan every few minutes (only folders whose modification
time changed are looked into), a full scan once a day, and a manual scan on request."""
import hashlib
import logging
import os
import re
import threading
import time
from pathlib import Path

try:                                       # optional: embedded tags. Without it titles and artists come from the path.
    import mutagen
except ImportError:                        # pragma: no cover - depends on the environment
    mutagen = None

log = logging.getLogger("service.sources")

AUDIO_EXT = {".flac", ".mp3", ".m4a", ".aac", ".wav", ".ogg", ".opus", ".wma", ".ape"}
VIDEO_EXT = {".mp4", ".mkv", ".avi", ".mov", ".mpg", ".mpeg", ".ts", ".webm"}
MEDIA_EXT = AUDIO_EXT | VIDEO_EXT

# a file whose title carries one of these markers is already an instrumental
INSTR_RE = re.compile(r"[(（\[【]\s*(?:纯?伴奏|純?伴奏|instrumental|karaoke(?:\s+version)?|off\s*vocal|backing\s*track|inst\.?)\s*[)）\]】]", re.I)
TRACK_NO_RE = re.compile(r"^\s*(?:\d{1,2}[-.]\s*)?\d{1,3}[\s._-]+")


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


def song_id(source, rel):
    return hashlib.sha1(("%s:%s" % (source, rel)).encode("utf-8")).hexdigest()[:16]


class Source:
    type = "base"

    def __init__(self, name):
        self.name = name
        self.index = None
        self.pinyin = None
        self.scan_lock = threading.Lock()

    def bind(self, index, pinyin):
        self.index, self.pinyin = index, pinyin

    def check(self):
        """Reachability: {"ok": bool, "latency_ms": int, "detail": str}."""
        raise NotImplementedError

    def scan(self, full=False):
        """Bring the index up to date; returns a dict of counts."""
        raise NotImplementedError

    def enrich(self):
        """Slow follow-up work after a scan (reading tags). Returns how many songs were updated."""
        return 0

    def path_of(self, song):
        raise NotImplementedError

    def fetch(self, song):
        """A local file with the song's audio, fetched first when the source is remote."""
        return self.path_of(song)

    def lyric_path(self, song):
        return None

    def live_search(self, query, limit=20):
        """Songs found by asking the source itself (search-only sources). Returns index rows."""
        return []

    def instr_path(self, song):
        return None


class LocalSource(Source):
    type = "local"

    def __init__(self, name, path, exclude=()):
        super().__init__(name)
        self.root = Path(path).resolve()
        self.exclude = {os.path.realpath(e) for e in exclude}

    # -- access
    def path_of(self, song):
        return self.root / song["rel"]

    def lyric_path(self, song):
        return self.root / song["lyric"] if song["lyric"] else None

    def instr_path(self, song):
        return self.root / song["instr"] if song["instr"] else None

    def check(self):
        t0 = time.perf_counter()
        try:
            n = len(os.listdir(self.root))
        except OSError as e:
            return {"ok": False, "latency_ms": round((time.perf_counter() - t0) * 1000), "detail": "%s: %s" % (self.root, e.strerror or e)}
        return {"ok": True, "latency_ms": round((time.perf_counter() - t0) * 1000), "detail": "%s, %d entries" % (self.root, n)}

    # -- scanning
    def _row(self, rel, d, st, lyric, old, now):
        singer, title, album = parse_meta(rel)
        row = dict(old) if old else {}
        row.update(id=song_id(self.name, rel), source=self.name, rel=rel, dir=d, size=st.st_size, mtime=st.st_mtime, lyric=lyric)
        if not old or old["size"] != st.st_size or abs((old["mtime"] or 0) - st.st_mtime) > 1e-3:       # new or modified file
            pin, pin_full = self.pinyin.variants(title + " " + singer)
            row.update(title=title, singer=singer, album=album, track=None, year=None, duration=None, tags=0,
                       is_instr=1 if INSTR_RE.search(title) else 0, hidden=0, instr="", language=guess_language(title + singer),
                       pinyin=pin, pinyin_full=pin_full)
        row.setdefault("added", now)
        return row

    def scan(self, full=False):
        index, name = self.index, self.name
        t0, now = time.time(), time.time()
        old_dirs = index.dir_mtimes(name)
        seen, work, errors = {}, [], []
        stack = [("", self.root)]
        while stack:
            d, p = stack.pop()
            try:
                entries = list(os.scandir(p))
                mtime = os.stat(p).st_mtime
            except OSError as e:
                errors.append("%s: %s" % (d or ".", e.strerror or e))
                continue
            for e in entries:
                try:
                    if e.is_dir() and not e.name.startswith(".") and not (self.exclude and os.path.realpath(e.path) in self.exclude):
                        stack.append((d + "/" + e.name if d else e.name, Path(e.path)))
                except OSError as err:
                    errors.append("%s: %s" % (e.path, err.strerror or err))
            seen[d] = mtime
            if full or old_dirs.get(d) != mtime:
                work.append((d, entries))
            log.debug("scan %s: %s %s", name, d or ".", "changed" if (full or old_dirs.get(d) != mtime) else "unchanged")

        upserts, deletes, new = [], [], 0
        for d, entries in work:
            names = {e.name.lower(): e.name for e in entries}
            existing = {r["rel"]: r for r in index.songs_in_dir(name, d)}
            for e in entries:
                if e.name.startswith(".") or os.path.splitext(e.name)[1].lower() not in MEDIA_EXT:
                    continue
                try:
                    if not e.is_file():
                        continue
                    st = e.stat()
                except OSError as err:
                    errors.append("%s: %s" % (e.path, err.strerror or err))
                    continue
                rel = d + "/" + e.name if d else e.name
                old = existing.pop(rel, None)
                lrc = names.get(os.path.splitext(e.name)[0].lower() + ".lrc")
                lyric = (d + "/" + lrc if d else lrc) if lrc else ""
                row = self._row(rel, d, st, lyric, old, now)
                if old is None:
                    new += 1
                if old is None or any(old[k] != row.get(k) for k in ("size", "mtime", "lyric")):
                    upserts.append(row)
            deletes += [r["id"] for r in existing.values()]
        removed_dirs = [p for p in old_dirs if p not in seen]
        if errors:
            log.warning("scan %s: %d error(s), deletions skipped: %s", name, len(errors), "; ".join(errors[:3]))
        else:
            for p in removed_dirs:
                deletes += [r["id"] for r in index.songs_in_dir(name, p)]
            index.drop_dirs(name, removed_dirs)
        index.upsert_many(upserts)
        index.delete(deletes)
        index.set_dirs(name, seen)
        paired = self._pair() if (upserts or deletes) else None
        if upserts or deletes:
            index.bump()
        res = {"full": full, "dirs": len(seen), "dirs_changed": len(work), "new": new, "changed": len(upserts) - new,
               "removed": len(deletes), "errors": len(errors), "seconds": round(time.time() - t0, 2)}
        if paired is not None:
            res["paired_instrumentals"] = paired
        log.info("scan %s (%s): %s", name, "full" if full else "cheap", res)
        return res

    def _pair(self):
        """Pair each standalone instrumental with the vocal version in the same folder and hide it from the catalog;
        an unpaired instrumental is listed as a song that already has its backing track."""
        index = self.index
        rows = index.songs_of(self.name)
        by_key = {}
        for r in rows:
            if not r["is_instr"]:
                by_key.setdefault((r["dir"], norm_key(parse_meta(r["rel"])[1])), []).append(r)
        want = {r["id"]: {"instr": "", "hidden": 0, "lyric": r["lyric"]} for r in rows}
        paired = 0
        for r in rows:
            if not r["is_instr"]:
                continue
            targets = by_key.get((r["dir"], norm_key(INSTR_RE.sub("", parse_meta(r["rel"])[1]))))
            if targets:
                paired += 1
                want[r["id"]]["hidden"] = 1
                for t in targets:
                    want[t["id"]]["instr"] = r["rel"]
                    if not want[t["id"]]["lyric"] and r["lyric"]:
                        want[t["id"]]["lyric"] = r["lyric"]
            else:
                want[r["id"]]["instr"] = r["rel"]
        updates = [(r["id"], want[r["id"]]) for r in rows if any(r[k] != want[r["id"]][k] for k in ("instr", "hidden", "lyric"))]
        if updates:
            index.update_many(updates)
        return paired

    # -- tags
    def enrich(self, batch=200):
        """Read embedded tags for songs that have none yet. With no mutagen installed the path-derived data stays."""
        index, name, done = self.index, self.name, 0
        if mutagen is None:
            with index.lock:
                index.db.execute("UPDATE songs SET tags=2 WHERE source=? AND tags=0", (name,))
            return 0
        while True:
            rows = index.songs_of(name, "tags=0", limit=batch)
            if not rows:
                break
            updates = []
            for r in rows:
                fields = {"tags": 1}
                try:
                    fields.update(self._read_tags(self.root / r["rel"], r))
                except Exception as e:                           # noqa: BLE001 - one unreadable file must not stop the rest
                    log.debug("tags %s: %s", r["rel"], e)
                    fields["tags"] = 2
                updates.append((r["id"], fields))
            index.update_many(updates)
            done += len(updates)
        if done:
            index.bump()
            log.info("enrich %s: read tags of %d songs", name, done)
        return done

    def _read_tags(self, path, row):
        f = mutagen.File(path, easy=True)
        if f is None:
            return {"tags": 2}
        t = f.tags or {}

        def first(key):
            v = t.get(key)
            return str(v[0]).strip() if v else ""
        out = {"duration": float(f.info.length) if getattr(f, "info", None) and getattr(f.info, "length", None) else None}
        title, singer, album = first("title"), first("artist") or first("albumartist"), first("album")
        track = re.match(r"\d+", first("tracknumber"))
        year = re.match(r"\d{4}", first("date"))
        if title:
            out["title"] = title
        if singer:
            out["singer"] = singer
        if album:
            out["album"] = album
        if track:
            out["track"] = int(track.group(0))
        if year:
            out["year"] = int(year.group(0))
        title, singer = out.get("title", row["title"]), out.get("singer", row["singer"])
        out["pinyin"], out["pinyin_full"] = self.pinyin.variants((title or "") + " " + (singer or ""))
        out["language"] = guess_language((title or "") + (singer or ""))
        return out


class SourceManager:
    def __init__(self, sources, index, scan_interval_s=300, full_hours=24):
        self.sources = {s.name: s for s in sources}
        self.index = index
        self.scan_interval, self.full_s = scan_interval_s, full_hours * 3600
        self.state = {n: dict(index.load_state(n), scanning=False) for n in self.sources}
        self.lock = threading.Lock()
        self.stop = threading.Event()

    def _scan_one(self, src, full):
        if not src.scan_lock.acquire(blocking=False):
            log.info("scan %s: already running", src.name)
            return None
        st = self.state[src.name]
        st["scanning"] = True
        try:
            st["last_scan"] = time.time()
            res = src.scan(full=full)
            st.update(last_result=res, error="", last_ok=time.time())
            if full:
                st["last_full"] = time.time()
            src.enrich()
            st["songs"] = self.index.count(src.name)
            return res
        except Exception as e:                                   # noqa: BLE001
            log.exception("scan %s failed", src.name)
            st["error"] = str(e)
            return None
        finally:
            st["scanning"] = False
            self.index.save_state(src.name, {k: v for k, v in st.items() if k != "scanning"})
            src.scan_lock.release()

    def scan(self, names=None, full=False, wait=False):
        """Scan the named sources (default all) in parallel. Returns {name: result} when wait, else starts and returns {}."""
        threads, out = [], {}
        for n in (names or list(self.sources)):
            src = self.sources.get(n)
            if not src:
                continue
            t = threading.Thread(target=lambda s=src: out.__setitem__(s.name, self._scan_one(s, full)), daemon=True, name="scan-" + n)
            t.start()
            threads.append(t)
        if wait:
            for t in threads:
                t.join()
        return out

    def check_all(self, timeout=8.0):
        """Reachability of every source, asked in parallel. A source that does not answer in time is reported down."""
        out, threads = {}, []

        def one(src):
            t0 = time.perf_counter()
            try:
                out[src.name] = src.check()
            except Exception as e:                               # noqa: BLE001
                out[src.name] = {"ok": False, "latency_ms": round((time.perf_counter() - t0) * 1000), "detail": "%s: %s" % (type(e).__name__, e)}
        for s in self.sources.values():
            t = threading.Thread(target=one, args=(s,), daemon=True, name="check-" + s.name)
            t.start()
            threads.append((s, t))
        end = time.time() + timeout
        for s, t in threads:
            t.join(max(0.0, end - time.time()))
            if s.name not in out:
                out[s.name] = {"ok": False, "latency_ms": round(timeout * 1000), "detail": "no answer within %gs" % timeout}
        for n, r in out.items():
            log.info("check %s: %s", n, r)
        return out

    def live_search(self, query, timeout=8.0, types=None):
        """Ask every search-only source in parallel; matches are added to the index (so they appear in the catalog and can
        be played). `types` (e.g. {"youtube"}) limits it to sources of those types. Returns {source: number of matches or an
        error text}."""
        wanted = [s for s in self.sources.values() if getattr(s, "search_only", False) and (not types or s.type in types)]
        out, threads = {}, []

        def one(src):
            try:
                rows = src.live_search(query)
                if rows:
                    self.index.upsert_many(rows)
                    self.index.bump()
                out[src.name] = len(rows)
            except Exception as e:                               # noqa: BLE001
                log.warning("search on %s failed: %s", src.name, e)
                out[src.name] = "error: %s" % e
        for s in wanted:
            t = threading.Thread(target=one, args=(s,), daemon=True, name="search-" + s.name)
            t.start()
            threads.append(t)
        end = time.time() + max([timeout] + [getattr(s, "search_timeout", 0) for s in wanted])
        for t in threads:
            t.join(max(0.0, end - time.time()))
        return dict(out)

    def status(self, check=False):
        reach = self.check_all() if check else {}
        res = []
        for n, s in self.sources.items():
            st = self.state[n]
            res.append(dict(name=n, type=s.type, songs=self.index.count(n), scanning=st.get("scanning", False),
                            last_scan=st.get("last_scan"), last_full=st.get("last_full"), last_result=st.get("last_result"),
                            error=st.get("error", ""), **({"reachable": reach[n]} if check else {})))
        return res

    def start(self):
        threading.Thread(target=self._loop, daemon=True, name="scheduler").start()

    def _loop(self):
        while not self.stop.is_set():
            for n, src in self.sources.items():
                full = time.time() - self.state[n].get("last_full", 0) > self.full_s or self.index.count(n) == 0
                threading.Thread(target=self._scan_one, args=(src, full), daemon=True, name="scan-" + n).start()
            if self.stop.wait(max(5.0, self.scan_interval)):
                break
