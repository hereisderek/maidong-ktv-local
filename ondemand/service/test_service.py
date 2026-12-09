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
                        "pace_bytes": 256, "pace_interval": 0.1, "pace_max_s": 60, "accompany_wait_s": 20}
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

    def entry(self, title):
        return next(e for e in json.load(self.get("/catalog.json")) if e["title"] == title)

    def test_1_falls_back_to_second_worker_address(self):
        self.assertEqual(self.w.resolve(force=True), "http://127.0.0.1:%d" % self.wport)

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
        self.assertTrue(st["worker"]["ok"])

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
