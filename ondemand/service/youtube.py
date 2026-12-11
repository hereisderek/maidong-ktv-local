"""YouTube source (spike): search YouTube live and download a chosen music video with yt-dlp.

Search-only like a search_only Subsonic source: nothing is synced. live_search() runs `yt-dlp -J --flat-playlist ytsearchN:`,
the matches are added to the index (video id = remote id) and can then be played. fetch() downloads the video as H.264/AAC mp4
into staging/<name>/<id>.mp4: the app plays it with its original audio, the split worker takes the audio (ffmpeg -vn) and
makes /accompany as for any other song. yt-dlp is run as a subprocess (list arguments, no shell, timeouts).

Personal use only: downloading from YouTube is against its Terms of Service. See README.md. Standard library only."""
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from sources import INSTR_RE, Source, guess_language, song_id

log = logging.getLogger("service.youtube")

SEARCH_TIMEOUT = 40.0
FETCH_TIMEOUT = 600.0
MIN_BYTES = 10_000
MAX_DURATION_S = 15 * 60          # a "music video" longer than this is a mix or a live set, not a song
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
SEARCH_CACHE_S = 600.0

# words that mark the upload, not the song; removed from titles when they sit in brackets, or trail the title after a dash
NOISE = (r"official(?:\s+(?:music|lyric|lyrics|audio|hd|4k))*(?:\s+(?:video|mv|m/v|clip|visualizer|audio))?(?:\s+\w+)?",
         r"(?:music|lyric|lyrics|audio|official)\s*(?:video|mv|m/v)", r"mv", r"m/v", r"pv", r"hd", r"hq", r"4k", r"1080p", r"720p",
         r"(?:4k\s+)?remaster(?:ed)?(?:\s+\d{4})?(?:\s+version)?", r"with\s+lyrics?", r"lyrics?", r"lyric\s+video", r"visuali[sz]er", r"audio",
         r"live(?:\s+\w+)*", r"官方(?:完整版)?(?:\s*(?:mv|MV|音乐|音樂|高清|版))*", r"完整版", r"高清", r"歌词版", r"歌詞版", r"动态歌词", r"動態歌詞",
         r"字幕版", r"mv\s*版?", r"完整高清版")
BRACKET_RE = re.compile(r"\s*[(（\[【「『]\s*([^)）\]】」』]*?)\s*[)）\]】」』]")
NOISE_RE = re.compile(r"^(?:%s)$" % "|".join(NOISE), re.I)
SEP_RE = re.compile(r"\s+[-–—|｜]\s+|\s*[｜|]\s*")
CHANNEL_NOISE_RE = re.compile(r"\s*(?:-\s*topic|vevo|official(?:\s+channel)?|官方频道|官方頻道|官方)\s*$", re.I)


class YouTubeError(Exception):
    pass


def clean_title(text):
    """Remove bracketed noise ("(Official Music Video)", "[HD]", "【官方MV】") and collapse spaces. Other brackets stay."""
    def keep(m):
        return "" if NOISE_RE.match(m.group(1).strip()) else m.group(0)
    out = BRACKET_RE.sub(keep, text or "")
    return re.sub(r"\s+", " ", out).strip(" -–—|｜")


def parse_names(raw_title, channel=""):
    """(artist, title) from an upload title like "Artist - Title (Official MV)"; without a separator the channel is the
    artist ("Adele - Topic" and "xxxVEVO" are cleaned)."""
    t = clean_title(raw_title)
    parts = [p.strip() for p in SEP_RE.split(t, maxsplit=1)] if SEP_RE.search(t) else []
    if len(parts) == 2 and parts[0] and parts[1]:
        artist, title = parts
        title = clean_title(title)           # a trailing "- Official Video" leaves noise after the split
        return artist, title or t
    chan = CHANNEL_NOISE_RE.sub("", channel or "").strip()
    return chan, t


def safe_part(text, default):
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", text or "").strip().strip(".")
    return (text or default)[:80]


def search_cmd(ytdlp, query, limit, cookies="", js_runtime="", player_client="", proxy=""):
    """Argument list for a fast metadata search (no per-video requests)."""
    cmd = [ytdlp] + common_args(cookies, js_runtime, player_client, proxy)
    return cmd + ["-J", "--flat-playlist", "--no-warnings", "--", "ytsearch%d:%s" % (limit, query)]


def common_args(cookies="", js_runtime="", player_client="", proxy=""):
    a = ["--no-playlist", "--socket-timeout", "20", "--no-cache-dir", "--ignore-config"]
    if cookies:
        a += ["--cookies", cookies]
    if js_runtime:
        a += ["--js-runtimes", js_runtime]
    if player_client:
        a += ["--extractor-args", "youtube:player_client=" + player_client]
    if proxy:
        a += ["--proxy", proxy]
    return a


