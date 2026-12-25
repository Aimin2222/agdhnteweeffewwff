"""Camera presets with janetto physics (fix82)."""
from __future__ import annotations

import math
import os

try:
    from .constants import DISTANCE_MULT_RANGE, PITCH_MAX_DEG, PITCH_MIN_DEG
except ImportError:  # direct script execution
    from constants import DISTANCE_MULT_RANGE, PITCH_MAX_DEG, PITCH_MIN_DEG  # noqa: F401

# fix222: janetto median ~2.1deg/s is material, not a cap.
# fix229 (Aimin): rotation rate caps abolished -- a whip
# move is >100deg/s and the cap made it impossible.
# fix236 (Aimin): continuous fast rotation is no longer
# the camera-jump default (it felt bad); the default is a
# keyframe step to another angle, whip only when the AI
# explicitly declares transition=whip.  Caps stay off.
# The
# old values stay as the restore point: set
# MONTAGE_CAMERA_RATE_LIMIT=1 (or pass explicit caps /
# cfg camera_yaw_rate_max etc.) to bring them back.
# Safety limits that remain: pitch range, distance floor,
# ground-height clamp in replay_film.
YAW_RATE_MAX = 12.0
PITCH_RATE_MAX = 8.0
ANGULAR_MAX = 14.0
DIST_LOG_RATE_MAX = 0.30
_YAW_RATE_MAX = YAW_RATE_MAX
_PITCH_RATE_MAX = PITCH_RATE_MAX
_ANGULAR_MAX = ANGULAR_MAX
_DIST_LOG_RATE_MAX = DIST_LOG_RATE_MAX
DIST_FLOOR = 950.0

CAMERA_PRESETS = {
    "orbit_left": {
        "description": "左回り込み（被写体を斜め左から）",
        "offset_start": (-6.0, 44.0, 1950.0),
        "offset_end": (-14.0, 40.0, 1550.0),
    },
    "orbit_right": {
        "description": "右回り込み（被写体を斜め右から）",
        "offset_start": (6.0, 44.0, 1950.0),
        "offset_end": (14.0, 40.0, 1550.0),
    },
    "push_in": {
        "description": "前進（被写体に寄る）",
        "offset_start": (0.0, 46.0, 2200.0),
        "offset_end": (0.0, 33.0, 1350.0),
    },
    "pull_back": {
        "description": "後退（余韻を残して引く）",
        "offset_start": (0.0, 32.0, 1450.0),
        "offset_end": (0.0, 52.0, 2150.0),
    },
    "low_hero": {
        # fix119: end pitch 26deg/dist1350 gave dy=592 and
        # foreground-terrain occlusion in 9/13 montage_15
        # shots (AI pitch looked fine; preset end was low).
        # 31deg/1400 -> dy=721, still a low hero angle.
        "description": "ローアングル（低い位置から見上げる）",
        "offset_start": (5.0, 32.0, 1750.0),
        "offset_end": (8.0, 31.0, 1400.0),
    },
    "high_crane": {
        "description": "俯瞰（高い位置から見下ろす）",
        "offset_start": (0.0, 52.0, 2050.0),
        "offset_end": (0.0, 62.0, 1850.0),
    },
    "close_quarter": {
        "description": "寄り（正面斜め45度、密着）",
        "offset_start": (20.0, 42.0, 1650.0),
        "offset_end": (28.0, 40.0, 1200.0),
    },
    "wide_establish": {
        "description": "引き（広い画角で状況を見せる）",
        "offset_start": (8.0, 46.0, 2350.0),
        "offset_end": (12.0, 44.0, 2050.0),
    },
}
DEFAULT_PRESET = "orbit_right"

# fix200: full 360-degree viewpoint coverage.  Preset yaw values
# are small movements around a base direction; the AI chooses
# camera_base_yaw_deg per shot (-180..180, 0 = default/blue-side
# view, +-90 = side, 180 = red-side/back view) and the program
# only adds it.  Without this every shot stayed within about
# +-58 degrees of the default view (montage_44-47 evidence).
VIEWPOINT_DIRECTIONS = (
    (0, "blue_default"), (45, "diag_right"), (90, "side_right"),
    (135, "red_diag_right"), (180, "red_back"),
    (-135, "red_diag_left"), (-90, "side_left"),
    (-45, "diag_left"))


