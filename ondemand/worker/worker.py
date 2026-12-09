#!/usr/bin/env python3
"""Maidong on-demand vocal-split worker (Mac, Linux or an LXC; CPU, CUDA or Apple MPS).

The LXC service uploads an audio file to this HTTP service, polls the job for
progress, then downloads the instrumental. Standard library only; the only
external tools are ffmpeg/ffprobe and, for the real backends, audio-separator
or demucs (see README.md).

API (JSON unless noted; all but /health need "Authorization: Bearer <token>"
when a token is configured):

  GET    /health                      liveness + backend info (no auth)
  GET    /                            status page (HTML)
  GET    /jobs                        all jobs, newest first
  POST   /jobs?id=..&name=..         raw audio bytes as the body; queues a job
  GET    /jobs/<id>                   one job
  GET    /jobs/<id>/result?stem=instrumental|vocals   the file (Range ok)
  POST   /jobs/<id>/priority?value=N  lower runs first
  DELETE /jobs/<id>                   cancel a running job, or delete a finished one
"""
from __future__ import annotations

import argparse
import glob
import heapq
import hmac
import itertools
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

VERSION = "0.2.0"
log = logging.getLogger("worker")

ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
ACTIVE = ("loading", "separating", "encoding")
FINISHED = ("done", "failed", "cancelled")
STEM_NAMES = ("instrumental", "vocals")
FORMATS = {"mp3": ["-c:a", "libmp3lame"], "m4a": ["-c:a", "aac"]}


class Cancelled(Exception):
    pass


# ---------------------------------------------------------------- subprocess

