"""AI camera presets (fix81, DeepSeek proposal, janetto-measured caps).

The local AI picks one of eight preset *names* per shot; it never
emits angles or distances.  Rules convert the name into the existing
filming parameters (capture_bridge scene params / angle overrides),
so every physical constraint that already protects the footage --
angular-speed cap, approved-style ledger, decide_camera, camera QA --
still applies unchanged.

Measured values win over the proposal where they conflict
(~/workspace/janetto-study/janetto-camera-spec.md, v3.1):

* orbit apparent angular speed median 2.1 deg/s, usual cap ~4;
  the app's stricter 2.5 deg/s cap (capture_bridge) is kept, not
  DeepSeek's 10 deg/s yaw / 12 deg/s angular limits.
* push-in occupancy +20-35%/s for 1-2.5s; 8%->18% in 2s or
  6%->15% in 3s.  DeepSeek's 1150->750 units over one shot is
  faster and closer than that, and 650-750 units already proved
  too close on the PC (victim leaves frame, fix49), so distances
  stay >=950 units and the push is a gentle dist_start/dist_end
  ramp realised by sequence_capture.DirectionalPlan.
* pitch: wide 50-65 deg, medium 40-55, kill push 25-40,
  hero 15-30 only for the finale moment.  Elevation floors stay
  at/above the proven finale 35 deg except low_hero's 32 deg end,
  because lower elevations bury the camera in terrain (fix59).
* orbit direction never reverses between consecutive shots
  (janetto: one-direction orbit, no reverse rotation).  If the AI
  asks for the opposite orbit after a direction is established,
  the magnitude is kept and the sign is unified; the record says so.
* FOV stays whatever the filming path already uses; janetto's
  FOV40 is a lolnam setting, not something to smuggle in here.
"""
from __future__ import annotations

import math

# Physical caps (janetto measured / app-proven).  These bound the
# abstract preset trajectory; capture_bridge re-caps the real
# filming params (arc by shot length) on top of this.
YAW_RATE_MAX = 2.5        # deg/s, app cap (janetto median 2.1)
PITCH_RATE_MAX = 2.5      # deg/s
ANGULAR_MAX = 3.5         # deg/s combined (janetto usual <=4)
DIST_LOG_RATE_MAX = 0.30  # occupancy +35%/s == dist log rate -0.30
DIST_MIN = 950.0          # fix49: 820 too close, victim left frame
PITCH_MIN, PITCH_MAX = 25.0, 65.0

# offset_start / offset_end: (yaw_deg, pitch_deg, dist_units) for the
# abstract trajectory + prompt description.  "style"/"params" are the
# real filming conversion: an approved scene style plus validated
# angle-param overrides (capture_bridge._ANGLE_PARAM_RANGES).
CAMERA_PRESETS = {
    "orbit_left": {
        "description": "左回り込み（ゆっくり一方向に回る）",
        "offset_start": (-6.0, 48.0, 1200.0),
        "offset_end": (-14.0, 44.0, 1080.0),
        "style": "lolnam_cinema",
        "params": {"motion_arc": -8.0, "motion_dolly": 2.0,
                   "third_dist": 1080.0, "third_elev": 44.0,
                   "elev_start": 48.0, "elev_end": 44.0},
    },
    "orbit_right": {
        "description": "右回り込み（ゆっくり一方向に回る）",
        "offset_start": (6.0, 48.0, 1200.0),
        "offset_end": (14.0, 44.0, 1080.0),
        "style": "lolnam_cinema",
        "params": {"motion_arc": 8.0, "motion_dolly": 2.0,
                   "third_dist": 1080.0, "third_elev": 44.0,
                   "elev_start": 48.0, "elev_end": 44.0},
    },
    "push_in": {
        "description": "緩やかに寄る（ワイドからキルへ、俯角も下げる）",
        "offset_start": (0.0, 52.0, 1350.0),
        "offset_end": (4.0, 36.0, 980.0),
        "style": "lolnam_cinema",
        "params": {"motion_arc": 5.0, "motion_dolly": 3.0,
                   "third_dist": 1080.0, "third_elev": 38.0,
                   "elev_start": 50.0, "elev_end": 36.0,
                   "dist_start": 1.25, "dist_end": 0.92},
    },
    "pull_back": {
        "description": "引いて余韻（寄りからワイドへ戻す）",
        "offset_start": (4.0, 36.0, 980.0),
        "offset_end": (8.0, 50.0, 1350.0),
        "style": "lolnam_cinema",
        "params": {"motion_arc": 5.0, "motion_dolly": 2.0,
                   "third_dist": 1150.0, "third_elev": 42.0,
                   "elev_start": 36.0, "elev_end": 50.0,
                   "dist_start": 0.92, "dist_end": 1.25},
    },
    "low_hero": {
        "description": "低めの決め画（フィナーレ級の山場だけ）",
        "offset_start": (8.0, 40.0, 1080.0),
        "offset_end": (12.0, 32.0, 950.0),
        "style": "lolnam_cinema",
        "params": {"motion_arc": 6.0, "motion_dolly": 3.0,
                   "third_dist": 950.0, "third_elev": 35.0,
                   "elev_start": 40.0, "elev_end": 32.0,
                   "dist_start": 1.10, "dist_end": 1.0},
    },
    "high_crane": {
        "description": "俯瞰ワイド（位置関係を読ませる）",
        "offset_start": (0.0, 55.0, 1300.0),
        "offset_end": (6.0, 58.0, 1400.0),
        "style": "cinema_top",
        "params": {"motion_arc": 5.0, "motion_dolly": 1.0,
                   "third_dist": 1400.0, "third_elev": 55.0,
                   "elev_start": 52.0, "elev_end": 56.0},
    },
    "close_quarter": {
        "description": "寄り追従（単独キルの密着、被害者は画角内）",
        "offset_start": (10.0, 42.0, 1050.0),
        "offset_end": (16.0, 36.0, 950.0),
        "style": "third",
        "params": {"motion_arc": 6.0, "motion_dolly": 3.0,
                   "third_dist": 950.0, "third_elev": 36.0,
                   "elev_start": 42.0, "elev_end": 36.0,
                   "dist_start": 1.10, "dist_end": 1.0},
    },
    "wide_establish": {
        "description": "引きワイド維持（集団戦・長尺・寄りゼロの現在形）",
        "offset_start": (4.0, 52.0, 1400.0),
        "offset_end": (10.0, 50.0, 1400.0),
        "style": "cinema_top",
        "params": {"motion_arc": 4.0, "motion_dolly": 0.5,
                   "third_dist": 1400.0, "third_elev": 50.0,
                   "elev_start": 52.0, "elev_end": 50.0},
    },
}

