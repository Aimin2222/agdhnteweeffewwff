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
# A highest-energy window must beat the head window's mean
# energy by at least this much (energy is 0..1, p90-normalised)
# to move the section off the head.  Below it the song is
# effectively flat and the argmax is noise picking an arbitrary
# late window; the head (with its intro phrasing) wins.
ENERGY_SECTION_MIN_GAIN = 0.02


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
    # Two passes: the smoothed rise of a sharp step has (nearly)
    # constant slope, so the 2s rises are near-tied across the whole
    # smeared rise (they differ by ~1e-6, far above the 1e-9 epsilon
    # a single pass used). Taking the first max window put the drop
    # at the START of the smeared rise, 2.5s before the actual step
    # (measured: a step at 30s was reported at 27.5s, outside the
    # design's +-2s acceptance). The drop is the step itself, so the
    # LAST window within 1% of the max rise wins.
    rise_bins = max(1, int(round(2.0 / step)))
    search_bins = max(1, int(round(DROP_SEARCH_SECONDS / step)))
    rises = {}
    for i in range(max(0, a - search_bins), a + 1):
        j = min(i + rise_bins, len(s) - 1)
        rises[i] = float(s[j] - s[i])
    drop_time = None
    if rises:
        best_rise = max(rises.values())
        if best_rise >= MIN_RISE:
            best_i = max(i for i, rise in rises.items()
                         if rise >= best_rise * 0.99)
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


