"""Presentation vocabulary for おまかせ (auto) production.

Rebuilt 2026-12-12 from the lolnam / janetto analysis
(research/lolnam-janetto-effects-analysis.md): the references do
not stack effects on the kill.  One unified low-saturation warm
grade for the whole montage, a bright haze instead of a dark
vignette, highlight glow, exactly one small punctuation after
the kill, a small name-plate callout, fade/dissolve/fog
transitions only, no beat shake, and one smooth speed hill
around the kill.  Scene variety comes from camera and speed,
never from cycling hues.

This module is pure logic: it turns one judged shot (tier, energy,
BPM, events) into a bounded ``presentation`` dict that travels in
the style, so preview and production render identically and the
segment cache key separates different presentations.  Rendering
lives in production_render (per-shot video/audio) and assemble
(music ducking only; no synthesized kill SFX).

All strengths are scaled from PRESENTATION_INTENSITY below -- the
single place to turn the whole vocabulary down if it ever feels
too strong.  The kill moment itself is never covered: speed ramps
keep the kill frame and both shot endpoints fixed, and the
callout is small, bottom-left, fade-only.
"""
from __future__ import annotations

from .planner import FPS, PlanError, number

# Single tuning point for the whole presentation vocabulary.
# 1.0 = as designed; 0 disables that family.
PRESENTATION_INTENSITY = {
    "speed": 1.0,        # slow into kill / accelerate out
    "music_duck": 1.0,   # music stop/duck on kills
    # No "sfx" intensity: Aimin 2026-12-12 rejected synthesized
    # kill sounds ("pon" etc.) -- never add them back.
    "grade": 1.0,        # unified colour grade (same every scene)
    "callout": 1.0,      # small name-plate kill callout
    "beat_motion": 1.0,  # section-boundary zoom punch (no shake)
    "glow": 1.0,         # highlight glow + bright haze
    "structure": 1.0,    # energy-curve intensity scaling
}

TIER_FACTOR = {"quiet": 0.35, "medium": 0.7, "hot": 1.0}

# Transitions: fade / dissolve / fog-fade only.  The geometric
# xfade shapes (circleopen, radial, pixelize, zoomin, smooth*)
# never appear in the references and read as broken video.
TRANSITION_CYCLE = ("fade", "dissolve", "fadewhite")

# One unified grade for the whole montage (measured references:
# HSV saturation median 0.23-0.34 vs our old 0.48, R/B 1.10-1.22
# warm, corners brighter than centre from haze).  Saturation is
# pulled DOWN to 0.85, hue never rotates, blacks are lifted and
# highlights rolled off in production_render's base chain.
UNIFIED_GRADE = {"name": "unified", "hue": 0.0, "saturation": 0.85,
                 "contrast": 1.04, "balance": (0.04, 0.01, -0.05)}
# Kept as a one-entry tuple for callers that iterate palettes.
GRADE_PALETTES = (UNIFIED_GRADE,)


def _clamp(value, lo, hi):
    return max(lo, min(hi, float(value)))