PRESET_NAMES = tuple(CAMERA_PRESETS)
DEFAULT_PRESET = "orbit_right"


def get_preset_names():
    return list(PRESET_NAMES)


def preset_menu_text():
    return "\n".join(
        f"  - {name}: {spec['description']}"
        for name, spec in CAMERA_PRESETS.items())


def rule_suggested_preset(row):
    """Rule suggestion shown to the AI (and the fallback intent).

    Mirrors janetto selection: finale hero/push, multi-kill and
    dispersed fights stay wide, quiet shots establish, a lone
    climax kill pushes in.
    """
    row = row or {}
    if row.get("is_final"):
        return "low_hero"
    if row.get("multi_kill") or (row.get("kill_count") or 0) >= 2:
        return "wide_establish"
    if row.get("tier") == "quiet":
        return "wide_establish"
    if row.get("climax_aligned") or row.get("tier") == "hot":
        return "push_in"
    if (row.get("assist_count") or 0) and not row.get("kill_count"):
        return "high_crane"
    return "orbit_right"


def resolve_preset(name, *, orbit_sign=0):
    """Validate an AI preset name and convert to filming params.

    Returns (style, params, record) or None for an unknown name --
    the caller then keeps the rule-chosen camera untouched.
    ``orbit_sign`` is the direction established by earlier shots
    (+1/-1/0); an opposite orbit is sign-unified, never reversed.
    """
    spec = CAMERA_PRESETS.get(name)
    if spec is None:
        return None
    params = dict(spec["params"])
    record = {"preset": name, "style": spec["style"],
              "direction_unified": False}
    arc = params.get("motion_arc", 0.0)
    if arc and orbit_sign and (arc > 0) != (orbit_sign > 0):
        params["motion_arc"] = -arc
        record["direction_unified"] = True
    record["orbit_sign"] = (1 if params.get("motion_arc", 0) > 0
                            else -1 if params.get("motion_arc", 0) < 0
                            else int(orbit_sign or 0))
    return spec["style"], params, record


def _smoothstep(u):
    u = max(0.0, min(1.0, float(u)))
    return u * u * (3.0 - 2.0 * u)


