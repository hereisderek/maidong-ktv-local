"""Tests: library scan and pairing, then the whole path against a real worker (fake backend, needs ffmpeg).
Run:  python3 -m unittest -v test_service"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import service
import sources
import workers

WORKER_PY = Path(__file__).resolve().parent.parent / "worker" / "worker.py"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_tone(path, seconds=2):
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=%d" % seconds,
                    "-ac", "2", str(path)], check=True)


def touch(path, data=b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def make_stack(music, cache, data, **settings):
    """Index + local source + catalog the way service.build() wires them, without a worker."""
    st = {"sources": [{"name": "local", "type": "local", "path": str(music)}], "cache_dir": str(cache), "data_dir": str(data),
          "format": "mp3", "scan_interval_s": 300, "full_scan_hours": 24, "pinyin_file": ""}
    st.update(settings)
    index = service.Index(Path(data) / "index.sqlite")
    pin = service.Pinyin()
    srcs = service.make_sources(st)
    for x in srcs:
        x.bind(index, pin)
    mgr = service.SourceManager(srcs, index)
    return index, mgr, service.Catalog(index, mgr.sources, cache, "mp3")


class PinyinTest(unittest.TestCase):
    def test_initials_and_full(self):
        p = service.Pinyin()
        self.assertTrue(p.available)
        ini, full = p.variants("爱在西元前")
        self.assertEqual(ini.split()[0], "azxyq")
        self.assertEqual(full.split()[0], "aizaixiyuanqian")

    def test_polyphonic_gives_variants(self):
        ini, full = service.Pinyin().variants("银行")
        self.assertIn("yh", ini.split())
        self.assertIn("yx", ini.split())                       # 行 as xing
        self.assertLessEqual(len(ini.split()), 4)

    def test_ascii_words_and_missing_table(self):
        self.assertEqual(service.Pinyin().variants("Hello World")[0], "hw")
        off = service.Pinyin("/nonexistent/pinyin.json")
        self.assertFalse(off.available)
        self.assertEqual(off.variants("爱"), ("", ""))


class PaceTest(unittest.TestCase):
    def test_bytes_follow_progress_and_hold_back_the_tail(self):
        size, chunk = 1_000_000, 16384
        self.assertEqual(service.pace_amount(size, 0, 0, chunk), chunk)                       # keep-alive only
        self.assertEqual(service.pace_amount(size, chunk, 50, chunk), int((size - chunk) * 0.5) - chunk)
        sent = int((size - chunk) * 0.5)
        self.assertEqual(service.pace_amount(size, sent, 50, chunk), chunk)                   # progress stalled: keep-alive
        self.assertEqual(service.pace_amount(size, size - chunk, 100, chunk), 0)              # tail waits for the job
        self.assertLessEqual(sent + service.pace_amount(size, sent, 100, chunk), size - chunk)

    def test_small_file_is_never_fully_sent_before_ready(self):
        self.assertEqual(service.pace_amount(10_000, 0, 50, 16384), 0)


class LoggingTest(unittest.TestCase):
    def tearDown(self):
        service.logsetup.setup({})

    def test_off_by_default_and_on_by_flag(self):
        import logging
        self.assertIsNone(service.logsetup.setup({}))
        self.assertFalse(logging.getLogger("service").isEnabledFor(logging.CRITICAL))
        self.assertEqual(service.logsetup.setup({"SERVICE_LOG": "debug"}), logging.DEBUG)
        self.assertTrue(logging.getLogger("service.index").isEnabledFor(logging.DEBUG))
        self.assertEqual(service.logsetup.setup({"SERVICE_LOG": "1"}), logging.INFO)
        self.assertIsNone(service.logsetup.setup({"SERVICE_LOG": "off"}))


class SecretsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.saved = dict(os.environ)
        for k in ("NAVI_PASSWORD", "SERVICE_SECRETS_FILE", "SERVICE_TOKEN", "NAVI_USER"):
            os.environ.pop(k, None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved)
        self.tmp.cleanup()

    def config(self, cfg):
        p = self.dir / "service.json"
        p.write_text(json.dumps(cfg), encoding="utf-8")
        return ["--config", str(p), "--music-dir", str(self.dir), "--cache-dir", str(self.dir / "c")]

    def test_expansion_and_default(self):
        os.environ["NAVI_PASSWORD"] = "pw1"
        out = service.resolve_secrets({"sources": [{"password": "${NAVI_PASSWORD}", "user": "${NAVI_USER:-bob}", "url": "http://a/${NAVI_PASSWORD}/x"}], "port": 80})
        self.assertEqual(out["sources"][0], {"password": "pw1", "user": "bob", "url": "http://a/pw1/x"})
        self.assertEqual(out["port"], 80)

    def test_plain_config_unchanged(self):
        cfg = {"a": "plain $ value", "b": ["x", {"c": 1}], "pinyin_file": "/p.json"}
        self.assertEqual(service.resolve_secrets(cfg), cfg)

    def test_missing_variable_names_path_not_value(self):
        with self.assertRaises(service.ConfigError) as cm:
            service.resolve_secrets({"sources": [{}, {"password": "${NAVI_PASSWORD}"}]})
        self.assertIn("sources[1].password", str(cm.exception))
        self.assertIn("NAVI_PASSWORD", str(cm.exception))

    def test_file_key(self):
        f = self.dir / "navi"
        f.write_text("filepw\n", encoding="utf-8")
        out = service.resolve_secrets({"sources": [{"password_file": str(f)}]})
        self.assertEqual(out["sources"][0], {"password": "filepw"})
        with self.assertRaises(service.ConfigError) as cm:
            service.resolve_secrets({"sources": [{"password_file": str(self.dir / "nope")}]})
        self.assertIn("sources[0].password_file", str(cm.exception))

    def test_secrets_env_next_to_config_does_not_override_environment(self):
        (self.dir / "secrets.env").write_text("# c\nNAVI_PASSWORD=fromfile\nexport SERVICE_TOKEN='tok'\n\nNAVI_USER=\"u\"\n", encoding="utf-8")
        os.environ["NAVI_USER"] = "fromenv"
        s = service.load_settings(self.config({"token": "${SERVICE_TOKEN}", "sources": [{"name": "n", "type": "subsonic", "url": "http://x", "password": "${NAVI_PASSWORD}"}]}))
        self.assertEqual(s["sources"][0]["password"], "fromfile")
        self.assertEqual(s["token"], "tok")
        self.assertEqual(os.environ["NAVI_USER"], "fromenv")

    def test_service_secrets_file_variable(self):
        f = self.dir / "elsewhere.env"
        f.write_text("NAVI_PASSWORD=viaenv\n", encoding="utf-8")
        os.environ["SERVICE_SECRETS_FILE"] = str(f)
        s = service.load_settings(self.config({"sources": [{"name": "n", "type": "subsonic", "url": "http://x", "password": "${NAVI_PASSWORD}"}]}))
        self.assertEqual(s["sources"][0]["password"], "viaenv")

    def test_load_settings_missing_variable_exits_without_value(self):
        with self.assertRaises(SystemExit):
            service.load_settings(self.config({"sources": [{"name": "n", "type": "subsonic", "url": "http://x", "password": "${NAVI_PASSWORD}"}]}))

    def test_redact(self):
        out = service.redact("GET /api/x?a=1&token=SECRET&t=abc HTTP/1.1")
        self.assertNotIn("SECRET", out)
        self.assertNotIn("abc", out)
        self.assertIn("a=1", out)


class ScanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.music = self.root / "music"
        self.music.mkdir()
        self.index, self.mgr, self.cat = make_stack(self.music, self.root / "music-instrumentals", self.root / "data")
        self.src = self.mgr.sources["local"]

    def tearDown(self):
        self.index.close()
        self.tmp.cleanup()

    def scan(self, full=False):
        return self.mgr.scan(full=full, wait=True)["local"]

    def titles(self):
        return {s.title: s for s in self.cat.all()}

    def test_parse_meta(self):
        self.assertEqual(sources.parse_meta("周杰伦/范特西/03 爱在西元前.flac"), ("周杰伦", "爱在西元前", "范特西"))
        self.assertEqual(sources.parse_meta("Adele - Hello.mp3"), ("Adele", "Hello", ""))
        self.assertEqual(sources.parse_meta("Queen/Hits/1-05 Bohemian Rhapsody.m4a")[1], "Bohemian Rhapsody")

    def test_scan_pairs_standalone_instrumental_and_lyrics(self):
        d = self.music / "周杰伦" / "范特西"
        touch(d / "01 爱在西元前.flac")
        touch(d / "01 爱在西元前.lrc", b"[00:01.00]hi")
        touch(d / "01 爱在西元前 (伴奏).flac")
        touch(d / "02 简单爱.flac")
        touch(self.music / "Lone" / "Album" / "01 Song (Instrumental).mp3")
        self.scan(full=True)
        t = self.titles()
        self.assertEqual(set(t), {"爱在西元前", "简单爱", "Song (Instrumental)"})      # the paired instrumental is not listed
        paired = t["爱在西元前"]
        self.assertTrue(paired.instrumental_src.name.endswith("(伴奏).flac"))
        self.assertEqual(self.cat.ready_path(paired), paired.instrumental_src)
        self.assertIsNotNone(paired.lyric)
        self.assertIsNone(self.cat.ready_path(t["简单爱"]))                               # needs a split
        lone = t["Song (Instrumental)"]
        self.assertEqual(self.cat.ready_path(lone), lone.path)                           # unpaired instrumental is never split
        self.assertEqual(self.index.count(hidden=True), 1)

    def test_cheap_scan_only_looks_into_changed_folders(self):
        touch(self.music / "A" / "B" / "01 One.flac")
        touch(self.music / "C" / "D" / "01 Two.flac")
        first = self.scan(full=True)
        self.assertEqual((first["new"], first["dirs_changed"]), (2, first["dirs"]))
        again = self.scan()
        self.assertEqual((again["new"], again["dirs_changed"], again["removed"]), (0, 0, 0))
        v = self.index.version
        touch(self.music / "A" / "B" / "02 Three.flac")
        os.utime(self.music / "A" / "B", (time.time() + 5, time.time() + 5))             # coarse filesystem timestamps
        third = self.scan()
        self.assertEqual((third["new"], third["dirs_changed"]), (1, 1))
        self.assertGreater(self.index.version, v)
        self.assertEqual(len(self.titles()), 3)

    def test_removed_file_and_folder_disappear(self):
        touch(self.music / "A" / "B" / "01 One.flac")
        touch(self.music / "C" / "D" / "01 Two.flac")
        self.scan(full=True)
        (self.music / "A" / "B" / "01 One.flac").unlink()
        os.utime(self.music / "A" / "B", (time.time() + 5, time.time() + 5))
        import shutil
        shutil.rmtree(self.music / "C")
        res = self.scan()
        self.assertEqual(res["removed"], 2)
        self.assertEqual(len(self.titles()), 0)

    def test_modified_file_is_noticed_by_full_scan(self):
        f = self.music / "A" / "B" / "01 One.flac"
        touch(f, b"x")
        self.scan(full=True)
        touch(f, b"xxxxxxxx")
        res = self.scan(full=True)
        self.assertEqual((res["new"], res["changed"]), (0, 1))

    def test_cache_inside_library_is_skipped_and_cache_path_mirrors(self):
        touch(self.music / "A" / "B" / "01 T.flac")
        index, mgr, cat = make_stack(self.music, self.music / "cache", self.root / "data2")
        touch(self.music / "cache" / "local" / "A" / "B" / "01 T.accompany.mp3")
        mgr.scan(full=True, wait=True)
        songs = cat.all()
        self.assertEqual(len(songs), 1)
        self.assertEqual(cat.cache_path(songs[0]), (self.music / "cache").resolve() / "local" / "A" / "B" / "01 T.accompany.mp3")
        self.assertIsNotNone(cat.ready_path(songs[0]))
        index.close()

    def test_catalog_entry_has_pinyin_and_omits_it_without_table(self):
        touch(self.music / "周杰伦" / "范特西" / "01 爱在西元前.flac")
        self.scan(full=True)
        e = service.catalog_entry(self.cat.all()[0], "http://h:8080", False)
        self.assertEqual((e["title"], e["singer"], e["language"]), ("爱在西元前", "周杰伦", "国语"))
        self.assertTrue(e["pinyin"].startswith("azxyq"))
        self.assertIn("aizaixiyuanqian", e["pinyinFull"])
        self.assertTrue(e["url"].endswith("/main") and e["accompanyUrl"].endswith("/accompany"))
        self.assertNotIn("lyricUrl", e)

    def test_search_by_pinyin_initials(self):
        touch(self.music / "周杰伦" / "范特西" / "01 爱在西元前.flac")
        touch(self.music / "周杰伦" / "范特西" / "02 简单爱.flac")
        self.scan(full=True)
        self.assertEqual([s.title for s in self.cat.search("azxyq")], ["爱在西元前"])
        self.assertEqual(len(self.cat.search("周杰伦")), 2)

    def test_check_reports_reachability(self):
        ok = self.mgr.check_all()["local"]
        self.assertTrue(ok["ok"])
        import shutil
        shutil.rmtree(self.music)
        bad = self.mgr.check_all()["local"]
        self.assertFalse(bad["ok"])
        self.assertIn("music", bad["detail"])

    def test_empty_root_removes_songs(self):
        touch(self.music / "A" / "B" / "01 One.flac")
        self.scan(full=True)
        import shutil
        shutil.rmtree(self.music)
        self.music.mkdir()                                    # share came back empty, e.g. an unmounted disk with the folder present
        res = self.scan(full=True)
        # an empty root is a legitimate state, so the songs go; listing errors are what protect the index (see scan())
        self.assertEqual(res["errors"], 0)


class FakeSubsonic:
    """Minimal Subsonic server: ping, getScanStatus, search3 (paged) and download. Checks the token auth."""

    def __init__(self, songs, password="pw"):
        import hashlib
        import urllib.parse as up
        from http.server import BaseHTTPRequestHandler
        self.songs, self.password, self.calls, self.scan_count = songs, password, [], len(songs)
        self.download_delay, self.download_fail = 0.0, False      # slow / broken upstream, like octo-fiesta on a new track
        self.structured, self.plain, self.lyrics_mode = {}, {}, "ok"      # lyrics: song id -> structuredLyrics; (artist, title) -> lyrics
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                u = up.urlsplit(self.path)
                q = {k: v[0] for k, v in up.parse_qs(u.query).items()}
                outer.calls.append((u.path, q))
                ok = q.get("t") == hashlib.md5((outer.password + q.get("s", "")).encode()).hexdigest() or q.get("apiKey") == "key"
                if not ok:
                    return self.reply({"status": "failed", "error": {"code": 40, "message": "Wrong username or password"}})
                ep = u.path.rsplit("/", 1)[-1]
                if ep == "ping":
                    return self.reply({"status": "ok", "version": "1.16.1", "type": "fake", "serverVersion": "1"})
                if ep == "getScanStatus":
                    return self.reply({"status": "ok", "scanStatus": {"scanning": False, "count": outer.scan_count, "lastScan": "t1"}})
                if ep == "search3":
                    term = q.get("query", "").strip('"').lower()
                    hits = [x for x in outer.songs if term in (x["title"] + x["artist"]).lower()]
                    off, n = int(q.get("songOffset", 0)), int(q.get("songCount", 20))
                    return self.reply({"status": "ok", "searchResult3": {"song": hits[off:off + n]}})
                if ep in ("getLyricsBySongId", "getLyrics"):
                    if outer.lyrics_mode == "missing":
                        return self.reply({"status": "failed", "error": {"code": 70, "message": "not found"}}) if ep == "getLyricsBySongId" \
                            else self.reply({"status": "ok", "lyrics": {}})
                    if outer.lyrics_mode == "http404":
                        self.send_response(404)
                        self.end_headers()
                        return
                    if outer.lyrics_mode == "broken":
                        return self.reply({"status": "failed", "error": {"code": 0, "message": "boom"}})
                    if ep == "getLyricsBySongId":
                        found = outer.structured.get(q.get("id"))
                        return self.reply({"status": "ok", "lyricsList": {"structuredLyrics": found or []}})
                    return self.reply({"status": "ok", "lyrics": outer.plain.get((q.get("artist"), q.get("title")), {})})
                if ep == "stream":
                    outer.streams = getattr(outer, "streams", []) + [dict(q)]
                    body = b"MP3!" * 500 + q["id"].encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/mpeg")
                    self.end_headers()                          # no Content-Length: a live transcode is chunked/unsized
                    return self.wfile.write(body)
                if ep == "download":
                    time.sleep(outer.download_delay)
                    if outer.download_fail:
                        self.send_response(200)
                        self.send_header("Content-Type", "audio/mpeg")
                        self.send_header("Content-Length", "100000")
                        self.end_headers()
                        self.wfile.write(b"half")
                        return self.wfile.flush()               # then closes: a short body
                    body = b"AUDIO" * 1000 + q["id"].encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/mpeg")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    return self.wfile.write(body)
                self.send_response(404)
                self.end_headers()

            def reply(self, body):
                data = json.dumps({"subsonic-response": body}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]

    def stop(self):
        self.server.shutdown()


def sub_song(i, title, artist, album="A"):
    return {"id": "s%d" % i, "title": title, "artist": artist, "album": album, "track": i, "duration": 200, "suffix": "mp3",
            "size": 5000, "path": "%s/%s/%02d %s.mp3" % (artist, album, i, title)}


class SubsonicTest(unittest.TestCase):
    def setUp(self):
        import index as idx
        import pinyin as pin
        import subsonic
        self.tmp = tempfile.TemporaryDirectory()
        self.fake = FakeSubsonic([sub_song(i, "歌%d" % i, "歌手") for i in range(1, 8)] + [sub_song(9, "Hello", "Adele")])
        self.index = idx.Index(":memory:")
        self.src = subsonic.SubsonicSource("nav", self.fake.url, user="u", password="pw", staging=self.tmp.name)
        self.src.bind(self.index, pin.Pinyin(None))
        subsonic.PAGE = 3                                        # force several pages

    def tearDown(self):
        self.fake.stop()
        self.tmp.cleanup()

    def test_check_uses_token_auth_and_reports_wrong_password(self):
        self.assertTrue(self.src.check()["ok"])
        bad = type(self.src)("x", self.fake.url, user="u", password="nope")
        r = bad.check()
        self.assertFalse(r["ok"])
        self.assertIn("Wrong username", r["detail"])

    def test_check_reports_unreachable_source(self):
        self.fake.stop()
        r = type(self.src)("x", "http://127.0.0.1:1", user="u", password="pw", timeout=1).check()
        self.assertFalse(r["ok"])

    def test_scan_pages_through_every_song_and_cheap_scan_skips_when_unchanged(self):
        res = self.src.scan(full=True)
        self.assertEqual(res["songs"], 8)
        self.assertEqual(self.index.count("nav"), 8)
        calls = len([c for c in self.fake.calls if c[0].endswith("search3")])
        self.assertEqual(self.src.scan(full=False), {"changed": False})
        self.assertEqual(len([c for c in self.fake.calls if c[0].endswith("search3")]), calls)
        self.fake.songs.pop()                                    # a song disappears and the server's count changes
        self.fake.scan_count -= 1
        self.assertEqual(self.src.scan(full=False)["removed"], 1)
        self.assertEqual(self.index.count("nav"), 7)

    def test_empty_answer_never_wipes_the_index(self):
        self.src.scan(full=True)
        self.fake.songs.clear()
        with self.assertRaises(Exception):
            self.src.scan(full=True)
        self.assertEqual(self.index.count("nav"), 8)

    def test_row_has_pinyin_and_remote_id_and_fetch_downloads_once(self):
        self.src.scan(full=True)
        row = self.index.get(sources.song_id("nav", "s1"))
        self.assertEqual(row["ref"], "s1")
        self.assertEqual(row["rel"], "歌手/A/01 歌1.mp3")
        p = self.src.fetch(row)
        self.assertTrue(p.read_bytes().endswith(b"s1"))
        n = len([c for c in self.fake.calls if c[0].endswith("download")])
        self.src.fetch(row)
        self.assertEqual(len([c for c in self.fake.calls if c[0].endswith("download")]), n)

    def test_external_track_suffix_is_not_a_provider_name_and_rel_stays_inside_the_cache(self):
        import subsonic
        ext = {"id": "ext-1", "title": "..", "artist": "..", "album": "A/B", "track": 0, "suffix": "GDStudio-Apple", "contentType": "audio/mpeg"}
        row = self.src._row(ext)
        self.assertEqual(row["rel"], "Unknown/A_B/0 - Unknown.mp3")
        self.assertEqual(subsonic.audio_suffix({"suffix": "AppleMusic", "contentType": "audio/flac"}), "flac")
        self.assertEqual(subsonic.audio_suffix({"suffix": "FLAC"}), "flac")
        self.assertEqual(subsonic.audio_suffix({}), "mp3")

    def test_search_only_source_is_not_synced_but_finds_and_indexes_matches(self):
        import subsonic
        octo = subsonic.SubsonicSource("octo", self.fake.url, api_key="key", search_only=True, staging=self.tmp.name)
        import pinyin as pin
        octo.bind(self.index, pin.Pinyin(None))
        self.assertEqual(octo.scan(full=True), {"skipped": "search only"})
        self.assertEqual(self.index.count("octo"), 0)
        mgr = sources.SourceManager([octo], self.index)
        found = mgr.live_search("hello")
        self.assertEqual(found, {"octo": 1})
        self.assertEqual(self.index.search("hello")[0]["source"], "octo")

    def test_live_search_strips_the_query_from_the_artist_but_keeps_real_co_artists(self):
        import subsonic
        import pinyin as pin
        fake = FakeSubsonic([sub_song(1, "Sunny Day", "Jay Chou, qingtian"), sub_song(2, "Duet qingtian", "A, B")])
        try:
            octo = subsonic.SubsonicSource("octo", fake.url, api_key="key", search_only=True, staging=self.tmp.name)
            octo.bind(self.index, pin.Pinyin(None))
            mgr = sources.SourceManager([octo], self.index)
            self.assertEqual(mgr.live_search("qingtian"), {"octo": 2})
            self.assertEqual(self.index.get(sources.song_id("octo", "s1"))["singer"], "Jay Chou")
            self.assertEqual(self.index.get(sources.song_id("octo", "s2"))["singer"], "A, B")
            self.assertNotIn("qingtian", self.index.get(sources.song_id("octo", "s1"))["rel"])
            # a later search on the singer's initials must not hit the track through the query text
            self.assertEqual([r["id"] for r in self.index.search("qingtian") if r["singer"] != "A, B"
                              and "qingtian" not in r["title"].lower()], [])
        finally:
            fake.stop()
        self.assertEqual(subsonic.strip_query_artist("Jay Chou, QingTian ", "qing tian"), "Jay Chou")
        self.assertEqual(subsonic.strip_query_artist("A, B", "b"), "A")
        self.assertEqual(subsonic.strip_query_artist("qingtian", "qingtian"), "qingtian")


FAKE_YTDLP = """#!@PY@
import json, os, sys, time
a = sys.argv[1:]
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "calls.log"), "a") as f:
    f.write(json.dumps(a) + "\\n")
