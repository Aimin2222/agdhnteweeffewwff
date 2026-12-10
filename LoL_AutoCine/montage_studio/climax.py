"""Climax / drop detection from the music energy curve. Pure logic, no tkinter.

Signal (v1): ONLY the energy curve from music.py (0.5s RMS, p90-normalized,
0..1). No onset, spectrum or ML model. The detector is a pure function
over the curve: smooth, find sustained high-energy plateaus, pick the
strongest (last on tie), then find the steepest 2s rise just before it
(the drop). Detection is advisory, never mandatory: a missing or unclear
climax never stops prepare().

Design: climax-drop-design.md.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

# Named thresholds (climax-drop-design.md section 2.2). Tune the constants
# only, after checking real songs; the algorithm shape stays fixed.
# Two deliberate deviations from the design doc, both found by running
# the design's own test shapes (see detect_climax): the baseline is the
# median OUTSIDE the climax segment (not the whole-song median), and
# MIN_RISE is 0.15 (not 0.2) so a 10s linear buildup (2s rise 0.178)
# counts as a drop while a 30s gentle swell (2s rise 0.04) does not.
SMOOTH_SECONDS = 5.0
HIGH = 0.75
MIN_PLATEAU_SECONDS = 6.0
MIN_RISE = 0.15
DROP_SEARCH_SECONDS = 10.0
MIN_SEPARATION = 0.2
MIN_CONFIDENCE = 0.35
MIN_DETECT_SECONDS = 15.0
CONFIDENCE_SCALE = 0.5
# Finale pull in make_plan()'s beat score (planner.py). The design
# (climax-drop-design.md sec. 4) says 0.5, but that cannot move the
# anchor in the real make_plan(): its base score has a gradient of
# 1.0 per frame towards max pre-roll, so a 0.5 pull is always
# outvoted and the finale never moves (verified: with 0.5 the anchor
# stays at its natural beat; with 1.0+ it moves onto the drop). 2.0
# makes the drop the dominant term while the anchor stays inside its
# reachable window (pre-roll >= 0.5s by construction), so the finale
# lands on the closest reachable beat to the drop.
CLIMAX_WEIGHT = 2.0


@dataclass(frozen=True)
class ClimaxResult:
    """Detection result. All times are seconds from the start of the
    analysed audio (the section start for prepare(), the file start
    for the whole-file GUI button). Defaults are the "nothing found"
    values, so callers can build a partial result (e.g. the
    ENERGY_UNAVAILABLE case in project._detect_climax) without
    repeating every field."""
    method: str  # "ENERGY_RISE_PLATEAU" | "NO_CLEAR_CLIMAX" | "TOO_SHORT" | "ENERGY_UNAVAILABLE"
    drop_time: float | None = None
    climax_start: float | None = None
    climax_end: float | None = None
    peak_energy: float | None = None  # mean smoothed energy over the climax segment (0..1)
    confidence: float = 0.0  # 0..1
    reason: str = ""  # Japanese, for GUI display


def _smooth(energy, energy_step):
    """Centered moving average over SMOOTH_SECONDS. Edge values are
    repeated so the output keeps the input length."""
    width = max(1, int(round(SMOOTH_SECONDS / energy_step)))
    if width % 2 == 0:
        width += 1
    if width <= 1 or len(energy) < width:
        return np.asarray(energy, dtype=np.float64).copy()
    pad = width // 2
    padded = np.pad(energy, (pad, pad), mode="edge")
    kernel = np.ones(width, dtype=np.float64) / width
    return np.convolve(padded, kernel, mode="valid")


def detect_climax(energy, energy_step=0.5):
    """Detect the climax / drop of an energy curve (0..1, one value per
    energy_step seconds). Pure function, O(n), well under 10ms for the
    bounded 1800-bin input. Never raises for short or flat input: it
    returns TOO_SHORT / NO_CLEAR_CLIMAX instead."""
    step = float(energy_step) if energy_step else 0.5
    if step <= 0:
        step = 0.5
    if energy is None:
        curve = np.zeros(0, dtype=np.float64)
    else:
        curve = np.clip(np.asarray(energy, dtype=np.float64), 0.0, 1.0)
    duration = len(curve) * step
    if duration < MIN_DETECT_SECONDS:
        return ClimaxResult(
            method="TOO_SHORT", drop_time=None, climax_start=None,
            climax_end=None, peak_energy=None, confidence=0.0,
            reason=(f"楽曲が短いため、盛り上がりを検出できませんでした"
                    f"（{duration:.1f}秒、{MIN_DETECT_SECONDS:.0f}秒以上が必要です）"))
    s = _smooth(curve, step)
    # Baseline: the median of the smoothed curve OUTSIDE the chosen
    # climax segment (the song's typical level apart from the climax).
    # The design doc says median(s) over the whole song, but that is
    # wrong when the climax dominates the song: in the design's own
    # step test (quiet 0-10s, loud 10-30s) the loud part is 2/3 of the
    # song, so median(s) IS the climax level and climax_mean - median
    # is ~0, which would report NO_CLEAR_CLIMAX for an obvious drop.
    # (A fixed low percentile does not fix it either: in the design's
    # buildup test the 25th percentile lands mid-ramp.) Comparing the
    # climax against the REST of the song is what "stands out" means,
    # and it behaves like the whole-song median for ordinary songs
    # (quiet verses + loud choruses). This is the one deliberate
    # deviation from the design doc; the algorithm shape and all
    # thresholds are unchanged.
    min_bins = max(1, int(round(MIN_PLATEAU_SECONDS / step)))
    # Sustained high-energy segments (s >= HIGH, at least 6 seconds).
    segments = []
    start = None
    for i, value in enumerate(s):
        if value >= HIGH and start is None:
            start = i
        elif value < HIGH and start is not None:
            segments.append((start, i))
            start = None
    if start is not None:
        segments.append((start, len(s)))
    segments = [(a, b) for a, b in segments if b - a >= min_bins]
    if not segments:
        return ClimaxResult(
            method="NO_CLEAR_CLIMAX", drop_time=None, climax_start=None,
            climax_end=None, peak_energy=None, confidence=0.0,
            reason="はっきりした盛り上がりが見つかりませんでした"
                   "（高い音量が続く区間がありません）")
    # Strongest segment wins; on a near-tie (within 0.01) the LAST one
    # wins, because songs usually build towards the end.
    best = None
    best_mean = -1.0
    for a, b in segments:
        mean = float(np.mean(s[a:b]))
        if mean > best_mean + 0.01:
            best = (a, b)
            best_mean = mean
    a, b = best
    climax_start = a * step
    climax_end = b * step
    outside = np.concatenate([s[:a], s[b:]]) if (a > 0 or b < len(s)) else np.zeros(0)
    baseline = float(np.median(outside)) if len(outside) else best_mean
    confidence = min(1.0, max(0.0, (best_mean - baseline) / CONFIDENCE_SCALE))
    # Drop: the steepest 2s rise starting within 10s before the climax.
    # On a tie (a sharp step has constant slope after smoothing) the
    # LAST window wins, so the drop lands at the step itself rather
    # than at the start of the smoothed rise (~2.5s early). The 1e-9
    # tolerance makes float noise unable to pick an arbitrary early
    # window among exactly-tied rises.
    rise_bins = max(1, int(round(2.0 / step)))
    search_bins = max(1, int(round(DROP_SEARCH_SECONDS / step)))
    drop_time = None
    best_rise = None
    for i in range(max(0, a - search_bins), a + 1):
        j = min(i + rise_bins, len(s) - 1)
        rise = float(s[j] - s[i])
        if best_rise is None or rise >= best_rise - 1e-9:
            best_rise = rise
            best_i = i
    if best_rise is not None and best_rise >= MIN_RISE:
        drop_time = best_i * step
    if best_mean - baseline < MIN_SEPARATION:
        return ClimaxResult(
            method="NO_CLEAR_CLIMAX", drop_time=None, climax_start=None,
            climax_end=None, peak_energy=None, confidence=confidence,
            reason="はっきりした盛り上がりが見つかりませんでした"
                   "（盛り上がりと全体の音量差が小さいです）")
    if confidence < MIN_CONFIDENCE:
        return ClimaxResult(
            method="NO_CLEAR_CLIMAX", drop_time=None, climax_start=None,
            climax_end=None, peak_energy=None, confidence=confidence,
            reason="はっきりした盛り上がりが見つかりませんでした"
                   "（信頼度が低いです）")
    if drop_time is not None:
        reason = (f"ドロップ {drop_time:.1f}秒 ／ クライマックス "
                  f"{climax_start:.1f}〜{climax_end:.1f}秒 ／ "
                  f"信頼度 {confidence:.2f}")
    else:
        reason = (f"クライマックス {climax_start:.1f}〜{climax_end:.1f}秒"
                  f"（ドロップなし） ／ 信頼度 {confidence:.2f}")
    return ClimaxResult(
        method="ENERGY_RISE_PLATEAU", drop_time=drop_time,
        climax_start=climax_start, climax_end=climax_end,
        peak_energy=round(best_mean, 4), confidence=round(confidence, 4),
        reason=reason)


def align_target(result):
    """Finale alignment target in seconds: the drop when there is one,
    else the climax start, else None. Pure function over a ClimaxResult."""
    if result is None:
        return None
    if result.drop_time is not None:
        return result.drop_time
    if result.climax_start is not None:
        return result.climax_start
    return None


def climax_to_dict(result, energy):
    """Build the plan["climax_analysis"] dict from a ClimaxResult and
    the energy curve. used_for_finale / finale_beat are filled in by
    the caller (prepare()) after make_plan() decides the finale."""
    return {
        "method": result.method,
        "drop_time": result.drop_time,
        "climax_start": result.climax_start,
        "climax_end": result.climax_end,
        "peak_energy": result.peak_energy,
        "confidence": result.confidence,
        "reason": result.reason,
        "energy": [float(v) for v in energy] if energy is not None else [],
        "align_time": align_target(result),
        "used_for_finale": False,
        "finale_beat": None,
    }


def detect_file(path, ffmpeg, ffprobe, max_seconds=900.0):
    """Detect the climax over a whole music file (GUI button path).

    Returns (ClimaxResult, energy list, seconds_used, total_seconds).
    Files longer than max_seconds are analysed from the start only.
    Raises MediaError / PlanError on decode or analysis failure; the
    caller turns that into a display message, never a crash.
    """
    from . import media  # lazy: media -> music -> planner -> climax

    info = media.probe(media.local_file(path), ffprobe)
    total = media.duration(info, "audio")
    seconds = min(total, max_seconds)
    analysis = media.decode_music(path, ffmpeg, seconds, 0.0)
    result = detect_climax(analysis.energy, analysis.energy_step)
    if total > max_seconds:
        result = ClimaxResult(
            method=result.method, drop_time=result.drop_time,
            climax_start=result.climax_start, climax_end=result.climax_end,
            peak_energy=result.peak_energy, confidence=result.confidence,
            reason=result.reason + f"（先頭{max_seconds:.0f}秒のみ分析）")
    return result, list(analysis.energy), seconds, total


class ClimaxState:
    """Whole-file detection display state. Pure logic, no tkinter.

    Holds the GUI button result and whether the detected climax lies
    inside the currently selected music section. Music changes make
    the result stale; the plan itself is unaffected (prepare()
    re-detects on the selected section).
    """

    def __init__(self):
        self.result = None
        self.energy = None
        self.section = None  # (start_seconds, duration_seconds) or None

    def set_detected(self, result, energy, section=None):
        self.result = result
        self.energy = list(energy) if energy is not None else None
        self.section = section

    def mark_stale(self):
        """The music file changed: the displayed result no longer
        applies. Returns nothing; the caller re-detects on demand."""
        self.result = None
        self.energy = None
        self.section = None

    def is_clear(self):
        return (self.result is not None
                and self.result.method == "ENERGY_RISE_PLATEAU")

    def section_contains_climax(self):
        """True when the detected drop (or climax start) lies inside
        the selected section, False when it lies outside, None when
        there is no clear result or no section to compare against."""
        if not self.is_clear() or self.section is None:
            return None
        target = align_target(self.result)
        if target is None:
            return None
        start, duration = self.section
        return start <= target < start + duration

    def summary_text(self):
        """One-line Japanese summary for the result label."""
        if self.result is None:
            return "まだ検出していません"
        return self.result.reason

    def section_text(self):
        """One-line Japanese note about the section relation."""
        inside = self.section_contains_climax()
        if inside is None:
            return ""
        if inside:
            return "選択中の区間に盛り上がりが含まれています"
        return "選択中の区間に盛り上がりが含まれていません"


# choose_music_section() is SPEC ONLY (climax-drop-design.md section 5).
# It is the next feature (music-section auto-selection) and is NOT
# implemented here: file_duration, climax and want_seconds in,
# (start, duration) out, with the drop at ~75% of the section.
