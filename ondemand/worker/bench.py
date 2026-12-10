#!/usr/bin/env python3
"""Benchmark the model profiles of a worker config: speed, memory and quality, then
recommend scheduler settings (written to tuning.json, which the worker reads).

    python3 bench.py --config worker.json --input clip.wav --reference clip_ref_inst.wav
    python3 bench.py --config worker.json --input clip.wav --profiles mdx-hq3-ort,demucs-cpu --parallel 1,2,4

For every profile: model load time, a cold and a warm run (a persistent runner pays
the cold cost once), the realtime factor (seconds of work per second of audio; below 1
is faster than playback), peak memory, and - with --reference, the official
instrumental of the same song - SI-SDR quality. CPU profiles are then run k at a time
(threads = cores / k) to find the best parallelism. Use a 30 to 60 second clip.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import worker

HERE = Path(__file__).resolve().parent


def timed_run(runner, clip, outdir):
    cancel = threading.Event()
    t0 = time.time()
    stems = runner.separate(clip, outdir, lambda frac: None, cancel)
    return time.time() - t0, stems


def score(metric_python, estimate, reference):
    out = subprocess.run([metric_python, str(HERE / "sdr.py"), str(estimate), str(reference)], capture_output=True, text=True)
    try:
        return json.loads(out.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": (out.stderr or out.stdout)[-300:]}


def gpu_index(p):
    if p["device"] != "cuda":
        return None
    return p["gpu_id"] if isinstance(p["gpu_id"], int) else 0


class VramSampler(threading.Thread):
    """Samples nvidia-smi while a GPU profile runs; peak = most memory used beyond the starting level."""

    def __init__(self, index):
        super().__init__(daemon=True)
        self.index, self.stop, self.base, self.peak = index, threading.Event(), None, 0

    def run(self):
        while not self.stop.is_set():
            for g in worker.gpu_list():
                if g["index"] == self.index:
                    used = g["total_mb"] - g["free_mb"]
                    self.base = used if self.base is None else self.base
                    self.peak = max(self.peak, used - self.base)
            self.stop.wait(0.5)


def bench_solo(name, p, args, duration, work, model_dir):
    threads = args.threads or worker.cpu_count()
    cancel = threading.Event()
    t0 = time.time()
    gpu = gpu_index(p)
    sampler = VramSampler(gpu) if gpu is not None else None
    if sampler:
        sampler.start()
    runner = worker.RunnerProc(p, threads, model_dir, work, gpu=gpu)
    try:
        runner.wait_ready(cancel)
        load_s = time.time() - t0
        cold_s, _ = timed_run(runner, args.input, work / (name + "-cold"))
        warm_s, stems = timed_run(runner, args.input, work / (name + "-warm"))
        res = {"threads": threads, "load_s": round(load_s, 1), "cold_s": round(cold_s, 1), "warm_s": round(warm_s, 1),
               "rtf": round(warm_s / duration, 3), "peak_mb": runner.record_peak()}
        if sampler:
            sampler.stop.set()
            res["peak_vram_mb"] = sampler.peak
        if args.reference:
            res["quality"] = score(args.metric_python, stems["instrumental"], args.reference)
        return res
    finally:
        if sampler:
            sampler.stop.set()
        runner.kill()


def bench_parallel(name, p, k, args, duration, work, model_dir, cores):
    threads = max(1, cores // k)
    runners = [worker.RunnerProc(p, threads, model_dir, work) for _ in range(k)]
    try:
        for r in runners:
            r.wait_ready(threading.Event())

        def pass_(tag):
            times = [0.0] * k

            def go(i):
                times[i], _ = timed_run(runners[i], args.input, work / ("%s-k%d-%s-%d" % (name, k, tag, i)))
            ts = [threading.Thread(target=go, args=(i,)) for i in range(k)]
            t0 = time.time()
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            return time.time() - t0
        pass_("warmup")
        wall = pass_("timed")
        peaks = [r.record_peak() for r in runners]
        return {"k": k, "threads": threads, "wall_s": round(wall, 1), "rtf_per_job": round(wall / duration, 3),
                "throughput_x": round(k * duration / wall, 3), "peak_mb_each": max(peaks), "peak_mb_total": sum(peaks)}
    finally:
        for r in runners:
            r.kill()


def table(rows, header):
    widths = [max(len(str(r[i])) for r in [header] + rows) for i in range(len(header))]
    line = lambda r: "| " + " | ".join(str(c).ljust(w) for c, w in zip(r, widths)) + " |"
    return "\n".join([line(header), "|" + "|".join("-" * (w + 2) for w in widths) + "|"] + [line(r) for r in rows])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True, help="worker JSON config with a models section")
    ap.add_argument("--input", required=True, type=Path, help="audio clip to separate (30-60 s)")
    ap.add_argument("--reference", type=Path, help="the official instrumental of the same clip, for quality scoring")
    ap.add_argument("--metric-python", default=sys.executable, help="python with numpy, for sdr.py")
    ap.add_argument("--profiles", default="", help="comma list; default all")
    ap.add_argument("--parallel", default="2,4", help="CPU profiles are also run k jobs at a time for these k (0 = skip)")
    ap.add_argument("--parallel-max-rtf", type=float, default=4.0, help="skip the parallel runs for profiles slower than this")
    ap.add_argument("--threads", type=int, default=0, help="threads for the solo run (0 = all cores)")
    ap.add_argument("--tune-for", default="", help="profile whose best parallelism becomes the recommendation (default: first)")
    ap.add_argument("--work-dir", type=Path, default=Path("bench-work"))
    ap.add_argument("--out", type=Path, default=Path("bench-results.json"))
    ap.add_argument("--tuning-out", type=Path, help="write recommended tuning.json here (the worker's data dir)")
    args = ap.parse_args()

    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    profiles = {n: worker.normalize_profile(n, raw) for n, raw in cfg["models"].items()}
    names = [n for n in (args.profiles.split(",") if args.profiles else profiles) if n]
    for n in names:
        if n not in profiles:
            sys.exit("unknown profile %s" % n)
    gpus = {g["index"] for g in worker.gpu_list()}
    skipped = [n for n in names if profiles[n]["device"] == "cuda" and not gpus]
    if skipped:
        print("skipping (no NVIDIA GPU here):", ", ".join(skipped))
        names = [n for n in names if n not in skipped]
    model_dir = Path(cfg.get("model_dir") or args.work_dir / "models")
    model_dir.mkdir(parents=True, exist_ok=True)
    args.work_dir.mkdir(parents=True, exist_ok=True)
    args.input = args.input.resolve()
    duration = worker.probe_duration(args.input)
    cores = worker.cpu_count()
    ks = [int(k) for k in args.parallel.split(",") if k.strip() and int(k) > 1 and int(k) <= cores]
    print("clip %.1fs, %d cores, %d MB free, profiles: %s" % (duration, cores, worker.mem_available_mb(), ", ".join(names)), flush=True)

    results = {"clip_s": round(duration, 1), "cores": cores, "mem_available_mb": worker.mem_available_mb(), "profiles": {}}
    for name in names:
        p = profiles[name]
        entry = {"device": p["device"], "backend": p["backend"], "model": p["model"], "resource": worker.resource_of(p)}
        results["profiles"][name] = entry
        print("\n== %s (%s, %s)" % (name, p["model"], p["device"]), flush=True)
        try:
            entry["solo"] = bench_solo(name, p, args, duration, args.work_dir, model_dir)
            print("   solo:", json.dumps(entry["solo"]), flush=True)
        except Exception as exc:                          # noqa: BLE001 - keep going with the other profiles
            entry["error"] = str(exc)[-400:]
            print("   FAILED:", entry["error"], flush=True)
            continue
        if worker.resource_of(p) == "cpu" and entry["solo"]["rtf"] <= args.parallel_max_rtf:
            entry["parallel"] = []
            for k in ks:
                need = k * entry["solo"]["peak_mb"] * 1.1
                free = worker.mem_available_mb() - 512
                if need > free:
                    print("   k=%d skipped: needs ~%d MB, %d MB free" % (k, need, free), flush=True)
                    continue
                try:
                    entry["parallel"].append(bench_parallel(name, p, k, args, duration, args.work_dir, model_dir, cores))
                    print("   parallel:", json.dumps(entry["parallel"][-1]), flush=True)
                except Exception as exc:                  # noqa: BLE001
                    print("   k=%d FAILED: %s" % (k, str(exc)[-300:]), flush=True)
        args.out.write_text(json.dumps(results, indent=2))

    # ---- report
    rows = []
    for name, e in results["profiles"].items():
        s = e.get("solo")
        if not s:
            rows.append([name, e["device"], "FAILED", "", "", "", "", "", ""])
            continue
        q = s.get("quality", {})
        rows.append([name, e["device"], s["load_s"], s["cold_s"], s["warm_s"], s["rtf"], s["peak_mb"], s.get("peak_vram_mb", ""), q.get("si_sdr_db", "")])
    print("\n" + table(rows, ["profile", "device", "load s", "cold s", "warm s", "rtf (solo)", "peak MB", "VRAM MB", "SI-SDR dB"]))
    prow = []
    for name, e in results["profiles"].items():
        for r in e.get("parallel", []):
            prow.append([name, r["k"], r["threads"], r["wall_s"], r["rtf_per_job"], r["throughput_x"], r["peak_mb_total"]])
        if e.get("solo") and e.get("parallel") is not None:
            s = e["solo"]
            prow.append([name, 1, s["threads"], s["warm_s"], s["rtf"], round(1 / s["rtf"], 3), s["peak_mb"]])
    if prow:
        print("\n" + table(sorted(prow, key=lambda r: (r[0], r[1])), ["profile", "jobs at once", "threads each", "wall s", "rtf per job", "throughput x", "total MB"]))

    # ---- recommendation for the scheduler
    tune_name = args.tune_for or next((n for n in names if results["profiles"][n].get("solo")), "")
    tuning = {"profiles": {}}
    for name, e in results["profiles"].items():
        if e.get("solo"):
            tuning["profiles"][name] = {"rtf": e["solo"]["rtf"], "mem_mb": e["solo"]["peak_mb"]}
            if e["solo"].get("peak_vram_mb"):
                tuning["profiles"][name]["vram_mb"] = e["solo"]["peak_vram_mb"]
    best = None
    e = results["profiles"].get(tune_name, {})
    if e.get("solo"):
        options = [{"k": 1, "threads": e["solo"]["threads"], "throughput_x": 1 / e["solo"]["rtf"], "rtf": e["solo"]["rtf"]}]
        options += [{"k": r["k"], "threads": r["threads"], "throughput_x": r["throughput_x"], "rtf": r["rtf_per_job"]} for r in e.get("parallel", [])]
        best = max(options, key=lambda o: (round(o["throughput_x"], 2), -o["k"]))
        tuning["threads"] = best["threads"]
        tuning["profiles"][tune_name]["rtf"] = round(best["rtf"], 3)
        print("\nbest CPU parallelism for %s: %d job(s) x %d threads (%.2fx realtime throughput)" % (tune_name, best["k"], best["threads"], best["throughput_x"]))
    results["recommendation"] = {"tuned_for": tune_name, "best": best, "tuning": tuning}
    args.out.write_text(json.dumps(results, indent=2))
    if args.tuning_out:
        args.tuning_out.parent.mkdir(parents=True, exist_ok=True)
        args.tuning_out.write_text(json.dumps(tuning, indent=2))
        print("wrote", args.tuning_out)
    print("results:", args.out)


if __name__ == "__main__":
    main()
