"""Deterministic frame-domain montage plan. Pure logic, no replay/API or media writes."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from math import isfinite, log2
from typing import Iterable

from .climax import CLIMAX_WEIGHT

FPS = 60
SCHEMA = "AC_MONTAGE_PLAN_V1"

# Beat-alignment fallback (PC test 2026-12-11): when the first usable
# beat lands after the normal pre-roll window (fast song, but the
# intro beat detection starts late), every group used to be omitted
# because the output cursor never advanced, and production stopped
# with zero shots.  Tier B extends the pre-roll up to this many
# seconds before the group's first event, heavily score-penalised so
# a normal-window beat always wins.  Tier C builds a plain-timing
# shot with a warning instead of omitting the kill.
EXTENDED_PRE_SECONDS = 6.0
EXTENSION_PENALTY = 10000
# Finale linger cap (janetto analysis 2026-12-11): the last shot may
# run this long past its final kill for the slow ease-out tail.
FINALE_POST_SECONDS = 1.5  # fix54: end 1-1.5s after last kill (other-AI harsh review: finale tail was empty ground)
# Hard cap on one shot (fix26-14): a chained multi-kill group or a
# Tier C plain-timing fallback must never become a giant shot, and
# the plan as a whole must never run past the music section.
# Groups whose span cannot fit under the cap are split into
# consecutive shots; groups that no longer fit in the remaining
# music are omitted with a warning (production used to truncate
# them later anyway, after filming decisions were made).
MAX_SHOT_SECONDS = 12.0
MAX_SHOT_FRAMES = int(MAX_SHOT_SECONDS * FPS)
# fix56 (0153 harsh review + perfect-10 proposals, central call):
# subject height at the kill peak is 25-35% of frame height
# (Genspark's 35-45% rejected as too tight / victim leaves frame).
SUBJECT_HEIGHT_TARGET_PCT = (25.0, 35.0)
# Occlusion elevation floor: strengthened at the intro (0153
# opening rock hid the subject) and relaxed towards the kill so
# the pitch can descend to the 22-30deg kill target.  An explicit
# low-angle take downstream must still be respected (the floor is
# a request recorded in the camera dict, not an override).
OCCLUSION_FLOOR_INTRO_DEG = 50.0
OCCLUSION_FLOOR_APPROACH_DEG = 38.0
OCCLUSION_FLOOR_KILL_DEG = 30.0
CAMERA_PITCH_TARGET_DEG = {"intro": 52.0, "approach": 38.0,
                           "kill": 26.0, "finale": 30.0}
CAMERA_FOV_TARGET_DEG = {"intro": 56.0, "approach": 50.0,
                         "kill": 44.0, "finale": 48.0}
FOCUS_WEIGHTS = {"hero": 0.65, "victim": 0.35}
CAMERA_SPRING_ZETA = 0.85
# Time-warp snap: stretch the 1.5s before the kill at
# 0.85-1.35x so the impact frame lands on a strong beat /
# downbeat within one frame (+/-16.6ms at 60fps).  The plan
# records the warp; rendering applies it (see build_time_warp_snap).
WARP_WINDOW_SECONDS = 1.5
WARP_SPEED_RANGE = (0.85, 1.35)
BEAT_SYNC_TOLERANCE_MS = 1000.0 / FPS
# Dead (non-combat) time before the action window is compressed
# 2.5-4x in the warp record; dead time target <=0.4s on screen.
DEAD_COMPRESSION_RANGE = (2.5, 4.0)
ACTION_LEAD_SECONDS = 1.2


def importance_lengths(roles, preferences, is_finale=False):
    """(pre, post) seconds for one scene, scaled by importance.

    Aimin 2026-12-11: every shot the same length is monotonous --
    a great kill gets a longer shot, an ordinary one a shorter
    shot.  Multi-kills (2+ kill-role events) run longest, a single
    kill keeps the preference lengths, assist/death-only scenes
    run shortest.  The finale keeps its long-tail post cap
    (FINALE_POST_SECONDS) regardless; only its pre-roll scales.
    Pure function of the group's roles.
    """
    if roles is None or isinstance(roles, (str, bytes)):
        raise PlanError("場面の役割一覧が不正です")
    roles = list(roles)
    if not isinstance(preferences, Preferences):
        raise PlanError("制作設定（Preferences）が不正です")
    kills = roles.count("kill")
    # fix43 (0026 analysis): caps now span the 3.5-6.5s target
    # range; target_shot_seconds picks the actual length inside
    # them, so uniform ~4.7s shots no longer happen.
    if kills >= 3:
        pre_scale, post_scale = 1.25, 1.5
    elif kills == 2:
        pre_scale, post_scale = 1.15, 1.4
    elif kills == 1:
        pre_scale, post_scale = 1.05, 1.3
    else:
        pre_scale, post_scale = 0.675, 0.8
    pre = preferences.pre * pre_scale
    post = (FINALE_POST_SECONDS if is_finale
            else min(3.0, preferences.post * post_scale))
    return pre, post


def target_shot_seconds(roles, energy=0.5, index=0, is_finale=False):
    """Desired shot length 3.5-6.5s by importance (fix43).

    0026 measured 17/18 shots at 4.57-4.78s: beat scoring
    preferred the maximum pre/post every time.  Strong kills
    run long, ordinary kills follow music energy, assist/death
    scenes run shortest; a small deterministic cycle keeps even
    same-tier shots from landing identical.  The finale target
    is the top of the range (its linger tail may exceed it when
    material/music allow)."""
    roles = list(roles or ())
    kills = roles.count("kill")
    try:
        energy = float(energy)
    except (TypeError, ValueError):
        energy = 0.5
    if not isfinite(energy):
        energy = 0.5
    energy = max(0.0, min(1.0, energy))
    # fix46 harsh review: long takes (lolnam 15-30s scenes,
    # janetto 24s one-cut) -- fewer, longer shots.
    # fix54 density (Gemini/ChatGPT/Genspark/Claude harsh reviews:
    # ~85% of the 2113 replay-only cut was not kill action --
    # long lead-ins, travel between kills, 4.3s empty finale).
    # Shots tighten around the kill; match time still only moves
    # forward and the mixed version stays recording-main.
    # fix56 density: one kill 3.2-3.8s (perfect-10 proposal
    # 2.2-3.8s, floored by the existing >=3.2s density contract
    # and the ~1s kill-visibility protection on both sides);
    # multi-kill / finale keep longer takes so successive kills
    # and the linger stay readable.
    if is_finale:
        target = 5.0
    elif kills >= 3:
        target = 6.5
    elif kills == 2:
        target = 5.6
    elif kills == 1:
        target = 3.25 + 0.45 * energy
        target += (-0.10, 0.08, -0.05, 0.10)[int(index or 0) % 4]
        return round(max(3.2, min(3.8, target)), 3)
    else:
        target = 3.2
    target += (-0.30, 0.20, -0.15, 0.30)[int(index or 0) % 4]
    return round(max(3.2, min(6.8, target)), 3)


class PlanError(ValueError):
    """An explicit HOLD, never a guess at missing event/beat evidence."""


def number(value, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
        raise PlanError(f"{label}: finite number required")
    return float(value)


def frame(value: float) -> int:
    return round(number(value, "time") * FPS)


def ident(value) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise PlanError("invalid identifier")
    return value.strip()


def norm(value: str) -> str:
    return "".join(value.split()).casefold() if isinstance(value, str) else ""


@dataclass(frozen=True)
class Sync:
    """Two explicit match/recording anchors; refuse non-unit or unstable timebases."""
    match0: float
    video0: float
    match1: float
    video1: float

    def __post_init__(self):
        m0,v0,m1,v1 = (number(x,"sync") for x in (self.match0,self.video0,self.match1,self.video1))
        if min(m0,v0) < 0 or m1-m0 < 5 or v1-v0 <= 0:
            raise PlanError("need two ordered sync anchors at least 5 seconds apart")
        if not .995 <= (v1-v0)/(m1-m0) <= 1.005:
            raise PlanError("recording clock drift exceeds 0.5%; re-check anchors")

    def to_video(self, match_time):
        t = number(match_time,"event time")
        if not self.match0 <= t <= self.match1:
            raise PlanError("event outside verified sync anchors")
        return self.video0 + (t-self.match0)*(self.video1-self.video0)/(self.match1-self.match0)

    def to_match(self, video_time):
        return self.match0 + (video_time-self.video0)*(self.match1-self.match0)/(self.video1-self.video0)


@dataclass(frozen=True)
class Impact:
    event_id: str
    match_time: float
    video_frame: int
    role: str
    victim: str = ""
    killer: str = ""


def _beat_period(beat_frames) -> float | None:
    """Mean inter-beat gap in frames (None when fewer than two beats)."""
    if not beat_frames or len(beat_frames) < 2:
        return None
    diffs = [b - a for a, b in zip(beat_frames, beat_frames[1:]) if b > a]
    if not diffs:
        return None
    return sum(diffs) / len(diffs)


def _median(values):
    vals = sorted(values)
    if not vals:
        return None
    mid = len(vals) // 2
    return vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2.0


def shot_strength(roles, match_times=(), index=0, total=1,
                  is_finale=False, prev_kill_time=None, energy=None):
    """Differentiated shot strength (fix56 P4).

    0153: every shot scored 2.01 (2.0 per single kill + 0.01) so
    highlight selection could not discriminate.  Strength now
    also carries kill density inside the group, momentum from
    the previous kill (short gap = hotter), position ramp
    towards the finale, the finale bonus itself and, when
    known, music energy.  Four single kills at different match
    times / positions therefore never tie.
    """
    roles = list(roles or ())
    kills = roles.count("kill")
    score = (2.0 * kills + 0.5 * roles.count("assist")
             - 1.0 * roles.count("death") + 0.01 * len(roles))
    times = [float(t) for t in (match_times or ())
             if isinstance(t, (int, float)) and isfinite(float(t))]
    if kills >= 2 and len(times) >= 2:
        span = max(times) - min(times)
        # Chained kills: tighter chain, stronger scene.
        score += 0.45 / (1.0 + span / 2.0)
    if prev_kill_time is not None and times:
        gap = min(times) - float(prev_kill_time)
        if gap > 0:
            # Momentum decays over ~90s of match time.
            score += 0.35 / (1.0 + gap / 30.0)
    total = max(1, int(total or 1))
    if total > 1:
        score += 0.30 * (max(0, int(index or 0)) / (total - 1))
    if is_finale:
        score += 0.60
    if energy is not None:
        try:
            score += 0.40 * max(0.0, min(1.0, float(energy)))
        except (TypeError, ValueError):
            pass
    return round(score, 4)


def resolve_octave_tempo(beat_times, downbeat_times=None,
                         beat_strengths=None):
    """Double-tempo (octave) judgement for BPM > 160 (fix56 P2).

    0153: Beat This! reported BPM 200 with downbeat gaps of
    2.38/2.36/2.34/1.18/1.18/2.36s -- i.e. a median of 8 beats
    per bar, the signature of eighth-note beats at a true
    ~100 BPM.  The half-tempo candidate (every other beat, phase
    chosen by downbeat alignment / beat strength) is scored
    against the full tempo on beats-per-bar (ideal 4), BPM prior
    (90-150 preferred) and alternating beat strength when
    supplied.  Halving requires positive evidence (downbeats or
    strengths) and a clear margin, so a genuine fast song with
    4 beats per bar keeps its tempo.  Pure function; returns a
    JSON-able record including the chosen beat list.
    """
    beats = sorted({float(b) for b in (beat_times or ())
                    if isinstance(b, (int, float))
                    and not isinstance(b, bool) and isfinite(float(b))
                    and float(b) >= 0})
    record = {"evaluated": False, "halved": False, "bpm": None,
              "chosen_bpm": None, "beats": beats, "reason": ""}
    if len(beats) < 4:
        record["reason"] = "ビート不足のため倍テンポ判定なし"
        return record
    gaps = [b - a for a, b in zip(beats, beats[1:]) if b > a]
    median_gap = _median(gaps)
    if not median_gap or median_gap <= 0:
        record["reason"] = "ビート間隔が読めないため倍テンポ判定なし"
        return record
    bpm = 60.0 / median_gap
    record.update({"evaluated": True, "bpm": round(bpm, 3),
                   "chosen_bpm": round(bpm, 3)})
    if bpm <= 160.0:
        record["reason"] = f"BPM {bpm:.0f} は160以下のため半分候補なし"
        return record
    downbeats = sorted({float(d) for d in (downbeat_times or ())
                        if isinstance(d, (int, float))
                        and not isinstance(d, bool)
                        and isfinite(float(d)) and float(d) >= 0})
    strengths = None
    if beat_strengths is not None:
        vals = [float(s) for s in beat_strengths
                if isinstance(s, (int, float)) and isfinite(float(s))]
        if len(vals) == len(beats):
            strengths = vals
    if len(downbeats) < 2 and strengths is None:
        record["reason"] = ("BPM>160だがダウンビート／ビート強度の"
                            "証拠がないため倍テンポと断定しない")
        return record

    def _phase_score(phase):
        cand = beats[phase::2]
        aligned = sum(1 for d in downbeats
                      if cand and min(abs(d - c) for c in cand) <= 0.09)
        strength = (sum(strengths[phase::2]) if strengths else 0.0)
        return (aligned, strength)

    phase = max((0, 1), key=_phase_score)
    half_beats = beats[phase::2]

    def _score(candidate_bpm, candidate_gap):
        score = 0.0
        # BPM prior: montage music mostly lives at 90-150.
        if candidate_bpm > 150.0:
            score -= 1.2 * log2(candidate_bpm / 150.0)
        elif candidate_bpm < 80.0:
            score -= 1.2 * log2(80.0 / candidate_bpm)
        beats_per_bar = None
        if len(downbeats) >= 2:
            down_gaps = [b - a for a, b in zip(downbeats, downbeats[1:])
                         if b > a]
            median_down = _median(down_gaps)
            if median_down:
                beats_per_bar = median_down / candidate_gap
                # Ideal 4 beats/bar; 8 (double tempo) or 2 (half
                # of a genuine fast song) are both penalised.
                score -= 2.0 * abs(log2(max(beats_per_bar, 0.25) / 4.0))
                # Downbeat-gap regularity (CV) is tempo-invariant,
                # but gaps that are not whole bars at this tempo
                # count against it.
                bar = 4.0 * candidate_gap
                residual = [abs(g / bar - round(g / bar))
                            for g in down_gaps]
                score -= 0.8 * (sum(residual) / len(residual))
        return score, beats_per_bar

    full_score, full_bpb = _score(bpm, median_gap)
    half_score, half_bpb = _score(bpm / 2.0, median_gap * 2.0)
    alternation = None
    if strengths:
        strong = strengths[phase::2]
        weak = strengths[1 - phase::2]
        if strong and weak and sum(strong) > 0:
            alternation = (sum(weak) / len(weak)) / (sum(strong)
                                                      / len(strong))
            # Weak off-beats support halving; equally strong
            # off-beats are a genuine fast tempo.
            if alternation <= 0.65:
                half_score += 0.8
            elif alternation >= 0.85:
                full_score += 0.8
    record.update({
        "full_score": round(full_score, 4),
        "half_score": round(half_score, 4),
        "beats_per_bar_full": (round(full_bpb, 3)
                               if full_bpb else None),
        "beats_per_bar_half": (round(half_bpb, 3)
                               if half_bpb else None),
        "alternation_ratio": (round(alternation, 4)
                              if alternation is not None else None),
        "half_phase": phase,
    })
    if half_score > full_score + 0.35 and len(half_beats) >= 4:
        record.update({
            "halved": True, "chosen_bpm": round(bpm / 2.0, 3),
            "beats": half_beats,
            "reason": (f"BPM {bpm:.0f} は倍テンポ疑い："
                       f"1小節{full_bpb:.1f}拍→半分で{half_bpb:.1f}拍、"
                       f"BPM {bpm / 2.0:.0f} を採用"
                       if full_bpb else
                       f"BPM {bpm:.0f} は倍テンポ疑い："
                       f"弱拍の強さ比から BPM {bpm / 2.0:.0f} を採用"),
        })
    else:
        record["reason"] = (f"BPM {bpm:.0f} は倍テンポ候補を評価したが"
                            "元のテンポを維持")
    return record


def snap_frame_to_grid(value, grid_frames, lo, hi, max_shift):
    """Nearest grid frame to ``value`` inside [lo, hi] (fix56 P2).

    Returns (frame, shifted_by); the original value is kept when
    no grid frame is reachable without breaking the shot-length
    constraints [lo, hi] or shifting more than ``max_shift``.
    """
    value = int(value)
    best = None
    for g in grid_frames or ():
        g = int(g)
        if lo <= g <= hi and abs(g - value) <= max_shift:
            if best is None or abs(g - value) < abs(best - value):
                best = g
    if best is None:
        return value, 0
    return best, best - value


def estimate_subject_height_pct(distance_units, fov_deg,
                                champion_height_units=190.0):
    """Projected subject height % of frame (occupancy solver).

    Pinhole projection: pct = h / (2 * d * tan(fov/2)) * 100.
    Used to record an occupancy estimate in the plan/diagnostics;
    it is an estimate from planned distance/FOV, not a measured
    bounding box.
    """
    from math import tan, radians
    d = float(distance_units)
    fov = float(fov_deg)
    if d <= 0 or not 5.0 < fov < 170.0:
        raise PlanError("占有率推定の距離／FOVが不正です")
    return round(100.0 * float(champion_height_units)
                 / (2.0 * d * tan(radians(fov) / 2.0)), 2)


def solve_distance_for_occupancy(target_pct, fov_deg,
                                 champion_height_units=190.0):
    """Distance (units) that projects the subject to target_pct."""
    from math import tan, radians
    pct = float(target_pct)
    fov = float(fov_deg)
    if pct <= 0 or not 5.0 < fov < 170.0:
        raise PlanError("占有率ソルバーの目標／FOVが不正です")
    return round(100.0 * float(champion_height_units)
                 / (2.0 * pct * tan(radians(fov) / 2.0)), 1)


def build_time_warp_snap(anchor_output, output_start, output_end,
                         strong_beat_frames, beat_frames=()):
    """Time-warp snap record for one shot (fix56 P2).

    Stretching the 1.5s before the kill at 0.88-1.12x (preferred,
    Claude proposal) -- expanding to 0.85-1.35x only when needed
    (Gemini proposal) -- moves the impact frame onto the nearest
    reachable strong beat/downbeat.  The shot IN/OUT do not move:
    the segment before the warp window (dead/approach time,
    compressed 2.5-4x when it is dead time) absorbs the opposite
    shift, falling back to the post-kill segment.  Rendering
    applies ``segments`` (source/output seconds relative to the
    shot); the planner itself keeps 1x frame timing, so this is
    a recorded, renderable instruction, not yet-applied warp.
    Target: impact within one frame (+/-16.6ms) of the strong
    beat; cuts stay on the beat grid.
    """
    anchor = int(anchor_output)
    start, end = int(output_start), int(output_end)
    window = int(round(WARP_WINDOW_SECONDS * FPS))
    # Reachable delta range at the widest allowed stretch.
    lo_speed, hi_speed = WARP_SPEED_RANGE
    max_delta = int(round(window / lo_speed)) - window   # slower: later
    min_delta = int(round(window / hi_speed)) - window   # faster: earlier
    candidates = []
    for kind, grid in (("downbeat_or_strong", strong_beat_frames),
                       ("beat", beat_frames)):
        for g in grid or ():
            delta = int(g) - anchor
            if min_delta <= delta <= max_delta:
                candidates.append((0 if kind != "beat" else 1,
                                   abs(delta), int(g), kind, delta))
        if candidates:
            break
    record = {
        "schema": "AC_TIME_WARP_SNAP_V1",
        "applied_in_plan": False,
        "render_instruction": True,
        "anchor_output_frame": anchor,
        "target_frame": anchor,
        "target_kind": "none",
        "delta_frames": 0,
        "residual_ms": None,
        "tolerance_ms": round(BEAT_SYNC_TOLERANCE_MS, 2),
        "within_tolerance": False,
        "warp_window_seconds": WARP_WINDOW_SECONDS,
        "speed": 1.0,
        "speed_range_preferred": [0.88, 1.12],
        "speed_range_max": list(WARP_SPEED_RANGE),
        "expanded_beyond_preferred": False,
        "segments": [],
        "reason": "",
    }
    if not candidates:
        record["reason"] = ("届く強拍／ダウンビートがないため"
                            "タイムワープ吸着なし（通常ビート着弾）")
        return record
    _, _, target, kind, delta = min(candidates)
    out_window = window + delta
    speed = window / out_window if out_window > 0 else 1.0
    record.update({
        "target_frame": target, "target_kind": kind,
        "delta_frames": delta,
        "residual_ms": 0.0, "within_tolerance": True,
        "speed": round(speed, 4),
        "expanded_beyond_preferred": not (0.88 <= speed <= 1.12),
    })
    # Segments relative to shot start (seconds).  Source timing
    # is the current 1x plan; output timing is post-warp.
    anchor_rel = anchor - start
    warp_src_start = max(0, anchor_rel - window)
    warp_src_len = anchor_rel - warp_src_start
    warp_out_len = warp_src_len + delta
    pre_src_len = warp_src_start
    post_src_len = max(0, (end - start) - anchor_rel)
    # Compensation absorbs -delta outside the warp window so
    # IN/OUT stay put; prefer the pre-window (dead/approach).
    comp_pre = 0
    comp_post = 0
    need = -delta
    if need != 0:
        if pre_src_len >= abs(need) + 12:
            comp_pre = need
        elif post_src_len >= abs(need) + 12:
            comp_post = need
        else:
            record["reason"] = ("吸着の補償区間が不足するため"
                                "タイムワープ吸着なし")
            record.update({"target_frame": anchor,
                           "target_kind": "none", "delta_frames": 0,
                           "within_tolerance": False, "speed": 1.0})
            return record
    dead_src = max(0.0, pre_src_len / FPS - ACTION_LEAD_SECONDS)
    segments = []
    src_cursor = out_cursor = 0
    if pre_src_len > 0:
        out_len = pre_src_len + comp_pre
        segments.append({
            "kind": "dead_or_approach",
            "source_start_s": 0.0,
            "source_end_s": round(pre_src_len / FPS, 4),
            "output_start_s": 0.0,
            "output_end_s": round(out_len / FPS, 4),
            "speed": round(pre_src_len / out_len, 4) if out_len else 1.0,
            "dead_seconds_source": round(dead_src, 3),
            "dead_compression_range": list(DEAD_COMPRESSION_RANGE),
        })
        src_cursor += pre_src_len
        out_cursor += out_len
    segments.append({
        "kind": "pre_kill_warp",
        "source_start_s": round(src_cursor / FPS, 4),
        "source_end_s": round((src_cursor + warp_src_len) / FPS, 4),
        "output_start_s": round(out_cursor / FPS, 4),
        "output_end_s": round((out_cursor + warp_out_len) / FPS, 4),
        "speed": round(warp_src_len / warp_out_len, 4)
        if warp_out_len else 1.0,
    })
    src_cursor += warp_src_len
    out_cursor += warp_out_len
    if post_src_len > 0:
        out_len = post_src_len + comp_post
        segments.append({
            "kind": "post_kill",
            "source_start_s": round(src_cursor / FPS, 4),
            "source_end_s": round((src_cursor + post_src_len) / FPS, 4),
            "output_start_s": round(out_cursor / FPS, 4),
            "output_end_s": round((out_cursor + out_len) / FPS, 4),
            "speed": round(post_src_len / out_len, 4) if out_len else 1.0,
        })
    record["segments"] = segments
    record["reason"] = (
        f"キル前{WARP_WINDOW_SECONDS:.1f}秒を{speed:.2f}倍に伸縮して"
        f"着弾を{'ダウンビート／強拍' if kind != 'beat' else 'ビート'}"
        f"へ吸着（誤差0ms目標／許容±{BEAT_SYNC_TOLERANCE_MS:.1f}ms、"
        "カットIN/OUTは不変）")
    return record


def impacts(events: Iterable[dict], aliases: Iterable[str], sync: Sync, total_frames: int,
              exclude_event_ids=None):
    """Use existing scanner's normalized ChampionKill events, not guessed vision labels.

    exclude_event_ids (optional): event ids (int or str) the user
    unchecked in the kill list. Those kills are skipped here, so they
    never enter the plan. The scanner export file itself is NOT
    filtered (the filming identity check needs the full match set);
    the exclusion is applied at the plan level only. An excluded
    event never enters the seen/pair dedup, so it cannot suppress a
    later kill with the same killer/victim pair.
    """
    if not isinstance(sync, Sync):
        raise PlanError("同期情報（Sync）が不正です")
    if type(total_frames) is not int or total_frames <= 0:
        raise PlanError("録画のフレーム数が不正です")
    if events is None or isinstance(events, (str, bytes, dict)):
        raise PlanError("イベント一覧が不正です")
    if aliases is None or isinstance(aliases, (str, bytes)):
        raise PlanError("対象プレイヤーの名前一覧が不正です")
    aliases = list(aliases)
    if not aliases or any(not isinstance(a, str) or not a.strip()
                           for a in aliases):
        raise PlanError("対象プレイヤーの名前が空です")
    names = {norm(x) for x in aliases if norm(x)}
    if not names:
        raise PlanError("target player alias required")
    excluded = set()
    if exclude_event_ids:
        if isinstance(exclude_event_ids, (str, bytes)):
            raise PlanError("除外イベントID一覧が不正です")
        for raw_id in exclude_event_ids:
            text = str(raw_id).strip()
            if text:
                excluded.add(text)
    seen = set()
    pairs = {}
    result = []
    events=list(events)
    if any(not isinstance(raw,dict) for raw in events):raise PlanError("invalid event row")
    for raw in sorted(events, key=lambda r: number(r.get("time"), "event time")):
        killer, victim = norm(raw.get("killer")), norm(raw.get("victim"))
        assists = raw.get("assisters", [])
        if not killer or not victim or not isinstance(assists, list) \
                or any(not isinstance(a, str) or not a.strip()
                       for a in assists):
            raise PlanError("malformed normalized ChampionKill")
        role = "kill" if killer in names else "death" if victim in names else "assist" if names.intersection(norm(a) for a in assists) else ""
        if not role:
            continue
        t = number(raw["time"],"event time")
        # A recording may cover only a known part of the match.
        if not sync.match0 <= t <= sync.match1:
            continue
        value=raw.get("event_id")
        if type(value) is not int or value<0:raise PlanError("valid scanner event id required")
        event_id=ident(str(value))
        if event_id in excluded:
            continue
        if event_id in seen:
            continue
        seen.add(event_id)
        pair = (killer,victim)
        if pair in pairs and t-pairs[pair] <= 1.5:
            continue
        pairs[pair] = t
        f = frame(sync.to_video(t))
        if not 0 <= f < total_frames:
            raise PlanError("mapped event outside recording")
        result.append(Impact(event_id,t,f,role,
                             victim=str(raw.get("victim") or ""),
                             killer=str(raw.get("killer") or "")))
    return result


@dataclass(frozen=True)
class Preferences:
    # Longer lead-in (Aimin 2026-12-12: 3-5s before the kill is
    # fine).  Single kill pre=4.0s, multi-kill 5.0s (x1.25),
    # assist/death-only 3.2s (x0.8) via importance_lengths.  The
    # planner clamps to available source/music, and clip sources
    # trim to the clip range, so a short material just shortens
    # the lead-in instead of failing.
    pre: float = 3.2  # fix54: shorter lead-in (density; was 5.0 fix46)
    # Short post-kill tail (Aimin 2026-12-12: about 1s after the
    # kill, then move to the next scene).  Importance scaling
    # still applies (multi-kill 1.5s, assist/death-only 0.8s);
    # only the finale keeps its long linger
    # (FINALE_POST_SECONDS in importance_lengths).
    post: float = 1.0
    group_gap: float = 2.2
    camera_intensity: float = .7
    grade: float = .28
    include_deaths: bool = False
    # Kill scenes only by default (Aimin 2026-12-11): assist scenes
    # enter the plan only when explicitly enabled.  The GUI checkbox
    # previously filtered only the kill list, not the plan, so
    # assists leaked into production.
    include_assists: bool = False

    def __post_init__(self):
        for name,lo,hi in (("pre",.5,5),("post",.5,3),("group_gap",.5,5),
                           ("camera_intensity",0,1),("grade",0,1)):
            if not lo <= number(getattr(self,name),name) <= hi:
                raise PlanError(f"{name}: outside supported range")
        if type(self.include_deaths) is not bool:
            raise PlanError("include_deaths must be boolean")
        if type(self.include_assists) is not bool:
            raise PlanError("include_assists must be boolean")


@dataclass(frozen=True)
class Shot:
    shot_id: str
    source_start: int
    source_end: int
    output_start: int
    output_end: int
    anchor_event: str
    anchor_output: int
    events: tuple[dict, ...]
    camera: dict
    grade: float
    # True only for the final shot whose anchor beat landed within
    # one beat period of the drop (climax alignment, design sec. 4).
    climax_aligned: bool = False
    # True for the final shot when it received the long janetto-style
    # tail (post-kill linger); render uses it for the slow fade-out.
    finale_tail: bool = False
    # fix56: differentiated strength (shot_strength) and the
    # renderable time-warp snap record (build_time_warp_snap).
    strength: float = 0.0
    time_warp_snap: dict = field(default_factory=dict)


def _camera(group, sync, start, end, intensity, energy, index,
            is_finale=False):
    """Existing CameraPlan.scene_keyframes schema: offsets relative to first kill.
    Request only; no visual or live world-coordinate claim.

    fix56 P1/P4: four-phase camera (引き静 WIDE -> 加速寄り
    TRACK/ACTION -> 保持 IMPACT/CONFIRM -> 戻し EXIT).  The kill
    keyframe now uses the full validated zoom/FOV envelope
    (zoom <=12, FOV >=-7; capture_bridge caps) instead of the
    old ~7 zoom / -2.3 FOV that left the subject at 5-15% of
    frame height: zoom 12 closes distance to x0.88 and FOV -7
    narrows the frame, together ~20% larger subject at the kill
    before the sequence-capture kill push-in (x0.82) and victim
    pull-back multiply on top, so a separated victim is still
    pulled back into frame downstream.  Multi-kill keeps a
    visibility margin (zoom 8.5-10, FOV -3.5) instead of the old
    near-zero push.  The approach is quiet then accelerating:
    intro zoom 2, approach point (-0.9s) at 45% of the kill
    zoom, kill at 100% -- 緩急 instead of a constant drift.
    Elevation/pitch/FOV targets, focus weights, spring damping
    and the occupancy estimate are recorded for the filming /
    diagnostics layers (scene_keyframes can only carry
    yaw/zoom/fov; see the fix56 report for the downstream
    changes needed to honour the rest).
    """
    first = group[0].match_time
    begin = sync.to_match(start/FPS)-first
    finish = sync.to_match(end/FPS)-first
    events = [e.match_time-first for e in group]
    roles = [e.role for e in group]
    kills = roles.count("kill")
    multi = kills >= 2
    amp_cycle = (1.0, 0.7, 1.15, 0.85)
    amp = intensity*(.65+.35*energy)*(0.8 if multi else 1) \
        * amp_cycle[index % len(amp_cycle)]
    direction = 1
    yaw = direction*min(45., 35.*amp)
    if kills == 0:
        zoom_kill, fov_kill = 6.0, -2.0
    elif multi:
        zoom_kill = min(8.0, 7.0 + 1.0*amp)  # fix58: was 8.5-10
        fov_kill = -3.5
    elif is_finale:
        zoom_kill, fov_kill = 8.0, -4.0  # fix58: was 12/-7 (stacked zoom jump)
    else:
        zoom_kill = min(8.0, 7.0 + 1.0*amp)  # fix58: was 10.5-12
        fov_kill = -3.5 - min(0.5, 0.5*amp)  # fix58: was -6..-7
    zoom_intro, fov_intro = 2.0, -1.0
    points = [(begin, -yaw*.2, zoom_intro, fov_intro)]
    # Quiet approach point: 45% of the push by -0.9s, the rest
    # accelerates into the kill (kill zoom-in design 120-220ms
    # for the final punch is recorded below; the keyframe
    # envelope rate cap is zoom 40/s).
    approach_t = events[0] - 0.9
    if approach_t > begin + 0.04:
        points.append((approach_t, yaw*.15,
                       zoom_intro + (zoom_kill-zoom_intro)*.45,
                       fov_intro + (fov_kill-fov_intro)*.45))
    for j,t in enumerate(events):
        # Later kills in a chain push slightly harder; the last
        # (anchor) kill is the closest framing.
        share = 0.85 + 0.15*(j+1)/len(events) if multi else 1.0
        points.append((t, yaw*(.3+.7*(j+1)/len(events)),
                       zoom_kill*share, fov_kill*share))
    if is_finale:
        # Finale pull-back through the linger, but not so far
        # that the subject shrinks back to a dot (was zoom -12).
        points.append((finish,yaw*.65,-10.,4.))
    else:
        # EXIT: ease back only part-way so the tail stays framed.
        points.append((finish,yaw*.65,4.,-2.))
    keys = []
    for t,y,z,f in points:
        z = max(-12., min(8., z)); f = max(-4., min(7., f))  # fix58 caps
        y = max(-45., min(45., y))
        if keys and t-keys[-1]["time"] < .04:
            continue
        if keys:
            # Stay inside the validated keyframe rate envelope
            # (capture_bridge: yaw 90/s, zoom 40/s, fov 25/s)
            # even when material edges shorten a phase.
            dt = t - keys[-1]["time"]
            for name, value, limit in (("yaw", y, 85.), ("zoom", z, 38.),
                                       ("fov", f, 23.)):
                prev = keys[-1][name]
                value = max(prev - limit*dt, min(prev + limit*dt, value))
                if name == "yaw": y = value
                elif name == "zoom": z = value
                else: f = value
        keys.append({"time":round(t,5),"yaw":round(y,4),"zoom":round(z,4),"fov":round(f,4)})
    # Occupancy solver record: distance that projects the
    # subject to the phase targets at the phase FOV targets.
    occupancy = {
        "basis": "projection_estimate_not_measured_bbox",
        "champion_height_units": 190.0,
        "wide_target_pct": [12.0, 18.0],
        "kill_target_pct": list(SUBJECT_HEIGHT_TARGET_PCT),
        "wide_distance_units": solve_distance_for_occupancy(
            15.0, CAMERA_FOV_TARGET_DEG["intro"]),
        "kill_distance_units": solve_distance_for_occupancy(
            30.0, CAMERA_FOV_TARGET_DEG["kill"]),
        "kill_estimate_pct_at_solved_distance":
            estimate_subject_height_pct(
                solve_distance_for_occupancy(
                    30.0, CAMERA_FOV_TARGET_DEG["kill"]),
                CAMERA_FOV_TARGET_DEG["kill"]),
    }
    # Camera state machine intervals (seconds rel. first event).
    last_event = events[-1] if events else 0.0
    states = [
        {"state": "WIDE", "phase_ja": "引き静",
         "start_s": round(begin, 4),
         "end_s": round(min(approach_t, last_event), 4)},
        {"state": "TRACK", "phase_ja": "加速寄り",
         "start_s": round(min(approach_t, last_event), 4),
         "end_s": round(events[0] - 0.35, 4) if events else round(begin, 4)},
        {"state": "ACTION", "phase_ja": "加速寄り",
         "start_s": round(events[0] - 0.35, 4) if events else round(begin, 4),
         "end_s": round(last_event, 4)},
        {"state": "IMPACT", "phase_ja": "保持",
         "start_s": round(last_event, 4),
         "end_s": round(min(finish, last_event + 0.4), 4)},
        {"state": "CONFIRM", "phase_ja": "保持",
         "start_s": round(min(finish, last_event + 0.4), 4),
         "end_s": round(min(finish, last_event + 1.0), 4)},
        {"state": "EXIT", "phase_ja": "戻し",
         "start_s": round(min(finish, last_event + 1.0), 4),
         "end_s": round(finish, 4)},
    ]
    _cursor = begin
    for _state in states:
        _state["start_s"] = round(max(_cursor, _state["start_s"]), 4)
        _state["end_s"] = round(max(_state["start_s"],
                                    min(finish, _state["end_s"])), 4)
        _cursor = _state["end_s"]
    return {"status":"PLANNED_NOT_CAPTURED", "style":"third_cinema",
            "target_lock":True,"first_event_match_time":first,
            "capture_start_match_time":round(sync.to_match(start/FPS),5),
            "capture_end_match_time":round(sync.to_match(end/FPS),5),
            "scene_keyframes":keys,"speed_policy":"existing_calibrated_camera",
            "requires_windows_visual_qa":True,
            # fix56 camera design values for filming/diagnostics.
            "subject_height_target_pct": list(SUBJECT_HEIGHT_TARGET_PCT),
            "kill_zoom": round(zoom_kill, 4),
            "kill_fov_delta": round(fov_kill, 4),
            "kill_zoom_in_ms": [120, 220],
            "approach": "quiet_then_accelerate",
            "pitch_target_deg": dict(CAMERA_PITCH_TARGET_DEG),
            "fov_target_deg": dict(CAMERA_FOV_TARGET_DEG),
            "occlusion_elevation_floor_deg": {
                "intro": OCCLUSION_FLOOR_INTRO_DEG,
                "approach": OCCLUSION_FLOOR_APPROACH_DEG,
                "kill": OCCLUSION_FLOOR_KILL_DEG},
            "min_elevation_deg": OCCLUSION_FLOOR_APPROACH_DEG,
            "explicit_low_angle_respected": True,
            "focus_weights": dict(FOCUS_WEIGHTS),
            "spring_damping_zeta": CAMERA_SPRING_ZETA,
            "spring_zeta_range": [0.85, 1.0],
            "tracking_error_target_pct": 5.0,
            "abrupt_stop_forbidden": True,
            "occupancy_estimate": occupancy,
            "state_machine": states}


def evaluate_plan_quality(plan, judgment=None):
    """Self-scorer: measurement record + pass/fail (fix56).

    Measures what the plan itself can prove -- beat error,
    strength contrast, first/last kill placement, dead-time
    share, occupancy estimate presence, slow ratio when a
    judgment is supplied -- and returns a 0-10 estimate with
    explicit failures and next adjustments.  It does NOT claim
    visual quality (subject size / occlusion on real footage
    still need the PC test); occupancy here is the projection
    estimate recorded in the camera dict.  Regeneration is
    bounded: see regenerate_plan_bounded (max 3 attempts).
    """
    shots = plan.get("shots") or [] if isinstance(plan, dict) else []
    failures = []
    metrics = {}
    if not shots:
        return {"schema": "AC_PLAN_QUALITY_V1", "score_10": 0.0,
                "passed": False, "metrics": {},
                "failures": ["ショットがありません"],
                "next_adjustments": ["キル選択を確認"],
                "basis": "plan_measurement_not_visual_qa"}
    duration_s = (plan.get("duration_frames") or 0) / FPS
    alignment = plan.get("beat_alignment") or {}
    diffs = [abs(r.get("diff_ms")) for r in
             alignment.get("kill_hit_diff_ms") or []
             if isinstance(r, dict)
             and isinstance(r.get("diff_ms"), (int, float))]
    if diffs:
        within = sum(1 for d in diffs
                     if d <= BEAT_SYNC_TOLERANCE_MS + 0.05)
        metrics["beat_error_ms"] = {
            "max": round(max(diffs), 2),
            "mean": round(sum(diffs) / len(diffs), 2),
            "within_16_6ms_ratio": round(within / len(diffs), 3)}
        # 95% of cuts within ~17ms, kills within 33ms (Claude).
        if within / len(diffs) < 0.95 and max(diffs) > 33.0:
            failures.append(
                f"音ハメ誤差が大きい（最大{max(diffs):.1f}ms）")
    strengths = [sh.get("strength") for sh in shots
                 if isinstance(sh.get("strength"), (int, float))]
    if strengths:
        metrics["strength"] = {
            "values": strengths,
            "distinct": len(set(strengths)),
            "range": round(max(strengths) - min(strengths), 4),
            "finale_is_strongest": bool(
                strengths[-1] >= max(strengths))}
        if len(shots) >= 3 and len(set(strengths)) < len(strengths):
            failures.append("ショット強度に同点があり判別できない")
        if not metrics["strength"]["finale_is_strongest"]:
            failures.append("フィナーレが最強になっていない")
    anchors = [sh.get("anchor_output", 0) / FPS for sh in shots]
    metrics["first_kill_s"] = round(anchors[0], 3)
    metrics["last_kill_before_end_s"] = round(
        duration_s - anchors[-1], 3)
    if anchors[0] > 1.5:
        failures.append(
            f"最初のキルが{anchors[0]:.1f}秒と遅い（目標1.5秒以内）")
    if duration_s - anchors[-1] < 1.0:
        failures.append("最後のキル後の余韻が1.0秒未満")
    # Dead time: pre-kill beyond the action lead, as a share.
    dead = 0.0
    for sh in shots:
        pre = (sh.get("anchor_output", 0)
               - sh.get("output_start", 0)) / FPS
        dead += max(0.0, pre - ACTION_LEAD_SECONDS - 0.3)
    metrics["dead_ratio_estimate"] = round(
        dead / duration_s, 4) if duration_s else None
    if duration_s and dead / duration_s > 0.35:
        failures.append(
            f"無交戦（死に時間）の割合が高い"
            f"（推定{dead / duration_s * 100:.0f}%）")
    occ = [(sh.get("camera") or {}).get("occupancy_estimate")
           for sh in shots]
    metrics["occupancy_estimate_recorded"] = bool(
        occ and all(isinstance(o, dict) for o in occ))
    if not metrics["occupancy_estimate_recorded"]:
        failures.append("主役占有率の推定記録がない")
    warp = [sh.get("time_warp_snap") or {} for sh in shots]
    metrics["warp_snap_within_tolerance"] = sum(
        1 for w in warp if w.get("within_tolerance"))
    metrics["warp_snap_total"] = len(warp)
    if judgment is not None:
        rows = judgment.get("shots") or []
        tiers = [r.get("tier") for r in rows]
        slow = sum(1 for r in rows
                   if (r.get("slow_judgment") or {}).get("applied"))
        metrics["tier_counts"] = {t: tiers.count(t)
                                  for t in ("quiet", "medium", "hot")}
        metrics["slow_shots"] = slow
        if len(rows) >= 3 and len(set(tiers)) == 1:
            failures.append("全ショット同じ強さで強弱がない")
        if rows and slow > max(1, len(rows) // 3):
            failures.append(f"スローが{slow}ショットと多すぎる")
    score = 10.0 - 1.6 * len(failures)
    if diffs and max(diffs) > BEAT_SYNC_TOLERANCE_MS + 0.05:
        score -= 0.7
    adjustments = []
    for failure in failures:
        if "音ハメ" in failure:
            adjustments.append("強拍へのタイムワープ吸着を優先")
        elif "強度" in failure or "強弱" in failure:
            adjustments.append("強度差別化（キル間隔・位置・フィナーレ）")
        elif "最初のキル" in failure:
            adjustments.append("冒頭ショットの前ロールを短縮")
        elif "余韻" in failure:
            adjustments.append("フィナーレ後ロールを1.0秒以上確保")
        elif "死に時間" in failure:
            adjustments.append("無交戦区間を2.5-4倍圧縮／前ロール短縮")
        elif "スロー" in failure:
            adjustments.append("スローは強い場面だけに配給")
        elif "占有率" in failure:
            adjustments.append("占有率ソルバーで距離を再計算")
    return {"schema": "AC_PLAN_QUALITY_V1",
            "score_10": round(max(0.0, min(10.0, score)), 2),
            "passed": not failures,
            "metrics": metrics, "failures": failures,
            "next_adjustments": adjustments,
            "regeneration": {"max_attempts": 3,
                             "policy": "bounded_no_infinite_loop"},
            "basis": "plan_measurement_not_visual_qa"}


def regenerate_plan_bounded(make_fn, max_attempts=3):
    """Bounded regeneration loop (fix56 self-scorer).

    ``make_fn(attempt, adjustments)`` returns a plan dict.
    Attempts stop at the first passing quality record or after
    ``max_attempts`` (hard-capped at 3, never infinite).  The
    best-scoring plan is returned with the attempt history
    attached as plan["quality"]["regeneration"].
    """
    cap = max(1, min(3, int(max_attempts or 3)))
    history = []
    best = None
    adjustments = []
    for attempt in range(1, cap + 1):
        plan = make_fn(attempt, list(adjustments))
        quality = plan.get("quality") or evaluate_plan_quality(plan)
        plan["quality"] = quality
        history.append({"attempt": attempt,
                        "score_10": quality.get("score_10"),
                        "passed": bool(quality.get("passed")),
                        "failures": list(quality.get("failures")
                                         or [])})
        if best is None or (quality.get("score_10") or 0) >= \
                ((best.get("quality") or {}).get("score_10") or 0):
            best = plan
        if quality.get("passed"):
            break
        adjustments = list(quality.get("next_adjustments") or [])
    if best is not None:
        best.setdefault("quality", {})["regeneration"] = {
            "max_attempts": cap, "attempts": history,
            "policy": "bounded_no_infinite_loop"}
    return best


def make_plan(events, sync: Sync, video_frames: int, beat_times, music_frames: int,
              preferences=Preferences(), energy_at=None, climax_frame=None,
              downbeat_times=None):
    """Chronological non-overlapping source groups; align peak impact to actual beat.
    Each shot is a continuous 1x stretch, no warping or synthetic frames.

    climax_frame (output frame of the drop, or None) pulls ONLY the
    final group's anchor beat towards the drop (climax-drop-design.md
    section 4). None means exactly the old behaviour. A climax_frame
    outside [0, music_frames) is ignored the same way (the drop is
    outside the selected music section, so the finale falls back to
    plain beat alignment). The final shot records "climax_aligned"
    when its anchor beat landed within one beat period of the drop.

    Beat-alignment fallback tiers, per group: (A) a beat inside the
    normal pre-roll window; (B) a beat reached by extending the
    pre-roll up to EXTENDED_PRE_SECONDS before the first event
    (score-penalised, so A always wins when it exists); (C) a
    plain-timing shot at the normal pre/post lengths when no beat
    fits at all.  Output shots always stay gapless (the cursor only
    advances by whole shots), so music sync is never broken by a
    gap.  Fallback use is reported in plan["warnings"] (Japanese,
    with the numbers) and plan["beat_alignment"]; production only
    stops when there is no kill to show or every kill sits on the
    recording edge where no shot can be cut.
    """
    if type(video_frames) is not int or type(music_frames) is not int \
            or min(video_frames, music_frames) <= 0:
        raise PlanError("映像または楽曲の長さが不正です")
    if not isinstance(sync, Sync):
        raise PlanError("同期情報（Sync）が不正です")
    if not isinstance(preferences, Preferences):
        raise PlanError("制作設定（Preferences）が不正です")
    if events is None or isinstance(events, (str, bytes, dict)):
        raise PlanError("キルイベント一覧が不正です")
    events = list(events)
    if beat_times is None or isinstance(beat_times, (str, bytes, dict)):
        raise PlanError("ビート一覧が不正です（空の場合は空リストにしてください）")
    beat_times = list(beat_times)
    for beat in beat_times:
        number(beat, "beat time")
        if beat < 0:
            raise PlanError("ビート時刻が負です")
    if climax_frame is not None:
        climax_frame = int(round(number(climax_frame, "climax frame")))
    use_climax = (climax_frame is not None
                  and 0 <= climax_frame < music_frames)
    if not all(isinstance(e,Impact) and type(e.video_frame) is int
               and 0<=e.video_frame<video_frames
               and isinstance(e.event_id, str) and e.event_id.strip()
               and e.role in ("kill", "death", "assist")
               for e in events):
        raise PlanError("キルの位置が録画の範囲外です")
    for e in events:
        number(e.match_time, "event time")
    # fix56 P2: double-tempo judgement before anything uses the
    # beats.  BPM>160 with downbeat evidence of 8 beats/bar is
    # halved (0153: BPM200 -> 100); a genuine fast song with
    # 4 beats/bar is kept.  The float beat times are retained
    # so kill_hit_diff can be measured sub-frame instead of
    # quantising to exactly -16.7ms.
    if downbeat_times is not None:
        if isinstance(downbeat_times, (str, bytes, dict)):
            raise PlanError("ダウンビート一覧が不正です")
        for downbeat in downbeat_times:
            number(downbeat, "downbeat time")
            if downbeat < 0:
                raise PlanError("ダウンビート時刻が負です")
    octave = resolve_octave_tempo(
        beat_times, downbeat_times or ())
    beat_seconds = [b for b in octave["beats"]
                    if frame(b) < music_frames]
    downbeat_seconds = sorted({float(d)
                               for d in (downbeat_times or ())})
    # fix48 sync precision: picture leads the hit by 1 frame
    # (CS practice; kill frame placed 1 frame before the
    # measured attack reads as synchronous).
    raw_beat_frames = sorted(set(frame(x) for x in beat_seconds))
    beats = sorted({max(0, b - 1) for b in raw_beat_frames})
    beats = [b for b in beats if 0 <= b < music_frames]
    downbeats = sorted({frame(x) for x in downbeat_seconds})
    downbeats = [b for b in downbeats if 0 <= b < music_frames]
    downbeat_set = set(downbeats)
    # Strong beats: downbeats plus every 4th beat in downbeat
    # phase (bar heads), in anchor convention (beat frame - 1).
    # Without downbeats the phase is unknown, so only the beats
    # themselves are strong candidates for the warp snap.
    strong_beats = set()
    if downbeats and beats:
        for idx, b in enumerate(beats):
            if any(abs((b + 1) - d) <= 1 for d in downbeats):
                for j in range(idx % 4, len(beats), 4):
                    strong_beats.add(beats[j])
        strong_beats |= {max(0, d - 1) for d in downbeats}
    strong_beat_frames = sorted(strong_beats)
    beat_period = _beat_period(beats)
    selected = sorted((e for e in events
                       if (preferences.include_deaths or e.role!="death")
                       and (preferences.include_assists or e.role!="assist")),
                      key=lambda e:e.video_frame)
    music_seconds = music_frames / FPS
    first_beat_seconds = beats[0] / FPS if beats else None
    if not selected:
        raise PlanError(
            f"対象のキルが0件のため制作できません（イベント{len(events)}件／"
            f"ビート{len(beats)}個／楽曲区間{music_seconds:.1f}秒）。"
            "対象とキルの選択を確認してください")
    groups = []
    for e in selected:
        if groups and e.video_frame-groups[-1][-1].video_frame <= frame(preferences.group_gap):
            groups[-1].append(e)
        else:
            groups.append([e])
    # Split a chained group whose span alone cannot fit under the
    # shot cap (fix26-14): consecutive sub-shots keep every kill on
    # screen instead of one giant shot. The span budget leaves room
    # for the normal pre/post rolls inside MAX_SHOT_FRAMES.
    span_budget = MAX_SHOT_FRAMES - frame(preferences.pre) \
        - frame(max(preferences.post, 1.6))
    split_groups = []
    split_hi_caps = {}
    for group in groups:
        chunk = [group[0]]
        for e in group[1:]:
            if e.video_frame - chunk[0].video_frame > span_budget:
                # The head chunk must end before the next chunk's
                # first kill (source ranges never overlap), sharing
                # the gap between the boundary kills.
                gap = e.video_frame - chunk[-1].video_frame
                split_hi_caps[len(split_groups)] = \
                    chunk[-1].video_frame + max(1, gap // 2)
                split_groups.append(chunk)
                chunk = [e]
            else:
                chunk.append(e)
        split_groups.append(chunk)
    groups = split_groups
    # fix48 wave composition (Valorant/CS): open with the
    # second-best scene, close with the best.  Strength = kills
    # weighted over assists/deaths.  Only with >=3 scenes.
    # Central decision: reordering conflicts with the standing
    # policy that match time only moves forward, so the reorder
    # itself is DISABLED -- groups stay in match-time order and
    # only the would-be wave order is recorded for diagnostics.
    # fix56 P4: differentiated strengths for every group (also
    # recorded per shot), not only when wave order is computed.
    group_strengths = []
    _prev_kill_time = None
    for _gi, _group in enumerate(groups):
        group_strengths.append(shot_strength(
            [e.role for e in _group],
            [e.match_time for e in _group],
            index=_gi, total=len(groups),
            is_finale=_gi == len(groups) - 1,
            prev_kill_time=_prev_kill_time))
        _kills = [e.match_time for e in _group if e.role == "kill"]
        if _kills:
            _prev_kill_time = max(_kills)
    wave_order = None
    if len(groups) >= 3:
        ranked = sorted(range(len(groups)),
                        key=lambda i: (group_strengths[i], i))
        best, second = ranked[-1], ranked[-2]
        order = [second] + [i for i in range(len(groups))
                            if i not in (best, second)] + [best]
        wave_order = {"opening_group": second,
                      "closing_group": best,
                      "order": order,
                      "applied": False,
                      "reason": "match time moves forward only; "
                                "wave reorder recorded, not applied",
                      "strengths": group_strengths}
    shots=[]; omitted=[]; cursor=0; prev_source_end=0
    used_source_intervals=[]
    music_omitted = []
    aligned_shots=[]; extended_shots=[]; unaligned_shots=[]
    unaligned_event_ids=[]; max_extended_pre=0.0
    for i,group in enumerate(groups):
        # Prefer final kill for a combo payoff; all events remain represented.
        anchor = next((x for x in reversed(group) if x.role=="kill"),group[-1])
        first,last=group[0].video_frame,group[-1].video_frame
        is_last_group = i == len(groups) - 1
        # Shot length scales with scene importance (multi-kill
        # longest, assist/death-only shortest; finale tail kept).
        pre_seconds, post_cap = importance_lengths(
            [e.role for e in group], preferences,
            is_finale=is_last_group)
        # Wave order may revisit earlier match time; never let
        # source ranges overlap (same moment twice).
        _prev_end=max([b for a,b in used_source_intervals
                       if b<=first] or [0])
        lo=max(0,_prev_end,first-frame(pre_seconds))
        # Finale long tail (janetto analysis: ~6s linger after the
        # climax): the final group may run up to FINALE_POST_SECONDS
        # past its last kill when the recording and the music section
        # allow it; shorter material simply gives a shorter tail.
        # (post_cap already carries the finale tail / importance
        # scaling from importance_lengths above.)
        # Never plan past the verified sync anchors: filming
        # validation rejects shots outside them, and a finale tail
        # must not turn the last shot unfilmable.
        _next_start=min([a for a,b in used_source_intervals
                         if a>=last] or [video_frames])
        hi=min(video_frames,frame(sync.video1),last+frame(post_cap),
               _next_start)
        if i in split_hi_caps:
            hi=min(hi,split_hi_caps[i])
        if first<lo or hi<=last:
            omitted.extend(e.event_id for e in group);continue
        # The kill itself must be on screen with room around it
        # (Aimin 2026-12-11: the kill scene was not visible): keep at
        # least ~1s of footage on each side of the group whenever
        # the recording allows, instead of letting beat alignment
        # push the kill to a shot edge.
        min_before=anchor.video_frame-first+min(frame(1.0),first-lo)
        max_before=anchor.video_frame-lo
        min_after=last-anchor.video_frame+min(frame(1.0),hi-last)
        max_after=hi-anchor.video_frame
        # Tier B reach: pre-roll extended up to EXTENDED_PRE_SECONDS
        # before the group's first event, never overlapping the
        # previous shot's source range.
        lo_ext=max(0,_prev_end,first-frame(EXTENDED_PRE_SECONDS))
        max_before_ext=max(max_before,anchor.video_frame-lo_ext)
        # Music cap (fix26-14): never plan past the music section.
        # Hard minimums keep every event of the group inside the
        # shot; the ~1s protection (min_before/min_after) is shrunk
        # only when the remaining music forces it.
        hard_before = anchor.video_frame - first + 1
        hard_after = last - anchor.video_frame + 1
        remaining = music_frames - cursor
        if remaining < min_before + min_after:
            # This and every later group no longer fit in the music.
            for rest in groups[i:]:
                music_omitted.extend(e.event_id for e in rest)
            break
        # fix43: desired length for this scene (importance +
        # music energy at the approximate anchor + cycle).
        if energy_at is not None and not callable(energy_at):
            raise PlanError("楽曲エネルギー関数が不正です")
        _hint = number(energy_at((cursor+frame(3.0))/FPS),
                       "music energy") if energy_at else .5
        _hint = max(0., min(1., _hint))
        _roles = [e.role for e in group]
        _target = frame(target_shot_seconds(
            _roles, _hint, i, is_finale=is_last_group))
        _kills = _roles.count("kill")
        _post_want = frame(FINALE_POST_SECONDS if is_last_group
                           else 1.2 if _kills >= 2
                           else 1.0 if _kills == 1 else 0.8)
        _before_want = max(min_before, _target - _post_want)
        if i == 0:
            # First kill within 1.5s: cap the wanted lead-in
            # (kill-visibility minimum still wins if larger).
            _before_want = max(min_before,
                               min(_before_want, frame(1.5)))
        opts=[]
        if len(beats)>=3:
            for b in beats:
                before=b-cursor
                if before<min_before: continue
                if before>max_before_ext: break
                ends=[z for z in beats if b+min_after<=z<=b+max_after and z>cursor]
                if not ends:
                    # Last/source-edge shot may end off-beat, but the impact remains on beat.
                    ends=[min(music_frames,b+max_after)]
                for end in ends:
                    if end-b<min_after or end-cursor<frame(.7) or end>music_frames:continue
                    if end-cursor>MAX_SHOT_FRAMES:continue
                    score=(2.0*abs((end-cursor)-_target)
                           + abs(before-_before_want)
                           + 0.5*abs((end-b)-_post_want))
                    if strong_beats:
                        # Bar-head anchors read as musical phrases.
                        # The finale gets the strongest pull (drop on
                        # a downbeat); ordinary shots a smaller one.
                        # fix56: compare in anchor convention
                        # (beat-1); the old code compared b against
                        # raw downbeat frames and rarely matched.
                        if b in strong_beats:
                            score -= 90 if i == len(groups) - 1 else 45
                        # Cut OUT on a strong beat / downbeat too:
                        # IN is the previous OUT, so both cuts land
                        # on the beat grid.
                        if end in strong_beats:
                            score -= 36
                        if beat_period:
                            bar = 4 * beat_period
                            remainder = (end - cursor) % bar
                            score += min(remainder, bar - remainder) * 0.08
                    # fix56 pacing: first kill within 1.5s of the
                    # start, last kill at least 1.0s before the
                    # end (linger), waste kept low.  Soft
                    # penalties: beat alignment / kill visibility
                    # still win when material forces a choice.
                    if i == 0 and b > frame(1.5):
                        score += 10.0 * (b - frame(1.5))
                    if is_last_group and end - b < frame(1.0):
                        score += 3.0 * (frame(1.0) - (end - b))
                    if before>max_before:
                        # Tier B: only when no normal-window beat fits.
                        score+=EXTENSION_PENALTY+4*(before-max_before)
                    if i == len(groups) - 1 and use_climax:
                        # Finale only: pull the anchor beat towards the drop.
                        score += CLIMAX_WEIGHT * abs(b - climax_frame)
                    opts.append((score,b,end))
        if opts:
            _,b,end=min(opts)
            extended = (b-cursor) > max_before
        else:
            # Tier C: plain timing at the normal pre/post lengths.
            # The kill is shown even though it cannot land on a beat;
            # the warning below says so with the numbers.
            before=min(max_before,max(min_before,_before_want))
            after=min(max_after,max(min_after,_post_want))
            # Cap by both the shot maximum and the remaining music
            # (fix26-14): shrink the tail first (a shorter finale
            # linger still beats none), then the pre-roll, down to
            # the hard minimums that keep the kill on screen. The
            # remaining-music check above guarantees the hard
            # minimums fit, so this shot always ends inside the
            # music and under MAX_SHOT_FRAMES.
            cap=min(MAX_SHOT_FRAMES,remaining)
            if before+after>cap:
                after=max(min_after,cap-before)
            if before+after>cap:
                before=max(min_before,cap-after)
            if before+after>cap:
                # Only reachable when the group span itself is near
                # the cap: shrink the ~1s protection, never the
                # events themselves (hard_before/hard_after).
                after=max(hard_after,cap-before)
                before=cap-after
            b=cursor+before; end=b+after; extended=False
            # fix56 cut snap: even in Tier C, move the OUT cut
            # to the nearest strong beat / beat within the
            # shot-length constraints (frame-exact, never
            # breaking min/max after or the music cap).
            _grid = strong_beat_frames or beats
            if _grid:
                end, _shift = snap_frame_to_grid(
                    end, _grid, b + min_after,
                    min(b + max_after, cursor + cap, music_frames),
                    max_shift=int(beat_period) if beat_period else 30)
        start=anchor.video_frame-(b-cursor)
        source_end=start+(end-cursor)
        if not(lo_ext<=start<=first<=last<source_end<=hi):
            raise PlanError("ショット区間の計算が不正です（内部エラー）")
        if energy_at is not None and not callable(energy_at):
            raise PlanError("楽曲エネルギー関数が不正です")
        strength=number(energy_at(b/FPS),"music energy") if energy_at else .5
        strength=max(0., min(1.,strength))
        aligned = bool(
            opts and i == len(groups) - 1 and use_climax
            and _beat_period(beats) is not None
            and abs(b - climax_frame) <= _beat_period(beats))
        shot_id=f"shot-{i+1:03d}"
        shot=Shot(shot_id,start,source_end,cursor,end,
                  anchor.event_id,b,tuple({"id":e.event_id,"role":e.role,
                    "match_time":e.match_time,"source_frame":e.video_frame,
                    "output_frame":cursor+e.video_frame-start,
                    "victim":e.victim,"killer":e.killer} for e in group),
                  _camera(group,sync,start,source_end,preferences.camera_intensity,strength,i,
                          is_finale=is_last_group),
                  round(preferences.grade*(.7+.3*strength),4),
                  climax_aligned=aligned,
                  finale_tail=bool(is_last_group
                                   and (end-b) >= frame(1.2)),
                  strength=group_strengths[i],
                  time_warp_snap=build_time_warp_snap(
                      b, cursor, end, strong_beat_frames, beats))
        shots.append(shot);cursor=end;prev_source_end=source_end
        used_source_intervals.append((start,source_end))
        if not opts:
            unaligned_shots.append(shot_id)
            unaligned_event_ids.extend(e.event_id for e in group)
        elif extended:
            extended_shots.append(shot_id)
            aligned_shots.append(shot_id)
            max_extended_pre=max(max_extended_pre,(first-start)/FPS)
        else:
            aligned_shots.append(shot_id)
    if not shots and music_omitted:
        raise PlanError(
            f"楽曲区間{music_seconds:.1f}秒が短すぎて、最初のキル場面が"
            "収まりません。楽曲区間を長くするか、別の楽曲を"
            "選んでください")
    if not shots:
        raise PlanError(
            f"キル{len(selected)}件すべてが録画の端にあり、ショットを"
            f"作れませんでした（ビート{len(beats)}個／"
            f"楽曲区間{music_seconds:.1f}秒）。録画の範囲を確認してください")
    warnings=[]
    if len(beats)<3:
        warnings.append(
            f"楽曲区間{music_seconds:.1f}秒で検出できたビートが{len(beats)}個"
            "だけのため、音ハメなしの通常タイミングで制作します。"
            "別の楽曲や区間だと合わせられる場合があります")
    if extended_shots:
        warnings.append(
            f"音ハメのため{len(extended_shots)}ショットはキル前の映像を"
            f"長めにしました（最長{max_extended_pre:.1f}秒／"
            f"最初のビート{first_beat_seconds:.1f}秒）")
    if unaligned_shots and len(beats)>=3:
        warnings.append(
            f"ビートに合わせられなかったキルが{len(unaligned_event_ids)}件"
            f"あります（ビート{len(beats)}個／"
            f"最初のビート{first_beat_seconds:.1f}秒／"
            f"楽曲区間{music_seconds:.1f}秒）。"
            "そのキルは通常タイミングで制作します")
    if music_omitted:
        omitted.extend(music_omitted)
        warnings.append(
            f"楽曲区間{music_seconds:.1f}秒でBGMが終わります。"
            f"残りのキル{len(music_omitted)}件は楽曲に収まらないため"
            "入りません。楽曲区間を長くすると改善します")
    if cursor>music_frames:  # defensive: the cap above prevents this
        warnings.append(
            f"ショットの合計{cursor/FPS:.1f}秒が楽曲区間{music_seconds:.1f}秒"
            "より長いため、後半はBGMが終わります。"
            "楽曲区間を長くすると改善します")
    if octave.get("halved"):
        warnings.append(
            f"楽曲のテンポ判定：{octave['reason']}。"
            "強拍に合わせてカットします")
    finale = shots[-1]
    plan = {"schema":SCHEMA,"fps":FPS,"status":"PLAN_ONLY", "duration_frames":cursor,
            "beat_frames":beats,"downbeat_frames":downbeats,
            "strong_beat_frames":strong_beat_frames,
            "shots":[asdict(s) for s in shots],
            "omitted_event_ids":omitted,"mode":"recording_preview",
            "capture_qa":"NOT_RUN","reference_analysis":"NOT_RUN",
            "warnings":warnings,
            "beat_alignment":{
                "beat_count":len(beats),
                "downbeat_count":len(downbeats),
                "first_beat_seconds":(round(first_beat_seconds,3)
                                      if first_beat_seconds is not None else None),
                "music_seconds":round(music_seconds,3),
                "kill_count":len(selected),
                "aligned_shots":aligned_shots,
                "extended_pre_shots":extended_shots,
                "unaligned_shots":unaligned_shots,
                "unaligned_event_ids":unaligned_event_ids,
                # fix56: measured sub-frame diff.  The old code
                # subtracted frame-quantised beats, so every
                # shot read exactly -16.7ms (0153).  Now the
                # float beat time (attack-refined upstream) is
                # compared with the anchor frame time; identical
                # values only remain when the beats themselves
                # are frame-aligned, which "basis" states.
                "kill_hit_diff_ms":[
                    {"shot_id":sh.shot_id,
                     "diff_ms":round(
                         (sh.anchor_output / FPS
                          - min(beat_seconds,
                                key=lambda t:abs(
                                    t - sh.anchor_output / FPS)))
                         * 1000.0, 2),
                     "nearest_beat_seconds":round(
                         min(beat_seconds,
                             key=lambda t:abs(
                                 t - sh.anchor_output / FPS)), 4),
                     "anchor_seconds":round(sh.anchor_output / FPS, 4),
                     "basis":"measured_float_beat_time",
                     "within_16_6ms":bool(abs(
                         sh.anchor_output / FPS
                         - min(beat_seconds,
                               key=lambda t:abs(
                                   t - sh.anchor_output / FPS)))
                         * 1000.0 <= BEAT_SYNC_TOLERANCE_MS + 0.05)}
                    for sh in shots] if beat_seconds else [],
                "octave_tempo":{k: v for k, v in octave.items()
                                if k != "beats"},
                "cut_grid":{"strong_beat_frames":strong_beat_frames,
                            "tolerance_ms":round(
                                BEAT_SYNC_TOLERANCE_MS, 2)},
                "wave_order":wave_order},
            # Climax alignment of the finale (design sec. 4). The frame
            # is recorded only when the drop was inside the selected
            # music section; "used" is True only when the final shot's
            # anchor beat actually landed within one beat period of it.
            "climax_frame": climax_frame if use_climax else None,
            "climax_finale": {"used": bool(finale.climax_aligned),
                              "finale_beat": finale.anchor_output if finale.climax_aligned else None}}
    plan["quality"] = evaluate_plan_quality(plan)
    return plan


def _shot_has_kill(shot):
    events = shot.get("events") if isinstance(shot, dict) else None
    return isinstance(events, (list, tuple)) and any(
        isinstance(e, dict) and e.get("role") == "kill" for e in events)


def all_kill_scenes_dropped(shots, keep_count):
    """True when truncating to ``keep_count`` shots removes every
    target kill scene while assist/death scenes remain.

    2026-12-11 PC: the first three shots were assist scenes and
    every kill scene sat in the truncated tail, so the exported
    montage contained no kill scene at all -- that must be shouted
    in the log, not buried in the truncation record.
    """
    if not isinstance(shots, list) or type(keep_count) is not int:
        return False
    kept, dropped = shots[:keep_count], shots[keep_count:]
    return (any(_shot_has_kill(s) for s in dropped)
            and not any(_shot_has_kill(s) for s in kept))


ALL_KILL_SCENES_DROPPED_WARNING = (
    "⚠ 注意：切り捨てにより、対象自身のキル場面が全部なくなります"
    "（残るのはアシスト／デス場面のみです）。"
    "キル場面を入れる場合は「場面の選び方」をキルだけにして"
    "再制作するか、切り捨ての原因を直してから再制作してください")


def truncate_plan(plan, keep_count, event):
    """End the montage after ``keep_count`` shots and record why.

    Aimin's rule (2026-12-11): when a filmed clip runs out or a shot
    cannot be filmed, finish and export up to the completed shots
    instead of stopping the whole production; the music likewise
    only has to cover the video, and when the music ends first the
    video ends there.  This helper is the single place that cuts
    the plan tail: shots, duration, and every per-shot record that
    must stay in step with the shot list (capture handoff/selection,
    auto judgment) are trimmed together, and the dropped shots with
    their reason are recorded in ``plan["truncation"]`` so the
    manifest explains the shorter video.  Identity/approval checks
    are NOT truncation reasons and never reach this helper.
    Returns the dropped shot ids ([] when nothing was dropped).
    """
    if not isinstance(event, dict):
        raise PlanError("切り捨ての理由が不正です")
    shots = plan.get("shots") if isinstance(plan, dict) else None
    if not isinstance(shots, list) or not shots:
        raise PlanError("切り捨てる計画にショットがありません")
    if type(keep_count) is not int or not 1 <= keep_count <= len(shots):
        raise PlanError("切り捨て後に残るショット数が不正です")
    if keep_count == len(shots):
        return []
    kept, dropped = shots[:keep_count], shots[keep_count:]
    kept_ids = [s["shot_id"] for s in kept]
    record = dict(event)
    record.update({
        "all_kill_scenes_dropped":
            all_kill_scenes_dropped(shots, keep_count),
        "kept_shots": keep_count,
        "original_shots": len(shots),
        "dropped_shot_ids": [s["shot_id"] for s in dropped],
        "original_duration_frames": plan.get("duration_frames"),
        "new_duration_frames": kept[-1]["output_end"],
    })
    plan["shots"] = kept
    plan["duration_frames"] = kept[-1]["output_end"]
    if isinstance(plan.get("downbeat_frames"), list):
        plan["downbeat_frames"] = [
            b for b in plan["downbeat_frames"]
            if isinstance(b, int) and b < plan["duration_frames"]]
    if isinstance(plan.get("beat_frames"), list):
        plan["beat_frames"] = [b for b in plan["beat_frames"]
                               if isinstance(b, int)
                               and b < plan["duration_frames"]]
    # fix49: beat_alignment must shrink with the shot list
    # (1714 diagnostics listed shot-004 / kill_count=4 for a
    # 3-shot output after truncation).
    alignment = plan.get("beat_alignment")
    if isinstance(alignment, dict):
        for key in ("aligned_shots", "extended_pre_shots",
                    "unaligned_shots"):
            if isinstance(alignment.get(key), list):
                alignment[key] = [sid for sid in alignment[key]
                                  if sid in kept_ids]
        if isinstance(alignment.get("kill_hit_diff_ms"), list):
            alignment["kill_hit_diff_ms"] = [
                row for row in alignment["kill_hit_diff_ms"]
                if not isinstance(row, dict)
                or row.get("shot_id") in kept_ids]
        kept_kills = sum(
            1 for s in kept for e in (s.get("events") or [])
            if isinstance(e, dict) and e.get("role") == "kill")
        if alignment.get("kill_count") != kept_kills:
            alignment["truncated_from_kill_count"] = alignment.get(
                "kill_count")
        alignment["kill_count"] = kept_kills
    for key in ("capture_handoff", "capture_selection", "auto_judgment"):
        section = plan.get(key)
        if isinstance(section, dict) and isinstance(section.get("shots"), list):
            section["shots"] = [row for row in section["shots"]
                                if not isinstance(row, dict)
                                or row.get("shot_id") in kept_ids]
    if isinstance(plan.get("climax_frame"), int) \
            and plan["climax_frame"] >= plan["duration_frames"]:
        plan["climax_frame"] = None
        plan["climax_finale"] = {"used": False, "finale_beat": None}
    truncation = plan.get("truncation")
    if not isinstance(truncation, dict) \
            or truncation.get("schema") != "AC_MONTAGE_TRUNCATION_V1" \
            or not isinstance(truncation.get("events"), list):
        truncation = {"schema": "AC_MONTAGE_TRUNCATION_V1", "events": []}
        plan["truncation"] = truncation
    truncation["events"].append(record)
    warnings = plan.get("warnings")
    if isinstance(warnings, list) and record.get("reason"):
        warnings.append(
            f"{keep_count}ショット目までで終わりにして書き出します"
            f"（{record['reason']}）")
    # fix56: quality / wave strengths must shrink with the shots.
    if isinstance(alignment, dict) and isinstance(
            alignment.get("wave_order"), dict) and isinstance(
            alignment["wave_order"].get("strengths"), list):
        alignment["wave_order"]["strengths"] = \
            alignment["wave_order"]["strengths"][:keep_count]
    if isinstance(plan.get("quality"), dict):
        plan["quality"] = evaluate_plan_quality(plan)
    return record["dropped_shot_ids"]
