"""Subject-relative spherical camera solver (fix63 distance).

One clean pipeline:

1. Desired offset (from the plan) -> spherical (yaw, pitch, dist)
   around the smoothed subject/focus point.
2. Occlusion-proxy yaw candidate (no terrain data exists in the
   app, so scoring is a documented proxy).
3. Hard constraints, in priority order: victim/subject screen-
   margin framing (pull back as far as needed, uncapped), then
   the distance floors, then the occupancy *upper* bound (never
   closer than the band).  There is deliberately NO distance
   ceiling / occupancy lower-bound clamp: fix62's ceiling pulled
   the camera in whenever framing wanted it out, which is why
   1842 was too close by design.
4. Zero-phase smoothing of yaw/pitch/log-distance only, then
   rate caps (tighter within +-0.25s of a kill).  The hard
   constraints are then re-applied as a rate-capped majorant
   (anticipating pull-back / lingering far), never as a bare
   per-key max(): the bare max() broke the 0.20 log-rate cap
   (0.35-0.53/s measured) whenever framing/floor jumped,
   while the majorant keeps framing, the 800 kill floor and
   the occupancy upper bound at every key AND the rate cap.
5. Rotation is ALWAYS analytic look-at (chest height) computed
   from the final solved offset.

Occupancy: occ = H / (2 * dist * tan(fov/2)), H=180u.
fix63 bands (1842 reviews): normal 8-14%, kill 12-20%, FOV
55-60.  At FOV57.5 that is dist ~1180-2070 normal and
~830-1380 at the kill; floors 700 absolute / 800 at the kill
(replay-only also 800) sit under the kill band, so the band --
not the floor -- is what normally decides.
"""
from __future__ import annotations

import math

PITCH_MIN_DEG = 25.0
PITCH_MAX_DEG = 60.0
SUBJECT_HEIGHT_UNITS = 180.0
OCCUPANCY_NORMAL = (0.08, 0.14)
OCCUPANCY_KILL = (0.12, 0.20)
CENTER_MARGIN_FRACTION = 0.15
FRAMING_INNER_FRACTION = 1.0 - 2.0 * CENTER_MARGIN_FRACTION  # 0.7
# QA centre-offset limit = the framing inner fraction itself:
# framing guarantees the subject inside the 15% screen margin
# (centre offset <= 0.70 of the half-frame), so a stricter QA
# threshold (the old 0.50) failed legitimate killer/victim
# focus blends that framing had deliberately produced.
CENTRE_OFFSET_MAX = FRAMING_INNER_FRACTION
FRAMING_SUBJECT_RADIUS = 90.0
FRAME_ASPECT = 16.0 / 9.0
FOCUS_HEIGHT_OFFSET = 100.0
ABSOLUTE_DISTANCE_FLOOR = 700.0
KILL_DISTANCE_FLOOR = 800.0
REPLAYONLY_KILL_DISTANCE_FLOOR = 800.0
YAW_RATE_MAX = 10.0  # fix61 smoothness first
PITCH_RATE_MAX = 6.0
DIST_LOG_RATE_MAX = 0.20  # reach kill occupancy within ramp
STILLNESS_HALF_WINDOW = 0.25
STILLNESS_YAW_RATE_MAX = 4.0
STILLNESS_PITCH_RATE_MAX = 3.0
STILLNESS_DIST_LOG_RATE_MAX = 0.05
ANGULAR_VELOCITY_MAX = 12.0  # combined yaw+pitch, deg/s
# fix73 (DeepSeek+Qwen, PC 2026-12-15 13:16): one
# velocity_change violation truncated shots 2-5 (2.6s video).
# Motion-smoothness violations are SOFT up to a hard ceiling:
# the shot is kept with gentler presentation (degraded)
# instead of discarding it and every later shot.  Framing
# violations (pitch/occupancy/centre/dark) stay HARD.
VELOCITY_CHANGE_MAX = 200.0
VELOCITY_CHANGE_HARD_MAX = 600.0
ANGULAR_VELOCITY_HARD_MAX = 24.0
# fix64 AA強調: during an AA-rush window (planner
# detect_aa_rush) the desired distance is capped at the
# occupancy for 12% + 6%*emphasis -- inside the kill band
# (12-20%), near but above the 800 kill floor, never closer.
# Outside the window the fix63 bands are untouched (pulled
# back).  Framing / floors still override the cap via max().
AA_OCCUPANCY_BASE = 0.12
AA_OCCUPANCY_SPAN = 0.06
AA_RAMP_IN_SECONDS = 0.90
AA_RAMP_OUT_SECONDS = 0.40
# Distance log-rate while pushing in for AA: only slightly
# above the normal 0.20 cap.  Smoothness outranks travel
# (Aimin): the zero-phase limiter anticipates the push, so
# it begins inside the normal occupancy band before the
# window and reaches kill-band framing during the rush
# instead of lunging.  The +-0.25s kill stillness cap is
# unchanged.
AA_DIST_LOG_RATE_MAX = 0.22
# fix66 (2357 reviews: direction reversals 40-100%, effective
# 10-42fps): velocity caps alone let acceleration/jerk spike
# at every key, which reads as direction reversal.  Generation
# now also caps acceleration and jerk per channel, and the
# focus path is a zero-phase critically-damped spring (no lag,
# no overshoot) instead of a plain Gaussian, then the same
# kinematic limiter.  Caps are generous -- they only cut
# spikes, normal travel is untouched.
FOCUS_SPRING_OMEGA = 6.0  # rad/s, ~fix61 sigma=0.30 response
FOCUS_VELOCITY_MAX = 900.0  # world units/s per axis
FOCUS_ACCEL_MAX = 4500.0  # world units/s^2 per axis
FOCUS_JERK_MAX = 45000.0  # world units/s^3 per axis
YAW_ACCEL_MAX = 60.0  # deg/s^2
YAW_JERK_MAX = 600.0  # deg/s^3
PITCH_ACCEL_MAX = 40.0
PITCH_JERK_MAX = 400.0
DIST_LOG_ACCEL_MAX = 1.2  # log-distance /s^2
DIST_LOG_JERK_MAX = 12.0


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