def viewpoint_direction_label(base_yaw_deg):
    """Nearest 45-degree direction bucket label for a base yaw."""
    yaw = _finite(base_yaw_deg, 0.0)
    yaw = (yaw + 180.0) % 360.0 - 180.0
    return min(VIEWPOINT_DIRECTIONS,
               key=lambda d: abs((yaw - d[0] + 180.0) % 360.0 - 180.0))[1]


def _base_yaw(value):
    return max(-180.0, min(180.0, _finite(value, 0.0)))


def _finite(value, default):
    """float(value) if it is a finite real number, else default.

    Guards against None/str/NaN/inf arriving from JSON configs or
    AI output, which otherwise crash int(round(...)) or poison
    every generated key with NaN."""
    if isinstance(value, bool):
        return default
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return value if math.isfinite(value) else default


def _clamp(value, lo, hi):
    return max(lo, min(hi, value))


def _clean_keys(keys):
    """Copy of keys with t/yaw/pitch/dist coerced to finite floats.

    Non-dict rows are dropped; a missing/non-numeric field falls
    back to the previous row's value (0.0 for the first row, the
    distance floor for dist).  Well-formed keys pass through
    unchanged apart from the copy."""
    if not isinstance(keys, (list, tuple)):
        return []
    out = []
    prev = {"t": 0.0, "yaw": 0.0, "pitch": 0.0, "dist": DIST_FLOOR}
    for row in keys:
        if not isinstance(row, dict):
            continue
        cur = dict(row)
        for field in ("t", "yaw", "pitch", "dist"):
            cur[field] = _finite(cur.get(field), prev[field])
        # Clamp to sane ranges: finite-but-astronomical values
        # (1e308) overflowed differences to inf and then
        # inf*0 produced NaN keys that poisoned the render.
        cur["t"] = _clamp(cur["t"], -1e9, 1e9)
        cur["yaw"] = _clamp(cur["yaw"], -1e6, 1e6)
        cur["pitch"] = _clamp(cur["pitch"], -360.0, 360.0)
        cur["dist"] = _clamp(cur["dist"], DIST_FLOOR, 1e7)
        out.append(cur)
        prev = cur
    return out


def get_preset_names():
    return list(CAMERA_PRESETS.keys())


def preset_menu_text():
    return "\n".join(
        f"  - {name}: {spec['description']}"
        for name, spec in CAMERA_PRESETS.items())


def generate_preset_keys(preset_name, kill_rel, total_dur, fps,
                          dist_mult=None, is_first_shot=False,
                          yaw_offset_deg=0.0, pitch_deg=None,
                          height_transition=None, base_yaw_deg=0.0):
    # fix98: AI-chosen angle/pitch, clamped to safe bounds here too
    # (defense in depth; ai_director already clamps).
    yaw_offset_deg = max(-30.0, min(30.0, _finite(yaw_offset_deg, 0.0)))
    base_yaw_deg = _base_yaw(base_yaw_deg)
    if pitch_deg is not None:
        pitch_deg = max(PITCH_MIN_DEG,
                        min(PITCH_MAX_DEG,
                            _finite(pitch_deg, 45.0)))  # fix115
    # fix108: preset is an AI decision; missing/invalid -> raise
    # (no program-side creative default).
    if not isinstance(preset_name, str) \
            or preset_name not in CAMERA_PRESETS:
        raise ValueError(
            f"camera presetが無い/不正です: {preset_name!r}（AI必須）")
    preset = CAMERA_PRESETS[preset_name]
    yaw0, pitch0, dist0 = preset["offset_start"]
    yaw1, pitch1, dist1 = preset["offset_end"]
    total_dur = max(0.1, _finite(total_dur, 3.0))
    kill_rel = max(0.0, min(total_dur, _finite(kill_rel, 0.0)))
    fps = max(1.0, min(240.0, _finite(fps, 30.0)))
    # fix110: distance multiplier is an AI decision; the old 1.0
    # program default is abolished (clamp only).
    if dist_mult is None or isinstance(dist_mult, bool) or \
            not isinstance(dist_mult, (int, float)):
        raise ValueError(
            f"camera_distance_multが無い/不正です: {dist_mult!r}"
            "（AI必須）")
    mult = max(DISTANCE_MULT_RANGE[0],
               min(DISTANCE_MULT_RANGE[1],
                   _finite(dist_mult, 1.0)))
    # Cap the key count so a corrupt duration/fps cannot try to
    # build an unbounded list (10 min at 60fps is far beyond a
    # single shot).
    n = max(3, min(36000, int(round(total_dur * fps))))
    if is_first_shot:
        settle_hold_s = min(0.5, total_dur * 0.15)
    else:
        settle_hold_s = min(0.3, total_dur * 0.10)
    settle_hold_frames = int(round(settle_hold_s * fps))
    motion_start = settle_hold_s
    motion_dur = max(0.1, kill_rel - motion_start)
    after_dur = max(0.1, total_dur - kill_rel)
    peak_ease = 0.85
    keys = []
    for i in range(n):
        t = i / fps
        if i < settle_hold_frames:
            ease = 0.0
        elif t < kill_rel:
            u = max(0.0, min(1.0, (t - motion_start) / motion_dur))
            ease = peak_ease * (3 * u * u - 2 * u * u * u)
        else:
            u = max(0.0, min(1.0, (t - kill_rel) / after_dur))
            ease = peak_ease + (1 - peak_ease) * (
                3 * u * u - 2 * u * u * u)
        yaw = base_yaw_deg + yaw0 + (yaw1 - yaw0) * ease + yaw_offset_deg
        pitch = pitch0 + (pitch1 - pitch0) * ease
        if pitch_deg is not None:
            # AI pitch is the base angle; preset motion delta kept
            pitch = max(PITCH_MIN_DEG, min(
                PITCH_MAX_DEG, pitch_deg + (pitch - pitch0)))
        # fix116: AI height_transition executes as a +-10deg
        # pitch ramp across the shot (rising=climb, falling=descend).
        if height_transition in ("rising", "falling"):
            _hd = 10.0 if height_transition == "rising" else -10.0
            pitch = max(PITCH_MIN_DEG,
                        min(PITCH_MAX_DEG, pitch + _hd * ease))
        dist = max(DIST_FLOOR,
                   (dist0 + (dist1 - dist0) * ease) * mult)
        keys.append({
            "t": round(t, 4),
            "yaw": round(yaw, 3),
            "pitch": round(pitch, 3),
            "dist": round(dist, 1),
            "zoom": 1.0,
        })
    return keys