def run_cmd(cmd, cancel, on_stdout=None, on_stderr=None):
    """Run cmd, feeding output to callbacks; kill it if `cancel` is set."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    tail = []

    def pump(stream, callback, keep):
        while True:
            chunk = stream.read1(4096) if hasattr(stream, "read1") else stream.read(4096)
            if not chunk:
                return
            text = chunk.decode("utf-8", "replace")
            if keep:
                tail.append(text)
                del tail[:-20]
            if callback:
                callback(text)

    threads = [
        threading.Thread(target=pump, args=(proc.stdout, on_stdout, False), daemon=True),
        threading.Thread(target=pump, args=(proc.stderr, on_stderr, True), daemon=True),
    ]
    for t in threads:
        t.start()
    while proc.poll() is None:
        if cancel.is_set():
            proc.kill()
            proc.wait()
            raise Cancelled()
        time.sleep(0.2)
    for t in threads:
        t.join(timeout=2)
    if proc.returncode != 0:
        raise RuntimeError("%s failed (%d): %s" % (Path(cmd[0]).name, proc.returncode, "".join(tail)[-600:].strip()))


def probe_duration(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True, timeout=60,
    )
    try:
        value = float(out.stdout.strip())
    except ValueError:
        raise ValueError("not a readable audio file")
    if value <= 0:
        raise ValueError("audio has no duration")
    return value


# ------------------------------------------------------------------- runtime

DEVICES = ("auto", "cpu", "cuda", "mps")
ROFORMER = "model_bs_roformer_ep_317_sdr_12.9755.ckpt"
# Default audio-separator model per device: the Roformer is the best but far too slow on a CPU.
DEFAULT_MODELS = {"cpu": "UVR-MDX-NET-Inst_HQ_3.onnx", "cuda": ROFORMER, "mps": ROFORMER}
# First guess of seconds of work per second of audio, before real jobs refine it.
INITIAL_RTF = {"cpu": 2.0, "cuda": 0.3, "mps": 0.5}


def detect_device(system=None, machine=None, nvidia=None):
    """auto: mps on Apple Silicon, cuda when an NVIDIA device node or nvidia-smi is
    visible (an LXC needs the /dev/nvidia* nodes passed in), else cpu."""
    system = system or sys.platform
    machine = machine or platform.machine()
    if system == "darwin":
        return "mps" if machine == "arm64" else "cpu"
    if nvidia is None:
        nvidia = bool(glob.glob("/dev/nvidia[0-9]*")) or shutil.which("nvidia-smi") is not None
    return "cuda" if nvidia and system.startswith("linux") else "cpu"


def resolve_device(requested):
    return detect_device() if requested in ("", "auto", None) else requested


def apply_runtime(device, threads):
    """Environment for the backends (in-process audio-separator and demucs children).
    threads=0 leaves the libraries on their default (all cores)."""
    if device == "cpu":
        os.environ["CUDA_VISIBLE_DEVICES"] = ""          # never grab a GPU the user did not ask for
    if threads > 0:
        for var in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
            os.environ[var] = str(threads)


# ------------------------------------------------------------------ backends

class Backend:
    name = "base"
    model = ""
    device = "cpu"
    reports_progress = False   # True: separate() calls report(frac) itself

    def prepare(self):
        """Load the model (once)."""

    def separate(self, inp, outdir, report, cancel):
        """Return {"instrumental": Path, "vocals": Path (optional)}."""
        raise NotImplementedError


class FakeBackend(Backend):
    """Center-channel cancellation with ffmpeg. Crude, but real audio and no
    dependencies: used by the tests and for trying the pipeline without a GPU."""
    name = "fake"
    model = "ffmpeg-center-cancel"
    reports_progress = True

    def __init__(self, delay=0.0):
        self.delay = delay

    def separate(self, inp, outdir, report, cancel):
        steps = 10
        for i in range(steps):
            if cancel.is_set():
                raise Cancelled()
            time.sleep(self.delay / steps)
            report((i + 1) / steps * 0.8)
        inst, voc = outdir / "instrumental.wav", outdir / "vocals.wav"
        base = ["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", str(inp), "-vn", "-af"]
        run_cmd(base + ["pan=stereo|c0=c0-c1|c1=c1-c0", str(inst)], cancel)
        run_cmd(base + ["pan=stereo|c0=0.5*c0+0.5*c1|c1=0.5*c0+0.5*c1", str(voc)], cancel)
        report(1.0)
        return {"instrumental": inst, "vocals": voc}


class AudioSeparatorBackend(Backend):
    """https://github.com/nomadkaraoke/python-audio-separator (UVR models).
    Runs in-process; it exposes no progress, so the manager estimates it."""
    name = "audio-separator"
    reports_progress = False

    def __init__(self, model, model_dir, device):
        self.model = model
        self.model_dir = model_dir
        self.device = device
        self._sep = None
        self._outdir = None

    def prepare(self):
        if self._sep is not None:
            return
        from audio_separator.separator import Separator  # imported late: heavy
        self._sep = Separator(
            output_dir=str(self.model_dir / "_out"), output_format="WAV",
            model_file_dir=str(self.model_dir),
        )
        self._sep.load_model(model_filename=self.model)

    def separate(self, inp, outdir, report, cancel):
        self._sep.output_dir = str(outdir)
        files = self._sep.separate(str(inp), custom_output_names={"Vocals": "vocals", "Instrumental": "instrumental"})
        found = {}
        for f in files:
            p = Path(f) if os.path.isabs(f) else outdir / f
            stem = p.stem.lower()
            if "instrumental" in stem:
                found["instrumental"] = p
            elif "vocal" in stem:
                found["vocals"] = p
        if "instrumental" not in found:
            raise RuntimeError("model produced no instrumental stem: %s" % files)
        return found


class DemucsBackend(Backend):
    """Demucs CLI (`pip install demucs`), two-stem vocals split."""
    name = "demucs"
    reports_progress = True

    def __init__(self, model, device):
        self.model = model or "htdemucs"
        self.device = device

    def separate(self, inp, outdir, report, cancel):
        cmd = [sys.executable, "-m", "demucs.separate", "--two-stems=vocals", "-n", self.model,
               "-d", self.device, "-o", str(outdir), str(inp)]
        seen = [0]

        def on_err(text):
            for m in re.finditer(r"(\d{1,3})%", text):
                seen[0] = max(seen[0], min(100, int(m.group(1))))
                report(seen[0] / 100)

        run_cmd(cmd, cancel, on_stderr=on_err)
        base = outdir / self.model / inp.stem
        inst, voc = base / "no_vocals.wav", base / "vocals.wav"
        if not inst.exists():
            raise RuntimeError("demucs produced no no_vocals.wav")
        return {"instrumental": inst, "vocals": voc}


# ------------------------------------------------------------------- manager

class Manager:
    def __init__(self, data_dir, backend, retain_hours=24.0, rtf0=None):
        self.dir = Path(data_dir)
        self.jobs_dir = self.dir / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.backend = backend
        self.retain = retain_hours * 3600
        self.lock = threading.RLock()
        self.cv = threading.Condition(self.lock)
        self.jobs = {}
        self.heap = []
        self.seq = itertools.count(1)
        self.cancels = {}
        self.rtf0 = rtf0 if rtf0 is not None else INITIAL_RTF.get(backend.device, 0.5)
        self.rtf = self._load_rtf()          # seconds of work per second of audio
        self._load_jobs()
        threading.Thread(target=self._worker_loop, daemon=True, name="worker").start()
        threading.Thread(target=self._janitor_loop, daemon=True, name="janitor").start()

    # -- persistence
    def job_dir(self, jid):
        return self.jobs_dir / jid

    def _save(self, job):
        d = self.job_dir(job["id"])
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / "job.json.tmp"
        tmp.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, d / "job.json")

    def _load_rtf(self):
        try:
            return float(json.loads((self.dir / "stats.json").read_text())["rtf"])
        except Exception:
            return self.rtf0

    def _save_rtf(self):
        (self.dir / "stats.json").write_text(json.dumps({"rtf": self.rtf}))

    def _load_jobs(self):
        for p in sorted(self.jobs_dir.glob("*/job.json")):
            try:
                job = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            jid = job["id"]
            if job["state"] in ("queued",) + ACTIVE:
                if (p.parent / job["input"]).exists():
                    job.update(state="queued", stage="Re-queued after restart", progress=0)
                    self.jobs[jid] = job
                    self._push(job)
                    continue
                job.update(state="failed", error="input lost across restart")
            elif job["state"] == "done" and not (p.parent / ("instrumental." + job["format"])).exists():
                job.update(state="failed", error="result file missing")
            self.jobs[jid] = job

    def _push(self, job):
        with self.cv:
            job["_seq"] = next(self.seq)
            heapq.heappush(self.heap, (job["priority"], job["_seq"], job["id"]))
            self.cv.notify()

    # -- public operations
    def create(self, jid, params, input_path, duration):
        with self.lock:
            now = time.time()
            job = {
                "id": jid, "name": params["name"], "state": "queued", "stage": "Queued", "progress": 0,
                "priority": params["priority"], "created": now, "started": None, "finished": None,
                "duration_s": round(duration, 2), "input": input_path.name, "input_bytes": input_path.stat().st_size,
                "format": params["format"], "bitrate": params["bitrate"], "stems": params["stems"],
                "backend": self.backend.name, "model": self.backend.model, "error": None, "results": [],
            }
            self.jobs[jid] = job
            self._save(job)
            self._push(job)
            return self.view(job)

    def get(self, jid):
        with self.lock:
            job = self.jobs.get(jid)
            return self.view(job) if job else None

    def exists_alive(self, jid):
        with self.lock:
            job = self.jobs.get(jid)
            return bool(job and job["state"] not in ("failed", "cancelled"))

    def list(self):
        with self.lock:
            jobs = sorted(self.jobs.values(), key=lambda j: j["created"], reverse=True)
            return [self.view(j) for j in jobs]

    def set_priority(self, jid, value):
        with self.lock:
            job = self.jobs.get(jid)
            if not job:
                return None
            job["priority"] = value
            if job["state"] == "queued":
                self._push(job)       # old heap entry goes stale (seq mismatch)
            self._save(job)
            return self.view(job)

    def delete(self, jid):
        """Cancel if active/queued, remove files if finished. Returns action or None."""
        with self.lock:
            job = self.jobs.get(jid)
            if not job:
                return None
            if job["state"] in ACTIVE:
                event = self.cancels.get(jid)
                if event:
                    event.set()
                return "cancelling"
            if job["state"] == "queued":
                job.update(state="cancelled", stage="Cancelled", finished=time.time())
                self._save(job)
                return "cancelled"
            del self.jobs[jid]
            shutil.rmtree(self.job_dir(jid), ignore_errors=True)
            return "deleted"

    def result_file(self, jid, stem):
        with self.lock:
            job = self.jobs.get(jid)
            if not job or job["state"] != "done" or stem not in job["results"]:
                return None
            return self.job_dir(jid) / ("%s.%s" % (stem, job["format"]))

    def status(self):
        with self.lock:
            counts = {}
            for j in self.jobs.values():
                counts[j["state"]] = counts.get(j["state"], 0) + 1
            return {"ok": True, "version": VERSION, "backend": self.backend.name, "model": self.backend.model, "device": self.backend.device,
                    "rtf": round(self.rtf, 3), "counts": counts, "busy": any(j["state"] in ACTIVE for j in self.jobs.values())}

    def view(self, job):
        """Public copy with queue position and ETA filled in."""
        out = {k: v for k, v in job.items() if not k.startswith("_")}
        now = time.time()
        ahead = 0.0
        if job["state"] == "queued":
            waiting = sorted((j for j in self.jobs.values() if j["state"] == "queued"), key=lambda j: (j["priority"], j["_seq"]))
            ids = [j["id"] for j in waiting]
            out["position"] = ids.index(job["id"]) + 1 if job["id"] in ids else None
            for j in waiting[:ids.index(job["id"])] if job["id"] in ids else []:
                ahead += j["duration_s"] * self.rtf
            for j in self.jobs.values():
                if j["state"] in ACTIVE:
                    ahead += self._remaining(j, now)
            out["eta_s"] = round(ahead + job["duration_s"] * self.rtf)
        elif job["state"] in ACTIVE:
            out["eta_s"] = round(self._remaining(job, now))
        return out

    def _remaining(self, job, now):
        total = job["duration_s"] * self.rtf
        elapsed = now - (job["started"] or now)
        return max(1.0, total - elapsed) if job["progress"] < 95 else 1.0

    # -- worker
    def _next(self):
        with self.cv:
            while True:
                while self.heap:
                    prio, seq, jid = heapq.heappop(self.heap)
                    job = self.jobs.get(jid)
                    if job and job["state"] == "queued" and job.get("_seq") == seq:
                        return jid
                self.cv.wait()

    def _set(self, job, **kw):
        with self.lock:
            job.update(kw)
            self._save(job)

    def _worker_loop(self):
        while True:
            jid = self._next()
            job = self.jobs[jid]
            cancel = self.cancels[jid] = threading.Event()
            try:
                self._process(job, cancel)
            except Cancelled:
                self._set(job, state="cancelled", stage="Cancelled", finished=time.time())
                shutil.rmtree(self.job_dir(jid) / "work", ignore_errors=True)
            except Exception as exc:                     # noqa: BLE001 - report any failure on the job
                log.exception("job %s failed", jid)
                self._set(job, state="failed", stage="Failed", error=str(exc)[:800], finished=time.time())
            finally:
                self.cancels.pop(jid, None)

    def _process(self, job, cancel):
        jid, d = job["id"], self.job_dir(job["id"])
        inp = d / job["input"]
        work = d / "work"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir()
        self._set(job, state="loading", stage="Loading model", progress=1, started=time.time())
        self.backend.prepare()
        if cancel.is_set():
            raise Cancelled()

        self._set(job, state="separating", stage="Separating vocals", progress=5)
        t0 = time.time()
        done = threading.Event()

        def report(frac):
            self._set(job, progress=max(job["progress"], round(5 + 80 * min(1.0, max(0.0, frac)))))

        if not self.backend.reports_progress:
            def tick():
                while not done.wait(1.0):
                    est = max(1.0, job["duration_s"] * self.rtf)
                    report(min(0.97, (time.time() - t0) / est))
            threading.Thread(target=tick, daemon=True).start()
        try:
            stems = self.backend.separate(inp, work, report, cancel)
        finally:
            done.set()
        if cancel.is_set():
            raise Cancelled()
        took = time.time() - t0
        with self.lock:
            self.rtf = 0.7 * self.rtf + 0.3 * (took / job["duration_s"])
            self._save_rtf()

        self._set(job, state="encoding", stage="Encoding", progress=85)
        wanted = [s for s in STEM_NAMES if s in job["stems"] and s in stems]
        for n, stem in enumerate(wanted):
            self._encode(job, stems[stem], d / ("%s.%s" % (stem, job["format"])), cancel, n, len(wanted))
        shutil.rmtree(work, ignore_errors=True)
        (d / job["input"]).unlink(missing_ok=True)           # the LXC owns the original
        self._set(job, state="done", stage="Done", progress=100, results=wanted, finished=time.time())
        log.info("job %s done in %.1fs (audio %.1fs)", job["id"], took, job["duration_s"])

    def _encode(self, job, src, dst, cancel, n, total):
        part = dst.with_name(dst.name + ".part." + job["format"])
        cmd = ["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-progress", "pipe:1", "-i", str(src), "-vn",
               *FORMATS[job["format"]], "-b:a", job["bitrate"], str(part)]

        def on_out(text):
            for m in re.finditer(r"out_time_us=(\d+)", text):
                frac = min(1.0, int(m.group(1)) / 1e6 / job["duration_s"])
                self._set(job, progress=round(85 + 15 * ((n + frac) / total)))

        run_cmd(cmd, cancel, on_stdout=on_out)
        os.replace(part, dst)

    def _janitor_loop(self):
        while True:
            cutoff = time.time() - self.retain
            with self.lock:
                for jid, job in list(self.jobs.items()):
                    if job["state"] in FINISHED and (job["finished"] or 0) < cutoff:
                        del self.jobs[jid]
                        shutil.rmtree(self.job_dir(jid), ignore_errors=True)
                        log.info("expired job %s", jid)
            time.sleep(600)


# ---------------------------------------------------------------------- HTTP

STATUS_PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Maidong split worker</title>
<style>body{font:14px system-ui;margin:20px;background:#111;color:#eee}table{border-collapse:collapse;width:100%}
td,th{padding:6px 10px;border-bottom:1px solid #333;text-align:left}.bar{background:#333;width:140px;height:10px;border-radius:5px}
.bar i{display:block;height:10px;border-radius:5px;background:#2f81f7}.failed{color:#f85149}.done{color:#3fb950}#h{color:#999}</style>
<h2>Maidong split worker</h2><div id=h></div><table><thead><tr><th>Song<th>State<th>Progress<th>ETA<th>Info</thead><tbody id=t></tbody></table>
<script>
const tok=new URLSearchParams(location.search).get('token');
const hdr=tok?{Authorization:'Bearer '+tok}:{};
function cell(tr,text,cls){const td=tr.insertCell();td.textContent=text;if(cls)td.className=cls;return td}
async function tick(){
 try{
  const h=await (await fetch('health')).json();
  document.getElementById('h').textContent=h.backend+' / '+h.model+' / v'+h.version;
  const r=await fetch('jobs',{headers:hdr});const jobs=(await r.json()).jobs;
  const t=document.getElementById('t');t.replaceChildren();
  for(const j of jobs){const tr=t.insertRow();cell(tr,j.name||j.id);cell(tr,j.stage+(j.position?' (#'+j.position+')':''),j.state);
   const td=tr.insertCell();const b=document.createElement('div');b.className='bar';const i=document.createElement('i');
   i.style.width=j.progress+'%';b.appendChild(i);td.appendChild(b);
   cell(tr,j.eta_s!=null?j.eta_s+'s':'');cell(tr,j.error||(j.duration_s+'s audio'));}
 }catch(e){document.getElementById('h').textContent='unreachable: '+e}
}
tick();setInterval(tick,2000);
</script>"""