def speed_breakpoints(n_frames, kill_frame, factor):
    """Piecewise-linear time map for one shot, or None.

    One smooth hill (2026-12-12 rebuild): playback eases down
    from 1.0 starting 0.6s before the kill to about 0.85 at the
    kill instant (dip centre 0.15s before it, depth 0.30 at full
    factor), then returns to 1.0 over about 0.8s.  The old
    fast-approach / slow-glide / burst / settle four-piece map
    felt busy and direction-changing.

    Returns [[out_frame, src_frame], ...] covering [0, n_frames].
    The kill frame and both endpoints map to themselves, so the
    shot length, the kill position on the beat and A/V sync at
    the kill are unchanged; the small compensation for the dip
    is spread over the whole side of the shot (a few percent),
    never as a visible burst.
    """
    if factor <= 0.01 or n_frames < 2 * FPS:
        return None
    k = int(kill_frame)
    if k < int(0.8 * FPS) or n_frames - k < int(0.8 * FPS):
        return None
    import math

    def speed(t):
        # t: seconds relative to the kill frame.
        dip = math.exp(-((t + 0.15) / 0.35) ** 2) if t < 0 else \
            math.exp(-(t / 0.40) ** 2) * 0.85
        return 1.0 - 0.30 * factor * dip

    # Integrate each side separately and normalise so the source
    # consumed on each side equals the output length exactly.
    def side_points(out_lo, out_hi):
        # Sample the speed profile, integrate, rescale to length.
        steps = max(4, (out_hi - out_lo) // 12)
        ts = [out_lo + (out_hi - out_lo) * i / steps
              for i in range(steps + 1)]
        src = [float(out_lo)]
        for a, b in zip(ts, ts[1:]):
            mid = (a + b) / 2.0
            src.append(src[-1] + (b - a) * speed((mid - k) / FPS))
        total = src[-1] - out_lo
        length = out_hi - out_lo
        if total <= 0:
            return None
        scale = length / total
        return [(t, out_lo + (v - out_lo) * scale)
                for t, v in zip(ts, src)]

    pre = side_points(0, k)
    post = side_points(k, n_frames)
    if pre is None or post is None:
        return None
    # Keep breakpoints dense only near the kill (where the curve
    # bends); far away the map is almost identity.
    points = []
    for out_f, src_f in pre + post[1:]:
        if abs(out_f - k) <= int(1.4 * FPS) or \
                out_f in (0, n_frames) or \
                (points and out_f - points[-1][0] >= int(0.8 * FPS)):
            points.append((out_f, src_f))
    if points[-1][0] != n_frames:
        points.append((float(n_frames), float(n_frames)))
    rounded = []
    for out_f, src_f in points:
        item = [int(round(out_f)), int(round(src_f))]
        if rounded and (item[0] <= rounded[-1][0]
                        or item[1] <= rounded[-1][1]):
            continue
        rounded.append(item)
    if rounded[0] != [0, 0] or rounded[-1] != [n_frames, n_frames]:
        return None
    if [k, k] not in rounded:
        return None
    return rounded


def build_presentation(shot, row, beat_frames=(), *, grade_name=None,
                       transition=None, callout_scale=None):
    """Presentation dict for one judged shot (auto mode only)."""
    tier = row.get("tier", "medium")
    energy = _clamp(row.get("energy", 0.5), 0.0, 1.0)
    index = int(row.get("index", 0))
    # Music structure: the energy curve scales every family, so
    # quiet sections stay quiet and the climax hits at full power.
    structure = (0.55 + 0.65 * energy) * PRESENTATION_INTENSITY["structure"]
    factor = _clamp(TIER_FACTOR.get(tier, 0.7) * structure, 0.0, 1.25)
    motion = row.get("motion")
    if isinstance(motion, (int, float)) and not isinstance(motion, bool):
        # PySceneDetect activity: busy footage needs less added
        # motion, calm footage can take a little more presentation.
        factor = _clamp(factor * (1.08 - 0.28 * _clamp(motion, 0, 1)),
                        0.0, 1.25)
    n_frames = int(shot["output_end"]) - int(shot["output_start"])
    events = [e for e in shot.get("events") or [] if isinstance(e, dict)]
    kill_frames = [int(e["output_frame"]) - int(shot["output_start"])
                   for e in events
                   if e.get("role") == "kill"
                   and isinstance(e.get("output_frame"), int)]
    anchor = shot.get("anchor_output")
    anchor_frame = (int(anchor) - int(shot["output_start"])
                    if isinstance(anchor, int) else
                    kill_frames[0] if kill_frames else n_frames // 2)

    pres = {"tier": tier, "energy": round(energy, 4),
            "factor": round(factor, 4)}

    # 1. Speed ramp around the first kill (or the anchor).
    ramp_at = kill_frames[0] if kill_frames else anchor_frame
    points = speed_breakpoints(
        n_frames, ramp_at, factor * PRESENTATION_INTENSITY["speed"])
    if points:
        pres["speed"] = {"breakpoints": points, "kill_frame": ramp_at}

    # 3. Unified colour grade: identical on every scene, never
    # scaled by tier/energy (the references keep one grade for
    # the whole montage; grade_name from the AI layer is accepted
    # for compatibility and ignored).  Render applies it in the
    # base chain; it is recorded here so the plan is explicit.
    if PRESENTATION_INTENSITY["grade"] > 0.01:
        pres["grade"] = {
            "name": UNIFIED_GRADE["name"],
            "hue": UNIFIED_GRADE["hue"],
            "saturation": UNIFIED_GRADE["saturation"],
            "contrast": UNIFIED_GRADE["contrast"],
            "balance": list(UNIFIED_GRADE["balance"]),
        }

    # 3b. Highlight glow + bright haze (replaces the dark
    # vignette): a constant soft screen-blend of the blurred
    # highlights, slightly stronger just after the kill and
    # decaying over ~0.8s.  Haze brightens the frame edges.
    glow_factor = PRESENTATION_INTENSITY["glow"]
    if glow_factor > 0.01:
        pres["glow"] = {
            "base": round(0.20 * glow_factor, 4),
            "kill_boost": round(
                0.10 * glow_factor * _clamp(factor, 0.0, 1.0), 4),
            "decay_seconds": 0.8,
            "haze": round(0.14 * glow_factor, 4),
        }

    # 5. Beat-synced zoom/shake (smooth pulse, never a jump).
    bpm = row.get("bpm")
    period = None
    if bpm:
        try:
            period = 60.0 / float(bpm)
        except (TypeError, ValueError, ZeroDivisionError):
            period = None
    if period is None and len(beat_frames) >= 2:
        diffs = [b - a for a, b in zip(beat_frames, beat_frames[1:])
                 if b > a]
        if diffs:
            period = sorted(diffs)[len(diffs) // 2] / FPS
    b = factor * PRESENTATION_INTENSITY["beat_motion"]
    # Section boundaries only (drop / finale): one small zoom
    # punch, never per-beat motion and never shake -- shake
    # fights the camera-smoothness work directly.
    if period and 0.25 <= period <= 2.0 and b > 0.01 \
            and (row.get("climax_aligned") or row.get("is_final")):
        pres["beat_motion"] = {
            "period": round(period, 4),
            "phase": round((anchor_frame / FPS) % period, 4),
            "zoom": round(min(0.02, 0.02 * b), 4),
            "shake_px": 0.0,
        }

    # 4. Small name-plate kill callout (auto mode turns it on):
    # about 4% of frame height, bottom-left, fade only, no pop.
    # scale is relative to that base size.
    if PRESENTATION_INTENSITY["callout"] > 0.01 and kill_frames:
        scale = (0.9 + 0.2 * _clamp(factor, 0.0, 1.0)) \
            * PRESENTATION_INTENSITY["callout"]
        if callout_scale is not None:
            scale *= _clamp(callout_scale, 0.7, 1.4)
        pres["callout"] = {"scale": round(_clamp(scale, 0.5, 1.4), 3)}

    # 6. xfade transition into the NEXT shot.  It is rendered in
    # assemble() over the next shot's pre-roll (never over a kill,
    # which sits >=~1s into its shot) while preserving total
    # duration, so beat/kill timing does not move.
    chosen_transition = transition or (
        "fade" if row.get("is_final") else
        TRANSITION_CYCLE[index % len(TRANSITION_CYCLE)])
    if chosen_transition in TRANSITION_CYCLE:
        pres["transition"] = {
            "name": chosen_transition,
            "duration": round(0.30 if tier == "hot" else
                              0.24 if tier == "medium" else 0.18, 3),
        }

    # 2. Music duck/stop + synthesized impact, per kill.  Times are
    # output-timeline seconds; assemble() applies them to the music.
    audio_events = []
    for frame in kill_frames:
        stop = bool(row.get("climax_aligned") or row.get("is_final")
                    or row.get("multi_kill") or tier == "hot")
        audio_events.append({
            "time": round((int(shot["output_start"]) + frame) / FPS, 4),
            "stop": stop,
            "depth": round(_clamp(
                (0.92 if stop else 0.55) * factor
                * PRESENTATION_INTENSITY["music_duck"], 0.0, 0.97), 4),
            "sfx_volume": 0.0,  # kill SFX removed (Aimin 2026-12-12)
        })
    if audio_events:
        pres["audio_events"] = audio_events
    return pres


_PRESENTATION_KEYS = {"tier", "energy", "factor", "speed", "grade",
                      "glow", "beat_motion", "callout", "audio_events",
                      "transition"}
_TRANSITION_NAMES = set(TRANSITION_CYCLE)


def validate_presentation(value):
    """Bounded validation for the style's presentation dict.

    Unknown keys or out-of-range numbers are PlanError, never
    silently rendered (same policy as effects)."""
    if not isinstance(value, dict) or not set(value) <= _PRESENTATION_KEYS:
        raise PlanError("演出（presentation）の形式が不正です")
    out = {}
    if "tier" in value:
        if value["tier"] not in TIER_FACTOR:
            raise PlanError("演出のtierが不正です")
        out["tier"] = value["tier"]
    for key, hi in (("energy", 1.0), ("factor", 1.5)):
        if key in value:
            v = number(value[key], f"演出 {key}")
            if not 0 <= v <= hi:
                raise PlanError(f"演出 {key} が範囲外です")
            out[key] = v
    if "speed" in value:
        speed = value["speed"]
        if not isinstance(speed, dict) \
                or set(speed) != {"breakpoints", "kill_frame"}:
            raise PlanError("速度緩急の形式が不正です")
        points = speed["breakpoints"]
        if not isinstance(points, list) or not 2 <= len(points) <= 64:
            raise PlanError("速度緩急の区間数が不正です")
        checked = []
        for point in points:
            if not isinstance(point, list) or len(point) != 2 \
                    or any(type(v) is not int or v < 0 for v in point):
                raise PlanError("速度緩急の区間が不正です")
            if checked and (point[0] <= checked[-1][0]
                            or point[1] <= checked[-1][1]):
                raise PlanError("速度緩急の区間が単調ではありません")
            checked.append(list(point))
        if type(speed["kill_frame"]) is not int or speed["kill_frame"] < 0:
            raise PlanError("速度緩急のキル位置が不正です")
        out["speed"] = {"breakpoints": checked,
                        "kill_frame": speed["kill_frame"]}
    if "grade" in value:
        grade = value["grade"]
        if not isinstance(grade, dict) or set(grade) != {
                "name", "hue", "saturation", "contrast", "balance"}:
            raise PlanError("色味の形式が不正です")
        hue = number(grade["hue"], "色味 hue")
        sat = number(grade["saturation"], "色味 saturation")
        con = number(grade["contrast"], "色味 contrast")
        if not (-30 <= hue <= 30 and 0.7 <= sat <= 1.0
                and 0.8 <= con <= 1.3):
            raise PlanError("色味が範囲外です")
        balance = grade["balance"]
        if not isinstance(balance, list) or len(balance) != 3:
            raise PlanError("色味 balance が不正です")
        bal = [number(v, "色味 balance") for v in balance]
        if any(not -0.2 <= v <= 0.2 for v in bal):
            raise PlanError("色味 balance が範囲外です")
        # Old plans may carry cycled hues; never rotate hue again.
        out["grade"] = {"name": str(grade["name"])[:20], "hue": 0.0,
                        "saturation": sat, "contrast": con,
                        "balance": bal}
    if "glow" in value:
        glow = value["glow"]
        if not isinstance(glow, dict) or set(glow) != {
                "base", "kill_boost", "decay_seconds", "haze"}:
            raise PlanError("グローの形式が不正です")
        base = number(glow["base"], "グロー base")
        boost = number(glow["kill_boost"], "グロー kill_boost")
        decay = number(glow["decay_seconds"], "グロー decay")
        haze = number(glow["haze"], "グロー haze")
        if not (0 <= base <= 0.4 and 0 <= boost <= 0.25
                and 0.1 <= decay <= 3.0 and 0 <= haze <= 0.35):
            raise PlanError("グローが範囲外です")
        out["glow"] = {"base": base, "kill_boost": boost,
                       "decay_seconds": decay, "haze": haze}
    if "beat_motion" in value:
        beat = value["beat_motion"]
        if not isinstance(beat, dict) or set(beat) != {
                "period", "phase", "zoom", "shake_px"}:
            raise PlanError("ビート動きの形式が不正です")
        period = number(beat["period"], "ビート period")
        phase = number(beat["phase"], "ビート phase")
        zoom = number(beat["zoom"], "ビート zoom")
        shake = number(beat["shake_px"], "ビート shake")
        if not (0.25 <= period <= 2.0 and 0 <= phase <= 2.0
                and 0 <= zoom <= 0.08 and 0 <= shake <= 12):
            raise PlanError("ビート動きが範囲外です")
        # Old plans may carry shake; it is never rendered again.
        out["beat_motion"] = {"period": period, "phase": phase,
                              "zoom": min(zoom, 0.02), "shake_px": 0.0}
    if "callout" in value:
        callout = value["callout"]
        if not isinstance(callout, dict) or set(callout) != {"scale"}:
            raise PlanError("キル表示の形式が不正です")
        scale = number(callout["scale"], "キル表示 scale")
        if not 0 < scale <= 2.0:
            raise PlanError("キル表示 scale が範囲外です")
        out["callout"] = {"scale": scale}
    if "transition" in value:
        transition = value["transition"]
        if not isinstance(transition, dict) or set(transition) != {
                "name", "duration"}:
            raise PlanError("遷移の形式が不正です")
        duration = number(transition["duration"], "遷移 duration")
        if not 0.05 <= duration <= 0.45:
            raise PlanError("遷移が範囲外です")
        # Old plans may carry geometric xfade names; they render
        # as a plain fade now instead of failing the production.
        name = transition["name"] if transition["name"] \
            in _TRANSITION_NAMES else "fade"
        out["transition"] = {"name": name, "duration": duration}
    if "audio_events" in value:
        events = value["audio_events"]
        if not isinstance(events, list) or len(events) > 64:
            raise PlanError("音の演出が不正です")
        checked = []
        for event in events:
            if not isinstance(event, dict) or set(event) != {
                    "time", "stop", "depth", "sfx_volume"}:
                raise PlanError("音の演出の形式が不正です")
            t = number(event["time"], "音の演出 time")
            depth = number(event["depth"], "音の演出 depth")
            number(event["sfx_volume"], "音の演出 sfx_volume")
            vol = 0.0  # old plans may carry a volume; never render SFX
            if t < 0 or not 0 <= depth <= 0.97 or not 0 <= vol <= 0.8 \
                    or not isinstance(event["stop"], bool):
                raise PlanError("音の演出が範囲外です")
            checked.append({"time": t, "stop": event["stop"],
                            "depth": depth, "sfx_volume": vol})
        out["audio_events"] = checked
    return out
