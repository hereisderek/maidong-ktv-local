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


class LibraryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.music = self.root / "music"

    def tearDown(self):
        self.tmp.cleanup()

    def lib(self):
        lib = service.Library(self.music, self.root / "music-instrumentals")
        lib.scan()
        return lib

    def test_parse_meta(self):
        self.assertEqual(service.parse_meta("周杰伦/范特西/03 爱在西元前.flac"), ("周杰伦", "爱在西元前", "范特西"))
        self.assertEqual(service.parse_meta("Adele - Hello.mp3"), ("Adele", "Hello", ""))
        self.assertEqual(service.parse_meta("Queen/Hits/1-05 Bohemian Rhapsody.m4a")[1], "Bohemian Rhapsody")

    def test_scan_pairs_standalone_instrumental_and_lyrics(self):
        d = self.music / "周杰伦" / "范特西"
        touch(d / "01 爱在西元前.flac")
        touch(d / "01 爱在西元前.lrc", b"[00:01.00]hi")
        touch(d / "01 爱在西元前 (伴奏).flac")
        touch(d / "02 简单爱.flac")
        touch(self.music / "Lone" / "Album" / "01 Song (Instrumental).mp3")
        lib = self.lib()
        titles = {s.title: s for s in lib.all()}
        self.assertEqual(set(titles), {"爱在西元前", "简单爱", "Song (Instrumental)"})      # the paired instrumental is not listed
        paired = titles["爱在西元前"]
        self.assertTrue(paired.instrumental_src.name.endswith("(伴奏).flac"))
        self.assertEqual(lib.ready_path(paired), paired.instrumental_src)
        self.assertIsNotNone(paired.lyric)
        self.assertIsNone(lib.ready_path(titles["简单爱"]))                                  # needs a split
        lone = titles["Song (Instrumental)"]
        self.assertEqual(lib.ready_path(lone), lone.path)                                    # unpaired instrumental is never split

    def test_cache_inside_library_is_skipped(self):
        touch(self.music / "A" / "B" / "01 T.flac")
        lib = service.Library(self.music, self.music / "cache")
        touch(lib.cache / "A" / "B" / "01 T.accompany.mp3")
        lib.scan()
        self.assertEqual(len(lib.all()), 1)

    def test_catalog_entry_and_language(self):
        touch(self.music / "周杰伦" / "范特西" / "01 爱在西元前.flac")
        lib = self.lib()
        e = service.catalog_entry(lib.all()[0], "http://h:8080", lib, False)
        self.assertEqual((e["title"], e["singer"], e["language"]), ("爱在西元前", "周杰伦", "国语"))
        self.assertTrue(e["url"].endswith("/main") and e["accompanyUrl"].endswith("/accompany"))
        self.assertNotIn("lyricUrl", e)
        self.assertEqual(service.guess_language("Hello"), "英语")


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
        cls.settings = {"music_dir": str(cls.root / "music"), "cache_dir": str(cls.root / "cache"), "worker_urls": ["127.0.0.1:1", "127.0.0.1:%d" % cls.wport],
                        "worker_token": "wt", "host": "127.0.0.1", "port": 0, "token": "st", "public_url": "", "model": "", "format": "mp3",
                        "bitrate": "128k", "original_url": False, "max_uploads": 2, "poll_s": 0.2, "retry_s": 60, "job_timeout_s": 60,
                        "pace_bytes": 256, "pace_interval": 0.1, "pace_max_s": 60, "accompany_wait_s": 20, "rescan_minutes": 0}
        cls.lib, cls.jobs, cls.w = service.build(cls.settings)
        cls.lib.scan()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), service.make_handler(cls.lib, cls.jobs, cls.w, cls.settings))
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
        cached = self.root / "cache" / "周杰伦" / "范特西" / "01 爱在西元前.accompany.mp3"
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

    def test_7_status_page(self):
        self.assertIn(b"Maidong on-demand service", self.get("/").read())


if __name__ == "__main__":
    unittest.main()
