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
FAKE = {"backend": "fake", "device": "cpu"}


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

    def job(self, jid):
        return self.json("GET", "/jobs/" + jid)[1]["job"]

    def wait(self, jid, states, timeout=40):
        end = time.time() + timeout
        job = None
        while time.time() < end:
            job = self.job(jid)
            if job["state"] in states:
                return job
            time.sleep(0.05)
        raise AssertionError("job %s never reached %s: %s" % (jid, states, job))


class Env:
    """A running worker (manager + HTTP server) in a temp dir; build it with make_env()."""

    def submit(self, jid, **extra):
        q = urllib.parse.urlencode(dict(id=jid, name="歌手 - 歌名.flac", **extra))
        return self.c.json("POST", "/jobs?" + q, self.audio, {"Content-Length": str(len(self.audio))})

    def close(self):
        self.server.shutdown()
        self.manager.shutdown()
        self.tmp.cleanup()


def make_env(**kw):
    """Manager takes mem_fn/cores as keyword arguments, not settings."""
    mem_fn = kw.pop("mem_fn", None)
    cores = kw.pop("cores", None)
    gpu_fn = kw.pop("gpu_fn", None)
    env = Env.__new__(Env)
    env.tmp = tempfile.TemporaryDirectory()
    root = Path(env.tmp.name)
    env.audio = make_audio(root / "in.flac")
    token = kw.pop("token", "")
    settings = {"data_dir": str(root / "data"), "model_dir": str(root / "models"),
                "models": {"fake": dict(FAKE)}, "reserve_mem_mb": 0}
    settings.update(kw)
    env.manager = worker.Manager(settings, mem_fn=mem_fn or (lambda: 100000), cores=cores or 4, **({"gpu_fn": gpu_fn} if gpu_fn else {}))
    env.server = ThreadingHTTPServer(("127.0.0.1", 0), worker.make_handler(env.manager, token, 50 << 20))
    env.server.daemon_threads = True
    threading.Thread(target=env.server.serve_forever, daemon=True).start()
    env.c = Client("http://127.0.0.1:%d" % env.server.server_address[1], token=token)
    return env


def states_over_time(env, ids, seconds):
    """Sample job states; returns the max number of jobs separating at the same moment."""
    peak, end = 0, time.time() + seconds
    while time.time() < end:
        peak = max(peak, sum(1 for i in ids if env.c.job(i)["state"] == "separating"))
        if all(env.c.job(i)["state"] in worker.FINISHED for i in ids):
            break
        time.sleep(0.03)
    return peak


class AudioInputTest(unittest.TestCase):
    """soundfile cannot open an mp4/m4a: the worker converts those to WAV before separating."""

    def test_plain_audio_is_used_as_is_and_a_video_becomes_wav(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            mp3 = tmp / "a.mp3"
            make_audio(mp3)
            self.assertEqual(worker.audio_input(mp3, tmp), mp3)
            mp4 = tmp / "mv.mp4"
            subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=160x90:rate=10:duration=2",
                            "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:v", "libx264", "-c:a", "aac", "-shortest", str(mp4)], check=True)
            m4a = tmp / "a.m4a"
            subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", str(mp3), "-c:a", "aac", str(m4a)], check=True)
            for src in (mp4, m4a):
                work = tmp / src.stem
                work.mkdir()
                out = worker.audio_input(src, work)
                self.assertEqual(out.suffix, ".wav", src)
                self.assertEqual(worker.probe_duration(out) // 1, 2.0, src)
                info = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(out)],
                                      capture_output=True, text=True).stdout.split()
                self.assertEqual(info, ["audio"], src)                     # no video stream is left in it

    def test_unreadable_input_gives_a_clear_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "x.mp4"
            bad.write_bytes(b"not a video" * 50)
            with self.assertRaises(RuntimeError) as cm:
                worker.audio_input(bad, tmp)
            self.assertIn("cannot read the audio of x.mp4", str(cm.exception))


class BasicTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env = make_env(token=TOKEN)
        cls.c, cls.manager = cls.env.c, cls.env.manager

    @classmethod
    def tearDownClass(cls):
        cls.env.close()

    def test_health_is_open_but_jobs_need_token(self):
        code, data = Client(self.c.base, token="").json("GET", "/health")
        self.assertEqual(code, 200)
        self.assertEqual(data["default_model"], "fake")
        self.assertEqual(data["cpu"]["cores"], 4)
        self.assertIn("mem_available_mb", data)
        self.assertEqual(Client(self.c.base, token="").call("GET", "/jobs")[0], 401)
        self.assertEqual(Client(self.c.base, token="").call("GET", "/models")[0], 401)

    def test_models_endpoint(self):
        code, data = self.c.json("GET", "/models")
        self.assertEqual(code, 200)
        m = data["models"][0]
        self.assertEqual((m["name"], m["device"], m["resource"], m["default"]), ("fake", "cpu", "cpu", True))

    def test_full_flow_and_range(self):
        code, data = self.env.submit("flow1")
        self.assertEqual(code, 202)
        self.assertEqual(data["job"]["duration_s"], 2.0)
        job = self.c.wait("flow1", ("done", "failed"))
        self.assertEqual(job["state"], "done", job)
        self.assertEqual((job["progress"], job["results"], job["device"], job["backend"]), (100, ["instrumental"], "cpu", "fake"))
        code, body, headers = self.c.call("GET", "/jobs/flow1/result")
        self.assertEqual((code, headers["Content-Type"]), (200, "audio/mpeg"))
        probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0", "-"],
                               input=body, capture_output=True)
        self.assertEqual(probe.stdout.decode().strip(), "mp3")
        code, part, headers = self.c.call("GET", "/jobs/flow1/result", headers={"Range": "bytes=10-19"})
        self.assertEqual((code, part), (206, body[10:20]))
        self.assertEqual(self.c.call("GET", "/jobs/flow1/result?stem=vocals")[0], 404)
        self.assertFalse((self.manager.job_dir("flow1") / "work").exists())

    def test_vocals_stem_and_m4a(self):
        self.env.submit("stems1", stems="instrumental,vocals", format="m4a")
        job = self.c.wait("stems1", ("done", "failed"))
        self.assertEqual(job["results"], ["instrumental", "vocals"], job)
        self.assertEqual(self.c.call("GET", "/jobs/stems1/result?stem=vocals")[2]["Content-Type"], "audio/mp4")

    def test_idempotent_submit(self):
        self.env.submit("idem1")
        code, data = self.env.submit("idem1")
        self.assertEqual((code, data["existing"]), (200, True))
        self.c.wait("idem1", ("done",))

    def test_rejects_bad_input(self):
        ok = {"Content-Length": str(len(self.env.audio))}
        self.assertEqual(self.c.json("POST", "/jobs?id=../x", b"abc", {"Content-Length": "3"})[0], 400)
        code, data = self.c.json("POST", "/jobs?id=junk1", b"not audio at all", {"Content-Length": "16"})
        self.assertEqual(code, 400)
        self.assertIn("rejected", data["error"])
        self.assertEqual(self.c.json("GET", "/jobs/junk1")[0], 404)
        self.assertEqual(self.c.json("POST", "/jobs?id=ok1&format=wav", self.env.audio, ok)[0], 400)
        code, data = self.c.json("POST", "/jobs?id=ok2&model=nope", self.env.audio, ok)
        self.assertEqual(code, 400)
        self.assertIn("unknown model", data["error"])
        self.assertEqual(self.c.json("GET", "/jobs/nope")[0], 404)

    def test_delete_finished_job(self):
        self.env.submit("del1")
        self.c.wait("del1", ("done",))
        self.assertEqual(self.c.json("DELETE", "/jobs/del1")[1]["action"], "deleted")
        self.assertEqual(self.c.json("GET", "/jobs/del1")[0], 404)
        self.assertFalse(self.manager.job_dir("del1").exists())

    def test_status_page(self):
        code, body, headers = Client(self.c.base, token="").call("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("text/html", headers["Content-Type"])

    def test_model_failure_is_reported(self):
        env = make_env(models={"bad": {"backend": "fake", "device": "cpu", "python": "/nonexistent/python"}})
        try:
            env.submit("bad1")
            job = env.c.wait("bad1", ("failed", "done"))
            self.assertEqual(job["state"], "failed")
            self.assertTrue(job["error"])
        finally:
            env.close()


class SchedulerTest(unittest.TestCase):
    """Parallelism rules, using slow fake jobs so overlap is observable."""

    def slow(self, **extra):
        return dict(FAKE, delay=1.2, **extra)

    def run_jobs(self, env, n=3, **extra):
        ids = ["j%d" % i for i in range(n)]
        for i in ids:
            self.assertEqual(env.submit(i, **extra)[0], 202)
        peak = states_over_time(env, ids, 40)
        for i in ids:
            self.assertEqual(env.c.job(i)["state"], "done", env.c.job(i))
        return peak

    def test_auto_runs_two_cpu_jobs_on_four_cores(self):
        env = make_env(models={"fake": self.slow()}, cores=4)
        try:
            self.assertEqual(env.manager.cpu_job_threads, 2)
            self.assertEqual(self.run_jobs(env), 2)             # 4 cores / 2 threads = 2 at a time
        finally:
            env.close()

    def test_two_cores_run_one_job(self):
        env = make_env(models={"fake": self.slow()}, cores=2)
        try:
            self.assertEqual(self.run_jobs(env, 2), 1)
        finally:
            env.close()

    def test_parallel_number_is_a_cap(self):
        one = make_env(models={"fake": self.slow()}, cores=4, parallel=1)
        four = make_env(models={"fake": self.slow()}, cores=8, parallel=4)
        try:
            self.assertEqual(self.run_jobs(one), 1)
            self.assertEqual(four.manager.cpu_job_threads, 2)    # 8 cores / 4 jobs
            self.assertEqual(self.run_jobs(four, 4), 4)
        finally:
            one.close()
            four.close()

    def test_reserved_cores_shrink_the_budget(self):
        env = make_env(models={"fake": self.slow()}, cores=4, reserve_cores=2)
        try:
            self.assertEqual(env.manager.cpu_budget, 2)
            self.assertEqual(self.run_jobs(env, 2), 1)
        finally:
            env.close()

    def test_explicit_threads_per_profile(self):
        env = make_env(models={"fake": self.slow(threads=1)}, cores=4)
        try:
            self.assertEqual(self.run_jobs(env, 4), 4)           # 1 thread each fits four
        finally:
            env.close()

    def test_gpu_slot_is_exclusive_but_runs_beside_cpu(self):
        env = make_env(models={"cpu": self.slow(), "gpu": self.slow(device="cuda")}, cores=4)
        try:
            ids = ["g1", "g2", "c1"]
            env.submit("g1", model="gpu")
            env.submit("g2", model="gpu")
            env.submit("c1", model="cpu")
            seen_both, end = False, time.time() + 30
            while time.time() < end and not all(env.c.job(i)["state"] in worker.FINISHED for i in ids):
                g1, g2, c1 = (env.c.job(i)["state"] for i in ids)
                self.assertFalse(g1 == "separating" and g2 == "separating")   # one GPU slot
                seen_both = seen_both or (c1 == "separating" and "separating" in (g1, g2))
                time.sleep(0.03)
            self.assertTrue(seen_both)
            self.assertEqual({env.c.job(i)["state"] for i in ids}, {"done"})
        finally:
            env.close()

    def test_memory_gate_delays_second_job(self):
        box = {}
        # like real memory: each live runner holds 1000 MB of the 1500 MB
        free = lambda: 1500 - 1000 * sum(1 for r in box["env"].manager.runners if r.alive())
        env = box["env"] = make_env(models={"fake": self.slow(mem_mb=1000)}, cores=4, mem_fn=free, reserve_mem_mb=0)
        try:
            self.assertEqual(self.run_jobs(env, 2), 1)           # 1500 MB free fits one 1000 MB runner, not two
        finally:
            env.close()

    def test_memory_gate_never_starves_the_first_job(self):
        env = make_env(models={"fake": dict(FAKE, mem_mb=5000)}, cores=4, mem_fn=lambda: 100)
        try:
            env.submit("only")
            self.assertEqual(env.c.wait("only", ("done", "failed"))["state"], "done")
        finally:
            env.close()

    def test_auto_model_falls_back_to_the_free_resource(self):
        env = make_env(models={"gpu": self.slow(device="cuda"), "cpu": self.slow()}, cores=4,
                       auto_order=["gpu", "cpu"])
        try:
            for i in ("a1", "a2"):
                env.submit(i, model="auto")
            end = time.time() + 30
            while time.time() < end and not all(env.c.job(i)["state"] in worker.FINISHED for i in ("a1", "a2")):
                time.sleep(0.05)
            used = sorted(env.c.job(i)["model_used"] for i in ("a1", "a2"))
            self.assertEqual(used, ["cpu", "gpu"])               # second job did not wait for the GPU
        finally:
            env.close()

    def test_priority_and_cancel(self):
        env = make_env(models={"fake": self.slow()}, cores=2)
        try:
            env.submit("a")
            self.assertEqual(env.c.wait("a", ("separating",))["state"], "separating")
            env.submit("b")
            env.submit("c")
            env.submit("d")
            pos = {j["id"]: j.get("position") for j in env.c.json("GET", "/jobs")[1]["jobs"]}
            self.assertEqual((pos["b"], pos["c"], pos["d"]), (1, 2, 3))
            self.assertIsNotNone(env.c.job("d")["eta_s"])
            env.c.json("POST", "/jobs/d/priority?value=0")
            self.assertEqual(env.c.job("d")["position"], 1)
            self.assertEqual(env.c.json("DELETE", "/jobs/c")[1]["action"], "cancelled")
            fin = {i: env.c.wait(i, ("done", "failed", "cancelled"))["finished"] for i in ("d", "b")}
            self.assertLess(fin["d"], fin["b"])
            self.assertEqual(env.c.job("c")["state"], "cancelled")
        finally:
            env.close()

    def test_cancel_running_job_kills_runner(self):
        env = make_env(models={"fake": self.slow()}, cores=2)
        try:
            env.submit("run1")
            env.c.wait("run1", ("separating",))
            self.assertEqual(env.c.json("DELETE", "/jobs/run1")[1]["action"], "cancelling")
            self.assertEqual(env.c.wait("run1", ("cancelled", "done", "failed"))["state"], "cancelled")
            env.submit("run2")                                   # a fresh runner serves the next job
            self.assertEqual(env.c.wait("run2", ("done", "failed"))["state"], "done")
        finally:
            env.close()

    def test_runner_is_reused_then_unloaded_when_idle(self):
        env = make_env(models={"fake": dict(FAKE)}, cores=4, idle_unload_s=1)
        try:
            env.submit("r1")
            env.c.wait("r1", ("done",))
            self.assertEqual(env.c.json("GET", "/models")[1]["models"][0]["warm_runners"], 1)
            first = env.manager.runners[0].proc.pid
            env.submit("r2")
            env.c.wait("r2", ("done",))
            self.assertEqual(env.manager.runners[0].proc.pid, first)   # same warm process
            end = time.time() + 40
            while env.manager.runners and time.time() < end:
                time.sleep(0.5)
            self.assertEqual(env.manager.runners, [])                  # janitor unloaded it
        finally:
            env.close()

    def test_measured_speed_and_memory_are_recorded(self):
        env = make_env(models={"fake": dict(FAKE)}, cores=4)
        try:
            env.submit("s1")
            env.c.wait("s1", ("done",))
            stats = json.loads((env.manager.dir / "stats.json").read_text())
            self.assertIn("fake", stats["rtf"])
            self.assertGreater(stats["peak_mb"]["fake"], 5)
        finally:
            env.close()


class RestartTest(unittest.TestCase):
    def test_done_job_survives_restart(self):
        env = make_env()
        try:
            env.submit("keep1")
            env.c.wait("keep1", ("done",))
            data_dir = env.manager.dir
            env.server.shutdown()
            env.manager.shutdown()
            m2 = worker.Manager({"data_dir": str(data_dir), "model_dir": str(data_dir / "m"), "models": {"fake": dict(FAKE)}},
                                mem_fn=lambda: 99999, cores=4)
            self.assertEqual(m2.get("keep1")["state"], "done")
            self.assertTrue(m2.result_file("keep1", "instrumental").exists())
            m2.shutdown()
        finally:
            env.tmp.cleanup()


class ConfigTest(unittest.TestCase):
    def test_detect_device(self):
        self.assertEqual(worker.detect_device("darwin", "arm64"), "mps")
        self.assertEqual(worker.detect_device("darwin", "x86_64"), "cpu")
        self.assertEqual(worker.detect_device("linux", "x86_64", nvidia=True), "cuda")
        self.assertEqual(worker.detect_device("linux", "aarch64", nvidia=False), "cpu")

    def test_profile_defaults_and_resources(self):
        mdx = worker.normalize_profile("mdx", {"device": "openvino-cpu"})
        self.assertEqual((mdx["backend"], mdx["model"], worker.resource_of(mdx)), ("audio-separator", worker.MDX_INST, "cpu"))
        igpu = worker.normalize_profile("igpu", {"device": "openvino-gpu"})
        self.assertEqual(worker.resource_of(igpu), "openvino-gpu")
        cuda = worker.normalize_profile("big", {"device": "cuda", "gpu_id": 1})
        self.assertEqual((cuda["model"], worker.resource_of(cuda)), (worker.ROFORMER, "cuda:1"))
        dem = worker.normalize_profile("dem", {"backend": "demucs"})
        self.assertEqual(dem["model"], "htdemucs")
        self.assertGreater(worker.default_mem_mb(cuda), worker.default_mem_mb(mdx))
        for bad in ({"device": "tpu"}, {"backend": "x"}):
            with self.assertRaises(ValueError):
                worker.normalize_profile("x", bad)
        with self.assertRaises(ValueError):
            worker.normalize_profile("bad name", {})

    def test_runtime_env(self):
        cpu = worker.normalize_profile("c", {"device": "cpu"})
        env = worker.runtime_env(cpu, 3)
        self.assertEqual((env["CUDA_VISIBLE_DEVICES"], env["OMP_NUM_THREADS"]), ("", "3"))
        gpu = worker.normalize_profile("g", {"device": "cuda"})
        self.assertNotIn("CUDA_VISIBLE_DEVICES", worker.runtime_env(gpu, 0))

    def test_openvino_providers(self):
        igpu = worker.normalize_profile("i", {"device": "openvino-gpu"})
        self.assertEqual(worker.AudioSeparatorBackend(igpu, 2, "/tmp").providers()[0],
                         ("OpenVINOExecutionProvider", {"device_type": "GPU"}))
        ov_cpu = worker.normalize_profile("o", {"device": "openvino-cpu"})
        self.assertEqual(worker.AudioSeparatorBackend(ov_cpu, 2, "/tmp").providers()[0][1],
                         {"device_type": "CPU", "num_of_threads": "2"})
        self.assertIsNone(worker.AudioSeparatorBackend(worker.normalize_profile("c", {}), 2, "/tmp").providers())

    def test_settings_from_file_cli_and_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "w.json"
            cfg.write_text(json.dumps({"port": 9001, "parallel": 3, "default_model": "b", "models": {"a": {}, "b": {"device": "cuda"}}}))
            _, s = worker.load_settings(["--config", str(cfg)])
            self.assertEqual((s["port"], s["parallel"], s["default_model"], list(s["models"])), (9001, 3, "b", ["a", "b"]))
            _, s = worker.load_settings(["--config", str(cfg), "--port", "9002", "--parallel", "auto"])
            self.assertEqual((s["port"], s["parallel"]), (9002, "auto"))
            _, s = worker.load_settings(["--backend", "fake", "--device", "cpu", "--threads", "2", "--model", "m"])
            self.assertEqual(s["models"]["default"], {"backend": "fake", "device": "cpu", "model": "m", "threads": 2, "delay": 0.0})

    def test_bad_default_model_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                worker.Manager({"data_dir": tmp, "model_dir": tmp, "models": {"a": {}}, "default_model": "zzz"})


if __name__ == "__main__":
    unittest.main()


class ChainTest(unittest.TestCase):
    MISSING = {"backend": "audio-separator", "device": "cuda", "python": "/nonexistent/python"}

    def test_parse_gpu_csv(self):
        out = "0, NVIDIA GeForce RTX 4070, 12282, 11000\n1, NVIDIA T400, 4096, 3900\nbad line\n"
        gpus = worker.parse_gpu_csv(out)
        self.assertEqual([g["index"] for g in gpus], [0, 1])
        self.assertEqual(gpus[0], {"index": 0, "name": "NVIDIA GeForce RTX 4070", "total_mb": 12282, "free_mb": 11000})

    def test_chain_skips_unavailable_profile(self):
        env = make_env(models={"gpu": self.MISSING, "cpu": dict(FAKE)}, chains={"best": ["gpu", "cpu"]}, default_model="best")
        try:
            st, _ = env.c.json("GET", "/models")[0], None
            models = {m["name"]: m for m in env.c.json("GET", "/models")[1]["models"]}
            self.assertFalse(models["gpu"]["available"])
            self.assertIn("python not found", models["gpu"]["reason"])
            self.assertEqual(env.submit("a", model="best")[0], 202)
            end = time.time() + 20
            while env.c.job("a")["state"] not in worker.FINISHED and time.time() < end:
                time.sleep(0.05)
            job = env.c.job("a")
            self.assertEqual((job["state"], job["model_used"]), ("done", "cpu"))
            code, body = env.submit("b", model="gpu")
            self.assertEqual(code, 409, body)
        finally:
            env.close()

    def test_unknown_chain_member_rejected(self):
        with self.assertRaises(ValueError):
            make_env(models={"cpu": dict(FAKE)}, chains={"best": ["nope"]})

    def test_auto_gpu_goes_to_the_gpu_with_most_free_vram(self):
        gpus = [{"index": 0, "name": "a", "total_mb": 8000, "free_mb": 2000}, {"index": 1, "name": "b", "total_mb": 8000, "free_mb": 7000}]
        env = make_env(models={"g": dict(FAKE, device="cuda", vram_mb=1500)}, gpu_fn=lambda: gpus)
        try:
            with env.manager.lock:
                alloc = env.manager._try_alloc("g")
            self.assertEqual((alloc["gpu"], alloc["res"]), (1, "cuda:1"))
        finally:
            env.close()

    def test_vram_gate_blocks_when_no_gpu_has_room(self):
        gpus = [{"index": 0, "name": "a", "total_mb": 8000, "free_mb": 1000}]
        env = make_env(models={"g": dict(FAKE, device="cuda", vram_mb=4000)}, gpu_fn=lambda: gpus)
        try:
            with env.manager.lock:
                self.assertIsNone(env.manager._try_alloc("g"))
        finally:
            env.close()

    def test_runtime_env_pins_gpu(self):
        p = worker.normalize_profile("g", dict(FAKE, device="cuda"))
        self.assertEqual(worker.runtime_env(p, 2, gpu=1)["CUDA_VISIBLE_DEVICES"], "1")
        self.assertEqual(worker.runtime_env(worker.normalize_profile("c", dict(FAKE)), 2)["CUDA_VISIBLE_DEVICES"], "")