def normalize_aa_windows(aa_windows):
    """[(start, end, emphasis), ...] from planner records.

    Accepts dicts (start_s/end_s or start/end, emphasis or
    strength; planner aa_window records as-is) or
    (start, end[, emphasis]) tuples, on the same clock as the
    solve times.  Malformed entries raise ValueError -- a
    silently dropped window would silently lose the AA
    emphasis.  None/empty -> []."""
    if not aa_windows:
        return []
    out = []
    for raw in aa_windows:
        if isinstance(raw, dict):
            start = raw.get("start_s", raw.get("start"))
            end = raw.get("end_s", raw.get("end"))
            emphasis = raw.get("emphasis",
                               raw.get("strength", 0.75))
        else:
            try:
                values = tuple(raw)
            except TypeError:
                raise ValueError(
                    f"AA区間が不正です: {raw!r}") from None
            if len(values) not in (2, 3):
                raise ValueError(f"AA区間が不正です: {raw!r}")
            start, end = values[0], values[1]
            emphasis = values[2] if len(values) == 3 else 0.75
        try:
            start, end, emphasis = (float(start), float(end),
                                    float(emphasis))
        except (TypeError, ValueError):
            raise ValueError(
                f"AA区間が数値ではありません: {raw!r}") from None
        if not all(math.isfinite(v)
                   for v in (start, end, emphasis)) \
                or end < start:
            raise ValueError(f"AA区間が不正です: {raw!r}")
        out.append((start, end, max(0.0, min(1.0, emphasis))))
    return sorted(out)


def aa_weight(t, aa_windows):
    """0 outside, emphasis inside an AA window (smoothstep
    ramp in before the first hit, hold through the kill,
    ramp out after).  ``aa_windows`` is the normalized
    [(start, end, emphasis)] form."""
    best = 0.0
    for start, end, emphasis in aa_windows or ():
        if start - AA_RAMP_IN_SECONDS <= t < start:
            w = _ease01((t - (start - AA_RAMP_IN_SECONDS))
                        / AA_RAMP_IN_SECONDS)
        elif start <= t <= end:
            w = 1.0
        elif end < t <= end + AA_RAMP_OUT_SECONDS:
            w = 1.0 - _ease01((t - end) / AA_RAMP_OUT_SECONDS)
        else:
            w = 0.0
        best = max(best, emphasis * w)
    return best


def framing_required_distance(offset, focus, points, fov_deg,
                              scales=None):
    """Distance so every point stays inside the 15% margin.

    ``scales`` (fix85) optionally fades each point's required
    distance in/out (0..1, aligned with ``points``).  The victim
    used to join the framing set in one key at kill-1.6s, so the
    hard distance floor jumped by hundreds of units in a single
    interval and the rate-capped majorant turned that into a
    velocity_change spike (PC 2026-12-15 18:24, shot-001 hard
    velocity_change x1 after every gentler re-solve -- the sigma
    ladder cannot calm a floor discontinuity).  Fading the
    victim's requirement with the same smoothstep ramp as the
    focus blend makes the floor itself C1; at the kill the
    scale is 1 and the victim framing guarantee is unchanged.
    """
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
    for index, point in enumerate(points):
        scale = 1.0
        if scales is not None and index < len(scales):
            scale = max(0.0, min(1.0, float(scales[index])))
        if scale <= 0.0:
            continue
        rel = tuple(point[a] - focus[a] for a in range(3))
        lat = abs(sum(rel[a] * right[a] for a in range(3)))
        vert = abs(sum(rel[a] * up[a] for a in range(3)))
        required = max(
            required,
            scale * max(
                (lat + FRAMING_SUBJECT_RADIUS)
                / (FRAMING_INNER_FRACTION * tan_h),
                (vert + FRAMING_SUBJECT_RADIUS)
                / (FRAMING_INNER_FRACTION * tan_v)))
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