def format_spec(max_height):
    """H.264 video + AAC audio merged to mp4, or a progressive mp4 (itag 18 is the 360p fallback)."""
    h = int(max_height)
    return "bv*[vcodec^=avc1][height<=%d]+ba[ext=m4a]/b[ext=mp4][height<=%d]" % (h, h)


def download_cmd(ytdlp, video_id, out_template, max_height=720, cookies="", js_runtime="", player_client="", proxy=""):
    """Argument list for one download. The id must be an 11 character YouTube id (never a free URL or an option)."""
    if not VIDEO_ID_RE.match(video_id or ""):
        raise YouTubeError("not a YouTube video id: %r" % (video_id,))
    cmd = [ytdlp] + common_args(cookies, js_runtime, player_client, proxy)
    cmd += ["--no-warnings", "--no-progress", "--retries", "3", "--fragment-retries", "3", "-f", format_spec(max_height),
            "--merge-output-format", "mp4", "-o", out_template, "--", "https://www.youtube.com/watch?v=" + video_id]
    return cmd


def classify_error(stderr):
    """A short, readable reason for a failed yt-dlp run."""
    s = stderr or ""
    low = s.lower()
    if "sign in to confirm" in low or "not a bot" in low:
        return "YouTube asks for a sign-in / bot check (set cookies_file, or this IP is flagged)"
    if "http error 403" in low:
        return "HTTP 403 from YouTube (PO token or IP block; update yt-dlp, try player_client or cookies)"
    if "javascript runtime" in low or "js runtime" in low or "n challenge" in low or "challenge solving failed" in low:
        return "no usable JavaScript runtime for yt-dlp (install deno, or set js_runtime like node:/usr/bin/node)"
    if "ffmpeg" in low and ("not found" in low or "not installed" in low):
        return "ffmpeg is missing (needed to merge video and audio)"
    if "requested format is not available" in low:
        return "no H.264/AAC format available for this video"
    if "video unavailable" in low or "private video" in low or "not available in your country" in low or "blocked" in low:
        return "video unavailable"
    if "http error 429" in low or "too many requests" in low:
        return "rate limited by YouTube (HTTP 429)"
    lines = [ln for ln in s.splitlines() if ln.strip()]
    return (lines[-1] if lines else "yt-dlp failed")[:300]


