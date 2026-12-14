"""fix61 subject-relative spherical camera solver.

Replaces the fix54-59 patchwork (stacked distance multipliers,
separate position/rotation smoothing, elevation/distance floors
fighting each other).  One clean pipeline:

1. Desired offset (from the plan) -> spherical (yaw, pitch, dist)
   around the smoothed subject/focus point.
2. Occlusion-proxy yaw candidate (8 directions, no terrain data
   exists in the app, so scoring is a documented proxy).
3. Hard clamps: pitch 25-60deg, subject screen-height occupancy
   (normal 15-25%, kill 25-40%), screen-margin framing pull-back.
4. Zero-phase smoothing of yaw/pitch/log-distance only, then
   rate caps (yaw 25deg/s, pitch 15deg/s, |d ln d/dt| 0.25/s;
   tighter within +-0.25s of a kill).  Subject trajectory is
   smoothed by the caller (zero-phase).
5. Rotation is ALWAYS analytic look-at (chest height) computed
   from the final solved offset.  No plan rotation, no stale
   fallback: failure raises and the take falls back upstream.

Occupancy formula: occ = H / (2 * dist * tan(fov/2)), H=180u.
At FOV45: occ15% -> dist1449, 25% -> 869, 40% -> 543.  Hence
distance floors 500/540/560 (nearClip 300 + margin); the old 700/720 floors capped kill occupancy at ~30% and, stacked
with pull-backs, left the subject 6-10% in 1511.
"""
from __future__ import annotations

import math

PITCH_MIN_DEG = 25.0
PITCH_MAX_DEG = 60.0
SUBJECT_HEIGHT_UNITS = 180.0
OCCUPANCY_NORMAL = (0.15, 0.25)
OCCUPANCY_KILL = (0.25, 0.40)
CENTER_MARGIN_FRACTION = 0.15
FRAMING_INNER_FRACTION = 1.0 - 2.0 * CENTER_MARGIN_FRACTION  # 0.7
FRAMING_SOLVE_MAX_FACTOR = 2.2
FRAMING_SUBJECT_RADIUS = 90.0
FRAME_ASPECT = 16.0 / 9.0
FOCUS_HEIGHT_OFFSET = 100.0
ABSOLUTE_DISTANCE_FLOOR = 500.0
KILL_DISTANCE_FLOOR = 560.0
REPLAYONLY_KILL_DISTANCE_FLOOR = 540.0
YAW_RATE_MAX = 10.0  # fix61 smoothness first
PITCH_RATE_MAX = 6.0
DIST_LOG_RATE_MAX = 0.20  # reach kill occupancy within ramp
STILLNESS_HALF_WINDOW = 0.25
STILLNESS_YAW_RATE_MAX = 4.0
STILLNESS_PITCH_RATE_MAX = 3.0
STILLNESS_DIST_LOG_RATE_MAX = 0.05
ANGULAR_VELOCITY_MAX = 12.0  # combined yaw+pitch, deg/s


def subject_occupancy(distance, fov_deg):
    if distance <= 0:
        return 0.0
    return SUBJECT_HEIGHT_UNITS / (
        2.0 * distance * math.tan(math.radians(fov_deg) / 2.0))


def occupancy_distance(occupancy, fov_deg):
    return SUBJECT_HEIGHT_UNITS / (
        2.0 * occupancy * math.tan(math.radians(fov_deg) / 2.0))


def _ease01(u):
    u = max(0.0, min(1.0, u))
    return u * u * (3.0 - 2.0 * u)


def kill_weight(t, kill_times):
    """0 in travel, 1 across the kill (smoothstep edges)."""
    best = 0.0
    for kill in kill_times or ():
        rel = t - kill
        if -1.6 < rel < -0.2:
            w = _ease01((rel + 1.6) / 1.4)
        elif -0.2 <= rel <= 0.5:
            w = 1.0
        elif 0.5 < rel < 1.4:
            w = 1.0 - _ease01((rel - 0.5) / 0.9)
        else:
            w = 0.0
        best = max(best, w)
    return best