def _clock_text(seconds):
    seconds = max(0.0, float(seconds))
    minutes = int(seconds // 60)
    rest = seconds - minutes * 60
    if minutes >= 60:
        return f"{minutes // 60}:{minutes % 60:02d}:{rest:04.1f}"
    return f"{minutes}:{rest:04.1f}"


def _beat_list_text(beats, limit=12):
    shown = "、".join(_clock_text(b) for b in beats[:limit])
    if len(beats) > limit:
        shown += f" …（ほか{len(beats) - limit}個）"
    return shown


def beat_summary_text(analysis, section=None, limit=12):
    """Japanese BPM / beat-position summary for section 06.

    ``analysis`` is music.MusicAnalysis (or any object with ``bpm``,
    ``beats`` and ``tempo_map``); beat times are seconds from the
    music file start. ``section`` is an optional
    (start_seconds, duration_seconds) pair: beats inside it are also
    listed relative to the section start, because those are the
    positions kills can actually land on. A tempo-changing song is
    shown as its tempo map instead of one misleading BPM.
    """
    if analysis is None:
        return "BPM・ビート：検出できませんでした"
    beats = [float(b) for b in (getattr(analysis, "beats", ()) or ())]
    tempo_map = [(float(start), float(bpm))
                 for start, bpm in (getattr(analysis, "tempo_map", ()) or ())]
    if len(tempo_map) > 1:
        changes = " → ".join(
            f"{_clock_text(start)}〜 BPM {bpm:.1f}"
            for start, bpm in tempo_map)
        lines = [f"BPM：テンポ変化あり（{changes}）"]
    else:
        lines = [f"BPM {float(analysis.bpm):.1f}"]
    lines[0] += f"／ビート {len(beats)}個（音ハメできる場所）"
    # fix56: BPM>160 may be double tempo (0153: 200 = eighth
    # notes at a true 100).  The planner halves it when the
    # downbeat evidence says so; surface the suspicion here.
    try:
        if len(tempo_map) <= 1 and float(analysis.bpm) > 160.0:
            lines[0] += "／倍テンポ疑い（制作時に半分候補を評価）"
    except (TypeError, ValueError):
        pass
    if beats:
        lines.append(f"最初のビート（曲の先頭から）：{_beat_list_text(beats, limit)}")
    if section is not None:
        start, duration = section
        if duration and duration > 0:
            inside = [b - start for b in beats
                      if start <= b < start + duration]
            if inside:
                lines.append(
                    f"選択区間内：{len(inside)}個"
                    f"（区間先頭から {_beat_list_text(inside, limit)}）")
            else:
                lines.append("選択区間内：ビートがありません")
    return "\n".join(lines)


def music_auto_summary_text(result, analysis):
    """One-line main-screen summary after automatic music analysis.

    Example: "BPM 128.0／盛り上がり 0:42.0／ビートに合わせて
    カットします".  A tempo-changing song shows its tempo map, and a
    song without a clear climax says so instead of inventing one.
    """
    if analysis is None:
        return "楽曲の解析：BPM・ビートを検出できませんでした"
    tempo_map = [(float(start), float(bpm))
                 for start, bpm in (getattr(analysis, "tempo_map", ()) or ())]
    if len(tempo_map) > 1:
        bpm_text = "BPM テンポ変化あり（" + " → ".join(
            f"{_clock_text(start)}〜 {bpm:.1f}"
            for start, bpm in tempo_map) + "）"
    else:
        bpm_text = f"BPM {float(analysis.bpm):.1f}"
    if result is not None and result.method == "ENERGY_RISE_PLATEAU":
        target = align_target(result)
        climax_text = (f"盛り上がり {_clock_text(target)}"
                       if target is not None else "盛り上がり検出済み")
    else:
        climax_text = "はっきりした盛り上がりなし"
    beats = getattr(analysis, "beats", ()) or ()
    return (f"{bpm_text}／{climax_text}／ビート {len(beats)}個"
            "（ビートに合わせてカットします）")


def detect_file(path, ffmpeg, ffprobe, max_seconds=900.0,
                return_analysis=False):
    """Detect the climax over a whole music file (GUI button path).

    Returns (ClimaxResult, energy list, seconds_used, total_seconds).
    With ``return_analysis=True`` the MusicAnalysis from the same
    decode (BPM, beats, tempo map) is appended, so the GUI can show
    BPM/beat positions without decoding the file a second time.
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
    found = (result, list(analysis.energy), seconds, total)
    return found + (analysis,) if return_analysis else found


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
        self.analysis = None  # MusicAnalysis: BPM / beats / tempo map
        self.section = None  # (start_seconds, duration_seconds) or None

    def set_detected(self, result, energy, section=None, analysis=None):
        self.result = result
        self.energy = list(energy) if energy is not None else None
        self.section = section
        self.analysis = analysis

    def mark_stale(self):
        """The music file changed: the displayed result no longer
        applies. Returns nothing; the caller re-detects on demand."""
        self.result = None
        self.energy = None
        self.analysis = None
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

    def beat_text(self, section=None):
        """BPM / beat-position summary for the detected analysis."""
        return beat_summary_text(
            self.analysis, self.section if section is None else section)

    def section_text(self):
        """One-line Japanese note about the section relation."""
        inside = self.section_contains_climax()
        if inside is None:
            return ""
        if inside:
            return "選択中の区間に盛り上がりが含まれています"
        return "選択中の区間に盛り上がりが含まれていません"


# Music-section auto-selection (music-section-design.md).
# The drop sits at ~75% of the chosen section: the first half holds
# the buildup, the drop lands in the second half, and a short outro
# follows. The final kill rides the drop and the montage ends shortly
# after. 75% is the design's starting point; tune the constant only
# after checking real songs.
MUSIC_SECTION_DROP_POSITION = 0.75


def _highest_energy_start(energy, energy_step, want, file_duration):
    """Start of the highest-mean-energy window of ``want`` seconds.

    fix63: when no clear climax/drop exists, the section used
    to be fixed at the head of the song (often a quiet intro).
    With the energy curve supplied, the loudest window of the
    wanted length wins instead; ties keep the earliest window,
    so a flat song still starts at the head.  A merely
    near-flat song (best window beats the head window by less
    than ENERGY_SECTION_MIN_GAIN mean energy) also stays at
    the head -- that difference is measurement noise, not a
    louder section.  Returns None when the curve cannot
    describe the file.
    """
    try:
        step = float(energy_step)
        curve = np.clip(np.asarray(energy, dtype=np.float64), 0.0, 1.0)
    except (TypeError, ValueError):
        return None
    if step <= 0 or curve.ndim != 1 or len(curve) == 0 \
            or not np.all(np.isfinite(curve)):
        return None
    width = max(1, int(round(want / step)))
    if width >= len(curve):
        return 0.0
    window_sums = np.convolve(
        curve, np.ones(width, dtype=np.float64), mode="valid")
    best = int(np.argmax(window_sums))
    if (window_sums[best] - window_sums[0]) / width \
            < ENERGY_SECTION_MIN_GAIN:
        return 0.0
    start = best * step
    return min(max(start, 0.0), max(0.0, file_duration - want))


def choose_music_section(file_duration, climax, want_seconds,
                         energy=None, energy_step=0.5):
    """Choose which part of the uploaded song to use.

    Pure function. file_duration is the whole file length (seconds),
    climax is the whole-file ClimaxResult (times from the file start),
    want_seconds is the wanted section length (fix63: sized from
    the 25-30s target-duration shot selection, see
    estimate_want_seconds). Returns (start, duration): start >= 0,
    start + duration <= file_duration, duration <= want_seconds,
    duration >= 4 (unless the file itself is shorter than 4s, in
    which case (0, file_duration) is returned and the caller's
    section validation rejects it as usual). The drop (or the
    climax start when there is no drop) is placed at ~75% of the
    section. With no clear climax, the highest-energy window of
    the wanted length is chosen when ``energy`` (the whole-file
    curve, one value per energy_step seconds) is supplied;
    without it the head of the song is used, as before.
    want_seconds under 4s raises PlanError (the function's
    contract; the caller clamps first, so this is normally
    unreachable).
    """
    from .planner import PlanError  # lazy: planner -> climax (CLIMAX_WEIGHT)

    file_duration = float(file_duration)
    want = float(want_seconds)
    if want < 4:
        raise PlanError("楽曲区間は4秒以上が必要です")
    if file_duration < 4:
        return (0.0, file_duration)
    if file_duration <= want:
        return (0.0, file_duration)
    target = None
    if climax is not None and climax.method == "ENERGY_RISE_PLATEAU":
        target = (climax.drop_time if climax.drop_time is not None
                  else climax.climax_start)
    if target is None:
        start = _highest_energy_start(
            energy, energy_step, want, file_duration)
        if start is None:
            start = 0.0
        return (start, min(want, file_duration - start))
    start = min(max(target - MUSIC_SECTION_DROP_POSITION * want, 0.0),
                file_duration - want)
    return (start, min(want, file_duration - start))


def estimate_want_seconds(impacts, prefs, file_duration):
    """Estimate the wanted music-section length from the scenes.

    Pure function, fix63: the section is sized to the montage
    itself, not to the match-time span between the first and
    last kill (which produced minutes-long sections for a
    ~15s video).  The same candidate filter, 8s chaining,
    shot-cap splitting and target-duration selection as
    make_plan() decide which scene groups are adopted, and
    want = their estimated on-screen seconds + 2.0s of slack
    (beat alignment can stretch a shot slightly; unused music
    at the tail is harmless, a section too short to hold the
    plan is not), clamped to [4, min(900, file_duration)].
    In scene_scope="auto" the estimate therefore lands near
    the 25-30s target whenever enough kills/assists exist;
    explicit kill-only / kill+assist scopes keep sizing to
    every adopted scene.  Raises PlanError when no candidate
    scene survives the scope/death filters.
    """
    from .planner import (  # lazy: planner -> climax
        PlanError, candidate_impacts, estimate_group_seconds,
        group_impacts, select_groups_for_target, split_long_groups)

    candidates = candidate_impacts(list(impacts or ()), prefs)
    if not candidates:
        raise PlanError("区間の推定にはイベントが必要です")
    groups, _caps = split_long_groups(
        group_impacts(candidates, prefs.group_gap), prefs)
    selected, _record = select_groups_for_target(groups, prefs)
    estimated = sum(
        estimate_group_seconds(groups[i], prefs,
                               is_finale=i == selected[-1])
        for i in selected)
    want = estimated + 2.0
    return max(4.0, min(want, 900.0, float(file_duration)))


class MusicSectionState:
    """Auto music-section selection GUI state. Pure logic, no tkinter.

    Mirrors the Studio widgets (the auto checkbox, the result label,
    the music_start/music_duration fields) so the state machine is
    testable headlessly. apply_section() decides what the fields
    should show from a plan["music_section"] dict; on_field_edited()
    turns auto off when the user edits a field (but not when the
    program fills it between begin_fill()/end_fill()).
    """

    MANUAL_STATUS = "楽曲の区間は手動で指定しています"
    AUTO_STATUS = ("楽曲の区間を自動選択します"
                   "（盛り上がりを含む区間。手で編集するとOFFになります）")
    EDITED_STATUS = "楽曲の区間を手動で編集したため、自動選択をOFFにしました"

    def __init__(self):
        self.status = self.MANUAL_STATUS
        self._filling = False

    def begin_fill(self):
        """Programmatic field fill starts; field edits are ignored
        until end_fill()."""
        self._filling = True

    def end_fill(self):
        self._filling = False

    def apply_section(self, section):
        """Apply a plan["music_section"] dict. Returns (start_text,
        duration_text) to fill the fields when the section was
        auto-selected, else None. Always updates the status text."""
        if not isinstance(section, dict):
            return None
        reason = section.get("reason") or ""
        if section.get("mode") == "AUTO":
            self.status = (f"自動選択：{reason}" if reason
                           else "自動選択：区間を選びました")
            start = section.get("start")
            duration = section.get("duration")
            if start is None or duration is None:
                return None
            return (str(round(float(start), 3)),
                    str(round(float(duration), 3)))
        self.status = reason or self.MANUAL_STATUS
        return None

    def on_field_edited(self, auto_on):
        """A music field was edited. Returns True when auto should
        turn off (user edit while auto is on). Programmatic fills
        and edits while auto is off return False."""
        if self._filling or not auto_on:
            return False
        self.status = self.EDITED_STATUS
        return True