def make_handler(manager, token, max_bytes):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "MaidongWorker/" + VERSION

        def log_message(self, fmt, *args):
            log.info("%s %s", self.address_string(), fmt % args)

        # -- helpers
        def send_json(self, code, obj):
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def fail(self, code, msg):
            self.close_connection = True
            self.send_json(code, {"ok": False, "error": msg})

        def authed(self, query):
            if not token:
                return True
            given = self.headers.get("Authorization", "")
            given = given[7:] if given.startswith("Bearer ") else query.get("token", [""])[0]
            return hmac.compare_digest(given.encode(), token.encode())

        def route(self):
            url = urlparse(self.path)
            return url.path.rstrip("/") or "/", parse_qs(url.query)

        def send_file(self, path):
            size = path.stat().st_size
            start, end, code = 0, size - 1, 200
            m = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range", ""))
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else size - 1
                else:
                    start = max(0, size - int(m.group(2)))
                end = min(end, size - 1)
                if start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", "bytes */%d" % size)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                code = 206
            ctype = "audio/mpeg" if path.suffix == ".mp3" else "audio/mp4"
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if code == 206:
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
            self.end_headers()
            with open(path, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)

        # -- verbs
        def do_GET(self):
            path, q = self.route()
            if path == "/health":
                return self.send_json(200, manager.status())
            if path == "/":
                body = STATUS_PAGE.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return self.wfile.write(body)
            if not self.authed(q):
                return self.fail(401, "bad or missing token")
            if path == "/jobs":
                return self.send_json(200, {"ok": True, "jobs": manager.list()})
            m = re.match(r"^/jobs/([^/]+)$", path)
            if m:
                job = manager.get(m.group(1))
                return self.send_json(200, {"ok": True, "job": job}) if job else self.fail(404, "no such job")
            m = re.match(r"^/jobs/([^/]+)/result$", path)
            if m:
                stem = q.get("stem", ["instrumental"])[0]
                f = manager.result_file(m.group(1), stem) if stem in STEM_NAMES else None
                return self.send_file(f) if f and f.exists() else self.fail(404, "result not available")
            self.fail(404, "not found")

        def do_POST(self):
            path, q = self.route()
            if not self.authed(q):
                return self.fail(401, "bad or missing token")
            if path == "/jobs":
                return self.create_job(q)
            m = re.match(r"^/jobs/([^/]+)/priority$", path)
            if m:
                try:
                    value = int(q.get("value", [""])[0])
                except ValueError:
                    return self.fail(400, "value must be an integer")
                job = manager.set_priority(m.group(1), value)
                return self.send_json(200, {"ok": True, "job": job}) if job else self.fail(404, "no such job")
            self.fail(404, "not found")

        def do_DELETE(self):
            path, q = self.route()
            if not self.authed(q):
                return self.fail(401, "bad or missing token")
            m = re.match(r"^/jobs/([^/]+)$", path)
            action = manager.delete(m.group(1)) if m else None
            return self.send_json(200, {"ok": True, "action": action}) if action else self.fail(404, "no such job")

        def create_job(self, q):
            jid = q.get("id", [""])[0]
            if not ID_RE.match(jid):
                return self.fail(400, "id must match [A-Za-z0-9._-]{1,80}")
            fmt = q.get("format", ["mp3"])[0]
            bitrate = q.get("bitrate", ["256k"])[0]
            stems = [s for s in q.get("stems", ["instrumental"])[0].split(",") if s]
            try:
                priority = int(q.get("priority", ["10"])[0])
            except ValueError:
                return self.fail(400, "priority must be an integer")
            if fmt not in FORMATS or not re.match(r"^\d{2,3}k$", bitrate) or not stems or any(s not in STEM_NAMES for s in stems):
                return self.fail(400, "bad format, bitrate or stems")
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                return self.fail(411, "Content-Length required")
            if length <= 0 or length > max_bytes:
                return self.fail(413, "body must be 1..%d bytes" % max_bytes)
            if manager.exists_alive(jid):            # idempotent: same id returns the existing job
                self.close_connection = True          # body is not read; drop the connection
                return self.send_json(200, {"ok": True, "existing": True, "job": manager.get(jid)})
            d = manager.job_dir(jid)
            shutil.rmtree(d, ignore_errors=True)      # clear a failed/cancelled attempt
            d.mkdir(parents=True)
            part = d / "input.part"
            try:
                left = length
                with open(part, "wb") as f:
                    while left > 0:
                        chunk = self.rfile.read(min(1 << 20, left))
                        if not chunk:
                            raise ConnectionError("upload ended early")
                        f.write(chunk)
                        left -= len(chunk)
                duration = probe_duration(part)
            except Exception as exc:                  # noqa: BLE001
                shutil.rmtree(d, ignore_errors=True)
                return self.fail(400, "upload rejected: %s" % exc)
            ext = re.sub(r"[^a-z0-9]", "", Path(q.get("name", [""])[0]).suffix.lower())[:5] or "bin"
            final = d / ("input." + ext)
            os.replace(part, final)
            params = {"name": q.get("name", [jid])[0][:200], "format": fmt, "bitrate": bitrate,
                      "stems": stems, "priority": priority}
            job = manager.create(jid, params, final, duration)
            self.send_json(202, {"ok": True, "job": job})

    return Handler