def framing_required_distance(offset, focus, points, fov_deg):
    """Distance so every point stays inside the 15% margin."""
    norm = math.sqrt(sum(c * c for c in offset))
    if norm <= 1e-9 or not points:
        return 0.0
    forward = tuple(-c / norm for c in offset)
    right = (-forward[2], 0.0, forward[0])
    rn = math.hypot(right[0], right[2])
    if rn <= 1e-9:
        right, rn = (1.0, 0.0, 0.0), 1.0
    right = (right[0] / rn, 0.0, right[2] / rn)
    up = (right[1] * forward[2] - right[2] * forward[1],
          right[2] * forward[0] - right[0] * forward[2],
          right[0] * forward[1] - right[1] * forward[0])
    fov = fov_deg if 1.0 < fov_deg < 179.0 else 60.0
    tan_v = math.tan(math.radians(fov) / 2.0)
    tan_h = tan_v * FRAME_ASPECT
    required = 0.0
    for point in points:
        rel = tuple(point[a] - focus[a] for a in range(3))
        lat = abs(sum(rel[a] * right[a] for a in range(3)))
        vert = abs(sum(rel[a] * up[a] for a in range(3)))
        required = max(
            required,
            (lat + FRAMING_SUBJECT_RADIUS)
            / (FRAMING_INNER_FRACTION * tan_h),
            (vert + FRAMING_SUBJECT_RADIUS)
            / (FRAMING_INNER_FRACTION * tan_v))
    return required


