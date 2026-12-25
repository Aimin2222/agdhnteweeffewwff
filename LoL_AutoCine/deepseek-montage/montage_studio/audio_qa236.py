"""fix236: finished-mix audio QA (crackle / double / drift /
shot-boundary step), measurement only.

Aimin verdict on the previous build: game audio crackles
and sounds wrong.  Numbers alone never prove it sounds
right: every report carries ear_check_required=True and a
status that says so, threshold breaches become named
warnings, and the caller records them as degraded.  No
metric here changes levels; the LUFS remix loop only uses
the crackle warnings to STOP raising level (safe side).

Proxy indicators (each is a proxy, not proof):
- crackle/clipping: sample clip rate, near-full-scale
  rate, true peak (ebur128 when decoding a file),
  short-time (10ms) peak concentration pinned at the
  0.841 limiter ceiling, and large sample-to-sample
  deltas (discontinuities) per second.
- doubled audio: autocorrelation peak of the 10ms onset
  envelope at 40-250ms lag (a delayed copy repeats the
  onset pattern; music periodicity can also raise it, so
  it is named a suspicion, never a verdict).
- drift: envelope cross-correlation lag against a
  reference track (e.g. the assembled game track).  With
  no reference, drift is reported unmeasured -- a finished
  mix alone cannot prove sync.
- shot-boundary step: RMS ratio and waveform step across
  each supplied boundary time.

CLI:
  python -m montage_studio.audio_qa236 OUT.mp4 \
      [--boundaries 3.20,6.85] [--reference game.wav] \
      [--json-out qa.json]
Exit 0 = no threshold exceeded (ear check still
required), 2 = named warnings present, 1 = unreadable.
"""
from __future__ import annotations

import argparse
import array
import json
import math
import os
import re
import shutil
import subprocess
import sys

# Thresholds.  Basis: final limiter ceiling is 0.841
# (-1.5dBFS); AAC overshoot budget to -1.0dBTP.  Samples
# pinned at/above 0.83 in many 10ms windows mean the
# limiter is working continuously (squash), not catching
# occasional peaks.  A 0.5 sample delta at 48kHz is a
# discontinuity no band-limited game/BGM signal makes
# except a cut/crackle.  Envelope autocorr >=0.35 at
# 40-250ms is the doubled-audio suspicion line (synthetic
# calibration in test_fix236_audio_crackle.py).
THRESHOLDS236 = {
    "clip_pct_max": 0.001,
    "near_full_scale_pct_max": 0.01,
    "true_peak_dbtp_max": -1.0,
    "ceiling_pinned_window_pct_max": 2.0,
    "large_delta_per_s_max": 2.0,
    "double_envelope_autocorr_max": 0.35,
    "drift_abs_ms_max": 40.0,
    "boundary_step_max": 0.35,
    "boundary_rms_ratio_db_max": 18.0,
}
CRACKLE_WARNING_NAMES236 = (
    "audio_clip_rate_high",
    "audio_near_full_scale_high",
    "audio_true_peak_high",
    "audio_ceiling_pinned_windows_high",
    "audio_large_delta_rate_high",
)


def _db(x):
    return round(20.0 * math.log10(x), 2) if x > 0 else None


def _mono(samples, channels):
    ch = max(1, int(channels or 1))
    if ch == 1:
        return list(samples)
    n = len(samples) // ch
    return [sum(samples[i * ch:(i + 1) * ch]) / ch
            for i in range(n)]


def _envelope(mono, rate, win_s=0.010):
    """10ms RMS envelope + positive-difference onsets."""
    win = max(1, int(round(rate * win_s)))
    env = []
    for i in range(0, len(mono) - win + 1, win):
        seg = mono[i:i + win]
        env.append(math.sqrt(
            sum(v * v for v in seg) / len(seg)))
    onset = [0.0]
    for i in range(1, len(env)):
        onset.append(max(0.0, env[i] - env[i - 1]))
    return env, onset


def _autocorr_peak(series, min_lag, max_lag):
    """Best normalized autocorrelation in a lag range."""
    n = len(series)
    if n < max_lag + 10:
        return None, None
    mean = sum(series) / n
    x = [v - mean for v in series]
    denom = sum(v * v for v in x)
    if denom <= 0:
        return None, None
    best_lag, best = None, -2.0
    for lag in range(max(1, min_lag),
                     min(max_lag, n - 10) + 1):
        num = sum(x[i] * x[i + lag]
                  for i in range(n - lag))
        val = num / denom
        if val > best:
            best, best_lag = val, lag
    return best_lag, best