def generate_preset_keys(preset_name, kill_rel, total_dur, fps=20.0,
                         is_first_shot=False):
    """Abstract preset trajectory (diagnostics / QA reference).

    Sampling is for checking the preset against the physical caps,
    not a live camera send: filming still goes through the existing
    sequence keys (quasi-dense linear, Hermite inside), never a
    fixed-rate POST.  Rates are capped by apply_rate_limits.

    fix85 (DeepSeek): smoothstep on BOTH sides of the kill -- the
    old post-kill settle was linear in u, so angular velocity
    jumped from ~0 (smoothstep end) to a constant at the kill
    instant -- plus a settle hold at the shot head (0.5s on the
    opening shot, 0.3s otherwise) so the move never starts with
    a velocity step.  Peak ease is 0.85 at the kill, then the
    remaining 15% completes with its own smoothstep (janetto:
    push, then ease out to show the result; never stay pushed
    in, never stop dead at the kill either).
    """
    spec = CAMERA_PRESETS.get(preset_name,
                              CAMERA_PRESETS[DEFAULT_PRESET])
    yaw0, pitch0, dist0 = spec["offset_start"]
    yaw1, pitch1, dist1 = spec["offset_end"]
    total = max(0.3, float(total_dur))
    kill = min(max(0.1, float(kill_rel)), total)
    settle_hold = (min(0.5, total * 0.15) if is_first_shot
                   else min(0.3, total * 0.10))
    settle_hold = min(settle_hold, max(0.0, kill - 0.1))
    peak_ease = 0.85
    n = max(3, int(round(total * fps)) + 1)
    keys = []
    for i in range(n):
        t = min(total, i / fps)
        if t < settle_hold:
            ease = 0.0
        elif t < kill:
            ease = peak_ease * _smoothstep(
                (t - settle_hold) / max(kill - settle_hold, 1e-6))
        else:
            ease = peak_ease + (1.0 - peak_ease) * _smoothstep(
                (t - kill) / max(total - kill, 1e-6))
        keys.append({
            "t": round(t, 4),
            "yaw": round(yaw0 + (yaw1 - yaw0) * ease, 3),
            "pitch": round(min(PITCH_MAX, max(
                PITCH_MIN, pitch0 + (pitch1 - pitch0) * ease)), 3),
            "dist": round(max(DIST_MIN,
                              dist0 + (dist1 - dist0) * ease), 1),
        })
    return apply_rate_limits(keys)


def compute_velocity_profile(keys):
    """Angular velocity/acceleration diagnostics for preset keys.

    fix85 (DeepSeek): lets a caller check whether a preset
    trajectory would trip the camera QA velocity_change gate
    before filming.  ``velocity_change_frames`` counts intervals
    whose angular acceleration exceeds 150 deg/s^2 (a 2.5 deg/s
    velocity step inside one 60Hz key interval).
    """
    if len(keys) < 3:
        return {"max_velocity_deg_per_s": 0.0,
                "max_acceleration_deg_per_s2": 0.0,
                "velocity_change_frames": 0}
    velocities = []
    for prev, cur in zip(keys, keys[1:]):
        dt = max(1e-4, cur["t"] - prev["t"])
        velocities.append(math.hypot(cur["yaw"] - prev["yaw"],
                                     cur["pitch"] - prev["pitch"])
                          / dt)
    accelerations = []
    for i in range(1, len(velocities)):
        dt = max(1e-4, keys[i + 1]["t"] - keys[i]["t"])
        accelerations.append(
            abs(velocities[i] - velocities[i - 1]) / dt)
    return {
        "max_velocity_deg_per_s": round(max(velocities), 3),
        "max_acceleration_deg_per_s2": round(
            max(accelerations) if accelerations else 0.0, 3),
        "velocity_change_frames": sum(
            1 for a in accelerations if a > 150.0),
    }


def apply_rate_limits(keys, yaw_rate_max=YAW_RATE_MAX,
                      pitch_rate_max=PITCH_RATE_MAX,
                      angular_max=ANGULAR_MAX,
                      dist_log_max=DIST_LOG_RATE_MAX):
    """Enforce the janetto/app physical caps on preset keys."""
    if len(keys) < 2:
        return keys
    out = [dict(keys[0])]
    for cur0 in keys[1:]:
        prev, cur = out[-1], dict(cur0)
        dt = max(1e-4, cur["t"] - prev["t"])
        for key, cap in (("yaw", yaw_rate_max),
                         ("pitch", pitch_rate_max)):
            delta = cur[key] - prev[key]
            limit = cap * dt
            if abs(delta) > limit:
                cur[key] = round(prev[key] + math.copysign(limit, delta), 3)
        d_ang = math.hypot(cur["yaw"] - prev["yaw"],
                           cur["pitch"] - prev["pitch"]) / dt
        if d_ang > angular_max:
            scale = angular_max / d_ang
            cur["yaw"] = round(prev["yaw"]
                               + (cur["yaw"] - prev["yaw"]) * scale, 3)
            cur["pitch"] = round(prev["pitch"]
                                 + (cur["pitch"] - prev["pitch"]) * scale, 3)
        if prev["dist"] > 0 and cur["dist"] > 0:
            log_ratio = math.log(cur["dist"] / prev["dist"])
            limit = dist_log_max * dt
            if abs(log_ratio) > limit:
                cur["dist"] = round(max(
                    DIST_MIN,
                    prev["dist"] * math.exp(
                        math.copysign(limit, log_ratio))), 1)
        cur["pitch"] = round(min(PITCH_MAX, max(PITCH_MIN, cur["pitch"])), 3)
        cur["dist"] = round(max(DIST_MIN, cur["dist"]), 1)
        out.append(cur)
    return out
