"""Bounded local PCM beat/energy analysis. No cloud, model or automatic download."""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

import numpy as np

from .planner import PlanError, resolve_octave_tempo


@dataclass(frozen=True)
class MusicAnalysis:
    beats: tuple[float, ...]
    bpm: float
    confidence: float
    energy: tuple[float, ...]
    energy_step: float = .5
    # Tempo map for songs whose tempo changes: ((start_seconds, bpm), ...).
    # Empty for a steady-tempo song (and for user-supplied beat maps).
    tempo_map: tuple = ()
    # Downbeats (bar heads) when Beat This! supplied them.  Empty for
    # the heuristic analysis and for user-supplied beat maps, which
    # keeps every existing caller byte-compatible in behaviour.
    downbeats: tuple[float, ...] = ()

    def energy_at(self, time: float) -> float:
        return self.energy[min(len(self.energy)-1,max(0,int(time/self.energy_step)))]


# --- fix66 stable BGM gain -------------------------------------------------
# Review 2357 (Gemini/Qwen): the music audibly shrank at moments and
# dropped out for 0.12-0.15s.  Two gain structures in the old mix
# explain that without any silence being inserted into the music
# track itself:
#   * the per-shot energy envelope stepped instantly between
#     0.32*(0.58+0.68*energy) levels -- up to 6.7dB in one frame at
#     a shot boundary;
#   * each kill stacked TWO dips (a Gaussian duck plus a 0.15s
#     sine "landing" dip of depth 0.55), reaching a combined
#     factor of ~0.32 (-9.9dB) for roughly the observed
#     0.12-0.15s, on top of an 800Hz lowpass gate.
# The helpers below are the single replacement policy, shared by
# every mix path: the envelope moves at most +-1dB around the base
# level and glides between shots (never steps), and ducking is one
# shallow raised-cosine dip per kill whose combined factor can
# never go below -3dB.  Pure functions returning an FFmpeg
# volume-expression string (eval=frame); no audio is touched here.
MUSIC_BASE_VOLUME = 0.32
MUSIC_ENVELOPE_MAX_DB = 1.0
MUSIC_DUCK_MAX_DB = 3.0
MUSIC_DUCK_MIN_FACTOR = 10 ** (-MUSIC_DUCK_MAX_DB / 20)  # 0.7079
# fix77: half width 0.12 -> 0.40s.  The -3dB floor stays (the
# fix66 dropout lesson), but the dip now spans the kill
# approach/aftermath so the foreground game audio (media.py
# +-1.6s kill window) is not fighting full-level music; a
# wider raised cosine also reads as breathing room, not a
# dropout hole.
MUSIC_DUCK_HALF_WIDTH_SECONDS = 0.40
MUSIC_ENVELOPE_TRANSITION_SECONDS = 0.6
_MAX_GAIN_TERMS = 64