def _rate_cap(value, legacy):
    """fix229: None = no rotation cap (default).  Explicit
    value wins; MONTAGE_CAMERA_RATE_LIMIT=1 restores the
    legacy cap.  0/negative also means no cap."""
    if value is None:
        if os.environ.get("MONTAGE_CAMERA_RATE_LIMIT") == "1":
            return legacy
        return None
    cap = _finite(value, None)
    return cap if cap is not None and cap > 0 else None


def apply_rate_limits(keys, yaw_rate_max=None,
                       pitch_rate_max=None,
                       angular_max=None,
                       dist_log_max=_DIST_LOG_RATE_MAX):
    keys = _clean_keys(keys)
    yaw_rate_max = _rate_cap(yaw_rate_max, _YAW_RATE_MAX)
    pitch_rate_max = _rate_cap(pitch_rate_max, _PITCH_RATE_MAX)
    angular_max = _rate_cap(angular_max, _ANGULAR_MAX)
    dist_log_max = max(
        0.0, _finite(dist_log_max, _DIST_LOG_RATE_MAX))
    if len(keys) < 2:
        return keys
    out = [dict(keys[0])]
    for i in range(1, len(keys)):
        prev = out[-1]
        cur = dict(keys[i])
        dt = max(1e-4, cur["t"] - prev["t"])
        dyaw = cur["yaw"] - prev["yaw"]
        max_dyaw = (yaw_rate_max * dt
                    if yaw_rate_max else abs(dyaw))
        if abs(dyaw) > max_dyaw:
            cur["yaw"] = round(
                prev["yaw"] + max_dyaw * (1 if dyaw > 0 else -1), 3)
        dpitch = cur["pitch"] - prev["pitch"]
        max_dpitch = (pitch_rate_max * dt
                      if pitch_rate_max else abs(dpitch))
        if abs(dpitch) > max_dpitch:
            cur["pitch"] = round(
                prev["pitch"] + max_dpitch * (1 if dpitch > 0 else -1), 3)
        d_ang = math.hypot(
            cur["yaw"] - prev["yaw"],
            cur["pitch"] - prev["pitch"]) / dt
        if angular_max and d_ang > angular_max:
            scale = angular_max / d_ang
            cur["yaw"] = round(
                prev["yaw"] + (cur["yaw"] - prev["yaw"]) * scale, 3)
            cur["pitch"] = round(
                prev["pitch"] + (cur["pitch"] - prev["pitch"]) * scale, 3)
        if prev["dist"] > 0 and cur["dist"] > 0:
            log_ratio = math.log(cur["dist"] / prev["dist"])
            max_log = dist_log_max * dt
            if abs(log_ratio) > max_log:
                new_dist = prev["dist"] * math.exp(
                    max_log * (1 if log_ratio > 0 else -1))
                cur["dist"] = round(new_dist, 1)
        cur["dist"] = round(max(DIST_FLOOR, cur["dist"]), 1)
        out.append(cur)
    return out


