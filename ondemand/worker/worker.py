#!/usr/bin/env python3
"""Maidong on-demand vocal-split worker (Mac, Linux or an LXC; CPU, CUDA, Apple MPS, Intel via OpenVINO).

The LXC service uploads an audio file to this HTTP service, polls the job for
progress, then downloads the instrumental. The server process uses only the
standard library. The separation itself runs in *runner* subprocesses (this same
file with --runner), one per concurrent job, each started with the Python of its
profile, so different models can live in different virtualenvs.

Model profiles (see README.md and worker.example.json) pair a model with a device.
A scheduler starts queued jobs in parallel when a CPU thread budget, a GPU slot
and enough free memory are available.

API (JSON unless noted; all but /health need "Authorization: Bearer <token>"
when a token is configured):

  GET    /health                      liveness, resources, memory (no auth)
  GET    /models                      the profiles and their measured speed/memory
  GET    /                            status page (HTML)
  GET    /jobs                        all jobs, newest first
  POST   /jobs?id=..&name=..&model=.. raw audio bytes as the body; queues a job
  GET    /jobs/<id>                   one job
  GET    /jobs/<id>/result?stem=instrumental|vocals   the file (Range ok)
  POST   /jobs/<id>/priority?value=N  lower runs first
  DELETE /jobs/<id>                   cancel a running job, or delete a finished one
"""
from __future__ import annotations

import argparse
import glob
import hmac
import itertools
import json
import logging
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

VERSION = "0.3.0"
log = logging.getLogger("worker")

ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,40}$")
ACTIVE = ("loading", "separating", "encoding")
FINISHED = ("done", "failed", "cancelled")
STEM_NAMES = ("instrumental", "vocals")
FORMATS = {"mp3": ["-c:a", "libmp3lame"], "m4a": ["-c:a", "aac"]}

BACKENDS = ("audio-separator", "demucs", "fake")
DEVICES = ("cpu", "cuda", "mps", "openvino-cpu", "openvino-gpu")
ROFORMER = "model_bs_roformer_ep_317_sdr_12.9755.ckpt"
MDX_INST = "UVR-MDX-NET-Inst_HQ_3.onnx"
# Default audio-separator model per device: the Roformer is the best but far too slow on a CPU.
DEFAULT_MODELS = {"cpu": MDX_INST, "cuda": ROFORMER, "mps": ROFORMER, "openvino-cpu": MDX_INST, "openvino-gpu": MDX_INST}
# First guess of seconds of work per second of audio, before real jobs (or a benchmark) refine it.
INITIAL_RTF = {"cpu": 2.0, "cuda": 0.3, "mps": 0.5, "openvino-cpu": 1.5, "openvino-gpu": 1.0}


class Cancelled(Exception):
    pass


# ------------------------------------------------------------------- system

def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def cgroup_cpu_limit():
    """CPU quota of the container (docker --cpus, LXC cpulimit) as a core count, or 0 when unlimited."""
    v2 = _read("/sys/fs/cgroup/cpu.max").split()                 # "max 100000" or "300000 100000"
    if len(v2) == 2 and v2[0] != "max":
        return float(v2[0]) / float(v2[1])
    quota, period = _read("/sys/fs/cgroup/cpu/cpu.cfs_quota_us"), _read("/sys/fs/cgroup/cpu/cpu.cfs_period_us")
    if quota.lstrip("-").isdigit() and int(quota) > 0 and period.isdigit():
        return int(quota) / int(period)
    return 0


def cpu_count():
    try:
        n = len(os.sched_getaffinity(0))
    except AttributeError:
        n = os.cpu_count() or 1
    limit = cgroup_cpu_limit()
    return max(1, min(n, int(limit + 0.5))) if limit else n