def estimate_lag_s(reference, test, rate, channels=1,
                   max_lag_s=0.5):
    """fix236 pure: envelope cross-correlation lag of test
    vs reference (positive = test late).  None when either
    side is silent/too short.  10ms resolution."""
    rate = int(rate or 0)
    if rate <= 0 or not reference or not test:
        return None
    ref_env, _ = _envelope(_mono(reference, channels), rate)
    tst_env, _ = _envelope(_mono(test, channels), rate)
    n = min(len(ref_env), len(tst_env))
    if n < 50:
        return None
    ref_env, tst_env = ref_env[:n], tst_env[:n]
    rm = sum(ref_env) / n
    tm = sum(tst_env) / n
    r = [v - rm for v in ref_env]
    t = [v - tm for v in tst_env]
    denom = math.sqrt(sum(v * v for v in r)
                      * sum(v * v for v in t))
    if denom <= 0:
        return None
    max_lag = max(1, int(round(max_lag_s / 0.010)))
    best_lag, best = 0, -2.0
    for lag in range(-max_lag, max_lag + 1):
        if lag >= 0:
            num = sum(r[i] * t[i + lag]
                      for i in range(n - lag))
        else:
            num = sum(r[i - lag] * t[i]
                      for i in range(n + lag))
        val = num / denom
        if val > best:
            best, best_lag = val, lag
    return {"lag_ms": round(best_lag * 10.0, 1),
            "correlation": round(best, 4),
            "resolution_ms": 10.0}


def boundary_step_metrics(mono, rate, boundaries_s):
    """fix236 pure: per-boundary RMS ratio + waveform step."""
    out = []
    half = max(1, int(round(rate * 0.050)))
    for b in boundaries_s or []:
        try:
            t = float(b)
        except (TypeError, ValueError):
            continue
        c = int(round(t * rate))
        if c < 1 or c >= len(mono):
            out.append({"boundary_s": round(t, 3),
                        "measurable": False})
            continue
        before = mono[max(0, c - half):c]
        after = mono[c:c + half]
        def _rms(seg):
            return math.sqrt(sum(v * v for v in seg)
                             / len(seg)) if seg else 0.0
        rb, ra = _rms(before), _rms(after)
        ratio = None
        if rb > 1e-6 and ra > 1e-6:
            ratio = round(abs(20.0 * math.log10(ra / rb)), 2)
        step = abs(mono[c] - mono[c - 1])
        local = max(rb, ra, 1e-9)
        out.append({
            "boundary_s": round(t, 3), "measurable": True,
            "rms_before_dbfs": _db(rb),
            "rms_after_dbfs": _db(ra),
            "rms_ratio_db": ratio,
            "step": round(step, 4),
            "step_over_local_rms": round(step / local, 3),
        })
    return out