def _spring_pass(times, values, omega):
    """One causal critically-damped spring tracking pass."""
    p, v = float(values[0]), 0.0
    out = [p]
    for i in range(1, len(values)):
        dt = max(1e-9, times[i] - times[i - 1])
        # Substep so semi-implicit Euler stays stable/accurate
        # even on coarse key grids.
        steps = max(1, int(math.ceil(dt * omega / 0.25)))
        h = dt / steps
        for _ in range(steps):
            a = omega * omega * (values[i] - p) - 2.0 * omega * v
            v += a * h
            p += v * h
        out.append(p)
    return out


def spring_smooth(times, values, omega=FOCUS_SPRING_OMEGA):
    """Zero-phase critically-damped spring lowpass (pure).

    Forward + backward passes averaged: no phase lag (the
    camera does not trail the subject), no overshoot/ringing
    (critically damped), and a constant signal is preserved
    exactly.  Replaces the fix61 Gaussian focus smoothing."""
    values = [float(v) for v in values]
    if len(values) < 3 or omega <= 0:
        return list(values)
    # Reflect-pad both ends (~3/omega seconds) so the spring
    # state settles before the real keys; without it the
    # endpoints keep half the raw first/last value.
    step = (times[-1] - times[0]) / (len(times) - 1)
    pad = min(len(values) - 1,
              max(1, int(math.ceil(3.0 / omega / max(step, 1e-9)))))
    ext_times = ([times[0] - step * (pad - i) for i in range(pad)]
                 + list(times)
                 + [times[-1] + step * (i + 1)
                    for i in range(pad)])
    ext_values = ([2.0 * values[0] - values[pad - i]
                   for i in range(pad)]
                  + values
                  + [2.0 * values[-1] - values[-2 - i]
                     for i in range(pad)])
    fwd = _spring_pass(ext_times, ext_values, omega)
    rev_times = [-t for t in reversed(ext_times)]
    bwd = list(reversed(_spring_pass(
        rev_times, list(reversed(ext_values)), omega)))
    out = [0.5 * (a + b) for a, b in zip(fwd, bwd)]
    return out[pad:pad + len(values)]


def _divided_diffs(times, values):
    """(velocities, accelerations, jerks) finite differences."""
    vels = [(values[i + 1] - values[i])
            / max(1e-9, times[i + 1] - times[i])
            for i in range(len(values) - 1)]
    accs = []
    for i in range(len(vels) - 1):
        dt = 0.5 * ((times[i + 1] - times[i])
                    + (times[i + 2] - times[i + 1]))
        accs.append((vels[i + 1] - vels[i]) / max(1e-9, dt))
    jerks = []
    for i in range(len(accs) - 1):
        dt = 0.5 * ((times[i + 2] - times[i])
                    + (times[i + 3] - times[i + 1]))
        jerks.append((accs[i + 1] - accs[i]) / max(1e-9, dt))
    return vels, accs, jerks


def kinematic_stats(times, values):
    """Observed max |velocity|/|acceleration|/|jerk| (pure)."""
    if len(values) < 2:
        return {"velocity_max": 0.0, "accel_max": 0.0,
                "jerk_max": 0.0}
    vels, accs, jerks = _divided_diffs(times, values)
    return {
        "velocity_max": round(max((abs(v) for v in vels),
                                  default=0.0), 4),
        "accel_max": round(max((abs(a) for a in accs),
                               default=0.0), 4),
        "jerk_max": round(max((abs(j) for j in jerks),
                              default=0.0), 4)}