def compute_velocity_profile(keys):
    keys = _clean_keys(keys)
    if len(keys) < 3:
        return {"max_velocity_deg_per_s": 0.0,
                "max_acceleration_deg_per_s2": 0.0,
                "velocity_change_frames": 0}
    velocities = []
    for i in range(1, len(keys)):
        if keys[i].get("whip") or keys[i - 1].get("whip") \
                or keys[i].get("jump_cut"):
            # fix229/236: AI-declared jump (whip move or
            # keyframe step into keys[i]) is intentional
            # presentation, not a flicker spike.  Its size
            # is in the jump record.  Excluded (None), not
            # zero-filled, so no fake accel spike either
            # side of the step.
            velocities.append(None)
            continue
        dt = max(1e-4, keys[i]["t"] - keys[i - 1]["t"])
        dyaw = keys[i]["yaw"] - keys[i - 1]["yaw"]
        dpitch = keys[i]["pitch"] - keys[i - 1]["pitch"]
        velocities.append(math.hypot(dyaw, dpitch) / dt)
    accelerations = []
    for i in range(1, len(velocities)):
        if velocities[i] is None or velocities[i - 1] is None:
            continue
        dt = max(1e-4, keys[i]["t"] - keys[i - 1]["t"])
        accelerations.append(
            abs(velocities[i] - velocities[i - 1]) / dt)
    velocities = [v for v in velocities if v is not None]
    jump_frames = sum(1 for a in accelerations if a > 150.0)

    def _capped(values):
        # inf/NaN here would be written into diagnostics JSON
        # as invalid Infinity/NaN literals.
        best = max(values) if values else 0.0
        if not math.isfinite(best):
            best = 1e9
        return round(min(best, 1e9), 3)

    return {
        "max_velocity_deg_per_s": _capped(velocities),
        "max_acceleration_deg_per_s2": _capped(accelerations),
        "velocity_change_frames": jump_frames,
    }

def generate_sequence_keys(viewpoints, kill_rel, total_dur, fps,
                           dist_mult=None, is_first_shot=False,
                           yaw_offset_deg=0.0, pitch_deg=None,
                           height_transition=None, base_yaw_deg=0.0):
    """fix111: AI viewpoint_sequence -> one smooth key track.

    Each viewpoint preset contributes its own keys; segments are
    spliced at even fractions of the shot with a 0.4s smoothstep
    cross-blend of yaw/pitch/dist, so the camera rotates / pushes
    / cranes within one shot without a hard cut or a re-film.
    """
    names = [v for v in (viewpoints or [])
             if isinstance(v, str) and v in CAMERA_PRESETS][:3]
    if not names:
        raise ValueError(
            f"viewpoint_sequenceが無い/不正です: {viewpoints!r}"
            "（AI必須）")
    tracks = [generate_preset_keys(
        name, kill_rel, total_dur, fps, dist_mult=dist_mult,
        is_first_shot=is_first_shot,
        yaw_offset_deg=yaw_offset_deg, pitch_deg=pitch_deg,
        height_transition=height_transition,
        base_yaw_deg=base_yaw_deg)
        for name in names]
    if len(tracks) == 1:
        return tracks[0]
    total_dur = max(0.1, _finite(total_dur, 3.0))
    blend = 0.4
    out = []
    n = len(tracks[0])
    for i in range(n):
        t = tracks[0][i]["t"]
        seg = min(len(names) - 1,
                  int(t / total_dur * len(names)))
        cur = dict(tracks[seg][i])
        # cross-blend across segment boundaries (both sides)
        for b in range(1, len(names)):
            boundary = total_dur * b / len(names)
            if boundary - blend / 2 <= t < boundary + blend / 2:
                u = (t - (boundary - blend / 2)) / blend
                u = u * u * (3 - 2 * u)
                prev = tracks[b - 1][i]
                nxt = tracks[b][i]
                for f in ("yaw", "pitch", "dist"):
                    cur[f] = prev[f] * (1 - u) + nxt[f] * u
                break
        out.append(cur)
    return out


