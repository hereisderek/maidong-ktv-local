#!/usr/bin/env python3
"""Score a separated instrumental against a reference recording (SI-SDR, dB; higher is better).

    python sdr.py estimate.wav reference.wav

Needs numpy and ffmpeg. The two files are aligned by cross-correlation first (the lag is
reported), so a reference with a slightly different start still gives a fair score.
Prints one JSON line: {"si_sdr_db": ..., "lag_ms": ...}.
"""
import json
import subprocess
import sys

import numpy as np

RATE = 22050


def load(path):
    raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", path, "-f", "f32le", "-ac", "1", "-ar", str(RATE), "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.float32).astype(np.float64)


def lag_of(est, ref, seconds=20, max_lag_s=1.0):
    """Samples by which `est` is delayed relative to `ref`."""
    n = min(len(est), len(ref), seconds * RATE)
    size = 1 << (2 * n - 1).bit_length()
    corr = np.fft.irfft(np.fft.rfft(est[:n], size) * np.conj(np.fft.rfft(ref[:n], size)), size)
    max_lag = int(max_lag_s * RATE)
    window = np.concatenate([corr[-max_lag:], corr[:max_lag + 1]])      # lags -max..+max
    return int(np.argmax(window)) - max_lag


def si_sdr(est, ref):
    ref = ref - ref.mean()
    est = est - est.mean()
    target = (est @ ref) / (ref @ ref + 1e-12) * ref
    noise = est - target
    return 10 * np.log10((target @ target + 1e-12) / (noise @ noise + 1e-12))


def main():
    est, ref = load(sys.argv[1]), load(sys.argv[2])
    lag = lag_of(est, ref)
    if lag > 0:
        est = est[lag:]
    elif lag < 0:
        ref = ref[-lag:]
    n = min(len(est), len(ref))
    print(json.dumps({"si_sdr_db": round(float(si_sdr(est[:n], ref[:n])), 2), "lag_ms": round(lag * 1000 / RATE, 1)}))


if __name__ == "__main__":
    main()