def analyze_samples(samples, rate, channels=1,
                    boundaries_s=(), true_peak_dbtp=None,
                    reference_samples=None,
                    thresholds=None):
    """fix236 pure: full QA report dict for decoded samples
    (float, nominal +-1.0).  Never returns a clean verdict:
    ear_check_required is always True."""
    th = dict(THRESHOLDS236)
    if isinstance(thresholds, dict):
        th.update(thresholds)
    rate = int(rate or 0)
    ch = max(1, int(channels or 1))
    data = samples if samples is not None else []
    frames = len(data) // ch
    warnings = []

    def _warn(name, value, limit, detail):
        warnings.append({"name": name, "value": value,
                         "threshold": limit,
                         "detail": detail})

    if rate <= 0 or frames < rate // 10:
        return {"measurable": False,
                "ear_check_required": True,
                "status": "unmeasured_ear_check_required",
                "warnings": [{"name": "audio_qa_unmeasured",
                              "value": frames,
                              "threshold": None,
                              "detail": "too short / no rate"}],
                "degraded": True}
    dur = frames / rate
    peak = max(abs(v) for v in data)
    rms = math.sqrt(sum(v * v for v in data) / len(data))
    clip_n = sum(1 for v in data if abs(v) >= 0.999)
    near_n = sum(1 for v in data if abs(v) >= 0.98)
    clip_pct = 100.0 * clip_n / len(data)
    near_pct = 100.0 * near_n / len(data)
    # 10ms window peak concentration (per channel max)
    win = max(1, int(round(rate * 0.010))) * ch
    win_peaks = []
    for i in range(0, len(data) - win + 1, win):
        win_peaks.append(max(abs(v)
                             for v in data[i:i + win]))
    pinned = (100.0 * sum(1 for p in win_peaks if p >= 0.83)
              / len(win_peaks)) if win_peaks else 0.0
    hot = (100.0 * sum(1 for p in win_peaks if p >= 0.708)
           / len(win_peaks)) if win_peaks else 0.0
    mono = _mono(data, ch)
    deltas = [abs(mono[i] - mono[i - 1])
              for i in range(1, len(mono))]
    large_delta_n = sum(1 for d in deltas if d > 0.5)
    large_delta_per_s = large_delta_n / dur if dur else 0.0
    max_delta = max(deltas) if deltas else 0.0
    # doubled-audio proxy: onset-envelope autocorrelation
    _env, onset = _envelope(mono, rate)
    # constant-envelope material (pure tone / steady pad)
    # has no onsets; autocorr of numerical residue would
    # be a spurious double suspicion.
    if onset and max(onset) < 0.02 * (sum(_env) / len(_env)
                                      if _env else 0.0):
        lag_win, autocorr = None, None
    else:
        lag_win, autocorr = _autocorr_peak(onset, 4, 25)
    # onset crest separates discrete-event echoes
    # (synthetic echo 6.8) from smooth periodic material
    # (AM/steady music 2.4, autocorr up to 0.97 at small
    # lag): require crest >= 4 before suspecting double.
    _onset_rms = math.sqrt(
        sum(v * v for v in onset) / len(onset)) if onset else 0.0
    onset_crest = (max(onset) / _onset_rms
                   if onset and _onset_rms > 0 else 0.0)
    double_proxy = {
        "envelope_autocorr_peak": (
            round(autocorr, 4)
            if autocorr is not None else None),
        "onset_crest": round(onset_crest, 2),
        "lag_ms": (lag_win * 10.0
                   if lag_win is not None else None),
        "lag_range_ms": [40.0, 250.0],
        "note": "proxy only; music periodicity can raise "
                "it, ear check decides",
    }
    drift = None
    if reference_samples:
        drift = estimate_lag_s(reference_samples, data,
                               rate, channels=ch)
    bounds = boundary_step_metrics(mono, rate, boundaries_s)

    if clip_pct > th["clip_pct_max"]:
        _warn("audio_clip_rate_high", round(clip_pct, 5),
              th["clip_pct_max"], "samples at >=0.999 FS")
    if near_pct > th["near_full_scale_pct_max"]:
        _warn("audio_near_full_scale_high",
              round(near_pct, 5),
              th["near_full_scale_pct_max"],
              "samples at >=0.98 FS")
    if (true_peak_dbtp is not None
            and true_peak_dbtp > th["true_peak_dbtp_max"]):
        _warn("audio_true_peak_high", true_peak_dbtp,
              th["true_peak_dbtp_max"], "dBTP (ebur128)")
    if pinned > th["ceiling_pinned_window_pct_max"]:
        _warn("audio_ceiling_pinned_windows_high",
              round(pinned, 3),
              th["ceiling_pinned_window_pct_max"],
              "% of 10ms windows peaking >=0.83 "
              "(limiter ceiling 0.841): limiter working "
              "continuously, squash/crackle risk")
    if large_delta_per_s > th["large_delta_per_s_max"]:
        _warn("audio_large_delta_rate_high",
              round(large_delta_per_s, 3),
              th["large_delta_per_s_max"],
              "sample deltas >0.5 per second "
              "(discontinuity/crackle proxy)")
    if (autocorr is not None
            and autocorr > th["double_envelope_autocorr_max"]
            and onset_crest >= 4.0):
        _warn("audio_double_suspected",
              round(autocorr, 4),
              th["double_envelope_autocorr_max"],
              f"onset-envelope autocorr at "
              f"{lag_win * 10.0:.0f}ms lag; proxy only")
    if drift and abs(drift["lag_ms"]) > th["drift_abs_ms_max"]:
        _warn("audio_drift_suspected", drift["lag_ms"],
              th["drift_abs_ms_max"],
              "envelope lag vs reference, ms")
    for b in bounds:
        if not b.get("measurable"):
            continue
        if b["step"] > th["boundary_step_max"]:
            _warn("audio_boundary_step_high", b["step"],
                  th["boundary_step_max"],
                  f"boundary {b['boundary_s']}s waveform "
                  "step")
        if (b["rms_ratio_db"] is not None
                and b["rms_ratio_db"]
                > th["boundary_rms_ratio_db_max"]):
            _warn("audio_boundary_rms_jump_high",
                  b["rms_ratio_db"],
                  th["boundary_rms_ratio_db_max"],
                  f"boundary {b['boundary_s']}s RMS jump dB")
    crackle = any(w["name"] in CRACKLE_WARNING_NAMES236
                  for w in warnings)
    return {
        "measurable": True,
        "duration_s": round(dur, 3),
        "rate": rate, "channels": ch,
        "sample_peak_dbfs": _db(peak),
        "rms_dbfs": _db(rms),
        "crest_db": (round(20.0 * math.log10(peak / rms), 2)
                     if peak > 0 and rms > 0 else None),
        "clip_pct": round(clip_pct, 5),
        "near_full_scale_pct": round(near_pct, 5),
        "true_peak_dbtp": true_peak_dbtp,
        "ceiling_pinned_window_pct": round(pinned, 3),
        "hot_window_pct_ge_minus3db": round(hot, 3),
        "large_delta_per_s": round(large_delta_per_s, 3),
        "max_sample_delta": round(max_delta, 4),
        "double_proxy": double_proxy,
        "drift": drift if drift is not None else {
            "lag_ms": None,
            "note": "unmeasured: no reference track; a "
                    "finished mix alone cannot prove sync"},
        "boundaries": bounds,
        "warnings": warnings,
        "crackle_detected": crackle,
        "degraded": bool(warnings),
        "ear_check_required": True,
        "status": ("warnings_present_ear_check_required"
                   if warnings else
                   "no_threshold_exceeded_"
                   "ear_check_required"),
    }


