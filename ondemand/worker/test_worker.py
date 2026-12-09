"""End-to-end tests for worker.py using the fake backend (needs ffmpeg/ffprobe).

    python3 -m unittest -v test_worker
"""
import argparse
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import worker

TOKEN = "secret"


def make_audio(path, seconds=2):
    subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-loglevel", "error",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=%d" % seconds,
         "-f", "lavfi", "-i", "sine=frequency=880:duration=%d" % seconds,
         "-filter_complex", "[0][1]amerge=inputs=2", str(path)], check=True)
    return Path(path).read_bytes()


class Client:
    def __init__(self, base, token=TOKEN):
        self.base, self.token = base, token

    def call(self, method, path, body=None, headers=None, token=True):
        h = dict(headers or {})
        if token and self.token:
            h["Authorization"] = "Bearer " + self.token
        req = urllib.request.Request(self.base + path, data=body, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers

    def json(self, *a, **kw):
        code, body, _ = self.call(*a, **kw)
        return code, json.loads(body)

    def wait(self, jid, states, timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            _, data = self.json("GET", "/jobs/" + jid)
            if data["job"]["state"] in states:
                return data["job"]
            time.sleep(0.1)
        raise AssertionError("job %s never reached %s: %s" % (jid, states, data))


class WorkerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.audio = make_audio(Path(cls.tmp.name) / "in.flac")
        cls.backend = worker.FakeBackend(delay=0.0)
        cls.manager = worker.Manager(Path(cls.tmp.name) / "data", cls.backend)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), worker.make_handler(cls.manager, TOKEN, 50 << 20))
        cls.server.daemon_threads = True
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.c = Client("http://127.0.0.1:%d" % cls.server.server_address[1])

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.tmp.cleanup()

    def submit(self, jid, **extra):
        q = urllib.parse.urlencode(dict(id=jid, name="歌手 - 歌名.flac", **extra))
        return self.c.json("POST", "/jobs?" + q, self.audio, {"Content-Length": str(len(self.audio))})

    def test_health_is_open_but_jobs_need_token(self):
        code, data = Client(self.c.base, token="").json("GET", "/health")
        self.assertEqual(code, 200)
        self.assertEqual(data["backend"], "fake")
        self.assertEqual(data["device"], "cpu")
        self.assertEqual(Client(self.c.base, token="").call("GET", "/jobs")[0], 401)
        self.assertEqual(Client(self.c.base, token="wrong").call("GET", "/jobs")[0], 401)

    def test_full_flow_and_range(self):
        code, data = self.submit("flow1")
        self.assertEqual(code, 202)
        self.assertEqual(data["job"]["duration_s"], 2.0)
        job = self.c.wait("flow1", ("done", "failed"))
        self.assertEqual(job["state"], "done", job)
        self.assertEqual(job["progress"], 100)
        self.assertEqual(job["results"], ["instrumental"])
        code, body, headers = self.c.call("GET", "/jobs/flow1/result")
        self.assertEqual(code, 200)
        self.assertEqual(headers["Content-Type"], "audio/mpeg")
        self.assertGreater(len(body), 1000)
        probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0", "-"],
                               input=body, capture_output=True)
        self.assertEqual(probe.stdout.decode().strip(), "mp3")
        code, part, headers = self.c.call("GET", "/jobs/flow1/result", headers={"Range": "bytes=10-19"})
        self.assertEqual((code, part), (206, body[10:20]))
        self.assertEqual(headers["Content-Range"], "bytes 10-19/%d" % len(body))
        self.assertEqual(self.c.call("GET", "/jobs/flow1/result?stem=vocals")[0], 404)
        self.assertFalse((self.manager.job_dir("flow1") / "work").exists())

    def test_vocals_stem_and_m4a(self):
        self.submit("stems1", stems="instrumental,vocals", format="m4a")
        job = self.c.wait("stems1", ("done", "failed"))
        self.assertEqual(job["state"], "done", job)
        self.assertEqual(job["results"], ["instrumental", "vocals"])
        self.assertEqual(self.c.call("GET", "/jobs/stems1/result?stem=vocals")[2]["Content-Type"], "audio/mp4")

    def test_idempotent_submit(self):
        self.submit("idem1")
        code, data = self.submit("idem1")
        self.assertEqual(code, 200)
        self.assertTrue(data["existing"])
        self.c.wait("idem1", ("done",))

    def test_rejects_bad_input(self):
        self.assertEqual(self.c.json("POST", "/jobs?id=../x", b"abc", {"Content-Length": "3"})[0], 400)
        code, data = self.c.json("POST", "/jobs?id=junk1", b"not audio at all", {"Content-Length": "16"})
        self.assertEqual(code, 400)
        self.assertIn("rejected", data["error"])
        self.assertEqual(self.c.json("GET", "/jobs/junk1")[0], 404)
        self.assertEqual(self.c.json("POST", "/jobs?id=ok1&format=wav", self.audio, {"Content-Length": str(len(self.audio))})[0], 400)
        self.assertEqual(self.c.json("GET", "/jobs/nope")[0], 404)

    def test_delete_finished_job(self):
        self.submit("del1")
        self.c.wait("del1", ("done",))
        self.assertEqual(self.c.json("DELETE", "/jobs/del1")[1]["action"], "deleted")
        self.assertEqual(self.c.json("GET", "/jobs/del1")[0], 404)
        self.assertFalse(self.manager.job_dir("del1").exists())

    def test_status_page(self):
        code, body, headers = Client(self.c.base, token="").call("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("text/html", headers["Content-Type"])


class QueueTest(unittest.TestCase):
    """Slow backend: check queue order, priority bump, cancel and progress."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.audio = make_audio(Path(cls.tmp.name) / "in.flac")
        cls.manager = worker.Manager(Path(cls.tmp.name) / "data", worker.FakeBackend(delay=1.5))
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), worker.make_handler(cls.manager, "", 50 << 20))
        cls.server.daemon_threads = True
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.c = Client("http://127.0.0.1:%d" % cls.server.server_address[1], token="")

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.tmp.cleanup()

    def submit(self, jid, priority=10):
        return self.c.json("POST", "/jobs?id=%s&priority=%d" % (jid, priority), self.audio,
                           {"Content-Length": str(len(self.audio))})

    def test_priority_cancel_progress(self):
        self.submit("a")                          # starts immediately
        end = time.time() + 10
        while self.c.json("GET", "/jobs/a")[1]["job"]["state"] == "queued" and time.time() < end:
            time.sleep(0.05)
        self.submit("b", priority=10)
        self.submit("c", priority=10)
        self.submit("d", priority=10)
        _, jobs = self.c.json("GET", "/jobs")
        pos = {j["id"]: j.get("position") for j in jobs["jobs"]}
        self.assertEqual((pos["b"], pos["c"], pos["d"]), (1, 2, 3))
        self.assertIsNotNone(self.c.json("GET", "/jobs/d")[1]["job"]["eta_s"])

        self.c.json("POST", "/jobs/d/priority?value=0")          # d jumps the queue
        self.assertEqual(self.c.json("GET", "/jobs/d")[1]["job"]["position"], 1)
        self.assertEqual(self.c.json("DELETE", "/jobs/c")[1]["action"], "cancelled")

        seen = set()
        end = time.time() + 20
        while time.time() < end and self.c.json("GET", "/jobs/a")[1]["job"]["state"] != "done":
            seen.add(self.c.json("GET", "/jobs/a")[1]["job"]["state"])
            time.sleep(0.1)
        self.assertIn("separating", seen)

        order = []
        for jid in ("d", "b"):
            order.append((self.c.wait(jid, ("done", "failed"))["finished"], jid))
        self.assertEqual(sorted(order)[0][1], "d")                # d finished before b
        self.assertEqual(self.c.json("GET", "/jobs/c")[1]["job"]["state"], "cancelled")

    def test_cancel_running_job(self):
        self.submit("run1", priority=-5)
        end = time.time() + 20
        while self.c.json("GET", "/jobs/run1")[1]["job"]["state"] != "separating" and time.time() < end:
            time.sleep(0.05)
        self.assertEqual(self.c.json("DELETE", "/jobs/run1")[1]["action"], "cancelling")
        self.assertEqual(self.c.wait("run1", ("cancelled", "done", "failed"))["state"], "cancelled")


class RestartTest(unittest.TestCase):
    def test_done_job_survives_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            audio = make_audio(Path(tmp) / "in.flac")
            m1 = worker.Manager(Path(tmp) / "data", worker.FakeBackend())
            srv = ThreadingHTTPServer(("127.0.0.1", 0), worker.make_handler(m1, "", 50 << 20))
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            c = Client("http://127.0.0.1:%d" % srv.server_address[1], token="")
            c.json("POST", "/jobs?id=keep1", audio, {"Content-Length": str(len(audio))})
            c.wait("keep1", ("done",))
            srv.shutdown()
            m2 = worker.Manager(Path(tmp) / "data", worker.FakeBackend())
            self.assertEqual(m2.get("keep1")["state"], "done")
            self.assertTrue(m2.result_file("keep1", "instrumental").exists())


class DeviceTest(unittest.TestCase):
    def test_detect_device(self):
        self.assertEqual(worker.detect_device("darwin", "arm64"), "mps")
        self.assertEqual(worker.detect_device("darwin", "x86_64"), "cpu")
        self.assertEqual(worker.detect_device("linux", "x86_64", nvidia=True), "cuda")
        self.assertEqual(worker.detect_device("linux", "aarch64", nvidia=False), "cpu")
        self.assertEqual(worker.resolve_device("cpu"), "cpu")
        self.assertEqual(worker.resolve_device("cuda"), "cuda")

    def test_backend_defaults_follow_device(self):
        def ns(**kw):
            base = dict(backend="audio-separator", model="", data_dir="/tmp/x", fake_delay=0)
            base.update(kw)
            return argparse.Namespace(**base)
        cpu = worker.build_backend(ns(), "cpu")
        self.assertEqual((cpu.model, cpu.device), (worker.DEFAULT_MODELS["cpu"], "cpu"))
        gpu = worker.build_backend(ns(), "cuda")
        self.assertEqual(gpu.model, worker.ROFORMER)
        self.assertEqual(worker.build_backend(ns(model="custom.ckpt"), "cpu").model, "custom.ckpt")
        dem = worker.build_backend(ns(backend="demucs"), "cuda")
        self.assertEqual((dem.model, dem.device), ("htdemucs", "cuda"))       # not the audio-separator default

    def test_initial_estimate_depends_on_device(self):
        with tempfile.TemporaryDirectory() as tmp:
            cpu = worker.AudioSeparatorBackend("m", Path(tmp), "cpu")
            self.assertEqual(worker.Manager(Path(tmp) / "a", cpu).rtf, worker.INITIAL_RTF["cpu"])
            gpu = worker.AudioSeparatorBackend("m", Path(tmp), "cuda")
            self.assertEqual(worker.Manager(Path(tmp) / "b", gpu).rtf, worker.INITIAL_RTF["cuda"])

    def test_apply_runtime(self):
        keys = ("CUDA_VISIBLE_DEVICES", "OMP_NUM_THREADS", "MKL_NUM_THREADS")
        saved = {k: os.environ.get(k) for k in keys}
        try:
            worker.apply_runtime("cpu", 3)
            self.assertEqual(os.environ["CUDA_VISIBLE_DEVICES"], "")
            self.assertEqual((os.environ["OMP_NUM_THREADS"], os.environ["MKL_NUM_THREADS"]), ("3", "3"))
            os.environ.pop("CUDA_VISIBLE_DEVICES")
            worker.apply_runtime("cuda", 0)
            self.assertNotIn("CUDA_VISIBLE_DEVICES", os.environ)       # a GPU run must not hide the GPU
        finally:
            for k, v in saved.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


if __name__ == "__main__":
    unittest.main()