def generate_free_keys(keyframes, total_dur, fps, beat_period=None,
                       base_yaw_deg=0.0):
    """fix111 free mode: AI keyframes (beat_offset,yaw,pitch,dist,
    easing) -> dense keys. Program interpolates/clamps only.
    beat_offset is in beats from shot start; beat_period converts
    to seconds (measured music grid)."""
    rows = [k for k in (keyframes or []) if isinstance(k, dict)]
    if len(rows) < 2:
        raise ValueError("camera_keyframes不足（AI必須）")
    period = _finite(beat_period, 0.5)
    period = max(0.1, min(2.0, period))
    pts = []
    for k in rows[:8]:
        pts.append((max(0.0, _finite(k.get("beat_offset"), 0.0)) * period,
                    _base_yaw(base_yaw_deg) + _clamp(_finite(k.get("yaw"), 0.0), -60, 60),
                    _clamp(_finite(k.get("pitch"), 45.0),
                           PITCH_MIN_DEG, PITCH_MAX_DEG),
                    _clamp(_finite(k.get("dist"), 1800.0), 950, 2600),
                    k.get("easing") if k.get("easing") in
                    ("linear", "ease_in", "ease_out",
                     "ease_in_out", "smoothstep") else None))
    if any(p[4] is None for p in pts):
        raise ValueError("camera_keyframes easing不正（AI必須）")
    pts.sort(key=lambda p: p[0])
    total_dur = max(0.1, _finite(total_dur, 3.0))
    fps = max(1.0, min(240.0, _finite(fps, 30.0)))
    def _ease(name, u):
        if name == "ease_in":
            return u * u
        if name == "ease_out":
            return 1 - (1 - u) ** 2
        if name in ("ease_in_out", "smoothstep"):
            return u * u * (3 - 2 * u)
        return u
    out = []
    n = max(3, int(round(total_dur * fps)))
    for i in range(n):
        t = i / fps
        if t <= pts[0][0]:
            _, yaw, pitch, dist, _ = pts[0]
        elif t >= pts[-1][0]:
            _, yaw, pitch, dist, _ = pts[-1]
        else:
            for a, b in zip(pts, pts[1:]):
                if a[0] <= t <= b[0]:
                    u = (t - a[0]) / max(1e-6, b[0] - a[0])
                    e = _ease(b[4], u)
                    yaw = a[1] + (b[1] - a[1]) * e
                    pitch = a[2] + (b[2] - a[2]) * e
                    dist = a[3] + (b[3] - a[3]) * e
                    break
        out.append({"t": t, "yaw": yaw, "pitch": pitch,
                    "dist": dist})
    return out


def generate_segment_keys(segments, kill_rel, total_dur, fps,
                          dist_mult=None, beat_period=None,
                          yaw_offset_deg=0.0, pitch_deg=None,
                          base_yaw_deg=0.0):
    """fix111 preset_sequence: AI segments (beat ranges + preset)
    -> one key track, cross-blended at segment boundaries.
    Single filming pass; program interpolates/clamps only."""
    rows = [r for r in (segments or []) if isinstance(r, dict)]
    if not rows:
        raise ValueError("camera_segments不足（AI必須）")
    period = max(0.1, min(2.0, _finite(beat_period, 0.5)))
    tracks = []
    for r in rows[:4]:
        tracks.append((max(0.0, _finite(r.get("beat_start"), 0.0)) * period,
                       max(0.0, _finite(r.get("beat_end"), 0.0)) * period,
                       generate_preset_keys(
                           r.get("preset"), kill_rel, total_dur, fps,
                           dist_mult=dist_mult,
                           yaw_offset_deg=yaw_offset_deg,
                           pitch_deg=pitch_deg,
                           base_yaw_deg=base_yaw_deg)))
    base = tracks[0][2]
    out = []
    blend = 0.3
    for i, key in enumerate(base):
        t = key["t"]
        cur = None
        for (t0, t1, track) in tracks:
            if t0 - blend / 2 <= t < t1 + blend / 2:
                if cur is None:
                    cur = dict(track[i])
                else:
                    u = min(1.0, max(0.0, (t - (t0 - blend / 2)) / blend))
                    u = u * u * (3 - 2 * u)
                    for f in ("yaw", "pitch", "dist"):
                        cur[f] = cur[f] * (1 - u) + track[i][f] * u
        out.append(cur if cur is not None else dict(key))
    return out