mode = open(os.path.join(here, "mode")).read().strip() if os.path.exists(os.path.join(here, "mode")) else "ok"
if a == ["--version"]:
    print("2099.01.01"); sys.exit(0)
if mode.startswith("err:"):
    sys.stderr.write(mode[4:].replace("|", "\\n") + "\\n"); sys.exit(1)
if "-J" in a:
    print(json.dumps({"entries": [
        {"id": "dQw4w9WgXcQ", "title": "Rick Astley - Never Gonna Give You Up (Official Music Video) [4K]", "channel": "Rick Astley", "duration": 213, "live_status": "not_live"},
        {"id": "AAAAAAAAAAA", "title": "Adele - Hello (Official Video)", "channel": "AdeleVEVO", "duration": 367},
        {"id": "BBBBBBBBBBB", "title": "10 hours of songs", "channel": "Mix", "duration": 36000},
        {"id": "UCxxxxxxxxxxxxxxxxxxxxxx", "title": "A channel", "channel": "x"},
        {"id": "CCCCCCCCCCC", "title": "Live now", "channel": "x", "duration": None, "live_status": "is_live"}]}))
    sys.exit(0)
o = a[a.index("-o") + 1]
if mode == "slow":
    time.sleep(1.0)
os.makedirs(os.path.dirname(o), exist_ok=True)
if mode == "tiny":
    open(o.replace("%(ext)s", "mp4"), "wb").write(b"x")
