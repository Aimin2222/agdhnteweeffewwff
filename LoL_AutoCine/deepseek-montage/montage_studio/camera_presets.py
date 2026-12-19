"""Camera presets with janetto physics (fix82)."""
from __future__ import annotations

import math

_YAW_RATE_MAX = 2.5
_PITCH_RATE_MAX = 2.5
_ANGULAR_MAX = 2.5
_DIST_LOG_RATE_MAX = 0.10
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
        "offset_end": (0.0, 40.0, 1350.0),
    },
    "pull_back": {
        "description": "後退（余韻を残して引く）",
        "offset_start": (0.0, 40.0, 1450.0),
        "offset_end": (0.0, 48.0, 2150.0),
    },
    "low_hero": {
        "description": "ローアングル（低い位置から見上げる）",
        "offset_start": (5.0, 40.0, 1750.0),
        "offset_end": (8.0, 40.0, 1350.0),
    },
    "high_crane": {
        "description": "俯瞰（高い位置から見下ろす）",
        "offset_start": (0.0, 48.0, 2050.0),
        "offset_end": (0.0, 54.0, 1850.0),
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
                          yaw_offset_deg=0.0, pitch_deg=None):
    # fix98: AI-chosen angle/pitch, clamped to safe bounds here too
    # (defense in depth; ai_director already clamps).
    yaw_offset_deg = max(-30.0, min(30.0, _finite(yaw_offset_deg, 0.0)))
    if pitch_deg is not None:
        pitch_deg = max(40.0, min(60.0, _finite(pitch_deg, 45.0)))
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
        yaw = yaw0 + (yaw1 - yaw0) * ease + yaw_offset_deg
        pitch = pitch0 + (pitch1 - pitch0) * ease
        if pitch_deg is not None:
            # AI pitch is the base angle; preset motion delta kept
            pitch = max(40.0, min(60.0, pitch_deg + (pitch - pitch0)))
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