# fix229/236: AI-declared camera jump (angle/distance/
# height switch inside one shot).  The AI decides
# trigger/timing/destination/count/transition (or none);
# the program only clamps to safety bounds and records
# what it did.  No pass/fail gate: malformed entries are
# dropped/coerced with a named reason, never a re-question.
# fix236 (Aimin: continuous instant rotation felt bad;
# janetto-style is likely frame-skipping to another angle
# at a keyframe): default transition=cut is a step change
# at the at_s keyframe -- yaw/pitch/dist switch in one key
# step, no intermediate interpolation keys.  blur/flash
# keep the same step and only add a short render window
# when the AI explicitly declares them.  whip (the old
# continuous 0.15-0.5s smoothstep move) remains available
# ONLY as an explicit AI choice, never the default.
CAMERA_JUMP_MAX = 3
CAMERA_JUMP_MIN_SEPARATION_S = 0.30
CAMERA_JUMP_TRIGGERS = ("kill", "beat", "skill_hit", "time")
CAMERA_JUMP_TRANSITIONS = ("cut", "blur", "flash", "whip")
# transition -> (default, min, max) duration_s.  cut is a
# step, so its duration is forced to 0 whatever was sent.
_CAMERA_JUMP_DURATION = {
    "cut": (0.0, 0.0, 0.0),
    "blur": (0.12, 0.05, 0.20),
    "flash": (0.12, 0.05, 0.20),
    "whip": (0.3, 0.15, 0.5),
}


def normalize_camera_jumps(raw):
    """(jumps, dropped) cleaned/clamped AI camera_jumps.

    Each jump: trigger kill|beat|skill_hit|time, offset_s
    (kill/skill_hit: seconds from that anchor; beat/time:
    shot-relative seconds), yaw_delta_deg (-180..180),
    optional pitch_deg (25..65) and dist_mult (0.6..1.6),
    transition cut|blur|flash|whip (default cut, the
    keyframe step; duration_s only sizes the blur/flash
    window or the explicit whip move).  Missing/empty ->
    ([], []): not using jumps is a valid AI choice and
    stays bit-identical to the old path."""
    jumps, dropped = [], []
    if raw is None or raw == []:
        return jumps, dropped
    if not isinstance(raw, (list, tuple)):
        return jumps, [f"camera_jumps_not_list:{type(raw).__name__}"]
    for row in raw:
        if len(jumps) >= CAMERA_JUMP_MAX:
            dropped.append("camera_jump_over_max3")
            break
        if not isinstance(row, dict):
            dropped.append("camera_jump_not_dict")
            continue
        trigger = row.get("trigger")
        if trigger not in CAMERA_JUMP_TRIGGERS:
            dropped.append(f"camera_jump_bad_trigger:{trigger!r}")
            continue
        transition = row.get("transition")
        if transition is None:
            transition = "cut"
        elif transition not in CAMERA_JUMP_TRANSITIONS:
            # Named coercion, not a gate: the jump the AI
            # asked for still happens, as the default step.
            dropped.append(
                f"camera_jump_bad_transition:{transition!r}->cut")
            transition = "cut"
        yaw_delta = _clamp(_finite(row.get("yaw_delta_deg"), 0.0),
                           -180.0, 180.0)
        pitch = row.get("pitch_deg")
        pitch = (_clamp(_finite(pitch, 40.0),
                        PITCH_MIN_DEG, PITCH_MAX_DEG)
                 if isinstance(pitch, (int, float))
                 and not isinstance(pitch, bool) else None)
        dist_mult = row.get("dist_mult")
        dist_mult = (_clamp(_finite(dist_mult, 1.0), 0.6, 1.6)
                     if isinstance(dist_mult, (int, float))
                     and not isinstance(dist_mult, bool) else None)
        if yaw_delta == 0.0 and pitch is None \
                and dist_mult in (None, 1.0):
            dropped.append("camera_jump_no_change")
            continue
        _default, _lo, _hi = _CAMERA_JUMP_DURATION[transition]
        jumps.append({
            "trigger": trigger,
            "transition": transition,
            "duration_s": round(_clamp(
                _finite(row.get("duration_s"), _default),
                _lo, _hi), 3),
            "offset_s": round(_clamp(
                _finite(row.get("offset_s"), 0.0), -3.0, 10.0), 3),
            "yaw_delta_deg": round(yaw_delta, 2),
            "pitch_deg": (round(pitch, 2)
                          if pitch is not None else None),
            "dist_mult": (round(dist_mult, 3)
                          if dist_mult is not None else None),
        })
    return jumps, dropped


