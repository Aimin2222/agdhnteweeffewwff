"""Presentation vocabulary for おまかせ (auto) production.

Aimin 2026-12-11 asked for all of: speed ramps (slow into the
kill, accelerate out), music stop/duck + synthesized sound
effects on kills, per-scene colour grades, big animated kill
callouts, beat-synced zoom/shake, and music-structure-driven
intensity (quiet parts stay quiet, the climax hits hard).

This module is pure logic: it turns one judged shot (tier, energy,
BPM, events) into a bounded ``presentation`` dict that travels in
the style, so preview and production render identically and the
segment cache key separates different presentations.  Rendering
lives in production_render (per-shot video/audio) and assemble
(music ducking only; no synthesized kill SFX).

All strengths are scaled from PRESENTATION_INTENSITY below -- the
single place to turn the whole vocabulary down if it ever feels
too strong.  The kill moment itself is never covered: speed ramps
keep the kill frame and both shot endpoints fixed, callouts start
at the kill and sit in a corner, beat motion is a smooth pulse,
and grades are mild.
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
    "grade": 1.0,        # per-scene colour grade
    "callout": 1.0,      # big animated kill callout
    "beat_motion": 1.0,  # beat-synced zoom / shake
    "structure": 1.0,    # energy-curve intensity scaling
}

TIER_FACTOR = {"quiet": 0.35, "medium": 0.7, "hot": 1.0}

# Per-scene colour palettes, cycled by scene index so consecutive
# shots differ.  Values are deliberately mild (hue degrees,
# saturation/contrast multipliers, colorbalance midtone shifts).
TRANSITION_CYCLE = (
    "fade", "smoothleft", "zoomin", "smoothright", "circleopen",
    "dissolve", "radial", "pixelize",
)

GRADE_PALETTES = (
    {"name": "warm", "hue": 6.0, "saturation": 1.10, "contrast": 1.04,
     "balance": (0.05, 0.01, -0.05)},
    {"name": "cool", "hue": -7.0, "saturation": 1.04, "contrast": 1.05,
     "balance": (-0.04, 0.0, 0.06)},
    {"name": "teal", "hue": -12.0, "saturation": 1.08, "contrast": 1.06,
     "balance": (-0.05, 0.03, 0.04)},
    {"name": "vivid", "hue": 3.0, "saturation": 1.16, "contrast": 1.03,
     "balance": (0.03, -0.01, 0.03)},
)


def _clamp(value, lo, hi):
    return max(lo, min(hi, float(value)))


def speed_breakpoints(n_frames, kill_frame, factor):
    """Piecewise-linear time map for one shot, or None.

    Returns [[out_frame, src_frame], ...] covering [0, n_frames].
    The kill frame and both endpoints map to themselves, so the
    shot length, the kill position on the beat and A/V sync at the
    kill are unchanged; only the approach and the exit change
    speed.  Before the kill: a faster approach compensates a slow
    0.45s glide into the kill.  After it: a fast 0.5s burst is
    compensated by a gentler stretch, so the total source consumed
    on each side equals the output length exactly.
    """
    if factor <= 0.01 or n_frames < 2 * FPS:
        return None
    k = int(kill_frame)
    if k < int(0.8 * FPS) or n_frames - k < int(0.8 * FPS):
        return None
    slow_len = min(int(0.45 * FPS), k // 2)
    approach_len = min(int(0.75 * FPS), k - slow_len)
    if approach_len < 6 or slow_len < 6:
        return None
    slow_slope = 1.0 - 0.5 * factor          # source per output frame
    approach_slope = 1.0 + slow_len * (1.0 - slow_slope) / approach_len
    burst_len = min(int(0.5 * FPS), (n_frames - k) // 2)
    settle_len = min(int(0.8 * FPS), n_frames - k - burst_len)
    if burst_len < 6 or settle_len < 6:
        return None
    burst_slope = 1.0 + 0.6 * factor
    settle_slope = 1.0 - burst_len * (burst_slope - 1.0) / settle_len
    if settle_slope < 0.55 or approach_slope > 1.6:
        return None
    points = [(0, 0)]
    out = k - slow_len - approach_len
    src = out
    if out > 0:
        points.append((out, src))
    out += approach_len
    src += approach_len * approach_slope
    points.append((out, src))
    points.append((k, float(k)))
    out = k + burst_len
    src = k + burst_len * burst_slope
    points.append((out, src))
    out += settle_len
    src += settle_len * settle_slope
    points.append((out, src))
    if out < n_frames:
        points.append((n_frames, float(n_frames)))
    # Round to whole frames, keeping strict monotonicity.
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

    # 3. Per-scene colour grade.
    palette = next((g for g in GRADE_PALETTES
                    if g["name"] == grade_name),
                   GRADE_PALETTES[index % len(GRADE_PALETTES)])
    g = factor * PRESENTATION_INTENSITY["grade"]
    if g > 0.01:
        pres["grade"] = {
            "name": palette["name"],
            "hue": round(palette["hue"] * g, 3),
            "saturation": round(1.0 + (palette["saturation"] - 1.0) * g, 4),
            "contrast": round(1.0 + (palette["contrast"] - 1.0) * g, 4),
            "balance": [round(v * g, 4) for v in palette["balance"]],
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
    if period and 0.25 <= period <= 2.0 and b > 0.01 and tier != "quiet":
        # Phase: pulses land on the plan's beat frames.  The anchor
        # is beat-aligned by the planner, so phase from the anchor.
        pres["beat_motion"] = {
            "period": round(period, 4),
            "phase": round((anchor_frame / FPS) % period, 4),
            "zoom": round(0.035 * b, 4),
            "shake_px": round(5.0 * b, 3),
        }

    # 4. Big animated kill callout (auto mode turns it on).
    if PRESENTATION_INTENSITY["callout"] > 0.01 and kill_frames:
        scale = (0.9 + 0.5 * factor) * PRESENTATION_INTENSITY["callout"]
        if callout_scale is not None:
            scale *= _clamp(callout_scale, 0.7, 1.4)
        pres["callout"] = {"scale": round(_clamp(scale, 0.1, 2.0), 3)}

    # 6. xfade transition into the NEXT shot.  It is rendered in
    # assemble() over the next shot's pre-roll (never over a kill,
    # which sits >=~1s into its shot) while preserving total
    # duration, so beat/kill timing does not move.
    chosen_transition = transition or (
        "fadeblack" if row.get("is_final") else
        TRANSITION_CYCLE[index % len(TRANSITION_CYCLE)])
    if chosen_transition in TRANSITION_CYCLE + ("fadeblack", "fadewhite"):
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
                      "beat_motion", "callout", "audio_events",
                      "transition"}
_TRANSITION_NAMES = set(TRANSITION_CYCLE) | {"fadeblack", "fadewhite"}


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
        if not isinstance(points, list) or not 2 <= len(points) <= 8:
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
        if not (-30 <= hue <= 30 and 0.7 <= sat <= 1.4
                and 0.8 <= con <= 1.3):
            raise PlanError("色味が範囲外です")
        balance = grade["balance"]
        if not isinstance(balance, list) or len(balance) != 3:
            raise PlanError("色味 balance が不正です")
        bal = [number(v, "色味 balance") for v in balance]
        if any(not -0.2 <= v <= 0.2 for v in bal):
            raise PlanError("色味 balance が範囲外です")
        out["grade"] = {"name": str(grade["name"])[:20], "hue": hue,
                        "saturation": sat, "contrast": con,
                        "balance": bal}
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
        out["beat_motion"] = {"period": period, "phase": phase,
                              "zoom": zoom, "shake_px": shake}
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
        if transition["name"] not in _TRANSITION_NAMES \
                or not 0.05 <= duration <= 0.45:
            raise PlanError("遷移が範囲外です")
        out["transition"] = {"name": transition["name"],
                             "duration": duration}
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