def cgroup_mem_free_mb():
    """Room left under the container's memory limit in MB, or None when there is no limit."""
    for limit_f, used_f in (("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current"),
                            ("/sys/fs/cgroup/memory/memory.limit_in_bytes", "/sys/fs/cgroup/memory/memory.usage_in_bytes")):
        limit, used = _read(limit_f), _read(used_f)
        if limit.isdigit() and used.isdigit() and int(limit) < (1 << 50):      # v1 reports a huge number for "none"
            return max(0, (int(limit) - int(used)) // (1 << 20))
    return None


def _win_mem_mb():
    import ctypes

    class Status(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
    st = Status()
    st.dwLength = ctypes.sizeof(st)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
    return int(st.ullAvailPhys // (1 << 20))


def _mac_mem_mb():
    out = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=5).stdout
    page = int(re.search(r"page size of (\d+) bytes", out).group(1))
    pages = sum(int(m.group(1)) for m in re.finditer(r"Pages (?:free|inactive|speculative):\s+(\d+)", out))
    return pages * page // (1 << 20)


def mem_available_mb():
    """Free RAM in MB: MemAvailable on Linux (an LXC shows its own limit through lxcfs),
    GlobalMemoryStatusEx on Windows, vm_stat on macOS. 4096 if it cannot be read."""
    try:
        if sys.platform == "win32":
            return _win_mem_mb()
        if sys.platform == "darwin":
            return _mac_mem_mb()
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    host = int(line.split()[1]) // 1024
                    cg = cgroup_mem_free_mb()                 # a docker --memory limit is not in /proc/meminfo
                    return host if cg is None else min(host, cg)
    except Exception:                                    # noqa: BLE001 - an unreadable meter must not stop the worker
        pass
    return 4096


def _win_peak_mb(pid):
    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
    kernel32, psapi = ctypes.windll.kernel32, ctypes.windll.psapi
    kernel32.OpenProcess.restype = wintypes.HANDLE
    handle = kernel32.OpenProcess(0x0410, False, pid)     # QUERY_INFORMATION | VM_READ
    if not handle:
        return 0
    try:
        c = Counters()
        c.cb = ctypes.sizeof(c)
        if psapi.GetProcessMemoryInfo(handle, ctypes.byref(c), c.cb):
            return int(c.PeakWorkingSetSize // (1 << 20))
    finally:
        kernel32.CloseHandle(handle)
    return 0


def proc_peak_mb(pid):
    """Peak resident memory of a process in MB (VmHWM on Linux, PeakWorkingSet on Windows,
    current RSS on macOS); 0 when it cannot be read, for example after the process exited."""
    try:
        if sys.platform == "win32":
            return _win_peak_mb(pid)
        if sys.platform == "darwin":
            out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout
            return int(out.strip() or 0) // 1024
        with open("/proc/%d/status" % pid) as f:
            for line in f:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1]) // 1024
    except Exception:                                    # noqa: BLE001
        pass
    return 0


NVIDIA_SMI_WINDOWS = (r"C:\Windows\System32\nvidia-smi.exe", r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe")


def parse_gpu_csv(text):
    """Parse `nvidia-smi --query-gpu=index,name,memory.total,memory.free --format=csv,noheader,nounits`."""
    gpus = []
    for line in text.splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) >= 4 and parts[0].isdigit():
            try:
                gpus.append({"index": int(parts[0]), "name": parts[1], "total_mb": int(float(parts[2])), "free_mb": int(float(parts[3]))})
            except ValueError:
                pass
    return gpus


def gpu_list():
    """NVIDIA GPUs with total and free VRAM in MB; [] when there is no GPU or no nvidia-smi."""
    exe = shutil.which("nvidia-smi")
    if not exe and sys.platform == "win32":
        exe = next((p for p in NVIDIA_SMI_WINDOWS if os.path.exists(p)), None)
    if not exe:
        return []
    try:
        out = subprocess.run([exe, "--query-gpu=index,name,memory.total,memory.free", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    return parse_gpu_csv(out.stdout) if out.returncode == 0 else []


def has_nvidia():
    return bool(glob.glob("/dev/nvidia[0-9]*")) or bool(gpu_list())


def detect_device(system=None, machine=None, nvidia=None):
    """auto: mps on Apple Silicon, cuda when an NVIDIA GPU is visible (Linux with /dev/nvidia* or
    nvidia-smi, which an LXC needs passed in; Windows with nvidia-smi), else cpu."""
    system = system or sys.platform
    machine = machine or platform.machine()
    if system == "darwin":
        return "mps" if machine == "arm64" else "cpu"
    if nvidia is None:
        nvidia = has_nvidia()
    return "cuda" if nvidia and (system.startswith("linux") or system == "win32") else "cpu"


def resolve_device(requested):
    return detect_device() if requested in ("", "auto", None) else requested


def utf8_streams():
    """Chinese song names must not crash logging on a Windows console (cp1252/cp936)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                # noqa: BLE001
            pass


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


# What the separation backends (soundfile/librosa) open directly. Anything else (an mp4/mkv music video, m4a, aac, ogg, opus,
# wma, ...) is first converted to WAV with ffmpeg: soundfile cannot open a video container ("Format not recognised").
DIRECT_AUDIO = {".wav", ".flac", ".mp3"}


def audio_input(path, workdir, timeout=900):
    """The file to hand to a backend: `path` itself when it is plain audio, else a WAV of its first audio stream."""
    path = Path(path)
    if path.suffix.lower() in DIRECT_AUDIO:
        return path
    out = Path(workdir) / "input_audio.wav"
    r = subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", str(path), "-vn", "-map", "0:a:0", "-c:a", "pcm_s16le",
                        str(out)], capture_output=True, timeout=timeout)
    if r.returncode != 0 or not out.exists():
        raise RuntimeError("cannot read the audio of %s: %s" % (path.name, r.stderr.decode("utf-8", "replace").strip()[-300:] or "ffmpeg failed"))
    return out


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


# ------------------------------------------------------------------ profiles

def normalize_profile(name, raw):
    """Validate one profile from the config file and fill defaults."""
    if not NAME_RE.match(name) or name == "auto":
        raise ValueError("bad profile name %r (letters, digits, . _ -; 'auto' is reserved)" % name)
    p = dict(raw)
    p["name"] = name
    p["backend"] = p.get("backend", "audio-separator")
    p["device"] = p.get("device", "cpu")
    if p["backend"] not in BACKENDS:
        raise ValueError("profile %s: backend must be one of %s" % (name, BACKENDS))
    if p["device"] not in DEVICES:
        raise ValueError("profile %s: device must be one of %s" % (name, DEVICES))
    if not p.get("model"):
        p["model"] = {"demucs": "htdemucs", "fake": "ffmpeg-center-cancel"}.get(p["backend"], DEFAULT_MODELS[p["device"]])
    p["python"] = p.get("python", "")
    for key in ("threads", "mem_mb", "slots", "vram_mb"):
        p[key] = int(p.get(key, 0))
    p["enabled"] = bool(p.get("enabled", True))
    gpu_id = p.get("gpu_id", "auto")
    p["gpu_id"] = "auto" if gpu_id in ("auto", None, "") else int(gpu_id)
    p["separator_args"] = dict(p.get("separator_args", {}))
    p["delay"] = float(p.get("delay", 0))
    return p


def resource_of(p):
    """The thing a job occupies: 'cpu' (shared thread budget), 'cuda:0', 'mps' or 'openvino-gpu'."""
    d = p["device"]
    if d in ("cpu", "openvino-cpu"):
        return "cpu"
    if d == "cuda":
        return "cuda" if p["gpu_id"] == "auto" else "cuda:%d" % p["gpu_id"]    # a concrete GPU is chosen at dispatch
    return d


def default_mem_mb(p):
    if p["backend"] == "fake":
        return 64
    if p["backend"] == "demucs":
        return 3000
    name = p["model"].lower()
    return 4000 if ("roformer" in name or name.endswith(".ckpt")) else 1500


def default_vram_mb(p):
    if p["device"] != "cuda" or p["backend"] == "fake":
        return 0
    if p["backend"] == "demucs":
        return 3500
    name = p["model"].lower()
    return 4500 if ("roformer" in name or name.endswith(".ckpt")) else 1500


def runtime_env(p, threads, gpu=None):
    """Environment for a runner process (set before any library is imported). A CUDA runner sees only
    its assigned GPU, as device 0, in nvidia-smi's numbering."""
    env = {"PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
    if resource_of(p) == "cpu":
        env["CUDA_VISIBLE_DEVICES"] = ""             # never grab a GPU the profile did not ask for
    elif p["device"] == "cuda" and gpu is not None:
        env["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
        env["CUDA_VISIBLE_DEVICES"] = str(gpu)
    if threads > 0:
        for var in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
            env[var] = str(threads)
    return env


# ------------------------------------------------- backends (run in a runner)

class FakeBackend:
    """Center-channel cancellation with ffmpeg. Crude, but real audio and no
    dependencies: used by the tests and for trying the pipeline without a model."""
    reports_progress = True

    def __init__(self, p, threads, model_dir):
        self.delay = p["delay"]

    def prepare(self):
        pass

    def separate(self, inp, outdir, report, cancel):
        outdir.mkdir(parents=True, exist_ok=True)
        steps = 10
        for i in range(steps):
            time.sleep(self.delay / steps)
            report((i + 1) / steps * 0.8)
        inst, voc = outdir / "instrumental.wav", outdir / "vocals.wav"
        base = ["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", str(inp), "-vn", "-af"]
        run_cmd(base + ["pan=stereo|c0=c0-c1|c1=c1-c0", str(inst)], cancel)
        run_cmd(base + ["pan=stereo|c0=0.5*c0+0.5*c1|c1=0.5*c0+0.5*c1", str(voc)], cancel)
        report(1.0)
        return {"instrumental": inst, "vocals": voc}


class AudioSeparatorBackend:
    """https://github.com/nomadkaraoke/python-audio-separator (UVR models).
    It exposes no progress, so the manager estimates it."""
    reports_progress = False

    def __init__(self, p, threads, model_dir):
        self.p, self.threads, self.model_dir = p, threads, Path(model_dir)
        self.sep = None

    def providers(self):
        """ONNX Runtime providers for the Intel devices; None keeps audio-separator's own choice."""
        d = self.p["device"]
        if d not in ("openvino-cpu", "openvino-gpu"):
            return None
        opts = {"device_type": "GPU" if d == "openvino-gpu" else "CPU"}
        if d == "openvino-cpu" and self.threads > 0:
            opts["num_of_threads"] = str(self.threads)
        return [("OpenVINOExecutionProvider", opts), "CPUExecutionProvider"]

    def prepare(self):
        if self.threads > 0:
            try:                                          # ONNX Runtime ignores OMP_NUM_THREADS; set it per session
                import onnxruntime as ort
                orig, n = ort.SessionOptions, self.threads

                def session_options():
                    options = orig()
                    options.intra_op_num_threads = n
                    options.inter_op_num_threads = 1
                    return options
                ort.SessionOptions = session_options
            except ImportError:
                pass
        import torch
        from audio_separator.separator import Separator   # heavy import, so late
        if self.threads > 0:
            torch.set_num_threads(self.threads)
        self.sep = Separator(output_dir=str(self.model_dir / "_out"), output_format="WAV",
                             model_file_dir=str(self.model_dir), log_level=logging.WARNING,
                             **self.p["separator_args"])
        providers = self.providers()
        if providers:
            self.sep.onnx_execution_provider = providers      # read by load_model
        self.sep.load_model(model_filename=self.p["model"])

    def separate(self, inp, outdir, report, cancel):
        outdir.mkdir(parents=True, exist_ok=True)
        self.sep.output_dir = str(outdir)
        if self.sep.model_instance is not None:
            self.sep.model_instance.output_dir = str(outdir)  # copied at load time, so set it per job too
        files = self.sep.separate(str(inp), custom_output_names={"Vocals": "vocals", "Instrumental": "instrumental"})
        found = {}
        for f in files:
            path = Path(f)
            if not path.exists():
                path = outdir / path.name
            stem = path.stem.lower()
            if "instrumental" in stem:
                found["instrumental"] = path
            elif "vocal" in stem:
                found["vocals"] = path
        if "instrumental" not in found and len(files) == 2 and "vocals" in found:
            found["instrumental"] = next(Path(f) if Path(f).exists() else outdir / Path(f).name
                                         for f in files if (Path(f).stem.lower() != found["vocals"].stem.lower()))
        if "instrumental" not in found:
            raise RuntimeError("model produced no instrumental stem: %s" % files)
        return found


class DemucsBackend:
    """Demucs, two-stem vocals split, run in-process so the runner's memory is the real peak."""
    reports_progress = True     # its tqdm output is parsed from stderr by the manager

    def __init__(self, p, threads, model_dir):
        self.model = p["model"]
        self.device = {"cuda": "cuda", "mps": "mps"}.get(p["device"], "cpu")

    def prepare(self):
        import demucs.separate  # noqa: F401  (fail early if demucs is not installed)

    def separate(self, inp, outdir, report, cancel):
        from demucs.separate import main as demucs_main
        outdir.mkdir(parents=True, exist_ok=True)
        demucs_main(["--two-stems=vocals", "-n", self.model, "-d", self.device, "-o", str(outdir), str(inp)])
        base = outdir / self.model / inp.stem
        inst, voc = base / "no_vocals.wav", base / "vocals.wav"
        if not inst.exists():
            raise RuntimeError("demucs produced no no_vocals.wav")
        return {"instrumental": inst, "vocals": voc}


def make_backend(p, threads, model_dir):
    cls = {"fake": FakeBackend, "demucs": DemucsBackend}.get(p["backend"], AudioSeparatorBackend)
    return cls(p, threads, model_dir)


def runner_main():
    """Child process: load one model, then answer separation requests on stdin/stdout (JSON lines)."""
    utf8_streams()
    spec = json.loads(os.environ["WORKER_RUNNER_SPEC"])
    proto = os.fdopen(os.dup(1), "w", buffering=1, encoding="utf-8")       # keep fd 1 for the protocol only
    os.dup2(2, 1)                                        # libraries that print go to stderr

    def send(obj):
        proto.write(json.dumps(obj) + "\n")
        proto.flush()

    try:
        backend = make_backend(spec["profile"], spec["threads"], spec["model_dir"])
        backend.prepare()
        send({"type": "ready", "pid": os.getpid()})
    except BaseException:                               # noqa: BLE001
        send({"type": "error", "msg": traceback.format_exc()[-1500:]})
        return 1
    for line in sys.stdin:
        if not line.strip():
            continue
        req = json.loads(line)
        try:
            stems = backend.separate(Path(req["input"]), Path(req["outdir"]),
                                     lambda frac: send({"type": "progress", "frac": frac}), threading.Event())
            send({"type": "done", "stems": {k: str(v) for k, v in stems.items()}})
        except BaseException:                           # noqa: BLE001
            send({"type": "error", "msg": traceback.format_exc()[-1500:]})
    return 0


# ----------------------------------------------------------- runner (parent)

class RunnerProc:
    """One warm runner subprocess bound to a profile and a thread count."""

    def __init__(self, profile, threads, model_dir, cwd, gpu=None, low_priority=False):
        self.profile, self.threads, self.gpu = profile, threads, gpu
        self.busy = True
        self.ready = False
        self.last_used = time.time()
        self.peak_mb = 0
        self.msgs = queue.Queue()
        self.err_tail = deque(maxlen=40)
        env = os.environ.copy()
        env.update(runtime_env(profile, threads, gpu))
        env["WORKER_RUNNER_SPEC"] = json.dumps({"profile": profile, "threads": threads, "model_dir": str(model_dir)})
        python = profile["python"] or sys.executable
        extra = {}
        if low_priority:                                  # stay behind whatever else runs on this machine
            if sys.platform == "win32":
                extra["creationflags"] = 0x00004000       # BELOW_NORMAL_PRIORITY_CLASS
            else:
                extra["preexec_fn"] = lambda: os.nice(10)
        self.proc = subprocess.Popen([python, str(Path(__file__).resolve()), "--runner"], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=str(cwd), **extra)
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stdout(self):
        for line in self.proc.stdout:
            try:
                self.msgs.put(json.loads(line))
            except ValueError:
                self.err_tail.append(line.decode("utf-8", "replace").rstrip())
        self.msgs.put(None)

    def _read_stderr(self):
        demucs = self.profile["backend"] == "demucs"
        while True:
            chunk = self.proc.stderr.read1(2048)
            if not chunk:
                return
            text = chunk.decode("utf-8", "replace")
            for part in re.split(r"[\r\n]+", text):
                if part.strip():
                    self.err_tail.append(part.strip()[-300:])
            if demucs:
                for m in re.finditer(r"(\d{1,3})%\|", text):
                    self.msgs.put({"type": "progress", "frac": min(100, int(m.group(1))) / 100})

    def alive(self):
        return self.proc.poll() is None

    def kill(self):
        self.record_peak()
        try:
            self.proc.kill()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass

    def record_peak(self):
        """Peak resident memory of the runner in MB; remembered after it exits."""
        self.peak_mb = max(self.peak_mb, proc_peak_mb(self.proc.pid))
        return self.peak_mb

    def _next(self, cancel, deadline):
        while True:
            if cancel.is_set():
                self.kill()
                raise Cancelled()
            try:
                msg = self.msgs.get(timeout=0.2)
            except queue.Empty:
                if time.time() > deadline:
                    self.kill()
                    raise RuntimeError("runner timed out")
                continue
            if msg is None:
                raise RuntimeError("runner exited: %s" % " | ".join(list(self.err_tail)[-6:])[-700:])
            return msg

    def wait_ready(self, cancel, timeout=1800):
        deadline = time.time() + timeout
        while True:
            msg = self._next(cancel, deadline)
            if msg["type"] == "ready":
                self.ready = True
                return
            if msg["type"] == "error":
                self.kill()
                raise RuntimeError(msg["msg"].strip().splitlines()[-1] if msg["msg"].strip() else "runner failed to start")

    def separate(self, inp, outdir, report, cancel, timeout=7200):
        self.proc.stdin.write((json.dumps({"op": "separate", "input": str(inp), "outdir": str(outdir)}) + "\n").encode())
        self.proc.stdin.flush()
        deadline = time.time() + timeout
        while True:
            msg = self._next(cancel, deadline)
            if msg["type"] == "progress":
                report(msg["frac"])
            elif msg["type"] == "done":
                self.record_peak()
                return {k: Path(v) for k, v in msg["stems"].items()}
            elif msg["type"] == "error":
                lines = msg["msg"].strip().splitlines()
                raise RuntimeError(lines[-1] if lines else "separation failed")


# ------------------------------------------------------------------- manager

class Manager:
    def __init__(self, settings, mem_fn=mem_available_mb, cores=None, gpu_fn=gpu_list):
        s = settings
        self.dir = Path(s["data_dir"])
        self.jobs_dir = self.dir / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.model_dir = Path(s["model_dir"])
        self.model_dir.mkdir(parents=True, exist_ok=True)
        self.profiles = {n: normalize_profile(n, raw) for n, raw in s["models"].items()}
        if not self.profiles:
            raise ValueError("no model profiles configured")
        # chains: named fallback orders, e.g. "best": ["roformer-cuda", "mdx-hq"]; "auto" is always one
        chains = {k: list(v) for k, v in (s.get("chains") or {}).items()}
        chains.setdefault("auto", list(s.get("auto_order") or self.profiles))
        for cname, members in chains.items():
            if cname in self.profiles:
                raise ValueError("chain %r has the name of a profile" % cname)
            unknown = [m for m in members if m not in self.profiles]
            if unknown:
                raise ValueError("chain %r lists unknown profiles %s" % (cname, unknown))
        self.chains = chains
        self.default_model = s.get("default_model") or next(iter(self.profiles))
        if self.default_model not in self.profiles and self.default_model not in self.chains:
            raise ValueError("default_model %r is not a profile or chain" % self.default_model)
        self.gpu_fn = gpu_fn
        self._gpu_cache = (0.0, [])
        self.reserve_vram = int(s.get("reserve_vram_mb", 512))
        self.low_priority = bool(s.get("low_priority", False))
        self.unavailable = {n: self._check_available(p) for n, p in self.profiles.items()}
        self.retain = float(s.get("retain_hours", 24.0)) * 3600
        self.idle_unload = float(s.get("idle_unload_s", 300))
        self.reserve_mem = int(s.get("reserve_mem_mb", 768))
        self.gpu_slots = int(s.get("gpu_slots", 1))
        self.mem_fn = mem_fn
        self.cores = cores or cpu_count()
        self.cpu_budget = max(1, (int(s.get("cpu_threads", 0)) or self.cores) - int(s.get("reserve_cores", 0)))
        self.tuning = self._load_json(self.dir / "tuning.json", {})
        parallel = s.get("parallel", "auto")
        self.parallel_cap = 0 if parallel in ("auto", 0, None) else int(parallel)
        if int(s.get("cpu_job_threads", 0)):
            self.cpu_job_threads = int(s["cpu_job_threads"])
        elif self.parallel_cap:
            self.cpu_job_threads = max(1, self.cpu_budget // self.parallel_cap)
        else:                                                   # auto: benchmark result, else two slots on 4+ cores
            guess = max(1, self.cpu_budget // max(1, min(2, self.cpu_budget // 2)))
            self.cpu_job_threads = int(self.tuning.get("threads") or guess)
        self.lock = threading.RLock()
        self.cv = threading.Condition(self.lock)
        self.jobs, self.running, self.cancels, self.runners = {}, {}, {}, []
        self.seq = itertools.count(1)
        self.stats = self._load_json(self.dir / "stats.json", {})
        self.stats.setdefault("rtf", {})
        self.stats.setdefault("peak_mb", {})
        self._load_jobs()
        threading.Thread(target=self._dispatch_loop, daemon=True, name="dispatch").start()
        threading.Thread(target=self._janitor_loop, daemon=True, name="janitor").start()

    # -- persistence
    @staticmethod
    def _load_json(path, default):
        try:
            return json.loads(Path(path).read_text())
        except Exception:
            return default

    def job_dir(self, jid):
        return self.jobs_dir / jid

    def _save(self, job):
        d = self.job_dir(job["id"])
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / "job.json.tmp"
        tmp.write_text(json.dumps({k: v for k, v in job.items() if not k.startswith("_")}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, d / "job.json")

    def _save_stats(self):
        (self.dir / "stats.json").write_text(json.dumps(self.stats))

    def _load_jobs(self):
        for p in sorted(self.jobs_dir.glob("*/job.json")):
            try:
                job = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            job.setdefault("model", self.default_model)
            if not self.known(job["model"]):
                job["model"] = self.default_model
            job["_seq"] = next(self.seq)
            if job["state"] in ("queued",) + ACTIVE:
                if (p.parent / job["input"]).exists():
                    job.update(state="queued", stage="Re-queued after restart", progress=0)
                else:
                    job.update(state="failed", error="input lost across restart")
            elif job["state"] == "done" and not (p.parent / ("instrumental." + job["format"])).exists():
                job.update(state="failed", error="result file missing")
            self.jobs[job["id"]] = job

    # -- profile numbers
    def rtf(self, name):
        p = self.profiles[name]
        tuned = self.tuning.get("profiles", {}).get(name, {}).get("rtf")
        return float(self.stats["rtf"].get(name) or tuned or INITIAL_RTF[p["device"]])

    def mem_estimate(self, name):
        p = self.profiles[name]
        tuned = self.tuning.get("profiles", {}).get(name, {}).get("mem_mb")
        return int(p["mem_mb"] or self.stats["peak_mb"].get(name) or tuned or default_mem_mb(p))

    def threads_for(self, p):
        if resource_of(p) != "cpu":
            return p["threads"] or min(2, self.cpu_budget)       # host-side work of a GPU job
        return min(self.cpu_budget, p["threads"] or self.cpu_job_threads)

    def vram_estimate(self, name):
        p = self.profiles[name]
        tuned = self.tuning.get("profiles", {}).get(name, {}).get("vram_mb")
        return int(p["vram_mb"] or tuned or default_vram_mb(p))

    def gpus(self):
        """NVIDIA GPUs with free VRAM (cached for 2 s)."""
        now = time.time()
        if now - self._gpu_cache[0] > 2.0:
            try:
                self._gpu_cache = (now, self.gpu_fn())
            except Exception:                                    # noqa: BLE001
                self._gpu_cache = (now, [])
        return self._gpu_cache[1]

    def _check_available(self, p):
        """Why a profile cannot run on this machine ('' when it can), so one config works on every machine."""
        if not p["enabled"]:
            return "disabled"
        if p["backend"] == "fake":
            return ""
        py = p["python"]
        if py and (os.sep in py or "/" in py) and not Path(py).exists():
            return "python not found: %s" % py
        d = p["device"]
        if d == "cuda":
            found = {g["index"] for g in self.gpu_fn()}
            if not found:
                return "no NVIDIA GPU found"
            if isinstance(p["gpu_id"], int) and p["gpu_id"] not in found:
                return "GPU %d not found" % p["gpu_id"]
        if d == "mps" and sys.platform != "darwin":
            return "MPS needs a Mac"
        if d == "openvino-gpu" and sys.platform.startswith("linux") and not glob.glob("/dev/dri/renderD*"):
            return "no /dev/dri render node"
        return ""

    def known(self, name):
        return name in self.profiles or name in self.chains

    def resolve(self, name):
        """Profiles to try for a requested model name, in order, skipping unavailable ones."""
        members = self.chains[name] if name in self.chains else [name]
        return [n for n in members if n in self.profiles and not self.unavailable.get(n)]

    def why_unavailable(self, name):
        members = self.chains[name] if name in self.chains else [name]
        return "; ".join("%s: %s" % (n, self.unavailable.get(n) or "ok") for n in members)

    # -- public operations
    def create(self, jid, params, input_path, duration):
        with self.lock:
            now = time.time()
            job = {
                "id": jid, "name": params["name"], "state": "queued", "stage": "Queued", "progress": 0,
                "priority": params["priority"], "created": now, "started": None, "finished": None,
                "duration_s": round(duration, 2), "input": input_path.name, "input_bytes": input_path.stat().st_size,
                "format": params["format"], "bitrate": params["bitrate"], "stems": params["stems"],
                "model": params["model"], "device": None, "backend": None, "error": None, "results": [],
                "_seq": next(self.seq),
            }
            self.jobs[jid] = job
            self._save(job)
            self.cv.notify_all()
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
            self._save(job)
            self.cv.notify_all()
            return self.view(job)

    def delete(self, jid):
        """Cancel if active/queued, remove files if finished. Returns the action taken or None."""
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

    def models(self):
        with self.lock:
            out = []
            for name, p in self.profiles.items():
                out.append({
                    "name": name, "backend": p["backend"], "model": p["model"], "device": p["device"],
                    "resource": resource_of(p), "default": name == self.default_model,
                    "available": not self.unavailable[name], "reason": self.unavailable[name],
                    "rtf": round(self.rtf(name), 3), "mem_mb": self.mem_estimate(name), "vram_mb": self.vram_estimate(name),
                    "warm_runners": sum(1 for r in self.runners if r.profile["name"] == name and r.alive()),
                })
            return out

    def status(self):
        with self.lock:
            counts = {}
            for j in self.jobs.values():
                counts[j["state"]] = counts.get(j["state"], 0) + 1
            used = {}
            for a in self.running.values():
                used[a["res"]] = used.get(a["res"], 0) + (a["threads"] if a["res"] == "cpu" else 1)
            return {"ok": True, "version": VERSION, "platform": sys.platform, "default_model": self.default_model,
                    "counts": counts, "running": len(self.running), "parallel": self.parallel_cap or "auto",
                    "cpu": {"cores": self.cores, "budget_threads": self.cpu_budget, "used_threads": used.get("cpu", 0),
                            "threads_per_job": self.cpu_job_threads},
                    "gpus": self.gpus(), "gpu_slots": self.gpu_slots, "used": used, "mem_available_mb": self.mem_fn(),
                    "reserve_mem_mb": self.reserve_mem, "models": [n for n in self.profiles if not self.unavailable[n]],
                    "chains": self.chains, "unavailable": {n: r for n, r in self.unavailable.items() if r}}

    def view(self, job):
        """Public copy with queue position and ETA filled in."""
        out = {k: v for k, v in job.items() if not k.startswith("_")}
        now = time.time()
        name = self._first_profile(job)
        if job["state"] == "queued":
            waiting = sorted((j for j in self.jobs.values() if j["state"] == "queued"), key=lambda j: (j["priority"], j["_seq"]))
            ids = [j["id"] for j in waiting]
            out["position"] = ids.index(job["id"]) + 1 if job["id"] in ids else None
            ahead = sum(j["duration_s"] * self.rtf(self._first_profile(j)) for j in waiting[:ids.index(job["id"])]) if job["id"] in ids else 0.0
            ahead += sum(self._remaining(j, now) for j in self.jobs.values() if j["state"] in ACTIVE)
            out["eta_s"] = round(ahead / max(1, len(self.running) or 1) + job["duration_s"] * self.rtf(name))
        elif job["state"] in ACTIVE:
            out["eta_s"] = round(self._remaining(job, now))
        return out

    def _first_profile(self, job):
        if job.get("model_used") in self.profiles:
            return job["model_used"]
        names = self.resolve(job["model"]) if self.known(job["model"]) else []
        return names[0] if names else next(iter(self.profiles))

    def _remaining(self, job, now):
        total = job["duration_s"] * self.rtf(self._first_profile(job))
        elapsed = now - (job["started"] or now)
        return max(1.0, total - elapsed) if job["progress"] < 95 else 1.0

    # -- scheduler
    def _candidates(self, job):
        return self.resolve(job["model"])

    def _idle_runner(self, name, threads, gpu=None):
        for r in self.runners:
            if not r.busy and r.alive() and r.profile["name"] == name and r.threads == threads and r.gpu == gpu:
                return r
        return None

    def _unload_idle(self, need_mb):
        """Kill idle runners (oldest first) to make room; returns MB expected to be freed."""
        freed = 0
        for r in sorted((r for r in self.runners if not r.busy), key=lambda r: r.last_used):
            if freed >= need_mb:
                break
            freed += r.record_peak() or self.mem_estimate(r.profile["name"])
            r.kill()
            self.runners.remove(r)
            log.info("unloaded idle runner for %s to free memory", r.profile["name"])
        return freed

    def _pick_gpu(self, p, name, running):
        """A CUDA GPU for profile p: a free slot and enough free VRAM. Returns (index, resource) or None."""
        known = {g["index"]: g for g in self.gpus()}
        wanted = [p["gpu_id"]] if p["gpu_id"] != "auto" else (sorted(known, key=lambda i: -known[i]["free_mb"]) or [0])
        need = self.vram_estimate(name)
        for i in wanted:
            res = "cuda:%d" % i
            here = [a for a in running if a["res"] == res]
            if len(here) >= self.gpu_slots:
                continue
            g = known.get(i)
            if g and need:                              # nvidia-smi counts other programs' use of the GPU too
                pending = sum(a["vram"] for a in here if a.get("loading"))
                if g["free_mb"] - pending - self.reserve_vram < need:
                    continue
            return i, res
        return None

    def _try_alloc(self, name):
        """Reserve a slot for profile `name` if CPU threads, a GPU slot with VRAM, and memory allow.
        Called with the lock held."""
        p = self.profiles[name]
        res = resource_of(p)
        running = list(self.running.values())
        if self.parallel_cap and len(running) >= self.parallel_cap:
            return None
        if p["slots"] and sum(1 for a in running if a["profile"] == name) >= p["slots"]:
            return None
        threads = self.threads_for(p)
        gpu = None
        if p["device"] == "cuda":
            picked = self._pick_gpu(p, name, running)
            if picked is None:
                return None
            gpu, res = picked
        elif res == "cpu":
            used = sum(a["threads"] for a in running if a["res"] == "cpu")
            if used and used + threads > self.cpu_budget:
                return None
        elif sum(1 for a in running if a["res"] == res) >= self.gpu_slots:
            return None
        runner = self._idle_runner(name, threads, gpu)
        need = 0 if runner else self.mem_estimate(name)
        if need:
            pending = sum(a["mem"] for a in running if a.get("loading"))
            room = self.mem_fn() - self.reserve_mem - pending
            if room < need:
                room += self._unload_idle(need - room)
            if room < need and running:
                return None                         # wait for a running job to finish; with none running, try anyway
        if runner:
            runner.busy = True
        return {"res": res, "gpu": gpu, "threads": threads, "profile": name, "mem": need, "runner": runner,
                "vram": 0 if runner else self.vram_estimate(name), "loading": not runner}

    def _pick(self):
        queued = sorted((j for j in self.jobs.values() if j["state"] == "queued"), key=lambda j: (j["priority"], j["_seq"]))
        for job in queued:                          # strict priority, but a blocked job does not stop a runnable one
            for name in self._candidates(job):
                alloc = self._try_alloc(name)
                if alloc:
                    return job, name, alloc
        return None

    def _dispatch_loop(self):
        while True:
            with self.cv:
                picked = self._pick()
                if not picked:
                    self.cv.wait(timeout=2.0)       # re-check: memory and other load change without a signal
                    continue
                job, name, alloc = picked
                job.update(state="loading", stage="Starting", progress=1, started=time.time(),
                           device=self.profiles[name]["device"], backend=self.profiles[name]["backend"])
                job["model_used"] = name
                self.running[job["id"]] = alloc
                self.cancels[job["id"]] = threading.Event()
                self._save(job)
            threading.Thread(target=self._run, args=(job, name, alloc), daemon=True, name="job-" + job["id"]).start()

    def _release(self, jid):
        with self.cv:
            self.running.pop(jid, None)
            self.cv.notify_all()

    def _run(self, job, name, alloc):
        jid = job["id"]
        cancel = self.cancels[jid]
        runner = alloc["runner"]
        try:
            self._process(job, name, alloc, cancel)
        except Cancelled:
            self._set(job, state="cancelled", stage="Cancelled", finished=time.time())
            shutil.rmtree(self.job_dir(jid) / "work", ignore_errors=True)
        except Exception as exc:                     # noqa: BLE001 - report any failure on the job
            log.exception("job %s failed", jid)
            self._set(job, state="failed", stage="Failed", error=str(exc)[:800], finished=time.time())
        finally:
            runner = alloc["runner"] or runner
            with self.cv:
                if runner is not None and not alloc.get("released"):
                    if not runner.alive():
                        if runner in self.runners:
                            self.runners.remove(runner)
                    else:
                        runner.busy, runner.last_used = False, time.time()
            self._release(jid)
            self.cancels.pop(jid, None)

    def _set(self, job, **kw):
        with self.lock:
            job.update(kw)
            self._save(job)

    def _process(self, job, name, alloc, cancel):
        p = self.profiles[name]
        d = self.job_dir(job["id"])
        inp, work = d / job["input"], d / "work"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir()
        self._set(job, stage="Loading model %s" % name)
        runner = alloc["runner"]
        if runner is None:
            runner = RunnerProc(p, alloc["threads"], self.model_dir, self.dir, gpu=alloc["gpu"], low_priority=self.low_priority)
            alloc["runner"] = runner
            with self.lock:
                self.runners.append(runner)
        if not runner.ready:
            runner.wait_ready(cancel)
        with self.lock:
            alloc["loading"] = False

        self._set(job, state="separating", stage="Separating vocals (%s)" % name, progress=5)
        t0 = time.time()
        done = threading.Event()

        def report(frac):
            self._set(job, progress=max(job["progress"], round(5 + 80 * min(1.0, max(0.0, frac)))))

        if p["backend"] == "audio-separator":
            def tick():
                while not done.wait(1.0):
                    est = max(1.0, job["duration_s"] * self.rtf(name))
                    report(min(0.97, (time.time() - t0) / est))
            threading.Thread(target=tick, daemon=True).start()
        try:
            self._set(job, stage="Reading audio")
            inp = audio_input(inp, work)
            self._set(job, stage="Separating vocals (%s)" % name)
            stems = runner.separate(inp, work, report, cancel)
        finally:
            done.set()
        took = time.time() - t0
        with self.lock:
            self.stats["rtf"][name] = round(0.7 * self.rtf(name) + 0.3 * (took / job["duration_s"]), 4)
            peak = runner.record_peak()
            if peak:
                self.stats["peak_mb"][name] = max(peak, int(self.stats["peak_mb"].get(name, 0) * 0.95))
            self._save_stats()
        runner.busy, runner.last_used = False, time.time()
        alloc["released"] = True                    # _run must not touch the runner again: a queued job may own it by now
        self._release(job["id"])                    # the CPU/GPU is free now; encoding is cheap

        self._set(job, state="encoding", stage="Encoding", progress=85)
        wanted = [s for s in STEM_NAMES if s in job["stems"] and s in stems]
        for n, stem in enumerate(wanted):
            self._encode(job, stems[stem], d / ("%s.%s" % (stem, job["format"])), cancel, n, len(wanted))
        shutil.rmtree(work, ignore_errors=True)
        try:
            (d / job["input"]).unlink(missing_ok=True)       # the LXC owns the original
        except OSError:
            pass                                             # Windows: a runner may still hold the file; the janitor removes it later
        self._set(job, state="done", stage="Done", progress=100, results=wanted, finished=time.time())
        log.info("job %s done by %s in %.1fs (audio %.1fs, peak %s MB)", job["id"], name, took, job["duration_s"], peak)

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
        last_expire = 0.0
        while True:
            time.sleep(15)
            with self.lock:
                for r in [r for r in self.runners if not r.busy and (not r.alive() or time.time() - r.last_used > self.idle_unload)]:
                    r.kill()
                    self.runners.remove(r)
                    log.info("unloaded idle runner for %s", r.profile["name"])
                if time.time() - last_expire > 600:
                    last_expire = time.time()
                    cutoff = time.time() - self.retain
                    for jid, job in list(self.jobs.items()):
                        if job["state"] in FINISHED and (job["finished"] or 0) < cutoff:
                            del self.jobs[jid]
                            shutil.rmtree(self.job_dir(jid), ignore_errors=True)
                            log.info("expired job %s", jid)

    def shutdown(self):
        with self.lock:
            for r in self.runners:
                r.kill()
            self.runners.clear()


# ---------------------------------------------------------------------- HTTP

STATUS_PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Maidong split worker</title>
<style>body{font:14px system-ui;margin:20px;background:#111;color:#eee}table{border-collapse:collapse;width:100%}
td,th{padding:6px 10px;border-bottom:1px solid #333;text-align:left}.bar{background:#333;width:140px;height:10px;border-radius:5px}
.bar i{display:block;height:10px;border-radius:5px;background:#2f81f7}.failed{color:#f85149}.done{color:#3fb950}#h{color:#999;margin-bottom:10px}</style>
<h2>Maidong split worker</h2><div id=h></div><table><thead><tr><th>Song<th>State<th>Progress<th>ETA<th>Model<th>Info</thead><tbody id=t></tbody></table>
<script>
const tok=new URLSearchParams(location.search).get('token');
const hdr=tok?{Authorization:'Bearer '+tok}:{};
function cell(tr,text,cls){const td=tr.insertCell();td.textContent=text;if(cls)td.className=cls;return td}
async function tick(){
 try{
  const h=await (await fetch('health')).json();
  document.getElementById('h').textContent='v'+h.version+' | running '+h.running+' | cpu '+h.cpu.used_threads+'/'+h.cpu.budget_threads+' threads | free mem '+h.mem_available_mb+' MB | models: '+h.models.join(', ');
  const r=await fetch('jobs',{headers:hdr});const jobs=(await r.json()).jobs;
  const t=document.getElementById('t');t.replaceChildren();
  for(const j of jobs){const tr=t.insertRow();cell(tr,j.name||j.id);cell(tr,j.stage+(j.position?' (#'+j.position+')':''),j.state);
   const td=tr.insertCell();const b=document.createElement('div');b.className='bar';const i=document.createElement('i');
   i.style.width=j.progress+'%';b.appendChild(i);td.appendChild(b);
   cell(tr,j.eta_s!=null?j.eta_s+'s':'');cell(tr,(j.model_used||j.model||'')+(j.device?' / '+j.device:''));cell(tr,j.error||(j.duration_s+'s audio'));}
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
            if path == "/models":
                return self.send_json(200, {"ok": True, "default": manager.default_model, "models": manager.models(),
                                            "chains": manager.chains})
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
            model = q.get("model", [manager.default_model])[0]
            try:
                priority = int(q.get("priority", ["10"])[0])
            except ValueError:
                return self.fail(400, "priority must be an integer")
            if not manager.known(model):
                return self.fail(400, "unknown model %r (see GET /models)" % model)
            if not manager.resolve(model):
                return self.fail(409, "model %r is unavailable here (%s)" % (model, manager.why_unavailable(model)))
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
                      "stems": stems, "priority": priority, "model": model}
            job = manager.create(jid, params, final, duration)
            self.send_json(202, {"ok": True, "job": job})

    return Handler


# ---------------------------------------------------------------------- main

def load_settings(argv=None):
    """Settings: command line > WORKER_* environment > --config file > defaults."""
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", default=os.environ.get("WORKER_CONFIG", ""), help="JSON file with settings and model profiles")
    ap.add_argument("--host")
    ap.add_argument("--port", type=int)
    ap.add_argument("--data-dir")
    ap.add_argument("--model-dir", help="where models are downloaded (default <data-dir>/models)")
    ap.add_argument("--token", help="require this bearer token (recommended)")
    ap.add_argument("--max-upload-mb", type=int)
    ap.add_argument("--retain-hours", type=float, help="keep finished jobs this long")
    ap.add_argument("--parallel", help="max concurrent jobs: a number, or auto (CPU threads, GPU slots and memory decide)")
    ap.add_argument("--cpu-threads", type=int, help="CPU thread budget for all jobs (0 = all cores)")
    ap.add_argument("--reserve-cores", type=int, help="cores to leave free for other software")
    ap.add_argument("--reserve-mem-mb", type=int, help="memory to keep free (default 768)")
    ap.add_argument("--idle-unload-s", type=int, help="unload an idle model after this long (default 300)")
    ap.add_argument("--reserve-vram-mb", type=int, help="GPU memory to keep free for other programs (default 512)")
    ap.add_argument("--low-priority", action="store_true", default=None, help="run the model processes at low CPU priority")
    # single-profile shortcut, used when the config defines no models
    ap.add_argument("--backend", choices=BACKENDS)
    ap.add_argument("--model", help="model file or name for the single default profile")
    ap.add_argument("--device", choices=("auto",) + DEVICES)
    ap.add_argument("--threads", type=int, help="threads per job for the single default profile")
    ap.add_argument("--fake-delay", type=float, default=0.0, help="fake backend: simulated separation seconds")
    ap.add_argument("--runner", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.runner:
        return args, None

    cfg = json.loads(Path(args.config).read_text(encoding="utf-8")) if args.config else {}

    def pick(cli, env, key, default, cast=lambda v: v):
        if cli is not None:
            return cast(cli)
        if os.environ.get(env):
            return cast(os.environ[env])
        return cast(cfg[key]) if key in cfg else default

    data_dir = pick(args.data_dir, "WORKER_DATA", "data_dir", "data")
    settings = {
        "host": pick(args.host, "WORKER_HOST", "host", "0.0.0.0"),
        "port": pick(args.port, "WORKER_PORT", "port", 8780, int),
        "token": pick(args.token, "WORKER_TOKEN", "token", ""),
        "data_dir": data_dir,
        "model_dir": pick(args.model_dir, "WORKER_MODEL_DIR", "model_dir", str(Path(data_dir) / "models")),
        "max_upload_mb": pick(args.max_upload_mb, "WORKER_MAX_UPLOAD_MB", "max_upload_mb", 500, int),
        "retain_hours": pick(args.retain_hours, "WORKER_RETAIN_HOURS", "retain_hours", 24.0, float),
        "parallel": pick(args.parallel, "WORKER_PARALLEL", "parallel", "auto", lambda v: v if v == "auto" else int(v)),
        "cpu_threads": pick(args.cpu_threads, "WORKER_CPU_THREADS", "cpu_threads", 0, int),
        "reserve_cores": pick(args.reserve_cores, "WORKER_RESERVE_CORES", "reserve_cores", 0, int),
        "reserve_mem_mb": pick(args.reserve_mem_mb, "WORKER_RESERVE_MEM_MB", "reserve_mem_mb", 768, int),
        "idle_unload_s": pick(args.idle_unload_s, "WORKER_IDLE_UNLOAD_S", "idle_unload_s", 300, int),
        "reserve_vram_mb": pick(args.reserve_vram_mb, "WORKER_RESERVE_VRAM_MB", "reserve_vram_mb", 512, int),
        "low_priority": bool(args.low_priority or os.environ.get("WORKER_LOW_PRIORITY") in ("1", "true") or cfg.get("low_priority", False)),
        "chains": cfg.get("chains", {}),
        "gpu_slots": cfg.get("gpu_slots", 1),
        "cpu_job_threads": cfg.get("cpu_job_threads", 0),
        "default_model": cfg.get("default_model", ""),
        "auto_order": cfg.get("auto_order", []),
        "models": cfg.get("models", {}),
    }
    if not settings["models"]:                       # legacy flags / environment: one profile called "default"
        backend = pick(args.backend, "WORKER_BACKEND", "backend", "audio-separator")
        device = resolve_device(pick(args.device, "WORKER_DEVICE", "device", "auto"))
        settings["models"] = {"default": {
            "backend": backend, "device": device, "model": pick(args.model, "WORKER_MODEL", "model", ""),
            "threads": pick(args.threads, "WORKER_THREADS", "threads", 0, int), "delay": args.fake_delay}}
    return args, settings


def main(argv=None):
    args, settings = load_settings(argv)
    if args.runner:
        sys.exit(runner_main())
    utf8_streams()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            sys.exit("%s not found on PATH" % tool)
    manager = Manager(settings)
    server = ThreadingHTTPServer((settings["host"], settings["port"]), make_handler(manager, settings["token"], settings["max_upload_mb"] << 20))
    server.daemon_threads = True
    st = manager.status()
    log.info("worker %s on %s:%d models=%s default=%s parallel=%s cpu_budget=%d threads/job=%d mem_free=%dMB auth=%s",
             VERSION, settings["host"], settings["port"], ",".join("%s(%s)" % (n, p["device"]) for n, p in manager.profiles.items()),
             manager.default_model, st["parallel"], manager.cpu_budget, manager.cpu_job_threads, st["mem_available_mb"],
             "token" if settings["token"] else "NONE")
    for g in st["gpus"]:
        log.info("gpu %d: %s, %d MB free of %d MB", g["index"], g["name"], g["free_mb"], g["total_mb"])
    for name, reason in st["unavailable"].items():
        log.warning("model %s is unavailable on this machine: %s", name, reason)
    if not settings["token"] and settings["host"] not in ("127.0.0.1", "localhost"):
        log.warning("no token set and listening on %s: anyone on the network can queue jobs", settings["host"])
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        manager.shutdown()


if __name__ == "__main__":
    main()