# ---------------------------------------------------------------------- main

def build_backend(args, device):
    if args.backend == "fake":
        return FakeBackend(delay=args.fake_delay)
    if args.backend == "demucs":
        return DemucsBackend(args.model, device)
    return AudioSeparatorBackend(args.model or DEFAULT_MODELS[device], Path(args.data_dir) / "models", device)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--host", default=os.environ.get("WORKER_HOST", "0.0.0.0"),
                    help="listen address; use 127.0.0.1 when the server runs on the same machine")
    ap.add_argument("--port", type=int, default=int(os.environ.get("WORKER_PORT", "8780")))
    ap.add_argument("--data-dir", default=os.environ.get("WORKER_DATA", "data"))
    ap.add_argument("--backend", choices=["audio-separator", "demucs", "fake"], default=os.environ.get("WORKER_BACKEND", "audio-separator"))
    ap.add_argument("--model", default=os.environ.get("WORKER_MODEL", ""),
                    help="audio-separator model file or demucs model name (default depends on backend and device)")
    ap.add_argument("--device", choices=DEVICES, default=os.environ.get("WORKER_DEVICE", "auto"),
                    help="auto picks mps on Apple Silicon, cuda if an NVIDIA device is visible, else cpu")
    ap.add_argument("--threads", type=int, default=int(os.environ.get("WORKER_THREADS", "0")),
                    help="limit CPU threads (0 = library default, all cores); set it when sharing a machine")
    ap.add_argument("--token", default=os.environ.get("WORKER_TOKEN", ""), help="require this bearer token (recommended)")
    ap.add_argument("--max-upload-mb", type=int, default=500)
    ap.add_argument("--retain-hours", type=float, default=24.0, help="keep finished jobs this long")
    ap.add_argument("--fake-delay", type=float, default=0.0, help="fake backend: simulated separation seconds")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            sys.exit("%s not found on PATH" % tool)
    device = resolve_device(args.device)
    apply_runtime(device, args.threads)
    manager = Manager(args.data_dir, build_backend(args, device), args.retain_hours)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(manager, args.token, args.max_upload_mb << 20))
    server.daemon_threads = True
    log.info("worker %s on %s:%d backend=%s model=%s device=%s threads=%s auth=%s", VERSION, args.host, args.port,
             manager.backend.name, manager.backend.model, device, args.threads or "default",
             "token" if args.token else "NONE")
    if not args.token and args.host not in ("127.0.0.1", "localhost"):
        log.warning("no token set and listening on %s: anyone on the network can queue jobs", args.host)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