def resolve_camera_jump_times(jumps, kill_rel, total_dur,
                              beat_times_rel=None,
                              skill_hit_rel=None):
    """(resolved, dropped) with shot-relative at_s per jump.

    beat: offset_s is the shot-relative target, snapped to
    the nearest measured beat when one is within 0.25s
    (AI chose beat timing; the grid only locates it).
    skill_hit falls back to the kill anchor when no cast
    time is known, recorded as anchor=kill_proxy.
    Safety only: inside [0.15, total-0.15], >=0.30s apart."""
    total_dur = max(0.3, _finite(total_dur, 3.0))
    kill_rel = max(0.0, min(total_dur, _finite(kill_rel, 0.0)))
    beats = sorted(_finite(b, -1.0)
                   for b in (beat_times_rel or []))
    beats = [b for b in beats if 0.0 <= b <= total_dur]
    resolved, dropped = [], []
    for jump in jumps or []:
        trigger = jump.get("trigger")
        offset = _finite(jump.get("offset_s"), 0.0)
        anchor = trigger
        if trigger == "kill":
            at = kill_rel + offset
        elif trigger == "skill_hit":
            if skill_hit_rel is None:
                at = kill_rel + offset
                anchor = "kill_proxy"
            else:
                at = _finite(skill_hit_rel, kill_rel) + offset
        elif trigger == "beat":
            at = offset
            near = min(beats, key=lambda b: abs(b - at),
                       default=None)
            if near is not None and abs(near - at) <= 0.25:
                at = near
                anchor = "beat_snapped"
            else:
                anchor = "beat_unsnapped"
        else:  # time
            at = offset
        at = _clamp(at, 0.15, max(0.15, total_dur - 0.15))
        if any(abs(at - r["at_s"])
               < CAMERA_JUMP_MIN_SEPARATION_S
               for r in resolved):
            dropped.append(
                f"camera_jump_too_close:{trigger}@{at:.2f}")
            continue
        row = dict(jump)
        row["at_s"] = round(at, 3)
        row["anchor"] = anchor
        resolved.append(row)
    resolved.sort(key=lambda r: r["at_s"])
    return resolved, dropped