def _ffmpeg(ffmpeg=None):
    return (ffmpeg or os.environ.get("MONTAGE_FFMPEG")
            or shutil.which("ffmpeg") or "ffmpeg")


def _decode_f32(path, ffmpeg=None, rate=48000):
    proc = subprocess.run(
        [_ffmpeg(ffmpeg), "-hide_banner", "-nostats",
         "-i", str(path), "-map", "0:a:0", "-af",
         f"aresample={rate}", "-ac", "2",
         "-f", "f32le", "-"],
        capture_output=True, timeout=600)
    if proc.returncode != 0 or not proc.stdout:
        return None
    samples = array.array("f")
    samples.frombytes(proc.stdout[:len(proc.stdout) // 4 * 4])
    if sys.byteorder == "big":
        samples.byteswap()
    return samples


def _loudness(path, ffmpeg=None):
    try:
        proc = subprocess.run(
            [_ffmpeg(ffmpeg), "-hide_banner", "-nostats",
             "-i", str(path), "-map", "0:a:0", "-af",
             "ebur128=peak=true", "-vn", "-f", "null", "-"],
            capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=600)
        err = proc.stderr or ""
        m = re.findall(r"I:\s*(-?[0-9.]+) LUFS", err)
        tp = re.findall(
            r"True peak:\s*(?:Peak:\s*)?(-?[0-9.]+) dBFS",
            err)
        return (float(m[-1]) if m else None,
                float(tp[-1]) if tp else None)
    except Exception:
        return None, None


def analyze_file(path, boundaries_s=(), reference=None,
                 ffmpeg=None, true_peak_dbtp=None):
    """fix236: decode a finished video/audio file and run
    analyze_samples.  Unreadable -> named unmeasured
    report (degraded), never an exception, never clean."""
    try:
        samples = _decode_f32(path, ffmpeg=ffmpeg)
        if samples is None:
            raise RuntimeError("decode failed / no audio")
        lufs, tp = (None, true_peak_dbtp)
        if tp is None:
            lufs, tp = _loudness(path, ffmpeg=ffmpeg)
        ref = None
        if reference:
            ref = _decode_f32(reference, ffmpeg=ffmpeg)
        report = analyze_samples(
            samples, 48000, channels=2,
            boundaries_s=boundaries_s, true_peak_dbtp=tp,
            reference_samples=ref)
        report["path"] = str(path)
        report["integrated_lufs"] = lufs
        if reference and ref is None:
            report["drift"] = {
                "lag_ms": None,
                "note": "reference unreadable; drift "
                        "unmeasured"}
        return report
    except Exception as exc:
        return {"measurable": False, "path": str(path),
                "ear_check_required": True,
                "status": "unmeasured_ear_check_required",
                "warnings": [{
                    "name": "audio_qa_unmeasured",
                    "value": None, "threshold": None,
                    "detail": f"{type(exc).__name__}: {exc}"}],
                "crackle_detected": False,
                "degraded": True}


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="fix236 finished-mix audio QA "
                    "(measurement only; ear check "
                    "always required)")
    ap.add_argument("path")
    ap.add_argument("--boundaries", default="",
                    help="comma-separated shot boundary "
                         "seconds, e.g. 3.20,6.85")
    ap.add_argument("--reference",
                    help="reference track for drift lag "
                         "(e.g. assembled game track)")
    ap.add_argument("--json-out")
    args = ap.parse_args(argv)
    bounds = [float(x) for x in
              args.boundaries.split(",") if x.strip()]
    report = analyze_file(args.path, boundaries_s=bounds,
                          reference=args.reference)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if args.json_out:
        with open(args.json_out, "w",
                  encoding="utf-8") as fh:
            fh.write(text + "\n")
    if not report.get("measurable"):
        return 1
    return 2 if report.get("warnings") else 0


if __name__ == "__main__":
    raise SystemExit(main())