def limit_kinematics(times, values, velocity_max=None,
                     accel_max=None, jerk_max=None,
                     iterations=300):
    """Cap |velocity|, |acceleration| and |jerk| (pure).

    Cyclic projection (POCS) onto each finite-difference
    constraint: every constraint is convex, so iterating the
    exact projections converges to a curve satisfying all
    caps whenever one exists near the input; already-smooth
    input is returned unchanged on the first pass.  This is
    the generation-stage limiter fix66 adds on top of the
    existing velocity rate caps -- spikes are spread over
    neighbouring keys instead of reversing direction."""
    p = [float(v) for v in values]
    n = len(p)
    if n < 2:
        return p
    dts = [max(1e-9, times[i + 1] - times[i])
           for i in range(n - 1)]

    # Precompute every constraint once: (indices, coeffs,
    # bound, 1/|coeffs|^2).  Over-relaxed cyclic projection
    # (factor 1.6) converges far faster than plain POCS on
    # the stiff jerk constraints.
    constraints = []
    if velocity_max:
        for i in range(n - 1):
            coeffs = (-1.0 / dts[i], 1.0 / dts[i])
            constraints.append(((i, i + 1), coeffs, velocity_max))
    if accel_max and n >= 3:
        for i in range(n - 2):
            dtm = 0.5 * (dts[i] + dts[i + 1])
            coeffs = (1.0 / (dts[i] * dtm),
                      -(1.0 / dts[i] + 1.0 / dts[i + 1]) / dtm,
                      1.0 / (dts[i + 1] * dtm))
            constraints.append(((i, i + 1, i + 2), coeffs,
                                accel_max))
    if jerk_max and n >= 4:
        def acc_coeffs(j):
            dtm = 0.5 * (dts[j] + dts[j + 1])
            return (1.0 / (dts[j] * dtm),
                    -(1.0 / dts[j] + 1.0 / dts[j + 1]) / dtm,
                    1.0 / (dts[j + 1] * dtm))
        for i in range(n - 3):
            dt = 0.5 * (dts[i] + 2.0 * dts[i + 1] + dts[i + 2])
            a0, a1 = acc_coeffs(i), acc_coeffs(i + 1)
            coeffs = (-a0[0] / dt, (a1[0] - a0[1]) / dt,
                      (a1[1] - a0[2]) / dt, a1[2] / dt)
            constraints.append(((i, i + 1, i + 2, i + 3),
                                coeffs, jerk_max))
    constraints = [(idxs, coeffs, bound,
                    1.6 / sum(c * c for c in coeffs))
                   for idxs, coeffs, bound in constraints]
    for _ in range(iterations):
        worst_ratio = 0.0
        for idxs, coeffs, bound, scale in constraints:
            value = sum(c * p[i] for i, c in zip(idxs, coeffs))
            excess = abs(value) - bound
            if excess <= 0:
                continue
            worst_ratio = max(worst_ratio, excess / bound)
            step = (1.0 if value > 0 else -1.0) * excess * scale
            for i, c in zip(idxs, coeffs):
                p[i] -= step * c
        if worst_ratio <= 1e-9:
            break
    return p


def smooth_target_path(times, points, omega=FOCUS_SPRING_OMEGA,
                       velocity_max=FOCUS_VELOCITY_MAX,
                       accel_max=FOCUS_ACCEL_MAX,
                       jerk_max=FOCUS_JERK_MAX):
    """Spring-smooth + kinematic-limit a 3D target path (pure).

    Per-axis caps; returns a new list of (x, y, z) tuples."""
    points = [tuple(float(c) for c in pt) for pt in points]
    if len(points) < 3:
        return points
    cols = []
    for axis in range(3):
        col = spring_smooth(times, [pt[axis] for pt in points],
                            omega)
        cols.append(limit_kinematics(
            times, col, velocity_max, accel_max, jerk_max))
    return [tuple(cols[a][i] for a in range(3))
            for i in range(len(points))]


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


def _rate_capped_majorant(values, caps):
    """Smallest cap-Lipschitz curve that is >= values everywhere.

    This is the lower envelope of _rate_limit(): forward and
    backward max-propagation give f[i] = max_j(values[j] -
    cap-distance(i, j)), which never dips below values (hard
    constraints hold at every key) and never moves faster
    than the per-interval caps (smoothness holds too).  A
    jump in the hard floor becomes an anticipating ramp up
    before it and a capped decay after it, instead of a zoom
    step.  The price is sitting farther than strictly needed
    around the jump -- accepted: there is no distance ceiling
    and smoothness outranks subject size."""
    f = list(values)
    for i in range(1, len(f)):
        f[i] = max(f[i], f[i - 1] - caps[i - 1])
    for i in range(len(f) - 2, -1, -1):
        f[i] = max(f[i], f[i + 1] - caps[i])
    return f


def _caps(times, kill_times, normal, still, aa_windows=None):
    caps = []
    for i in range(len(times) - 1):
        dt = max(0.0, times[i + 1] - times[i])
        mid = 0.5 * (times[i] + times[i + 1])
        # +dt/2 so intervals touching the +-0.25s window
        # boundary are also stillness-capped.
        rate = still if any(
            abs(mid - k) <= STILLNESS_HALF_WINDOW + dt / 2.0
            for k in (kill_times or ())) else normal
        if aa_windows and rate == normal \
                and normal == DIST_LOG_RATE_MAX:
            # AA push-in travel (distance channel only; the
            # caller passes aa_windows only there).  Kill
            # stillness above still wins.
            if aa_weight(mid, aa_windows) > 0.0:
                rate = AA_DIST_LOG_RATE_MAX
        caps.append(rate * dt)
    return caps


