"""Workers: the machines that split the vocals. A Worker is the HTTP client for one ondemand/worker (reachable under
one or more addresses). The WorkerPool holds several and places each job on the one that will finish it soonest,
falling back to the next when one refuses or is down."""
import http.client
import json
import logging
import threading
import time
import urllib.parse

log = logging.getLogger("service.workers")
DEFAULT_DURATION_S = 240.0


class WorkerError(Exception):
    pass


class Worker:
    """HTTP client for ondemand/worker. `urls` are tried in order (IP, hostname, Tailscale); the first that
    answers /health is used and remembered for a while."""

    def __init__(self, urls, token="", timeout=15.0, name="worker"):
        self.name = name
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
        start = body.tell() if hasattr(body, "seek") and hasattr(body, "tell") else None
        for attempt in (0, 1):
            base = self.resolve(force=bool(attempt))
            try:
                if start is not None:
                    body.seek(start)                # the retry must send the upload from its first byte
                c = self._conn(base)
                c.request(method, path, body=body, headers=self._headers(headers))
                r = c.getresponse()
                if stream_to is not None and r.status == 200:
                    want, got = r.getheader("Content-Length"), 0
                    with open(stream_to, "wb") as f:
                        while True:
                            block = r.read(1 << 20)
                            if not block:
                                break
                            got += len(block)
                            f.write(block)
                    c.close()
                    if want is not None and want.isdigit() and got != int(want):
                        raise OSError("download cut: got %d of %s bytes" % (got, want))     # read() reports a cut connection as a clean end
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


class WorkerPool:
    def __init__(self, workers):
        self.workers = list(workers)
        self.models_cache = {}
        self.lock = threading.Lock()

    def _models(self, w):
        with self.lock:
            hit = self.models_cache.get(w.name)
        if hit and time.time() - hit[0] < 60:
            return hit[1]
        try:
            data = w.request("GET", "/models")[1]
            models = data.get("models", [])
        except WorkerError:
            models = []
        with self.lock:
            self.models_cache[w.name] = (time.time(), models)
        return models

    def rtf(self, w, model=""):
        """Measured real-time factor (seconds of work per second of audio) of the model the worker would use."""
        models = [m for m in self._models(w) if m.get("available", True)]
        pick = next((m for m in models if m["name"] == model), None) or next((m for m in models if m.get("default")), None) or (models[0] if models else None)
        return float(pick["rtf"]) if pick else 2.0

    def estimate(self, w, duration_s, model=""):
        """Seconds until a job of `duration_s` would be finished on `w`: the work queued or running ahead of it, spread over
        the jobs the worker runs at once, plus the job itself. None when the worker is down."""
        h = w.health()
        if not h.get("ok"):
            return None
        counts = h.get("counts", {})
        running = h.get("running", 0) or 0
        ahead = counts.get("queued", 0) + running
        par = max(1, running)
        one = (duration_s or DEFAULT_DURATION_S) * self.rtf(w, model)
        return (ahead * one) / par + one

    def ranked(self, duration_s, model=""):
        """Workers that answer, soonest finish first, with the estimate: [(seconds, worker)]."""
        out, threads = [], []

        def one(w):
            est = self.estimate(w, duration_s, model)
            if est is not None:
                out.append((est, w))
        for w in self.workers:
            t = threading.Thread(target=one, args=(w,), daemon=True)
            t.start()
            threads.append(t)
        for t in threads:
            t.join(10)
        return sorted(out, key=lambda x: x[0])

    def status(self):
        res = []
        for w in self.workers:
            h = w.health()
            res.append(dict(name=w.name, urls=w.urls, ok=bool(h.get("ok")), error=h.get("error", ""), running=h.get("running"),
                            counts=h.get("counts", {}), default_model=h.get("default_model"), models=h.get("models", [])))
        return res


class PriorityGate:
    """Counting semaphore that lets the lowest priority number in first (real requests before prefetches)."""

    def __init__(self, n):
        self.free, self.cond, self.waiting = n, threading.Condition(), []
        self.seq = 0

    def acquire(self, priority=5):
        with self.cond:
            self.seq += 1
            me = (priority, self.seq)
            self.waiting.append(me)
            while self.free <= 0 or min(self.waiting) != me:
                self.cond.wait()
            self.waiting.remove(me)
            self.free -= 1

    def release(self):
        with self.cond:
            self.free += 1
            self.cond.notify_all()