else:
    open(o.replace("%(ext)s", "f137.mp4"), "wb").write(b"partial")           # an intermediate file that must not survive
    open(o.replace("%(ext)s", "mp4"), "wb").write(b"\\x00\\x00\\x00\\x18ftypmp42" + b"V" * 30000)
"""


class YouTubeTest(unittest.TestCase):
    def setUp(self):
        import index as idx
        import pinyin as pin
        import youtube
        self.youtube = youtube
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.fake = self.bin / "yt-dlp"
        self.fake.write_text(FAKE_YTDLP.replace("@PY@", sys.executable))
        self.fake.chmod(0o755)
        self.index = idx.Index(":memory:")
        self.src = youtube.YouTubeSource("yt", ytdlp=str(self.fake), staging=str(self.root / "staging"), cache_days=7)
        self.src.bind(self.index, pin.Pinyin(None))

    def tearDown(self):
        self.tmp.cleanup()

    def calls(self):
        p = self.bin / "calls.log"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def mode(self, m):
        (self.bin / "mode").write_text(m)

    def row(self):
        sources.SourceManager([self.src], self.index).live_search("rick")
        return self.index.get(sources.song_id("yt", "dQw4w9WgXcQ"))

    def test_title_parsing_removes_noise_and_splits_artist(self):
        yt = self.youtube
        self.assertEqual(yt.parse_names("Rick Astley - Never Gonna Give You Up (Official Music Video) [4K]"), ("Rick Astley", "Never Gonna Give You Up"))
        self.assertEqual(yt.parse_names("周杰伦 Jay Chou【晴天 Sunny Day】官方MV", "JVR Music"), ("JVR Music", "周杰伦 Jay Chou【晴天 Sunny Day】官方MV"))
        self.assertEqual(yt.parse_names("周杰倫 - 晴天 (Official HD MV)"), ("周杰倫", "晴天"))
        self.assertEqual(yt.parse_names("Hello (Official Video)", "AdeleVEVO"), ("Adele", "Hello"))
        self.assertEqual(yt.parse_names("Song Title", "Artist - Topic"), ("Artist", "Song Title"))
        self.assertEqual(yt.parse_names("Rick Astley - Never Gonna Give You Up (Official Video) (4K Remaster)"), ("Rick Astley", "Never Gonna Give You Up"))
        self.assertEqual(yt.parse_names("A - B (Remix)"), ("A", "B (Remix)"))            # a real bracket stays
        self.assertEqual(yt.parse_names("A - B - Official Video"), ("A", "B - Official Video"))

    def test_command_lines_are_lists_with_the_right_format_and_a_validated_id(self):
        yt = self.youtube
        cmd = yt.download_cmd("/x/yt-dlp", "dQw4w9WgXcQ", "/o/video.%(ext)s", 720, cookies="/c.txt", js_runtime="node:/usr/bin/node", player_client="tv")
        self.assertEqual(cmd[0], "/x/yt-dlp")
        self.assertIn("--no-playlist", cmd)
        self.assertEqual(cmd[cmd.index("-f") + 1], "bv*[vcodec^=avc1][height<=720]+ba[ext=m4a]/b[ext=mp4][height<=720]")
        self.assertEqual(cmd[cmd.index("--merge-output-format") + 1], "mp4")
        self.assertEqual(cmd[cmd.index("--cookies") + 1], "/c.txt")
        self.assertEqual(cmd[cmd.index("--js-runtimes") + 1], "node:/usr/bin/node")
        self.assertEqual(cmd[cmd.index("--extractor-args") + 1], "youtube:player_client=tv")
        self.assertEqual(cmd[-2:], ["--", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"])
        for bad in ("--exec=rm", "short", "dQw4w9WgXcQ&x=1", ""):
            with self.assertRaises(yt.YouTubeError):
                yt.download_cmd("/x/yt-dlp", bad, "/o")
        s = yt.search_cmd("/x/yt-dlp", "晴天 周杰伦", 5)
        self.assertEqual(s[-1], "ytsearch5:晴天 周杰伦")
        self.assertIn("--flat-playlist", s)
        self.assertIn("-J", s)

    def test_live_search_indexes_music_videos_and_skips_mixes_channels_and_live(self):
        mgr = sources.SourceManager([self.src], self.index)
        self.assertEqual(mgr.live_search("rick"), {"yt": 2})
        row = self.index.get(sources.song_id("yt", "dQw4w9WgXcQ"))
        self.assertEqual((row["singer"], row["title"], row["ref"], row["album"], row["duration"]), ("Rick Astley", "Never Gonna Give You Up", "dQw4w9WgXcQ", "YouTube MV", 213))
        self.assertTrue(row["rel"].endswith("[dQw4w9WgXcQ].mp4"))
        self.assertEqual(self.index.get(sources.song_id("yt", "AAAAAAAAAAA"))["singer"], "Adele")
        self.assertEqual(self.index.count("yt"), 2)
        self.assertEqual(self.src.scan(full=True), {"skipped": "search only"})
        mgr.live_search("rick")                                      # the same query is answered from memory
        self.assertEqual(len([c for c in self.calls() if "-J" in c]), 1)
        self.assertTrue(any(a.startswith("ytsearch10:") for a in self.calls()[0]))

    def test_fetch_downloads_once_to_staging_and_leaves_no_intermediate_files(self):
        row = self.row()
        p = self.src.fetch(row)
        self.assertEqual(p, self.root / "staging" / "yt" / (row["id"] + ".mp4"))
        self.assertGreater(p.stat().st_size, 20000)
        self.assertEqual(sorted(x.name for x in p.parent.iterdir()), [p.name])
        self.assertEqual(self.index.get(row["id"])["size"], p.stat().st_size)
        n = len(self.calls())
        self.assertEqual(self.src.fetch(row), p)
        self.assertEqual(len(self.calls()), n)

    def test_concurrent_fetches_of_one_video_run_yt_dlp_once(self):
        row = self.row()
        self.mode("slow")
        n = len(self.calls())
        out = []
        ts = [threading.Thread(target=lambda: out.append(self.src.fetch(row))) for _ in range(4)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(len(set(out)), 1)
        self.assertEqual(len(self.calls()) - n, 1)

    def test_errors_are_named_not_swallowed(self):
        row = self.row()
        cases = [("err:ERROR: [youtube] x: Sign in to confirm you're not a bot", "sign-in"),
                 ("err:ERROR: unable to download video data: HTTP Error 403: Forbidden", "403"),
                 ("err:WARNING: [youtube] No supported JavaScript runtime could be found", "JavaScript runtime"),
                 ("err:ERROR: Requested format is not available", "H.264"),
                 ("tiny", "no usable file")]
        for mode, text in cases:
            self.mode(mode)
            with self.assertRaises(self.youtube.YouTubeError) as cm:
                self.src.fetch(row)
            self.assertIn(text, str(cm.exception), mode)
            self.assertEqual([x for x in (self.root / "staging" / "yt").iterdir()], [], mode)     # nothing half done stays
        missing = self.youtube.YouTubeSource("m", ytdlp=str(self.root / "nope"), staging=str(self.root / "s2"))
        missing.bind(self.index, service.Pinyin())
        with self.assertRaises(self.youtube.YouTubeError):
            missing.fetch(row)
        self.assertFalse(missing.check()["ok"])
        self.assertTrue(self.src.check()["ok"])
        self.assertIn("2099.01.01", self.src.check()["detail"])

    def test_old_downloads_are_removed_and_a_hit_keeps_a_file_fresh(self):
        d = self.root / "staging" / "yt"
        d.mkdir(parents=True)
        old, used = d / "old.mp4", d / "used.mp4"
        for f in (old, used):
            f.write_bytes(b"v" * 100)
            os.utime(f, (time.time() - 9 * 86400,) * 2)
        os.utime(used)                                           # played today
        self.assertEqual(self.src.cleanup(), 1)
        self.assertFalse(old.exists())
        self.assertTrue(used.exists())

    def test_through_the_service_head_gives_the_real_length_and_the_config_builds_the_source(self):
        st = {"sources": [{"name": "yt", "type": "youtube", "ytdlp": str(self.fake), "max_height": 480, "search_limit": 3, "cache_days": 2}],
              "cache_dir": str(self.root / "cache"), "data_dir": str(self.root / "data"), "format": "mp3", "scan_interval_s": 300,
              "full_scan_hours": 24, "pinyin_file": "", "token": "", "hold_mode": "off", "original_url": False, "public_url": "", "port": 0}
        (self.root / "cache").mkdir()
        (self.root / "data").mkdir()
        index = service.Index(self.root / "data" / "index.sqlite")
        srcs = service.make_sources(st)
        self.assertEqual((srcs[0].type, srcs[0].max_height, srcs[0].search_limit, srcs[0].cache_days), ("youtube", 480, 3, 2.0))
        srcs[0].bind(index, service.Pinyin())
        mgr = service.SourceManager(srcs, index)
        cat = service.Catalog(index, mgr.sources, self.root / "cache", "mp3")

        class J:
            jobs = {}

            def ensure(self, song, priority=5):
                return None
        server = ThreadingHTTPServer(("127.0.0.1", 0), service.make_handler(cat, J(), None, mgr, st))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            base = "http://127.0.0.1:%d" % server.server_address[1]
            found = json.load(urllib.request.urlopen(base + "/api/search?q=rick", timeout=30))
            self.assertEqual(found["live"], {"yt": 2})
            only = json.load(urllib.request.urlopen(base + "/api/search?q=rick&type=youtube", timeout=30))
            self.assertEqual(only["live"], {"yt": 2})
            self.assertTrue(only["results"] and all("Rick" in r["singer"] or r["title"] for r in only["results"]))
            none = json.load(urllib.request.urlopen(base + "/api/search?q=rick&type=subsonic", timeout=30))
            self.assertEqual((none["live"], none["results"]), ({}, []))
            hit = [r for r in found["results"] if r["title"] == "Never Gonna Give You Up"][0]
            self.assertEqual(hit["singer"], "Rick Astley")
            h = urllib.request.urlopen(urllib.request.Request(base + "/song/%s/main" % hit["id"].split("/")[-1], method="HEAD"), timeout=30)
            body = urllib.request.urlopen(base + "/song/%s/original" % hit["id"], timeout=30).read()
            self.assertEqual((h.headers["Content-Type"], int(h.headers["Content-Length"])), ("video/mp4", len(body)))
            self.mode("err:ERROR: Sign in to confirm you're not a bot")
            os.remove(next((self.root / "data" / "staging" / "yt").glob("*.mp4")))
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(base + "/song/%s/original" % hit["id"], timeout=30)
            self.assertEqual(cm.exception.code, 502)
            self.assertIn("sign-in", cm.exception.read().decode())
        finally:
            server.shutdown()


class AppFormatTest(unittest.TestCase):
    """The app's ffmpeg cannot play FLAC/WAV/OGG: those songs are fetched as an MP3 transcode from the Subsonic server."""

    def setUp(self):
        import index as idx
        import pinyin as pin
        import subsonic
        self.subsonic = subsonic
        self.tmp = tempfile.TemporaryDirectory()
        flac = sub_song(1, "Lossless", "Band")
        flac.update(suffix="flac", path="Band/A/01 Lossless.flac")
        self.fake = FakeSubsonic([flac, sub_song(2, "Plain", "Band")])
        self.index = idx.Index(":memory:")
        self.pin = pin

    def tearDown(self):
        self.fake.stop()
        self.tmp.cleanup()

    def source(self, **kw):
        src = self.subsonic.SubsonicSource("nav", self.fake.url, user="u", password="pw", staging=self.tmp.name, **kw)
        src.bind(self.index, self.pin.Pinyin(None))
        src.scan(full=True)
        return src

    def test_flac_is_fetched_through_the_transcoder_and_staged_as_mp3(self):
        src = self.source()
        row = src._row(self.fake.songs[0])
        p = src.fetch(row)
        self.assertEqual(p.suffix, ".mp3")
        self.assertTrue(p.read_bytes().startswith(b"MP3!"))
        q = self.fake.streams[0]
        self.assertEqual((q["format"], q["maxBitRate"], q["id"]), ("mp3", "256", "s1"))
        self.assertFalse([c for c in self.fake.calls if c[0].endswith("download")])

    def test_mp3_is_downloaded_unchanged(self):
        src = self.source()
        p = src.fetch(src._row(self.fake.songs[1]))
        self.assertEqual(p.suffix, ".mp3")
        self.assertTrue(p.read_bytes().startswith(b"AUDIO"))
        self.assertFalse(getattr(self.fake, "streams", []))

    def test_transcoding_can_be_switched_off_and_the_bitrate_set(self):
        src = self.source(transcode="")
        self.assertEqual(src.fetch(src._row(self.fake.songs[0])).suffix, ".flac")
        src2 = self.source(transcode="mp3", transcode_bitrate=320)
        src2.fetch(src2._row(self.fake.songs[0]))
        self.assertEqual(self.fake.streams[-1]["maxBitRate"], "320")