def choose_occlusion_yaw_offset(yaws, pitches, distances, targets,
                                victim_points=None):
    """Pick a constant yaw shift from 8 candidates (proxy score).

    No terrain/heightmap data exists in the app, so this cannot
    raycast.  Proxy: prefer higher pitch/height (less foreground
    in the way), prefer viewing perpendicular to the hero-victim
    axis (both champions separated on screen, neither behind the
    other), penalise deviation from the planned yaw.  Returns
    (offset_deg, scores dict).  Only applied by caller when it
    beats the planned yaw by a margin."""
    # fix61: no terrain data, so extreme shifts are harm
    # without evidence (1620: -52.5deg always, into terrain).
    candidates = [-22.5, -15.0, -7.5, 7.5, 15.0, 22.5]
    # hero-victim axis (mean), if available
    axis = None
    if victim_points:
        sx = sz = 0.0
        n = 0
        for target, victim in zip(targets, victim_points):
            if victim is None:
                continue
            sx += victim[0] - target[0]
            sz += victim[2] - target[2]
            n += 1
        if n and math.hypot(sx, sz) > 1e-6:
            axis = math.degrees(math.atan2(sx, sz))
    mean_pitch = sum(pitches) / len(pitches) if pitches else 40.0
    mean_yaw = yaws[len(yaws) // 2] if yaws else 0.0
    scores = {}
    for cand in [0.0] + candidates:
        score = 0.02 * mean_pitch  # height proxy, same for all
        # Continuity/hysteresis penalty: stay near planned yaw,
        # but not so strong the candidate can never win
        # (0.01/deg made every candidate lose to 0: dead code).
        score -= 0.002 * abs(cand)
        if axis is not None:
            # camera azimuth vs axis: perpendicular = 90deg diff
            diff = abs(((mean_yaw + cand - axis + 180.0) % 360.0)
                       - 180.0)
            score += 0.6 * (1.0 - abs(diff - 90.0) / 90.0)
        scores[cand] = round(score, 4)
    best = max(scores, key=lambda c: scores[c])
    return best, scores


def _smooth(values, sigma, step):
    if sigma <= 0 or len(values) < 3 or step <= 0:
        return list(values)
    radius = max(1, int(math.ceil(3.0 * sigma / step)))
    weights = [math.exp(-0.5 * (i * step / sigma) ** 2)
               for i in range(-radius, radius + 1)]
    total = sum(weights)
    weights = [w / total for w in weights]
    n = len(values)
    out = []
    for i in range(n):
        acc = 0.0
        for k, w in enumerate(weights):
            j = i + k - radius
            if j < 0:
                v = 2.0 * values[0] - values[min(-j, n - 1)]
            elif j >= n:
                v = 2.0 * values[-1] - values[max(2 * (n - 1) - j, 0)]
            else:
                v = values[j]
            acc += w * v
        out.append(acc)
    return out


def _unwrap(values):
    out, offset, prev = [], 0.0, None
    for v in values:
        if prev is not None:
            delta = (v - prev + 180.0) % 360.0 - 180.0
            offset += delta - (v - prev)
        out.append(v + offset)
        prev = v
    return out


def _rate_limit(values, caps):
    """Zero-phase envelope-average slope limiter.

    Upper/lower envelopes are cap-Lipschitz (triangle
    inequality over per-interval caps), so their average is
    too, and it anticipates ramps instead of lagging them
    (a forward/backward clamp lagged the kill occupancy
    ramp and failed the QA gate)."""
    y = list(values)
    if len(y) < 2:
        return y
    upper = list(y)
    for i in range(1, len(y)):
        upper[i] = min(upper[i], upper[i - 1] + caps[i - 1])
    for i in range(len(y) - 2, -1, -1):
        upper[i] = min(upper[i], upper[i + 1] + caps[i])
    lower = list(y)
    for i in range(1, len(y)):
        lower[i] = max(lower[i], lower[i - 1] - caps[i - 1])
    for i in range(len(y) - 2, -1, -1):
        lower[i] = max(lower[i], lower[i + 1] - caps[i])
    return [0.5 * (a + b) for a, b in zip(upper, lower)]


def _caps(times, kill_times, normal, still):
    caps = []
    for i in range(len(times) - 1):
        dt = max(0.0, times[i + 1] - times[i])
        mid = 0.5 * (times[i] + times[i + 1])
        # +dt/2 so intervals touching the +-0.25s window
        # boundary are also stillness-capped.
        rate = still if any(
            abs(mid - k) <= STILLNESS_HALF_WINDOW + dt / 2.0
            for k in (kill_times or ())) else normal
        caps.append(rate * dt)
    return caps


def solve_camera(times, targets, focus_points, desired_offsets,
                 fovs, kill_times=None, min_pitch_deg=None,
                 kill_distance_floor=KILL_DISTANCE_FLOOR,
                 framing_points=None, victim_points=None,
                 pitch_bonus_deg=0.0, yaw_offset_deg=None,
                 smooth_sigma=0.20):
    """Solve spherical camera keys. Returns (offsets, rotations,
    qa_rows, diagnostics).  Offsets are focus-relative; rotations
    are analytic look-at Euler dicts per key."""
    from core.camera_tuning import target_center_rotation
    n = len(times)
    # fix61 anti-flicker: zero-phase smooth the focus path
    # (Kalista hops made camera speed spike to 1791 u/s and
    # velocity change p95 420 u/s/key in 1620).  No lag:
    # symmetric kernel.  Targets stay raw for centre checks.
    if n >= 3:
        step0 = (times[-1] - times[0]) / (n - 1)
        cols = [_smooth([f[a] for f in focus_points], 0.30, step0)
                for a in range(3)]
        focus_points = [tuple(cols[a][i] for a in range(3))
                        for i in range(n)]
    pitch_floor = max(PITCH_MIN_DEG, float(min_pitch_deg or 0.0))
    pitch_floor = min(pitch_floor + pitch_bonus_deg, PITCH_MAX_DEG)
    yaws, pitches, dists = [], [], []
    framing_required = []
    for i in range(n):
        x, y, z = desired_offsets[i]
        dist = math.sqrt(x * x + y * y + z * z)
        if dist <= 1e-9:
            raise ValueError("desired camera offset is zero")
        yaws.append(math.degrees(math.atan2(x, z)))
        pitches.append(math.degrees(
            math.atan2(y, math.hypot(x, z))))
        dists.append(dist)
        points = (framing_points[i]
                  if framing_points and i < len(framing_points)
                  else [targets[i]])
        framing_required.append(framing_required_distance(
            desired_offsets[i], focus_points[i], points, fovs[i]))
    yaws = _unwrap(yaws)
    # Occlusion-proxy yaw candidate (constant shift, no jump).
    if yaw_offset_deg is None:
        yaw_offset, occ_scores = choose_occlusion_yaw_offset(
            yaws, pitches, dists, targets, victim_points)
        if occ_scores.get(yaw_offset, 0) <= occ_scores.get(0.0, 0) + 0.15:
            yaw_offset = 0.0
    else:
        yaw_offset, occ_scores = float(yaw_offset_deg), {}
    yaws = [v + yaw_offset for v in yaws]
    # Hard clamps before smoothing.
    for i in range(n):
        w = kill_weight(times[i], kill_times)
        pitches[i] = max(pitch_floor + 4.0 * w,
                         min(PITCH_MAX_DEG, pitches[i]))
        # framing pull-back (margin enforced, capped factor)
        if framing_required[i] > dists[i]:
            dists[i] = min(framing_required[i],
                           dists[i] * FRAMING_SOLVE_MAX_FACTOR)
        # occupancy distance band, interpolated by kill weight
        occ_min = OCCUPANCY_NORMAL[0] + w * (
            OCCUPANCY_KILL[0] - OCCUPANCY_NORMAL[0])
        occ_max = OCCUPANCY_NORMAL[1] + w * (
            OCCUPANCY_KILL[1] - OCCUPANCY_NORMAL[1])
        dist_max = occupancy_distance(occ_min, fovs[i])
        dist_min = occupancy_distance(occ_max, fovs[i])
        floor = max(ABSOLUTE_DISTANCE_FLOOR,
                    (kill_distance_floor or 0.0) if w > 0 else 0.0)
        dist_min = max(dist_min, floor)
        # fix61: occupancy is the hard constraint.  Victim
        # framing may pull back only to the occupancy floor
        # distance; beyond that the victim leaves frame edge
        # rather than shrinking the subject (1620: framing
        # 1761-2103 crushed occupancy to ~10%).
        dists[i] = min(dists[i], dist_max)
        dists[i] = max(dists[i], dist_min)
    # Smooth spherical channels only, then rate caps, re-clamp.
    step = (times[-1] - times[0]) / (n - 1) if n > 1 else 0.0
    yaws = _rate_limit(_smooth(yaws, smooth_sigma, step),
                       _caps(times, kill_times, YAW_RATE_MAX,
                             STILLNESS_YAW_RATE_MAX))
    pitches = _rate_limit(_smooth(pitches, smooth_sigma, step),
                          _caps(times, kill_times, PITCH_RATE_MAX,
                                STILLNESS_PITCH_RATE_MAX))
    logd = _rate_limit(
        _smooth([math.log(d) for d in dists], smooth_sigma, step),
        _caps(times, kill_times, DIST_LOG_RATE_MAX,
              STILLNESS_DIST_LOG_RATE_MAX))
    # Final distance clamps (floors + occupancy ceiling) are
    # applied to the whole curve, then the log-distance rate
    # cap is re-applied: clamping per-key after rate limiting
    # reintroduced zoom jumps (measured 0.73/s vs cap 0.35/s
    # when the kill occupancy ceiling pulled distance down).
    final_dists = []
    for i in range(n):
        dist = max(ABSOLUTE_DISTANCE_FLOOR, math.exp(logd[i]))
        if kill_weight(times[i], kill_times) > 0.5:
            dist = max(dist, kill_distance_floor or 0.0)
        w = kill_weight(times[i], kill_times)
        occ_min = OCCUPANCY_NORMAL[0] + w * (
            OCCUPANCY_KILL[0] - OCCUPANCY_NORMAL[0])
        dist_ceiling = occupancy_distance(occ_min, fovs[i])
        dist = min(dist, dist_ceiling)  # fix61 hard cap
        final_dists.append(dist)
    logd = _rate_limit(
        [math.log(d) for d in final_dists],
        _caps(times, kill_times, DIST_LOG_RATE_MAX,
              STILLNESS_DIST_LOG_RATE_MAX))
    final_dists = [max(ABSOLUTE_DISTANCE_FLOOR, math.exp(v))
                   for v in logd]
    for i in range(n):
        if kill_weight(times[i], kill_times) > 0.5:
            final_dists[i] = max(final_dists[i],
                                 kill_distance_floor or 0.0)
    offsets, rotations, rows = [], [], []
    for i in range(n):
        pitch = max(pitch_floor + 4.0 * kill_weight(times[i], kill_times),
                    min(PITCH_MAX_DEG, pitches[i]))
        dist = final_dists[i]
        yaw_r = math.radians(yaws[i])
        pitch_r = math.radians(pitch)
        horiz = dist * math.cos(pitch_r)
        offset = (horiz * math.sin(yaw_r), dist * math.sin(pitch_r),
                  horiz * math.cos(yaw_r))
        # fix61: clamp effective focus near the subject so
        # centre_offset stays within margin (victim blend
        # was dragging the subject off-centre).  Offset is
        # re-based on the caller's focus point.
        rel_focus = tuple(focus_points[i][a] - targets[i][a]
                          for a in range(3))
        rel_norm = math.sqrt(sum(c * c for c in rel_focus))
        max_rel = 0.20 * dist * math.tan(
            math.radians(fovs[i]) / 2.0) * FRAME_ASPECT
        if rel_norm > max_rel > 0:
            rel_focus = tuple(c * max_rel / rel_norm
                              for c in rel_focus)
        eff_focus = tuple(targets[i][a] + rel_focus[a]
                          for a in range(3))
        cam = tuple(eff_focus[a] + offset[a] for a in range(3))
        offsets.append(tuple(cam[a] - focus_points[i][a]
                             for a in range(3)))
        aim = (eff_focus[0],
               eff_focus[1] + FOCUS_HEIGHT_OFFSET,
               eff_focus[2])
        rot = target_center_rotation(
            tuple(cam[a] - aim[a] for a in range(3)))
        rotations.append(rot)
        occ = subject_occupancy(dist, fovs[i])
        # centre offset: subject vs focus, as fraction of half-frame
        rel = tuple(targets[i][a] - eff_focus[a]
                    for a in range(3))
        centre = math.sqrt(sum(c * c for c in rel)) / max(
            1e-9, dist * math.tan(math.radians(fovs[i]) / 2.0)
            * FRAME_ASPECT)
        rows.append({
            "time": round(times[i], 4),
            "yaw_deg": round(yaws[i], 3),
            "pitch_deg": round(pitch, 3),
            "distance": round(dist, 1),
            "occupancy": round(occ, 4),
            "centre_offset": round(centre, 4),
            "kill_weight": round(kill_weight(times[i], kill_times), 3),
        })
    # angular velocity per interval
    for i in range(1, n):
        dt = max(1e-9, times[i] - times[i - 1])
        rows[i]["angular_velocity_deg_s"] = round(math.hypot(
            rows[i]["yaw_deg"] - rows[i - 1]["yaw_deg"],
            rows[i]["pitch_deg"] - rows[i - 1]["pitch_deg"]) / dt, 3)
    if rows:
        rows[0]["angular_velocity_deg_s"] = 0.0
    # fix61: camera velocity change per key (flicker metric)
    cams = [tuple(focus_points[i][a] + offsets[i][a]
                  for a in range(3)) for i in range(n)]
    vels = []
    for i in range(1, n):
        dt = max(1e-9, times[i] - times[i - 1])
        vels.append(tuple((cams[i][a] - cams[i - 1][a]) / dt
                          for a in range(3)))
    for i in range(n):
        rows[i]["camera_speed"] = round(
            math.sqrt(sum(v * v for v in vels[min(i, len(vels) - 1)]))
            if vels else 0.0, 1)
        if 1 <= i < len(vels):
            rows[i]["velocity_change"] = round(math.sqrt(sum(
                (vels[i][a] - vels[i - 1][a]) ** 2
                for a in range(3))), 1)
        else:
            rows[i]["velocity_change"] = 0.0
    diag = {
        "solver": "spherical_fix61",
        "pitch_floor_deg": pitch_floor,
        "pitch_range_deg": [PITCH_MIN_DEG, PITCH_MAX_DEG],
        "occupancy_normal": list(OCCUPANCY_NORMAL),
        "occupancy_kill": list(OCCUPANCY_KILL),
        "centre_margin_fraction": CENTER_MARGIN_FRACTION,
        "occlusion_yaw_offset_deg": yaw_offset,
        "occlusion_proxy_scores": {str(k): v for k, v in occ_scores.items()},
        "framing_required_distance_max": round(
            max(framing_required, default=0.0), 1),
        "rotation_mode": "analytic_look_at_every_key",
        "rotation_recompute_fallbacks": 0,
    }
    return offsets, rotations, rows, diag


def camera_qa_gate(rows, dark_ratio=None):
    """Per-key QA gate. Returns dict with passed/violations/csv.

    Checks pitch range, occupancy band (kill vs normal by
    kill_weight), centre offset, angular velocity, and the
    dark-frame ratio when measured upstream (dark_qa)."""
    violations = []
    for row in rows:
        w = row.get("kill_weight", 0.0)
        occ_lo = OCCUPANCY_NORMAL[0] + w * (
            OCCUPANCY_KILL[0] - OCCUPANCY_NORMAL[0])
        occ_hi = OCCUPANCY_NORMAL[1] + w * (
            OCCUPANCY_KILL[1] - OCCUPANCY_NORMAL[1])
        # small tolerance for smoothing/floor interaction
        if not (PITCH_MIN_DEG - 0.01 <= row["pitch_deg"]
                <= PITCH_MAX_DEG + 0.01):
            violations.append({"time": row["time"], "check": "pitch",
                               "value": row["pitch_deg"]})
        if row["occupancy"] < occ_lo * 0.92 or \
                row["occupancy"] > occ_hi * 1.08:
            violations.append({"time": row["time"],
                               "check": "occupancy",
                               "value": row["occupancy"],
                               "band": [round(occ_lo, 3),
                                        round(occ_hi, 3)]})
        if row["centre_offset"] > CENTER_MARGIN_FRACTION + 0.10:
            violations.append({"time": row["time"],
                               "check": "centre_offset",
                               "value": row["centre_offset"]})
        if row.get("velocity_change", 0.0) > 200.0:
            violations.append({"time": row["time"],
                               "check": "velocity_change",
                               "value": row["velocity_change"]})
        if row.get("angular_velocity_deg_s", 0.0) > ANGULAR_VELOCITY_MAX:
            violations.append({"time": row["time"],
                               "check": "angular_velocity",
                               "value": row["angular_velocity_deg_s"]})
    if dark_ratio is not None and dark_ratio > 0.10:
        violations.append({"time": None, "check": "dark_ratio",
                           "value": dark_ratio})
    header = ("time,yaw_deg,pitch_deg,distance,occupancy,"
              "centre_offset,kill_weight,angular_velocity_deg_s")
    lines = [header] + [
        ",".join(str(row.get(k, "")) for k in (
            "time", "yaw_deg", "pitch_deg", "distance", "occupancy",
            "centre_offset", "kill_weight",
            "angular_velocity_deg_s")) for row in rows]
    return {
        "passed": not violations,
        "violation_count": len(violations),
        "violations": violations[:50],
        "keys_checked": len(rows),
        "dark_ratio": dark_ratio,
        "csv": "\n".join(lines),
    }