def apply_camera_jumps(keys, resolved):
    """(keys, records): camera jump at each resolved jump.

    fix236: default (cut, and blur/flash which only add a
    short render window) is a keyframe step: the first key
    at/after at_s already carries the full new yaw/pitch/
    dist shift and the previous key carries none of it --
    no intermediate interpolation keys, so the filmed
    camera skips straight to the other angle between two
    adjacent keys.  That key is marked jump_cut=True and
    cam_jump=<transition> so filming smoothing/kinematics
    split there instead of ramping across the step, and
    the record/log can tell it from foreign-frame flicker.
    transition=whip (explicit AI choice only) keeps the
    fix229 continuous smoothstep move over duration_s,
    marked whip=True as before.  The shift is cumulative
    (yaw delta adds, pitch lands on pitch_deg, dist scales
    by dist_mult).  No re-film.  No jumps -> keys unchanged.
    """
    keys = [dict(k) for k in (keys or [])]
    records = []
    if not keys or not resolved:
        return keys, records
    # cumulative shift state before/after each jump
    state = {"yaw": 0.0, "pitch": 0.0, "dist": 1.0}
    pending = sorted(resolved, key=lambda r: r["at_s"])
    active = None  # explicit whip: (jump, dur, from, to)
    prev_t = None
    for key in keys:
        if active is not None:
            _aj, _adur, _afrom, _ato = active
            if (key["t"] - _aj["at_s"]) / _adur >= 1.0:
                state = _ato
                active = None
                key["whip_end"] = True
        while pending and key["t"] >= pending[0]["at_s"]:
            jump = pending.pop(0)
            transition = jump.get("transition")
            if transition not in CAMERA_JUMP_TRANSITIONS:
                transition = "cut"
            _default, _lo, _hi = \
                _CAMERA_JUMP_DURATION[transition]
            dur = _clamp(
                _finite(jump.get("duration_s"), _default),
                _lo, _hi)
            if active is not None:
                # New jump lands mid-whip: start from the
                # shift actually on screen at this key.
                _aj, _adur, _afrom, _ato = active
                _u = max(0.0, min(
                    1.0, (key["t"] - _aj["at_s"]) / _adur))
                _e = _u * _u * (3.0 - 2.0 * _u)
                from_state = {
                    "yaw": _afrom["yaw"] + _e * (
                        _ato["yaw"] - _afrom["yaw"]),
                    "pitch": _afrom["pitch"] + _e * (
                        _ato["pitch"] - _afrom["pitch"]),
                    "dist": _afrom["dist"] * (
                        _ato["dist"]
                        / max(1e-9, _afrom["dist"])) ** _e}
            else:
                from_state = dict(state)
            to_state = dict(from_state)
            to_state["yaw"] = (from_state["yaw"]
                               + (jump.get("yaw_delta_deg")
                                  or 0.0))
            if jump.get("pitch_deg") is not None:
                to_state["pitch"] = (jump["pitch_deg"]
                                     - key["pitch"])
            if jump.get("dist_mult") is not None:
                to_state["dist"] = (from_state["dist"]
                                    * jump["dist_mult"])
            _is_whip = transition == "whip"
            records.append({
                "trigger": jump.get("trigger"),
                "anchor": jump.get("anchor"),
                "at_s": jump["at_s"],
                "transition": transition,
                "duration_s": round(dur, 3),
                "step": not _is_whip,
                "intermediate_keys": (
                    None if _is_whip else 0),
                "key_t": round(key["t"], 3),
                "prev_key_t": (round(prev_t, 3)
                               if prev_t is not None
                               else None),
                "yaw_delta_deg": jump.get("yaw_delta_deg"),
                "pitch_deg": jump.get("pitch_deg"),
                "dist_mult": jump.get("dist_mult"),
                "motion_blur": {
                    "cut": "none",
                    "blur": "jump_blur_window",
                    "flash": "none",
                    "whip": "whip_window"}[transition],
                "step_yaw_deg": (None if _is_whip else round(
                    to_state["yaw"] - from_state["yaw"], 2)),
                "peak_yaw_rate_deg_s": (round(
                    1.5 * abs(jump.get("yaw_delta_deg") or 0.0)
                    / dur, 1) if _is_whip and dur > 0
                    else None),
                "from": {
                    "yaw": round(key["yaw"] + from_state["yaw"], 2),
                    "pitch": round(
                        key["pitch"] + from_state["pitch"], 2),
                    "dist": round(
                        key["dist"] * from_state["dist"], 1)},
                "to": {
                    "yaw": round(key["yaw"] + to_state["yaw"], 2),
                    "pitch": round(_clamp(
                        key["pitch"] + to_state["pitch"],
                        PITCH_MIN_DEG, PITCH_MAX_DEG), 2),
                    "dist": round(max(
                        DIST_FLOOR,
                        key["dist"] * to_state["dist"]), 1)}})
            key["cam_jump"] = transition
            if _is_whip:
                active = (jump, dur, from_state, to_state)
                key["whip_start"] = True
            else:
                # Keyframe step: full shift from this key
                # on, none of it on the previous key.
                state = to_state
                active = None
                key["jump_cut"] = True
        if active is not None:
            jump, dur, from_state, to_state = active
            u = (key["t"] - jump["at_s"]) / dur
            if u >= 1.0:
                state = to_state
                active = None
                key["whip_end"] = True
            else:
                u = max(0.0, u)
                e = u * u * (3.0 - 2.0 * u)
                state = {
                    "yaw": from_state["yaw"] + e * (
                        to_state["yaw"] - from_state["yaw"]),
                    "pitch": from_state["pitch"] + e * (
                        to_state["pitch"] - from_state["pitch"]),
                    "dist": from_state["dist"] * (
                        to_state["dist"]
                        / max(1e-9, from_state["dist"])) ** e}
                key["whip"] = True
        key["yaw"] = round(key["yaw"] + state["yaw"], 3)
        key["pitch"] = round(_clamp(
            key["pitch"] + state["pitch"],
            PITCH_MIN_DEG, PITCH_MAX_DEG), 3)
        key["dist"] = round(max(
            DIST_FLOOR, key["dist"] * state["dist"]), 1)
        prev_t = key["t"]
    for jump in pending:
        records.append({"trigger": jump.get("trigger"),
                        "at_s": jump["at_s"],
                        "transition": jump.get("transition")
                        or "cut",
                        "dropped": "camera_jump_after_last_key"})
    return keys, records