def _gain_number(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not isfinite(value):
        raise PlanError(f"{label} must be a finite number")
    return float(value)


def stable_music_level(energy, base=MUSIC_BASE_VOLUME):
    """Music gain for a shot energy (0..1): base +-1dB, never more.

    The old 0.58..1.26 factor range (-4.7..+2.0dB) is what made
    quiet shots sound like the BGM had been turned down; energy
    still shades the level, but inside a +-1dB window.
    """
    base = _gain_number(base, "music base volume")
    if base <= 0:
        raise PlanError("music base volume must be positive")
    energy = min(1.0, max(0.0, _gain_number(energy, "music energy")))
    return base * 10 ** ((energy - 0.5) * 2 * MUSIC_ENVELOPE_MAX_DB / 20)


def clamp_duck_depth(depth):
    """Duck depth (0..1) clamped so one dip stays above -3dB."""
    depth = _gain_number(depth, "music duck depth")
    return min(max(depth, 0.0), 1.0 - MUSIC_DUCK_MIN_FACTOR)


def _smoothstep_expr(argument):
    return f"pow({argument},2)*(3-2*({argument}))"


def music_gain_expr(envelope=None, duck_events=None,
                    base=MUSIC_BASE_VOLUME,
                    transition_seconds=MUSIC_ENVELOPE_TRANSITION_SECONDS):
    """FFmpeg volume expression for the continuous music track.

    `envelope` is an iterable of (end_seconds, level) per shot;
    levels are clamped to base +-1dB (so even a caller still
    computing the old wide envelope gets a stable BGM) and each
    boundary glides over `transition_seconds` centred on the
    boundary instead of stepping.  `duck_events` is an iterable
    of {"time": kill_seconds, "depth": d} dicts or (time, depth)
    pairs; each becomes ONE raised-cosine dip centred 30ms
    before the kill, and the product of overlapping dips is
    floored at -3dB.  No envelope and no ducking returns the
    constant base level.  The music track itself is never cut,
    restarted, faded or lowpassed by this expression.
    """
    base = _gain_number(base, "music base volume")
    if base <= 0:
        raise PlanError("music base volume must be positive")
    transition = _gain_number(transition_seconds, "music transition")
    if transition <= 0:
        raise PlanError("music transition must be positive")
    lo = base * 10 ** (-MUSIC_ENVELOPE_MAX_DB / 20)
    hi = base * 10 ** (MUSIC_ENVELOPE_MAX_DB / 20)
    points = []
    for item in envelope or ():
        try:
            end, level = item
        except (TypeError, ValueError) as exc:
            raise PlanError("music envelope entries are (end, level)") \
                from exc
        end = _gain_number(end, "music envelope end")
        level = min(hi, max(lo, _gain_number(level, "music level")))
        if end <= 0 or (points and end <= points[-1][0]):
            raise PlanError("music envelope ends must ascend from > 0")
        points.append((end, level))
    if len(points) > _MAX_GAIN_TERMS:
        raise PlanError("too many music envelope points")
    if points:
        expr = f"{points[0][1]:.4f}"
        for (end, _level), (_next_end, next_level) in zip(
                points, points[1:]):
            delta = next_level - _level
            if abs(delta) < 1e-9:
                continue
            start = end - transition / 2
            glide = _smoothstep_expr(
                f"clip((t-{start:.4f})/{transition:.4f},0,1)")
            expr += f"+{delta:.4f}*({glide})"
    else:
        expr = f"{base:.4f}"
    factors = []
    seen = set()
    for event in duck_events or ():
        if isinstance(event, dict):
            when = event.get("time")
            depth = event.get("depth", 0.0)
        else:
            try:
                when, depth = event
            except (TypeError, ValueError) as exc:
                raise PlanError(
                    "duck events are dicts or (time, depth) pairs") \
                    from exc
        when = _gain_number(when, "duck time")
        depth = clamp_duck_depth(depth)
        if when < 0:
            raise PlanError("duck time must not be negative")
        if depth <= 0.01:
            continue
        key = round(when, 3)
        if key in seen:
            continue
        seen.add(key)
        centre = max(0.0, when - 0.03)
        half = MUSIC_DUCK_HALF_WIDTH_SECONDS
        factors.append(
            f"(1-{depth:.4f}*0.5*(1+cos(PI*clip("
            f"(t-{centre:.4f})/{half:.4f},-1,1))))")
    if len(factors) > _MAX_GAIN_TERMS:
        raise PlanError("too many music duck events")
    if factors:
        # The max() floor is the -3dB guarantee even when several
        # kills land inside one dip width and their factors stack.
        expr = (f"({expr})*max({MUSIC_DUCK_MIN_FACTOR:.4f},"
                + "*".join(factors) + ")")
    return expr


# --- Tempo-change detection (tempo-change-design.md) -----------------------
# Windowed local tempo: 8s windows, 2s step. A window is "reliable" when
# its beat-grid score is >= _RELIABLE_GRID. A tempo change needs two
# adjacent reliable windows agreeing on a new tempo that differs from the
# current segment by >8% (octave-equivalent tempos count as the same),
# with an abrupt jump from the last window that still read the old tempo
# (so a gradual drift never declares a change).
_WINDOW_S = 8.0
_WINDOW_STEP_S = 2.0
_RELIABLE_GRID = 0.40
_CHANGE_RATIO = 1.08
_MAX_CHANGES = 3
_MIN_DYNAMIC_S = 16.0
_CANDIDATE_CORR_BAND = 0.15


def energy_curve(pcm, rate: int = 11025):
    """Energy curve only (0.5s RMS, p90-normalized, 0..1).

    The energy part of analyze_pcm(), without the beat inference:
    a low beat confidence must never block the energy curve (music
    section auto-selection reads the whole file's energy, and a song
    with unreadable beats still has a readable energy curve). Pure
    function. Empty or non-finite PCM raises PlanError; silent PCM
    returns an all-zero curve (detect_climax() turns that into
    NO_CLEAR_CLIMAX, never an error).
    """
    y = np.asarray(pcm, dtype=np.float32)
    if y.ndim != 1 or len(y) == 0 or not np.isfinite(y).all():
        raise PlanError("energy curve requires non-empty finite mono PCM")
    if np.max(np.abs(y)) < 1e-4:
        block = round(rate * .5)
        return tuple(0.0 for _ in range(1 + (len(y) - 1) // block))
    e = []
    block = round(rate * .5)
    for i in range(0, len(y), block):
        e.append(float(np.sqrt(np.mean(y[i:i + block] ** 2))))
    cap = max(1e-5, float(np.percentile(e, 90)))
    return tuple(min(1., v / cap) for v in e)


def _lag_bounds(hz):
    return round(hz * 60 / 200), round(hz * 60 / 60)


def _onset_envelope(y, rate: int):
    """Spectral-flux onset envelope, factored out of analyze_pcm().

    Identical math to the original inline block (hop=110, win=512, 65th
    percentile removal, normalized to a max of 1). Returns
    (onset, hop, win, count). Raises PlanError when there are no
    musical transients, exactly as analyze_pcm() used to.
    """
    hop = round(rate / 100); win = 512
    count = 1 + (len(y) - win) // hop
    width = win // 2 + 1
    w = np.hanning(win).astype(np.float32)
    onset = np.zeros(count, dtype=np.float32)
    previous = np.zeros(width, dtype=np.float32)
    for i in range(0, count, 256):
        n = min(256, count - i)
        chunk = y[i * hop:(i + n - 1) * hop + win]
        blocks = np.lib.stride_tricks.sliding_window_view(chunk, win)[::hop][:n]
        spec = np.log1p(np.abs(np.fft.rfft(blocks * w, axis=1)))
        prior = np.concatenate((previous[None, :], spec[:-1]), axis=0)
        onset[i:i + n] = np.maximum(0, spec - prior).sum(axis=1)
        previous = spec[-1]
    onset[0] = 0
    # Keep transient peaks, remove steady spectral background.
    onset = np.maximum(0, onset - np.percentile(onset, 65))
    scale = float(onset.max())
    if scale <= 1e-7:
        raise PlanError("no musical transients; provide a verified beat map")
    onset /= scale
    return onset, hop, win, count


def _best_lag(onset, hz):
    """Best autocorrelation lag for the whole envelope (steady tempo).

    Same scoring as the original analyze_pcm(): normalized correlation,
    slightly preferring 120 BPM when the evidence is close (octave
    ambiguity). Returns (score, correlation, lag).
    """
    low, high = _lag_bounds(hz)
    scores = []
    for lag in range(low, high + 1):
        a, b = onset[:-lag], onset[lag:]
        denom = float(np.linalg.norm(a) * np.linalg.norm(b))
        corr = float(np.dot(a, b) / denom) if denom else 0
        # Slightly prefer 120 BPM only when the evidence is close (octave ambiguity).
        bpm = 60 * hz / lag
        scores.append((corr - .025 * abs(np.log2(bpm / 120)), corr, lag))
    return max(scores)


def _phase(onset, lag):
    """Onset-mass phase for a beat grid with the given lag (frame index)."""
    phases = np.array([onset[p::lag].sum() for p in range(lag)])
    return int(phases.argmax())


def _steady_beats(onset, rate: int, hop: int, win: int, lag: int):
    """Beat times for one lag over the whole envelope (steady path).

    Identical to the original analyze_pcm() loop: phase from onset mass,
    each target refined to the nearest onset peak within +/-65ms, a
    target kept as-is when its peak is weak (<0.08).
    """
    count = len(onset)
    hz = rate / hop
    phase = _phase(onset, lag)
    times = []; used = set()
    radius = max(2, round(.065 * hz))
    for target in range(phase, count, lag):
        left, right = max(0, target - radius), min(count, target + radius + 1)
        k = left + int(np.argmax(onset[left:right]))
        if onset[k] < .08:
            k = target
        if k in used: continue
        used.add(k)
        # FFT windows are centered within their analysis frame.
        times.append((k * hop + win / 2) / rate)
    return times


def _grid_score(seg, hz, lag):
    """Beat-grid score for one candidate lag on an onset slice.

    coverage * occupancy, where coverage is the share of onset mass
    within +/-65ms of a beat and occupancy is the share of beats that
    have an onset nearby. A half-tempo grid covers only ~half the
    onsets (low coverage) and a double-tempo grid has empty beats (low
    occupancy), so the true tempo wins over its octaves. Returns 0.0
    for an empty slice.
    """
    total = float(seg.sum())
    if total <= 0 or len(seg) <= lag:
        return 0.0
    phase = _phase(seg, lag)
    radius = max(2, round(.065 * hz))
    mask = np.zeros(len(seg), dtype=bool)
    peaks = []
    for t in range(phase, len(seg), lag):
        left, right = max(0, t - radius), min(len(seg), t + radius + 1)
        mask[left:right] = True
        peaks.append(float(seg[left:right].max()))
    coverage = float(seg[mask].sum() / total)
    thr = 0.2 * float(seg.max())
    occupancy = float(np.mean([p >= thr for p in peaks])) if peaks else 0.0
    return coverage * occupancy


def _local_tempo(seg, hz):
    """Best tempo for one onset slice: (bpm, grid_score, lag) or None.

    Autocorrelation candidates within _CANDIDATE_CORR_BAND of the best
    correlation are re-ranked by grid score, which resolves the octave
    ambiguity that plain autocorrelation gets wrong (a 160 BPM click
    track reads as 80 BPM by correlation alone, but its grid score is
    0.996 at 160 vs 0.52 at 80).
    """
    if len(seg) == 0 or float(seg.sum()) <= 0:
        return None
    low, high = _lag_bounds(hz)
    if len(seg) <= high:
        return None
    corrs = {}
    for lag in range(low, high + 1):
        a, b = seg[:-lag], seg[lag:]
        denom = float(np.linalg.norm(a) * np.linalg.norm(b))
        corrs[lag] = float(np.dot(a, b) / denom) if denom else 0
    top = max(corrs.values())
    best = None
    for lag, corr in corrs.items():
        if corr < top - _CANDIDATE_CORR_BAND:
            continue
        grid = _grid_score(seg, hz, lag)
        key = (grid, corr)
        if best is None or key > best[0]:
            best = (key, lag, corr, grid)
    if best is None:
        return None
    _, lag, corr, grid = best
    return (round(60 * hz / lag, 3), grid, lag)


def _local_windows(onset, hz):
    """Windowed local tempos: (index, start_s, end_s, bpm, grid, lag).

    bpm/grid/lag are None for a window with no usable onsets. Windows
    are 8s long, stepping 2s.
    """
    count = len(onset)
    wframes = int(_WINDOW_S * hz); sframes = int(_WINDOW_STEP_S * hz)
    windows = []
    start = 0
    while start + wframes <= count:
        got = _local_tempo(onset[start:start + wframes], hz)
        if got is None:
            windows.append((len(windows), start / hz, (start + wframes) / hz,
                            None, None, None))
        else:
            bpm, grid, lag = got
            windows.append((len(windows), start / hz, (start + wframes) / hz,
                            bpm, grid, lag))
        start += sframes
    return windows


def _same_tempo(a, b):
    """True when two BPMs are the same tempo up to an octave.

    Ratios near 0.5, 1.0 or 2.0 (within 8%) count as the same: a real
    song's double-time section reads as 2x the steady tempo, and a
    genuine octave change cannot be told apart from that, so v1 treats
    both as "no change" rather than risk a false change.
    """
    r = a / b
    return any(abs(r - f) <= 0.08 * f for f in (0.5, 1.0, 2.0))


def _differs(a, b):
    return not _same_tempo(a, b)


def _refine_change(onset, hz, hop, win, zone_start, zone_end, old_lag,
                   new_lag, duration):
    """Refine a change point inside [zone_start, zone_end] (seconds).

    Scans candidate times in 0.25s steps and keeps the one where the
    onset mass covered by the old grid before it plus the new grid
    after it is largest. Returns the best time, or None.
    """
    total = float(onset.sum())
    if total <= 0:
        return None
    count = len(onset)
    radius = max(2, round(.065 * hz))
    f_start = int(zone_start * hz); f_end = int(zone_end * hz)
    old_slice = onset[:f_start]
    new_slice = onset[f_end:]
    if len(old_slice) <= old_lag or len(new_slice) <= new_lag:
        return None
    old_phase = _phase(old_slice, old_lag)
    new_phase = _phase(new_slice, new_lag) + f_end
    best_t, best_cov = None, -1.0
    t = zone_start
    while t <= zone_end + 1e-9:
        ft = int(t * hz)
        mask = np.zeros(count, dtype=bool)
        for b in range(old_phase, ft, old_lag):
            mask[max(0, b - radius):min(count, b + radius + 1)] = True
        for b in range(new_phase, count, new_lag):
            if b < ft:
                continue
            mask[max(0, b - radius):min(count, b + radius + 1)] = True
        cov = float(onset[mask].sum())
        if cov > best_cov + 1e-9:
            best_cov, best_t = cov, t
        t += 0.25
    return best_t


def _segment_beats(onset, rate: int, hop: int, win: int, s0, s1, lag):
    """Beat times for one tempo segment [s0, s1), same refinement as steady."""
    hz = rate / hop
    f0, f1 = int(s0 * hz), int(s1 * hz)
    seg = onset[f0:f1]
    if len(seg) <= lag:
        return []
    phase = _phase(seg, lag)
    radius = max(2, round(.065 * hz))
    times = []
    for target in range(phase, len(seg), lag):
        left, right = max(0, target - radius), min(len(seg), target + radius + 1)
        k = left + int(np.argmax(seg[left:right]))
        if seg[k] < .08:
            k = target
        times.append(((f0 + k) * hop + win / 2) / rate)
    return times


def _detect_tempo_map(onset, hz, hop, win, duration):
    """Detect tempo changes; return ([(s0, s1, bpm, lag), ...], min_grid).

    Returns None when there is no change, or when the evidence is too
    weak/ambiguous to trust a dynamic grid (caller falls back to the
    steady result). Segment BPMs are re-measured on the full segment
    slice and must agree with the window BPMs that defined them.
    """
    windows = _local_windows(onset, hz)
    if len(windows) < 5 or duration < _MIN_DYNAMIC_S:
        return None
    reliable = [w for w in windows
                if w[4] is not None and w[4] >= _RELIABLE_GRID]
    if len(reliable) < 3:
        return None
    changes = []  # (change_time, bpm, lag)
    seg_bpm, seg_lag = reliable[0][3], reliable[0][5]
    i = 1
    while i < len(reliable):
        w = reliable[i]
        if _differs(w[3], seg_bpm):
            if i + 1 < len(reliable):
                nxt = reliable[i + 1]
                if nxt[0] == w[0] + 1 and _same_tempo(nxt[3], w[3]):
                    # Last reliable window before w that still read the
                    # old tempo: the new tempo must jump from it, so a
                    # gradual drift (which moves a little per window)
                    # never declares a change.
                    ref = None
                    for r in reversed(reliable[:i]):
                        if _same_tempo(r[3], seg_bpm):
                            ref = r
                            break
                    ref_bpm = ref[3] if ref is not None else seg_bpm
                    if _differs(w[3], ref_bpm):
                        if len(changes) >= _MAX_CHANGES:
                            return None
                        zone_start = (ref[1] + ref[2]) / 2 if ref is not None \
                            else max(0.0, w[1] - 4.0)
                        zone_end = (w[1] + w[2]) / 2
                        t = _refine_change(onset, hz, hop, win, zone_start,
                                           zone_end, seg_lag, w[5], duration)
                        if t is None or t < 4.0 or duration - t < 4.0:
                            return None
                        changes.append((t, w[3], w[5]))
                        seg_bpm, seg_lag = w[3], w[5]
                        i += 2
                        while i < len(reliable) and reliable[i][1] < t:
                            i += 1
                        continue
        i += 1
    if not changes:
        return None
    bounds = [0.0] + [c[0] for c in changes] + [duration]
    bpms = [reliable[0][3]] + [c[1] for c in changes]
    lags = [reliable[0][5]] + [c[2] for c in changes]
    segments = []
    min_grid = 1.0
    for k in range(len(bounds) - 1):
        s0, s1, bpm, lag = bounds[k], bounds[k + 1], bpms[k], lags[k]
        got = _local_tempo(onset[int(s0 * hz):int(s1 * hz)], hz)
        if got is None:
            return None
        sbpm, _sgrid, slag = got
        if _differs(sbpm, bpm):
            return None
        inside = [w for w in reliable if w[1] >= s0 - 1e-9 and w[2] <= s1 + 1e-9]
        if not inside:
            return None
        min_grid = min(min_grid, min(w[4] for w in inside))
        segments.append((s0, s1, sbpm, slag))
    return segments, round(min_grid, 4)


def refine_beat_attacks(pcm, rate, times, window_seconds=0.06):
    """Snap beat times to measured waveform attacks (fix48).

    CS/Valorant sync practice: the hit is the measured onset
    rise in the waveform, not the inferred grid.  For each beat,
    search +-60ms for the steepest short-window RMS rise and
    place the beat at that rise.  Beats with no clear rise keep
    their grid time.  Pure/synthetic-testable.
    """
    y = np.asarray(pcm, dtype=np.float64)
    if y.ndim != 1 or len(y) < rate or not times:
        return list(times)
    hop = max(1, int(rate * 0.005))          # 5ms
    win = max(hop, int(rate * 0.010))        # 10ms RMS
    count = 1 + max(0, (len(y) - win) // hop)
    if count < 3:
        return list(times)
    sq = np.concatenate(([0.0], np.cumsum(y * y)))
    starts = np.arange(count) * hop
    rms = np.sqrt(np.maximum(
        0.0, (sq[starts + win] - sq[starts]) / win))
    rise = np.zeros(count)
    rise[1:] = rms[1:] - rms[:-1]
    radius = max(1, int(window_seconds * rate / hop))
    out = []
    for t in times:
        centre = int(round(float(t) * rate / hop))
        lo = max(1, centre - radius)
        hi = min(count, centre + radius + 1)
        if hi <= lo:
            out.append(float(t)); continue
        k = lo + int(np.argmax(rise[lo:hi]))
        # Require a real rise relative to local level.
        if rise[k] < 0.15 * max(rms[k], 1e-9):
            out.append(float(t)); continue
        out.append((k * hop) / rate)
    # Keep strictly ascending with sane spacing.
    cleaned = []
    for t in out:
        if cleaned and t - cleaned[-1] < 0.12:
            continue
        cleaned.append(t)
    return cleaned if len(cleaned) >= 4 else list(times)



def _octave_correct(times, onset, rate, hop):
    """Halve a double-tempo beat list using onset strengths.

    Alternating weak off-beats (eighth-note hats at a true
    ~100 BPM read as 200) support halving; equally strong
    off-beats keep a genuine fast tempo.  Returns
    (times, bpm_or_None, record).
    """
    if not times:
        return times, None, {}
    hz = rate / hop
    strengths = []
    for t in times:
        k = int(round(t * hz))
        lo, hi = max(0, k - 3), min(len(onset), k + 4)
        strengths.append(float(onset[lo:hi].max()) if hi > lo else 0.0)
    record = resolve_octave_tempo(times, (), strengths)
    if record.get("halved"):
        return record["beats"], record["chosen_bpm"], record
    return times, None, record


def analyze_pcm(pcm, rate: int = 11025) -> MusicAnalysis:
    """Spectral flux and periodicity, with explicit low-confidence refusal.

    Beat-grid inference is a heuristic for steady-tempo music, not instrument
    separation or a validated tempo-map for music with tempo changes.
    When the tempo audibly changes mid-song, a dynamic grid is built
    instead (see tempo-change-design.md); when the evidence for a
    change is weak, the steady result below is returned unchanged.
    """
    y=np.asarray(pcm,dtype=np.float32)
    if y.ndim!=1 or len(y)<rate*4 or len(y)>rate*900 or not np.isfinite(y).all():
        raise PlanError("music analysis requires 4–900 seconds of finite mono PCM")
    if np.max(np.abs(y))<1e-4:
        raise PlanError("music is silent")
    onset,hop,win,count=_onset_envelope(y,rate)
    hz=rate/hop
    _,confidence,lag=_best_lag(onset,hz)
    if confidence<.22:
        raise PlanError(f"beat confidence too low ({confidence:.3f}); supply beat times")
    times=refine_beat_attacks(y,rate,_steady_beats(onset,rate,hop,win,lag))
    if len(times)<4:
        raise PlanError("fewer than four inferred beats")
    # fix56 P2: BPM>160 double-tempo judgement on measured
    # onset strengths (0153 BPM200 suspected eighth notes).
    times, _octave_bpm, _octave_record = _octave_correct(
        times, onset, rate, hop)
    if len(times)<4:
        raise PlanError("fewer than four inferred beats")
    e=[]
    block=round(rate*.5)
    for i in range(0,len(y),block):
        e.append(float(np.sqrt(np.mean(y[i:i+block]**2))))
    cap=max(1e-5,float(np.percentile(e,90)))
    e=tuple(min(1.,v/cap) for v in e)
    steady=MusicAnalysis(
        tuple(times),
        round(_octave_bpm,3) if _octave_bpm else round(60*hz/lag,3),
        round(confidence,4),e)
    # Dynamic tempo: only for tracks long enough for windowed detection.
    # Any failure here falls back to the steady result above, never to a
    # guessed grid.
    duration=len(y)/rate
    if duration>=_MIN_DYNAMIC_S:
        try:
            found=_detect_tempo_map(onset,hz,hop,win,duration)
            if found is not None:
                segments,min_grid=found
                beats=[]
                for s0,s1,_bpm,slag in segments:
                    beats.extend(_segment_beats(onset,rate,hop,win,s0,s1,slag))
                beats.sort()
                merged=[]
                for b in beats:
                    if merged and b-merged[-1]<.12:
                        continue
                    merged.append(b)
                ok=len(merged)>=4
                if ok:
                    for s0,s1,_bpm,_slag in segments:
                        n=sum(1 for b in merged if s0-1e-9<=b<s1-1e-9
                              or (s1>=duration-1e-9 and b>=s0-1e-9))
                        if n<2:
                            ok=False
                            break
                if ok:
                    longest=max(segments,key=lambda s:(s[1]-s[0],-s[0]))
                    merged=refine_beat_attacks(y,rate,merged)
                    merged, _dyn_bpm, _dyn_record = _octave_correct(
                        merged, onset, rate, hop)
                    return MusicAnalysis(
                        tuple(merged),
                        round(_dyn_bpm,3) if _dyn_bpm
                        else round(longest[2],3),min_grid,e,
                        tempo_map=tuple((round(s0,3),round(bpm,3))
                                        for s0,_s1,bpm,_lag in segments))
        except Exception:
            pass
    return steady


def supplied_beats(times, duration):
    if not isinstance(times,list) or len(times)<4 or len(times)>10000:
        raise PlanError("beat map requires 4–10000 seconds-valued beats")
    if any(isinstance(t,bool) or not isinstance(t,(int,float)) or not isfinite(t) or not 0<=t<duration for t in times):
        raise PlanError("beat outside selected music")
    if any(b-a<.12 for a,b in zip(times,times[1:])):
        raise PlanError("beat map must be strictly ascending and separated")
    avg=(times[-1]-times[0])/(len(times)-1)
    return MusicAnalysis(tuple(float(t) for t in times),round(60/avg,3),1.,(.5,))