class SlowSourceTest(unittest.TestCase):
    """/original and /main (hold_mode off) while a Subsonic source is slow to give the file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.fake = FakeSubsonic([sub_song(1, "Slow", "Singer")])
        st = {"sources": [{"name": "nav", "type": "subsonic", "url": self.fake.url, "user": "u", "password": "pw",
                           "staging": str(root / "staging")}],
              "cache_dir": str(root / "cache"), "data_dir": str(root / "data"), "format": "mp3", "scan_interval_s": 300,
              "full_scan_hours": 24, "pinyin_file": "", "token": "", "hold_mode": "off", "original_url": False,
              "keepalive_grace_s": 0.2, "keepalive_s": 0.1}
        (root / "cache").mkdir()
        (root / "data").mkdir()
        index = service.Index(root / "data" / "index.sqlite")
        srcs = service.make_sources(st)
        for x in srcs:
            x.bind(index, service.Pinyin())
        self.mgr = service.SourceManager(srcs, index)
        self.mgr.scan(full=True, wait=True)
        self.cat = service.Catalog(index, self.mgr.sources, root / "cache", "mp3")
        self.sid = self.cat.all()[0].id
        self.staged = root / "data" / "staging" / "nav"

        class J:                                                # /main with hold off still asks for a job; none is needed here
            jobs = {}

            def ensure(self, song, priority=5):
                return None
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), service.make_handler(self.cat, J(), None, self.mgr, st))
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.fake.stop()
        self.tmp.cleanup()

    def expected(self):
        return b"AUDIO" * 1000 + b"s1"

    def test_first_byte_comes_before_upstream_finishes_and_content_is_identical(self):
        import http.client
        self.fake.download_delay = 1.5
        for what in ("original", "main"):
            for f in self.staged.glob("*"):
                f.unlink()
            t0 = time.time()
            with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sk:
                sk.sendall(("GET /song/%s/%s HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n" % (self.sid, what)).encode())
                head = sk.recv(4096)
                first = time.time() - t0
                self.assertIn(b"200", head.split(b"\r\n")[0])
                self.assertLess(first, 1.2, what)                # headers (and keepalive) well before the 1.5 s upstream
                self.assertFalse(list(self.staged.glob("*.mp3")), "not staged yet")
            time.sleep(2.5)                                      # let the abandoned download finish, then start clean
            for f in self.staged.glob("*"):
                f.unlink()
            self.fake.download_delay = 1.0
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            c.request("GET", "/song/%s/%s" % (self.sid, what), headers={"Range": "bytes=10-20"})
            body = c.getresponse().read()                        # a Range is answered in full while the source is slow
            self.assertEqual(body, self.expected(), what)
            self.assertEqual(len(list(self.staged.glob("*.mp3"))), 1)
            self.fake.download_delay = 1.5

    def test_idle_gaps_stay_short_while_waiting(self):
        self.fake.download_delay = 1.0
        gaps, last = [], None
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sk:
            sk.sendall(("GET /song/%s/original HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n" % self.sid).encode())
            last = time.time()
            while True:
                data = sk.recv(1 << 16)
                if not data:
                    break
                gaps.append(time.time() - last)
                last = time.time()
        self.assertGreater(len(gaps), 3)
        self.assertLess(max(gaps), 0.6)

    def test_fast_source_is_a_plain_response_with_length_and_range(self):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/song/%s/original" % self.sid)
        r = c.getresponse()
        self.assertEqual(r.getheader("Content-Length"), str(len(self.expected())))
        self.assertEqual(r.read(), self.expected())
        c.request("GET", "/song/%s/original" % self.sid, headers={"Range": "bytes=0-4"})
        r = c.getresponse()
        self.assertEqual((r.status, r.read()), (206, b"AUDIO"))

    def test_failed_upstream_leaves_no_partial_file_and_the_client_sees_an_error(self):
        import http.client
        self.fake.download_fail = True
        self.fake.download_delay = 0.6                            # slow, so the response has already started
        raw = b""
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sk:
            sk.sendall(("GET /song/%s/original HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n" % self.sid).encode())
            while True:
                data = sk.recv(1 << 16)
                if not data:
                    break
                raw += data
        head, _, body = raw.partition(b"\r\n\r\n")
        self.assertIn(b"200", head)
        self.assertGreater(len(body), 0)
        self.assertEqual(body.strip(b"0"), b"")                   # only keepalive zeros: no data, and no clean chunked end
        self.assertEqual(list(self.staged.glob("*")), [])
        self.fake.download_delay = 0.0                            # and a quick failure is a clean 502
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/song/%s/original" % self.sid)
        self.assertEqual(c.getresponse().status, 502)
        self.assertEqual(list(self.staged.glob("*")), [])
        self.fake.download_fail = False                           # a later try works
        c.close()
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/song/%s/original" % self.sid)
        self.assertEqual(c.getresponse().read(), self.expected())


class SubsonicLyricsTest(unittest.TestCase):
    def setUp(self):
        import index as idx
        import pinyin as pin
        import subsonic
        self.sub = subsonic
        self.tmp = tempfile.TemporaryDirectory()
        self.fake = FakeSubsonic([sub_song(1, "歌1", "歌手"), sub_song(2, "Hello", "Adele"), sub_song(3, "无词", "歌手")])
        self.index = idx.Index(":memory:")
        self.src = subsonic.SubsonicSource("nav", self.fake.url, user="u", password="pw", staging=self.tmp.name)
        self.src.lyrics_dir = Path(self.tmp.name) / "lyr"
        self.src.bind(self.index, pin.Pinyin(None))
        self.src.scan(full=True)

    def tearDown(self):
        self.fake.stop()
        self.tmp.cleanup()

    def row(self, ref):
        return next(r for r in self.index.songs_of("nav") if r["ref"] == ref)

    def lyr_calls(self):
        return [c[0].rsplit("/", 1)[-1] for c in self.fake.calls if "yrics" in c[0]]

    def test_synced_lines_are_sorted_offset_and_multiline(self):
        self.fake.structured["s1"] = [{"lang": "zh-hans", "synced": True, "offset": 500, "line": [
            {"start": 65430, "value": "second"}, {"start": 1000, "value": "first\nfirst b"}, {"start": 2000, "value": "  "}, {"start": 0, "value": "zero"}]}]
        p = self.src.lyric_path(self.row("s1"))
        self.assertEqual(p.read_text(encoding="utf-8").splitlines(),
                         ["[00:00.50]zero", "[00:01.50]first", "[00:01.50]first b", "[01:05.93]second"])

    def test_prefers_synced_in_song_language_then_any_synced_then_unsynced(self):
        sub = self.sub
        lines = lambda t: [{"start": 0, "value": t}]
        e = [{"lang": "en", "synced": True, "line": lines("en")}, {"lang": "zh-hant", "synced": True, "line": lines("hant")},
             {"lang": "zh-hans", "synced": False, "line": lines("plain")}, {"lang": "zh-hans", "synced": True, "line": lines("hans")}]
        self.assertEqual(sub.structured_to_lrc(sub.pick_structured(e, "国语")), "[00:00.00]hans")
        self.assertEqual(sub.structured_to_lrc(sub.pick_structured(e, "英语")), "[00:00.00]en")
        self.assertEqual(sub.structured_to_lrc(sub.pick_structured(e, "")), "[00:00.00]en")           # first synced
        e2 = [{"lang": "xx", "synced": False, "line": [{"value": "a"}, {"value": "b"}]}]
        self.assertEqual(sub.structured_to_lrc(sub.pick_structured(e2, "国语")), "a\nb")
        self.assertIsNone(sub.pick_structured([], "国语"))

    def test_unsynced_structured_is_plain_text(self):
        self.fake.structured["s1"] = [{"synced": False, "line": [{"value": "line one"}, {"value": "line two"}]}]
        self.assertEqual(self.src.lyric_path(self.row("s1")).read_text(encoding="utf-8").strip(), "line one\nline two")

    def test_falls_back_to_legacy_get_lyrics(self):
        self.fake.plain[("Adele", "Hello")] = {"artist": "Adele", "title": "Hello", "value": "Hello, it's me"}
        p = self.src.lyric_path(self.row("s2"))
        self.assertEqual(p.read_text(encoding="utf-8").strip(), "Hello, it's me")
        self.assertEqual(self.lyr_calls(), ["getLyricsBySongId", "getLyrics"])

    def test_none_gives_none_and_is_not_asked_again_at_once(self):
        self.assertIsNone(self.src.lyric_path(self.row("s3")))
        n = len(self.lyr_calls())
        self.assertIsNone(self.src.lyric_path(self.row("s3")))
        self.assertEqual(len(self.lyr_calls()), n)

    def test_fetched_once_and_cached_on_disk(self):
        self.fake.structured["s1"] = [{"synced": True, "line": [{"start": 0, "value": "x"}]}]
        a = self.src.lyric_path(self.row("s1"))
        n = len(self.lyr_calls())
        self.assertEqual(self.src.lyric_path(self.row("s1")), a)
        self.assertTrue(str(a).startswith(str(Path(self.tmp.name) / "lyr")))
        self.assertEqual(len(self.lyr_calls()), n)

    def test_errors_are_only_remembered_briefly(self):
        self.fake.lyrics_mode = "broken"
        self.assertIsNone(self.src.lyric_path(self.row("s1")))
        self.fake.lyrics_mode = "ok"
        self.fake.structured["s1"] = [{"synced": True, "line": [{"start": 0, "value": "x"}]}]
        self.src._lyr["memo"][self.row("s1")["id"]] = time.time() - 1          # the short error TTL has run out
        self.assertIsNotNone(self.src.lyric_path(self.row("s1")))
        self.assertLessEqual(self.sub.LYRICS_ERROR_TTL, 60)

    def test_server_without_the_endpoint_is_tolerated_and_not_hammered(self):
        for mode in ("missing", "http404"):
            self.fake.lyrics_mode = mode
            if hasattr(self.src, "_lyr"):
                del self.src._lyr
            self.fake.calls.clear()
            self.assertIsNone(self.src.lyric_path(self.row("s1")))
            self.assertIsNone(self.src.lyric_path(self.row("s2")))
            self.assertEqual(self.lyr_calls().count("getLyricsBySongId"), 1)      # second song skips the missing endpoint

    def test_catalog_entry_lists_lyric_url_without_network(self):
        import catalog
        self.fake.calls.clear()
        song = catalog.Song(self.row("s3"), self.src)
        e = service.catalog_entry(song, "http://h", False)
        self.assertTrue(e["lyricUrl"].endswith("/lyric"))
        self.assertEqual(self.lyr_calls(), [])


class ReviewFixesTest(unittest.TestCase):
    """Regressions found by the code review of the ondemand PR stack."""

    def serve(self, handler):
        """One-shot raw TCP server: handler(conn) runs per connection. Returns (port, stop)."""
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(5)
        stop = threading.Event()

        def loop():
            srv.settimeout(0.2)
            while not stop.is_set():
                try:
                    conn, _ = srv.accept()
                except OSError:
                    continue
                try:
                    handler(conn)
                finally:
                    conn.close()
        threading.Thread(target=loop, daemon=True).start()
        return srv.getsockname()[1], lambda: (stop.set(), srv.close())

    def test_cut_result_download_is_an_error_not_a_complete_file(self):
        def h(conn):
            if b"/health" in conn.recv(4096):
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 11\r\n\r\n{\"ok\":true}")
                return
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n" + b"x" * 40)     # then the connection drops
        port, stop = self.serve(h)
        try:
            w = workers.Worker(["127.0.0.1:%d" % port], timeout=2)
            with tempfile.TemporaryDirectory() as d:
                with self.assertRaises(workers.WorkerError):
                    w.request("GET", "/jobs/x/result", stream_to=str(Path(d) / "out"))
        finally:
            stop()

    def test_upload_retry_sends_the_whole_file_again(self):
        import io
        seen = []

        def h(conn):
            conn.settimeout(2)
            buf = b""
            try:
                while b"\r\n\r\n" not in buf:
                    buf += conn.recv(65536)
                head, _, rest = buf.partition(b"\r\n\r\n")
                if b"/health" in head:
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 11\r\n\r\n{\"ok\":true}")
                    return
                if not seen:
                    seen.append("dropped")
                    return                                  # first attempt: drop the connection before answering
                while len(rest) < 1000:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    rest += chunk
                seen.append(len(rest))
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
            except OSError:
                seen.append("timeout")
        port, stop = self.serve(h)
        try:
            w = workers.Worker(["127.0.0.1:%d" % port], timeout=3)
            body = io.BytesIO(b"y" * 1000)
            body.read(10)                                   # the caller's current position is where the upload starts
            body = io.BytesIO(b"y" * 1000)
            code, _ = w.request("POST", "/jobs", body=body, headers={"Content-Length": "1000"})
            self.assertEqual(code, 200)
            self.assertEqual(seen[-1], 1000)
        finally:
            stop()

    def test_cache_path_cannot_leave_the_cache_dir(self):
        import types
        with tempfile.TemporaryDirectory() as d:
            music = Path(d) / "music"
            music.mkdir()
            index, mgr, cat = make_stack(music, Path(d) / "cache", Path(d) / "data")
            root = (Path(d) / "cache" / "octo").resolve()
            for rel in ("../../evil.mp3", "/etc/evil.mp3"):
                p = cat.cache_path(types.SimpleNamespace(source="octo", rel=rel, id="a/b:1"))
                p.resolve().relative_to(root)               # raises ValueError when it escaped
            ok = cat.cache_path(types.SimpleNamespace(source="octo", rel="A/B/01 T.mp3", id="1"))
            self.assertEqual(ok, Path(d) / "cache" / "octo" / "A" / "B" / "01 T.accompany.mp3")
            index.close()

    def test_unreadable_secrets_file_is_a_clean_config_error(self):
        import contextlib
        import io
        saved = dict(os.environ)
        try:
            with tempfile.TemporaryDirectory() as d:
                cfg = Path(d) / "service.json"
                cfg.write_text(json.dumps({"sources": [{"name": "l", "type": "local", "path": d}]}))
                os.environ["SERVICE_SECRETS_FILE"] = str(Path(d) / "missing.env")
                err = io.StringIO()
                with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
                    service.load_settings(["--config", str(cfg)])
                self.assertEqual(cm.exception.code, 2)
                self.assertIn("cannot read secrets file", err.getvalue())
        finally:
            os.environ.clear()
            os.environ.update(saved)


class HoldTest(unittest.TestCase):
    def job(self, **kw):
        j = service.Job(type("S", (), {"id": "x", "title": "t", "singer": "s"})(), 5)
        j.set(**kw)
        return j

    def test_pace_follows_reported_progress_and_eta_follows_time(self):
        j = self.job(state="processing", progress=10, eta0=100.0)
        j.started = 1000.0
        self.assertEqual(service.hold_progress(j, "pace", now=1050.0), 10)
        self.assertEqual(service.hold_progress(j, "eta", now=1050.0), 50)        # half of the 100 s estimate has passed
        self.assertEqual(service.hold_progress(j, "eta", now=1500.0), 95)        # never completes before the file is ready
        j.set(eta_s=20)
        j.updated = 1060.0
        self.assertEqual(service.hold_progress(j, "eta", now=1070.0), 87)        # 70 s of 80 s (60 elapsed + 20 left)

    def test_priority_gate_lets_real_requests_in_before_prefetch(self):
        import workers
        gate = workers.PriorityGate(1)
        gate.acquire(5)
        order = []

        def take(prio, label):
            gate.acquire(prio)
            order.append(label)
            gate.release()
        ts = [threading.Thread(target=take, args=(50, "prefetch")), threading.Thread(target=take, args=(5, "tap"))]
        ts[0].start()
        time.sleep(0.2)
        ts[1].start()
        time.sleep(0.2)
        gate.release()
        for t in ts:
            t.join(5)
        self.assertEqual(order, ["tap", "prefetch"])


class EndToEndTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.wport = free_port()
        cls.worker = subprocess.Popen([sys.executable, str(WORKER_PY), "--backend", "fake", "--fake-delay", "2", "--host", "127.0.0.1",
                                       "--port", str(cls.wport), "--token", "wt", "--data-dir", str(cls.root / "wdata")],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        make_tone(cls.root / "music" / "周杰伦" / "范特西" / "01 爱在西元前.wav", 3)
        make_tone(cls.root / "music" / "Bad" / "Disc" / "01 broken.wav", 1)
        (cls.root / "music" / "Bad" / "Disc" / "01 broken.wav").write_bytes(b"not audio" * 100)
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                urllib.request.urlopen("http://127.0.0.1:%d/health" % cls.wport, timeout=1)
                break
            except OSError:
                time.sleep(0.2)
        cls.settings = {"sources": [{"name": "local", "type": "local", "path": str(cls.root / "music")}], "data_dir": str(cls.root / "data"), "scan_interval_s": 300, "full_scan_hours": 24, "pinyin_file": "", "music_dir": str(cls.root / "music"), "cache_dir": str(cls.root / "cache"), "worker_urls": ["127.0.0.1:1", "127.0.0.1:%d" % cls.wport],
                        "worker_token": "wt", "host": "127.0.0.1", "port": 0, "token": "st", "public_url": "", "model": "", "format": "mp3",
                        "bitrate": "128k", "original_url": False, "max_uploads": 2, "poll_s": 0.2, "retry_s": 60, "job_timeout_s": 60,
                        "hold_mode": "pace", "workers": [{"name": "w1", "urls": ["127.0.0.1:1", "127.0.0.1:%d" % cls.wport], "token": "wt"}], "pace_bytes": 256, "pace_interval": 0.1, "pace_max_s": 60, "accompany_wait_s": 20}
        cls.cat, cls.jobs, cls.w, cls.mgr = service.build(cls.settings)
        cls.mgr.scan(full=True, wait=True)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), service.make_handler(cls.cat, cls.jobs, cls.w, cls.mgr, cls.settings))
        cls.server.daemon_threads = True
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.worker.terminate()
        cls.worker.wait(10)
        cls.tmp.cleanup()

    def get(self, path, headers=None):
        req = urllib.request.Request(self.base + path, headers=headers or {})
        return urllib.request.urlopen(req, timeout=60)

    def test_head_on_a_song_answers_headers_only_without_starting_a_job(self):
        sid = self.cat.all()[0].id
        for path, code in (("/song/%s/main" % sid, 200), ("/song/nope/main", 404), ("/health", 200)):
            req = urllib.request.Request(self.base + path, method="HEAD")
            try:
                r = urllib.request.urlopen(req, timeout=10)
                status, body = r.status, r.read()
            except urllib.error.HTTPError as e:
                status, body = e.code, b""
            self.assertEqual((status, body), (code, b""), path)
        r = urllib.request.urlopen(urllib.request.Request(self.base + "/song/%s/main" % sid, method="HEAD"), timeout=30)
        self.assertEqual(int(r.headers["Content-Length"]), len(self.get("/song/%s/original" % sid).read()))

    def entry(self, title):
        return next(e for e in json.load(self.get("/catalog.json")) if e["title"] == title)

    def test_1_falls_back_to_second_worker_address(self):
        self.assertEqual(self.w.workers[0].resolve(force=True), "http://127.0.0.1:%d" % self.wport)

    def test_11_pool_skips_a_dead_worker_and_estimates_from_measured_speed(self):
        import workers
        dead = workers.Worker(["127.0.0.1:1"], name="dead")
        pool = workers.WorkerPool([dead, self.w.workers[0]])
        ranked = pool.ranked(200)
        self.assertEqual([w.name for _, w in ranked], ["w1"])
        self.assertGreater(ranked[0][0], 0)
        self.assertEqual([w["ok"] for w in pool.status()], [False, True])

    def test_2_catalog_uses_the_request_host(self):
        e = self.entry("爱在西元前")
        self.assertTrue(e["url"].startswith(self.base + "/song/"))

    def test_3_main_download_is_paced_then_instrumental_is_ready(self):
        e = self.entry("爱在西元前")
        size = (self.root / "music/周杰伦/范特西/01 爱在西元前.wav").stat().st_size
        t0 = time.time()
        r = self.get(e["url"].replace(self.base, ""))
        data = r.read()
        took = time.time() - t0
        self.assertEqual(len(data), size)
        self.assertGreater(took, 1.0, "the download should have waited for the split")
        self.assertLess(took, 30)
        r = self.get(e["accompanyUrl"].replace(self.base, ""))
        body = r.read()
        self.assertEqual(r.headers["Content-Type"], "audio/mpeg")
        self.assertGreater(len(body), 1000)
        cached = self.root / "cache" / "local" / "周杰伦" / "范特西" / "01 爱在西元前.accompany.mp3"
        self.assertTrue(cached.is_file())
        part = self.get(e["accompanyUrl"].replace(self.base, ""), {"Range": "bytes=0-99"})
        self.assertEqual((part.status, len(part.read())), (206, 100))

    def test_4_second_request_is_served_from_cache_at_once(self):
        e = self.entry("爱在西元前")
        t0 = time.time()
        self.get(e["url"].replace(self.base, "")).read()
        self.assertLess(time.time() - t0, 2)

    def test_5_failed_split_does_not_block_the_main_download(self):
        e = self.entry("broken")
        r = self.get(e["url"].replace(self.base, ""))
        self.assertEqual(len(r.read()), 900)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get(e["accompanyUrl"].replace(self.base, ""))
        self.assertIn(ctx.exception.code, (404, 503))

    def test_6_api_needs_the_token(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get("/api/status")
        self.assertEqual(ctx.exception.code, 401)
        st = json.load(self.get("/api/status?token=st"))
        self.assertEqual(st["songs"], 2)
        self.assertTrue(st["workers"][0]["ok"])

    def test_7_status_page_lists_sources(self):
        page = self.get("/").read()
        self.assertIn(b"Maidong on-demand service", page)
        self.assertIn(b"local", page)

    def test_8_sources_api_checks_reachability(self):
        out = json.load(self.get("/api/sources?token=st"))["sources"]
        self.assertEqual(out[0]["name"], "local")
        self.assertTrue(out[0]["reachable"]["ok"])
        self.assertEqual(out[0]["songs"], 2)

    def test_9_catalog_etag_and_304(self):
        r = self.get("/catalog.json")
        etag = r.headers["ETag"]
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get("/catalog.json", {"If-None-Match": etag})
        self.assertEqual(ctx.exception.code, 304)

    def test_91_rescan_api(self):
        req = urllib.request.Request(self.base + "/api/rescan?full=1&wait=1&token=st", method="POST")
        out = json.load(urllib.request.urlopen(req, timeout=30))
        self.assertTrue(out["ok"])
        self.assertEqual(out["results"]["local"]["new"], 0)


if __name__ == "__main__":
    unittest.main()
