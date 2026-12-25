"""Camera presets with janetto physics (fix82)."""
from __future__ import annotations

import math

# fix222: janetto median ~2.1deg/s is material, not a cap.
# AI-declared orbit/whip must reach execution (360deg rule);
# flicker guard is accel smoothing in replay_film.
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
        pitch_deg = max(25.0, min(65.0, _finite(pitch_deg, 45.0)))  # fix115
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
    mult = max(0.75, min(1.35, _finite(dist_mult, 1.0)))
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
            pitch = max(25.0, min(65.0, pitch_deg + (pitch - pitch0)))  # fix115
        # fix116: AI height_transition executes as a +-10deg
        # pitch ramp across the shot (rising=climb, falling=descend).
        if height_transition in ("rising", "falling"):
            _hd = 10.0 if height_transition == "rising" else -10.0
            pitch = max(25.0, min(65.0, pitch + _hd * ease))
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


def apply_rate_limits(keys, yaw_rate_max=_YAW_RATE_MAX,
                       pitch_rate_max=_PITCH_RATE_MAX,
                       angular_max=_ANGULAR_MAX,
                       dist_log_max=_DIST_LOG_RATE_MAX):
    keys = _clean_keys(keys)
    yaw_rate_max = max(0.0, _finite(yaw_rate_max, _YAW_RATE_MAX))
    pitch_rate_max = max(
        0.0, _finite(pitch_rate_max, _PITCH_RATE_MAX))
    angular_max = max(0.0, _finite(angular_max, _ANGULAR_MAX))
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
        max_dyaw = yaw_rate_max * dt
        if abs(dyaw) > max_dyaw:
            cur["yaw"] = round(
                prev["yaw"] + max_dyaw * (1 if dyaw > 0 else -1), 3)
        dpitch = cur["pitch"] - prev["pitch"]
        max_dpitch = pitch_rate_max * dt
        if abs(dpitch) > max_dpitch:
            cur["pitch"] = round(
                prev["pitch"] + max_dpitch * (1 if dpitch > 0 else -1), 3)
        d_ang = math.hypot(
            cur["yaw"] - prev["yaw"],
            cur["pitch"] - prev["pitch"]) / dt
        if d_ang > angular_max:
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
        dt = max(1e-4, keys[i]["t"] - keys[i - 1]["t"])
        dyaw = keys[i]["yaw"] - keys[i - 1]["yaw"]
        dpitch = keys[i]["pitch"] - keys[i - 1]["pitch"]
        velocities.append(math.hypot(dyaw, dpitch) / dt)
    accelerations = []
    for i in range(1, len(velocities)):
        dt = max(1e-4, keys[i]["t"] - keys[i - 1]["t"])
        accelerations.append(
            abs(velocities[i] - velocities[i - 1]) / dt)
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
                    _clamp(_finite(k.get("pitch"), 45.0), 25, 65),  # fix115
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