def solve_camera(times, targets, focus_points, desired_offsets,
                 fovs, kill_times=None, min_pitch_deg=None,
                 kill_distance_floor=KILL_DISTANCE_FLOOR,
                 framing_points=None, victim_points=None,
                 pitch_bonus_deg=0.0, yaw_offset_deg=None,
                 smooth_sigma=0.20, aa_windows=None,
                 framing_scales=None):
    """Solve spherical camera keys. Returns (offsets, rotations,
    qa_rows, diagnostics).  Offsets are focus-relative; rotations
    are analytic look-at Euler dicts per key.

    fix64: ``aa_windows`` (planner aa_window records or
    (start, end, emphasis) tuples, same clock as ``times``)
    caps the desired distance at AA occupancy only while a
    window is active; framing/floors still override, and
    None keeps the fix63 solve bit-for-bit."""
    from core.camera_tuning import target_center_rotation
    aa_windows = normalize_aa_windows(aa_windows)
    n = len(times)
    # fix61 anti-flicker: zero-phase smooth the focus path
    # (Kalista hops made camera speed spike to 1791 u/s and
    # velocity change p95 420 u/s/key in 1620).  fix66
    # replaces the Gaussian with a zero-phase critically-
    # damped spring + velocity/acceleration/jerk limiter
    # (2357: direction reversals 40-100%).  No lag, no
    # overshoot.  Targets stay raw for centre checks.
    if n >= 3:
        focus_points = smooth_target_path(times, focus_points)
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
        scales = (framing_scales[i]
                  if framing_scales and i < len(framing_scales)
                  else None)
        framing_required.append(framing_required_distance(
            desired_offsets[i], focus_points[i], points, fovs[i],
            scales=scales))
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
        # Hard constraints, priority order (fix63):
        # 1. victim/subject framing: pull back uncapped so
        #    everyone stays inside the screen margin;
        # 2. distance floors (700 absolute, 800 at the kill);
        # 3. occupancy upper bound: never closer than the
        #    band top.  No distance ceiling: occupancy below
        #    the band (subject smaller) is accepted whenever
        #    framing asks for it -- the dying victim staying
        #    in frame beats subject size.
        occ_max = OCCUPANCY_NORMAL[1] + w * (
            OCCUPANCY_KILL[1] - OCCUPANCY_NORMAL[1])
        # fix64 AA: raise the occupancy ceiling to the AA
        # target while the window is active and cap the
        # desired distance there (push in only then).  The
        # cap is a ceiling on desire, not a floor: framing,
        # dist_min and the kill floor below still win.
        aa_w = aa_weight(times[i], aa_windows)
        if aa_w > 0.0:
            aa_occ = AA_OCCUPANCY_BASE + AA_OCCUPANCY_SPAN * aa_w
            occ_max = max(occ_max, aa_occ)
            dists[i] = min(
                dists[i],
                occupancy_distance(aa_occ, fovs[i]))
        dist_min = occupancy_distance(occ_max, fovs[i])
        floor = max(ABSOLUTE_DISTANCE_FLOOR,
                    (kill_distance_floor or 0.0) if w > 0 else 0.0)
        dists[i] = max(dists[i], framing_required[i],
                       dist_min, floor)
    # Smooth spherical channels only, then rate caps, re-clamp.
    step = (times[-1] - times[0]) / (n - 1) if n > 1 else 0.0
    # fix66: after the velocity rate caps, also cap
    # acceleration/jerk at generation (limit_kinematics).
    # Velocity caps are re-asserted inside the limiter so
    # the projection cannot reintroduce a rate spike; the
    # tighter kill-stillness caps were already applied by
    # _rate_limit and the limiter only spreads spikes.
    yaws = limit_kinematics(
        times,
        _rate_limit(_smooth(yaws, smooth_sigma, step),
                    _caps(times, kill_times, YAW_RATE_MAX,
                          STILLNESS_YAW_RATE_MAX)),
        YAW_RATE_MAX, YAW_ACCEL_MAX, YAW_JERK_MAX)
    pitches = limit_kinematics(
        times,
        _rate_limit(_smooth(pitches, smooth_sigma, step),
                    _caps(times, kill_times, PITCH_RATE_MAX,
                          STILLNESS_PITCH_RATE_MAX)),
        PITCH_RATE_MAX, PITCH_ACCEL_MAX, PITCH_JERK_MAX)
    logd = limit_kinematics(
        times,
        _rate_limit(
            _smooth([math.log(d) for d in dists],
                    smooth_sigma, step),
            _caps(times, kill_times, DIST_LOG_RATE_MAX,
                  STILLNESS_DIST_LOG_RATE_MAX,
                  aa_windows=aa_windows)),
        AA_DIST_LOG_RATE_MAX, DIST_LOG_ACCEL_MAX,
        DIST_LOG_JERK_MAX)
    # Re-apply the hard constraints to the smoothed curve as
    # a rate-capped majorant: the result is >= the hard floor
    # (framing / 800 kill floor / occupancy upper bound) at
    # every key AND within the log-rate caps on every
    # interval.  The old bare max() after rate limiting let
    # framing/floor jumps through as 0.35-0.53/s zoom steps
    # against the 0.20 cap; the majorant anticipates the
    # pull-back and decays at the cap instead.  Smoothness
    # first (Aimin), hard constraints unbroken.
    def hard_floor(i):
        w = kill_weight(times[i], kill_times)
        occ_max = OCCUPANCY_NORMAL[1] + w * (
            OCCUPANCY_KILL[1] - OCCUPANCY_NORMAL[1])
        aa_w = aa_weight(times[i], aa_windows)
        if aa_w > 0.0:
            occ_max = max(occ_max, AA_OCCUPANCY_BASE
                          + AA_OCCUPANCY_SPAN * aa_w)
        return max(framing_required[i],
                   occupancy_distance(occ_max, fovs[i]),
                   ABSOLUTE_DISTANCE_FLOOR,
                   (kill_distance_floor or 0.0) if w > 0 else 0.0)
    hard_floors = [hard_floor(i) for i in range(n)]
    logd = _rate_capped_majorant(
        [max(logd[i], math.log(hard_floors[i]))
         for i in range(n)],
        _caps(times, kill_times, DIST_LOG_RATE_MAX,
              STILLNESS_DIST_LOG_RATE_MAX,
              aa_windows=aa_windows))
    final_dists = [max(math.exp(logd[i]), hard_floors[i])
                   for i in range(n)]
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
        # Victim framing is the hard constraint (fix63): the
        # focus point is used exactly as planned (killer/
        # victim blend).  The old clamp that dragged focus
        # back toward the subject invalidated the framing
        # distance and pushed the victim out of frame.
        eff_focus = focus_points[i]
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
            "aa_weight": round(aa_weight(times[i], aa_windows), 3),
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
    def _band(values):
        if not values:
            return None
        return {"min": round(min(values), 4),
                "mean": round(sum(values) / len(values), 4),
                "max": round(max(values), 4)}
    aa_rows = [r for r in rows if r.get("aa_weight", 0.0) > 0.5]
    kill_rows = [r for r in rows if r["kill_weight"] > 0.5]
    normal_rows = [r for r in rows if r["kill_weight"] <= 0.5]
    diag = {
        "solver": "spherical_fix63",
        "effective_distance": _band(
            [r["distance"] for r in rows]),
        "effective_distance_kill": _band(
            [r["distance"] for r in kill_rows]),
        "effective_distance_normal": _band(
            [r["distance"] for r in normal_rows]),
        "effective_occupancy": _band(
            [r["occupancy"] for r in rows]),
        "effective_occupancy_kill": _band(
            [r["occupancy"] for r in kill_rows]),
        "effective_occupancy_normal": _band(
            [r["occupancy"] for r in normal_rows]),
        "distance_floors": {
            "absolute": ABSOLUTE_DISTANCE_FLOOR,
            "kill": kill_distance_floor},
        "distance_ceiling": None,
        # fix64 AA emphasis actually applied in this solve.
        "aa_windows": [{"start": s, "end": e, "emphasis": em}
                       for s, e, em in aa_windows],
        "effective_distance_aa": _band(
            [r["distance"] for r in aa_rows]),
        "effective_occupancy_aa": _band(
            [r["occupancy"] for r in aa_rows]),
        "pitch_floor_deg": pitch_floor,
        "pitch_range_deg": [PITCH_MIN_DEG, PITCH_MAX_DEG],
        "occupancy_normal": list(OCCUPANCY_NORMAL),
        "occupancy_kill": list(OCCUPANCY_KILL),
        "centre_margin_fraction": CENTER_MARGIN_FRACTION,
        "centre_offset_max": CENTRE_OFFSET_MAX,
        "distance_log_rate_max": DIST_LOG_RATE_MAX,
        "distance_log_rate_stillness_max":
            STILLNESS_DIST_LOG_RATE_MAX,
        "distance_log_rate_observed_max": round(max(
            (abs(math.log(final_dists[i] / final_dists[i - 1]))
             / max(1e-9, times[i] - times[i - 1])
             for i in range(1, n)), default=0.0), 4),
        "distance_hard_floor_mode": "rate_capped_majorant",
        "occlusion_yaw_offset_deg": yaw_offset,
        "occlusion_proxy_scores": {str(k): v for k, v in occ_scores.items()},
        "framing_required_distance_max": round(
            max(framing_required, default=0.0), 1),
        # fix66 generation-stage kinematic limits + observed.
        "focus_smoothing": (
            "zero_phase_critically_damped_spring"
            "+kinematic_limit"),
        "kinematic_limits": {
            "focus_velocity_max": FOCUS_VELOCITY_MAX,
            "focus_accel_max": FOCUS_ACCEL_MAX,
            "focus_jerk_max": FOCUS_JERK_MAX,
            "yaw_accel_max": YAW_ACCEL_MAX,
            "yaw_jerk_max": YAW_JERK_MAX,
            "pitch_accel_max": PITCH_ACCEL_MAX,
            "pitch_jerk_max": PITCH_JERK_MAX,
            "dist_log_accel_max": DIST_LOG_ACCEL_MAX,
            "dist_log_jerk_max": DIST_LOG_JERK_MAX},
        "kinematic_observed": {
            "yaw": kinematic_stats(times, yaws),
            "pitch": kinematic_stats(times, pitches),
            "log_distance": kinematic_stats(times, logd)},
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
        # fix64: AA push-in may legitimately reach the AA
        # occupancy target inside its window.
        aa_w = row.get("aa_weight", 0.0) or 0.0
        if aa_w > 0.0:
            occ_hi = max(occ_hi, AA_OCCUPANCY_BASE
                         + AA_OCCUPANCY_SPAN * aa_w)
        # fix63: occupancy is an upper bound only (too
        # close).  Below-band occupancy means framing pulled
        # back for the victim, which outranks subject size,
        # so it is recorded in diagnostics, not a violation.
        if not (PITCH_MIN_DEG - 0.01 <= row["pitch_deg"]
                <= PITCH_MAX_DEG + 0.01):
            violations.append({"time": row["time"], "check": "pitch",
                               "value": row["pitch_deg"],
                               "severity": "hard"})
        if row["occupancy"] > occ_hi * 1.08:
            violations.append({"time": row["time"],
                               "check": "occupancy",
                               "value": row["occupancy"],
                               "severity": "hard",
                               "band": [round(occ_lo, 3),
                                        round(occ_hi, 3)]})
        # Centre offset: victim-blend focus legitimately
        # moves the subject off centre up to the framing
        # margin (CENTRE_OFFSET_MAX = FRAMING_INNER_FRACTION
        # = 0.70 of the half-frame); only beyond the margin
        # framing itself guarantees is it a violation.
        if row["centre_offset"] > CENTRE_OFFSET_MAX:
            violations.append({"time": row["time"],
                               "check": "centre_offset",
                               "value": row["centre_offset"],
                               "severity": "hard"})
        if row.get("velocity_change", 0.0) > VELOCITY_CHANGE_MAX:
            violations.append({"time": row["time"],
                               "check": "velocity_change",
                               "value": row["velocity_change"],
                               "severity": (
                                   "hard" if row["velocity_change"]
                                   > VELOCITY_CHANGE_HARD_MAX
                                   else "soft")})
        if row.get("angular_velocity_deg_s", 0.0) > ANGULAR_VELOCITY_MAX:
            violations.append({"time": row["time"],
                               "check": "angular_velocity",
                               "value": row["angular_velocity_deg_s"],
                               "severity": (
                                   "hard"
                                   if row["angular_velocity_deg_s"]
                                   > ANGULAR_VELOCITY_HARD_MAX
                                   else "soft")})
    if dark_ratio is not None and dark_ratio > 0.10:
        violations.append({"time": None, "check": "dark_ratio",
                           "value": dark_ratio,
                           "severity": "hard"})
    header = ("time,yaw_deg,pitch_deg,distance,occupancy,"
              "centre_offset,kill_weight,angular_velocity_deg_s")
    lines = [header] + [
        ",".join(str(row.get(k, "")) for k in (
            "time", "yaw_deg", "pitch_deg", "distance", "occupancy",
            "centre_offset", "kill_weight",
            "angular_velocity_deg_s")) for row in rows]
    hard = sum(1 for v in violations
               if v.get("severity") == "hard")
    return {
        "passed": not violations,
        # fix73: soft-only failure = degraded (keep the shot,
        # gentler presentation), never a truncation reason.
        "degraded": bool(violations) and hard == 0,
        "hard_violation_count": hard,
        "soft_violation_count": len(violations) - hard,
        "violation_count": len(violations),
        "violations": violations[:50],
        "keys_checked": len(rows),
        "dark_ratio": dark_ratio,
        "csv": "\n".join(lines),
    }

# ====================================================================
# fix68/69: Hermite interpolation for smooth keyframes
# ====================================================================
import os as _os
import bisect as _bisect

_HERMITE_TENSION = float(
    _os.environ.get("MONTAGE_HERMITE_TENSION", "0.35"))
_HERMITE_OUT_FPS = int(
    _os.environ.get("MONTAGE_HERMITE_OUT_FPS", "60"))


def _bezier_hermite(t, t0, t1, v0, v1, m0, m1):
    if t1 <= t0:
        return v1
    u = max(0.0, min(1.0, (t - t0) / (t1 - t0)))
    u2 = u * u
    u3 = u2 * u
    h00 = 2.0 * u3 - 3.0 * u2 + 1.0
    h10 = u3 - 2.0 * u2 + u
    h01 = -2.0 * u3 + 3.0 * u2
    h11 = u3 - u2
    return h00 * v0 + h10 * m0 + h01 * v1 + h11 * m1


def smooth_keyframe_channel(times, values, t, tension=None):
    if tension is None:
        tension = _HERMITE_TENSION
    n = len(times)
    if n == 0:
        return 0.0
    if n == 1:
        return values[0]
    i = _bisect.bisect_right(times, t) - 1
    if i < 0:
        return values[0]
    if i >= n - 1:
        return values[-1]
    t0, t1 = times[i], times[i + 1]
    v0, v1 = values[i], values[i + 1]
    span = t1 - t0
    if span <= 1e-9:
        return v1
    if i > 0:
        m0 = (values[i + 1] - values[i - 1]) / max(
            1e-6, times[i + 1] - times[i - 1]) * span * tension
    else:
        m0 = (v1 - v0) * tension
    if i + 2 < n:
        m1 = (values[i + 2] - values[i]) / max(
            1e-6, times[i + 2] - times[i]) * span * tension
    else:
        m1 = (v1 - v0) * tension
    return _bezier_hermite(t, t0, t1, v0, v1, m0, m1)


def resample_keys_with_hermite(keys, out_fps=None, tension=None):
    if out_fps is None:
        out_fps = _HERMITE_OUT_FPS
    if tension is None:
        tension = _HERMITE_TENSION
    if not keys or not isinstance(keys, list) or len(keys) < 2:
        return list(keys) if isinstance(keys, list) else keys
    if not isinstance(keys[0], dict):
        return keys
    time_key = None
    for cand in ("t", "time", "t_seconds", "seconds"):
        if cand in keys[0]:
            time_key = cand
            break
    if time_key is None:
        return keys
    try:
        times = [float(k.get(time_key, 0.0)) for k in keys]
    except (TypeError, ValueError):
        return keys
    if any(times[i + 1] < times[i] for i in range(len(times) - 1)):
        return keys
    numeric_channels = []
    for ch in keys[0].keys():
        if ch == time_key:
            continue
        if all(isinstance(k.get(ch), (int, float))
               and not isinstance(k.get(ch), bool) for k in keys):
            numeric_channels.append(ch)
    non_numeric = [ch for ch in keys[0].keys()
                   if ch != time_key and ch not in numeric_channels]
    t_start = times[0]
    t_end = times[-1]
    step = 1.0 / max(1, int(out_fps))
    out = []
    t = t_start
    while t <= t_end + 1e-9:
        row = {time_key: round(t, 4)}
        for ch in numeric_channels:
            vals = [float(k.get(ch, 0.0)) for k in keys]
            row[ch] = round(
                smooth_keyframe_channel(times, vals, t, tension), 4)
        if non_numeric:
            idx = min(range(len(times)),
                      key=lambda i: abs(times[i] - t))
            for ch in non_numeric:
                row[ch] = keys[idx].get(ch)
        out.append(row)
        t += step
    return out


def solve_smooth(*args, **kwargs):
    solver = globals().get("solve")
    if solver is None:
        raise RuntimeError(
            "camera_solver.solve が見つかりません")
    result = solver(*args, **kwargs)
    if isinstance(result, tuple) and result:
        keys = result[0]
        if isinstance(keys, list) and keys \
                and isinstance(keys[0], dict):
            smoothed = resample_keys_with_hermite(
                keys, out_fps=_HERMITE_OUT_FPS,
                tension=_HERMITE_TENSION)
            return (smoothed,) + result[1:]
    if isinstance(result, list) and result \
            and isinstance(result[0], dict):
        return resample_keys_with_hermite(
            result, out_fps=_HERMITE_OUT_FPS,
            tension=_HERMITE_TENSION)
    return result