class YouTubeSource(Source):
    type = "youtube"
    search_only = True
    search_timeout = SEARCH_TIMEOUT

    def __init__(self, name, ytdlp="yt-dlp", staging="", max_height=720, search_limit=10, cache_days=7, cookies_file="",
                 js_runtime="", player_client="", proxy="", fetch_timeout=FETCH_TIMEOUT, max_parallel=2):
        super().__init__(name)
        self.ytdlp, self.max_height, self.search_limit = ytdlp, int(max_height), int(search_limit)
        self.cache_days, self.cookies, self.js_runtime = float(cache_days), cookies_file or "", js_runtime or ""
        self.player_client, self.proxy, self.fetch_timeout = player_client or "", proxy or "", float(fetch_timeout)
        self.staging = Path(staging or "staging")
        self.fetch_lock, self.guard = {}, threading.Lock()
        self.slots = threading.Semaphore(int(max_parallel))
        self.search_memo = {}

    # -- running yt-dlp
    def run(self, cmd, timeout):
        try:
            r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=timeout)
        except FileNotFoundError as e:
            raise YouTubeError("yt-dlp not found: %s" % self.ytdlp) from e
        except subprocess.TimeoutExpired as e:
            raise YouTubeError("yt-dlp timed out after %gs" % timeout) from e
        except OSError as e:
            raise YouTubeError("cannot run yt-dlp: %s" % e) from e
        if r.returncode != 0:
            raise YouTubeError(classify_error(r.stderr))
        return r.stdout

    # -- source interface
    def check(self):
        t0 = time.perf_counter()
        try:
            ver = self.run([self.ytdlp, "--version"], 20).strip()
        except YouTubeError as e:
            return {"ok": False, "latency_ms": round((time.perf_counter() - t0) * 1000), "detail": str(e)}
        runtimes = [r for r in ("deno", "node", "bun", "qjs") if shutil.which(r)]
        js = self.js_runtime or ("auto: " + ",".join(runtimes) if runtimes else "none found (YouTube needs deno or node)")
        return {"ok": True, "latency_ms": round((time.perf_counter() - t0) * 1000),
                "detail": "yt-dlp %s, JS runtime %s, ffmpeg %s, search only" % (ver, js, "yes" if shutil.which("ffmpeg") else "MISSING")}

    def scan(self, full=False):
        return {"skipped": "search only"}

    def _row(self, entry, old=None):
        vid = entry["id"]
        artist, title = parse_names(entry.get("title") or "", entry.get("channel") or entry.get("uploader") or "")
        rel = "%s/YouTube MV/%s [%s].mp4" % (safe_part(artist, "YouTube"), safe_part(title, vid), vid)
        pin, pin_full = self.pinyin.variants(title + " " + artist)
        row = dict(old) if old else {}
        row.update(id=song_id(self.name, vid), source=self.name, rel=rel, dir=os.path.dirname(rel), ref=vid, title=title,
                   singer=artist, album="YouTube MV", track=None, year=None, duration=entry.get("duration"), size=(old or {}).get("size") or 0,
                   mtime=0, lyric="", instr="", is_instr=1 if INSTR_RE.search(title) else 0, hidden=0, tags=1,
                   language=guess_language(title + artist), pinyin=pin, pinyin_full=pin_full)
        row.setdefault("added", time.time())
        return row

    def live_search(self, query, limit=20):
        key = query.strip().lower()
        hit = self.search_memo.get(key)
        if hit and time.time() - hit[0] < SEARCH_CACHE_S:
            return hit[1]
        n = max(1, min(int(limit), self.search_limit))
        out = self.run(search_cmd(self.ytdlp, query, n, self.cookies, self.js_runtime, self.player_client, self.proxy), SEARCH_TIMEOUT)
        try:
            data = json.loads(out)
        except ValueError as e:
            raise YouTubeError("yt-dlp search did not return JSON") from e
        rows = []
        for e in data.get("entries") or []:
            if not e or not VIDEO_ID_RE.match(str(e.get("id") or "")):
                continue                                   # a channel or playlist hit
            dur = e.get("duration")
            if e.get("live_status") in ("is_live", "is_upcoming") or (dur and dur > MAX_DURATION_S):
                continue
            rows.append(self._row(e, self.index.get(song_id(self.name, e["id"]))))
        self.search_memo[key] = (time.time(), rows)
        return rows

    # -- files
    def path_of(self, song):
        return self.staging / self.name / (song["id"] + ".mp4")

    def cleanup(self):
        """Delete downloads not used for cache_days (LRU: a cache hit touches the file)."""
        if self.cache_days <= 0:
            return 0
        root, limit, n = self.staging / self.name, time.time() - self.cache_days * 86400, 0
        for f in root.glob("*.mp4") if root.is_dir() else []:
            try:
                if f.stat().st_mtime < limit:
                    f.unlink()
                    n += 1
            except OSError:
                pass
        if n:
            log.info("cleanup %s: removed %d old downloads", self.name, n)
        return n

    def fetch(self, song):
        """Download the video once (concurrent callers wait for the same download)."""
        dest = self.path_of(song)
        if dest.is_file() and dest.stat().st_size > 0:
            os.utime(dest)
            return dest
        with self.guard:
            lock = self.fetch_lock.setdefault(song["id"], threading.Lock())
        with lock:
            if dest.is_file() and dest.stat().st_size > 0:
                return dest
            dest.parent.mkdir(parents=True, exist_ok=True)
            work = dest.with_name(song["id"] + ".dl")              # yt-dlp's intermediate files live here, never next to the result
            shutil.rmtree(work, ignore_errors=True)
            work.mkdir()
            t0 = time.time()
            try:
                cmd = download_cmd(self.ytdlp, song["ref"], str(work / "video.%(ext)s"), self.max_height, self.cookies,
                                   self.js_runtime, self.player_client, self.proxy)
                with self.slots:
                    self.run(cmd, self.fetch_timeout)
                made = work / "video.mp4"
                size = made.stat().st_size if made.is_file() else 0
                if size < MIN_BYTES:
                    raise YouTubeError("download of %s produced no usable file (%d bytes)" % (song["ref"], size))
                part = dest.with_name(dest.name + ".part")
                shutil.move(str(made), str(part))
                os.replace(part, dest)
            finally:
                shutil.rmtree(work, ignore_errors=True)
            try:
                self.index.update(song["id"], size=dest.stat().st_size)
            except Exception:                                        # noqa: BLE001 - the size column is informative only
                pass
            log.info("fetched %s from %s: %d bytes in %.1fs", song["ref"], self.name, dest.stat().st_size, time.time() - t0)
            self.cleanup()
            return dest
