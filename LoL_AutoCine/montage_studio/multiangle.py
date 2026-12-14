"""Multi-angle montage: extra camera takes of the same kill scene,
sliced into one composite take per shot (Aimin 2026-12-12).

The normal take is angle 0.  Extra angles are filmed of the same
shot (same match window, clearly different camera direction --
opposite side, side tracking, rising/falling, dolly in/out),
then the shot duration is divided into windows: the kill moment
itself (+-0.6s) always shows the normal take, the other windows
rotate through the extra angles.  Match time only moves forward
-- the windows tile [0, duration] exactly once, so no instant is
ever repeated and the composite take has the same length as the
shot.  Bold directions live only in this multi-angle version;
the normal take keeps its consistent direction and low angular
speed (camera-direction research, 2026-12-12).

Pure planning (angle definitions, slice_windows) plus one FFmpeg
composite step.  Filming lives in live_capture, production wiring
in production.produce; a failed extra angle is skipped there and
never stops the normal montage.

fix64 contrast structure (Aimin: multiangle and replayonly both
read as the same all-3D video): the multiangle (normal) version
shows the original recording at the opening / transitions and
the replay 3D composite at the climax (kill / finale), while
replayonly stays all-3D.  contrast_source_ranges() partitions
one shot into recording / 3D ranges that tile the shot exactly
once, so match time only moves forward and no instant (in
particular no kill) is ever shown twice; the recording head is
the stretch BEFORE the climax, never a replay of it.  The
render reuses the existing mixed cutaway overlay (recording
underneath at original framing size, 3D overlaid on its ranges
with the usual crossfade) with these ranges instead of the old
accent cutaway_ranges.  Without recording material the shot
falls back to all-3D and the fallback is recorded.
"""
from __future__ import annotations

import math
import subprocess
import time
from pathlib import Path

from .planner import FPS, PlanError

# Extra camera angles, in filming order (direction research
# 2026-12-12: azimuth offset first -- the old "reverse orbit" only
# flipped the orbit sign from the same side, so it looked like
# the same shot).  Every style is one of the approved scene
# styles (capture_bridge.SCENE_STYLES); direction is expressed
# through validated angle params:
#   third_yaw   azimuth offset in degrees (180 = opposite side,
#               +-90 = side, +-135 = diagonal opposite)
#   yaw_sweep   total azimuth travel over the shot, centred on
#               third_yaw (left-to-right / right-to-left tracking)
#   elev_start / elev_end  elevation at shot start/end
#               (falling = high to low, rising = low to high)
#   dist_start / dist_end  distance factors at shot start/end
#               (dolly-in = far to near, dolly-out = near to far)
# The time-varying params are realised by the sequence keyframe
# plan (sequence_capture.DirectionalPlan); third_yaw also reaches
# the conventional filming path through Template.third_yaw.
# Parameter variants stay distinct even when the normal take
# already uses that style; plain top/third are dropped when the
# normal take already is that view (see extra_angles).
ANGLE_DEFS = (
    # 反対側: from the enemy side, gentle same-direction orbit.
    {"key": "opposite", "label": "反対側", "style": "lolnam_cinema",
     "params": {"third_yaw": 180.0, "motion_arc": 4.0}},
    # 低角度寄り: raised in priority (biggest visual difference).
    {"key": "low", "label": "低角度寄り", "style": "third",
     "params": {"third_dist": 800.0, "third_elev": 36.0,
                "elev_start": 38.0, "elev_end": 36.0,
                "motion_arc": 4.0}},
    # 俯瞰: manual top view.  third_dist/elev describe the
    # measured top camera (~2260 units / 56deg) so the sequence
    # keyframes approximate it too; conventional filming uses
    # the real top mode and ignores them.
    {"key": "top", "label": "俯瞰", "style": "cinema_top",
     "params": {"third_dist": 2260.0, "third_elev": 56.0,
                "elev_start": 56.0, "elev_end": 56.0,
                # Cancel the built-in descent distance factor
                # (1.5x -> 1.0x) so the top view stays put.
                "dist_start": 0.67, "dist_end": 1.0,
                "motion_arc": 0.0}},
    # 左→右: side tracking, azimuth sweeps across the side view.
    {"key": "side_lr", "label": "左から右へ", "style": "third",
     "params": {"third_yaw": 90.0, "yaw_sweep": 40.0,
                "third_dist": 1050.0, "third_elev": 36.0,
                "elev_start": 36.0, "elev_end": 36.0,
                "motion_arc": 0.0}},
    # 下→上: rising from low angle to overhead while pulling out.
    {"key": "rise", "label": "下から上へ", "style": "lolnam_cinema",
     "params": {"elev_start": 36.0, "elev_end": 50.0,
                "dist_start": 0.80, "dist_end": 1.25,
                "motion_arc": 4.0}},
    # 上→下: explicit falling shot, overhead down to low third
    # person while dollying in (the normal take descends too,
    # but shallower and from the normal side).
    {"key": "fall", "label": "上から下へ", "style": "lolnam_cinema",
     "params": {"elev_start": 54.0, "elev_end": 36.0,
                "dist_start": 1.5, "dist_end": 0.9,
                "motion_arc": 4.0}},
    # 右→左: side tracking from the other side.
    {"key": "side_rl", "label": "右から左へ", "style": "third",
     "params": {"third_yaw": -90.0, "yaw_sweep": -40.0,
                "third_dist": 1050.0, "third_elev": 36.0,
                "elev_start": 36.0, "elev_end": 36.0,
                "motion_arc": 0.0}},
    # 斜め反対: diagonal opposite, less extreme than 180.
    {"key": "diagonal", "label": "斜め反対側",
     "style": "lolnam_cinema",
     "params": {"third_yaw": 135.0, "motion_arc": 4.0}},
    # 寄り: straight dolly-in from the normal side.
    {"key": "dolly_in", "label": "寄り", "style": "third",
     "params": {"dist_start": 1.6, "dist_end": 0.75,
                "third_elev": 36.0, "elev_start": 36.0,
                "elev_end": 36.0, "motion_arc": 0.0}},
    # 引き: straight dolly-out.
    {"key": "dolly_out", "label": "引き", "style": "third",
     "params": {"dist_start": 0.8, "dist_end": 1.6,
                "third_elev": 38.0, "elev_start": 38.0,
                "elev_end": 38.0, "motion_arc": 0.0}},
    {"key": "third", "label": "三人称", "style": "third",
     "params": {}},
    {"key": "reverse", "label": "反対回り込み",
     "style": "lolnam_cinema", "params": {"motion_arc": -8.0}},
)

# Finale-only: spiral rise (rising + orbit + pull-out) as the
# closing shot's first extra angle.
FINALE_ANGLE_DEF = {
    "key": "spiral", "label": "螺旋上昇", "style": "lolnam_cinema",
    "params": {"elev_start": 36.0, "elev_end": 52.0,
               "dist_start": 0.9, "dist_end": 1.5,
               "yaw_sweep": 30.0, "motion_arc": 6.0}}

# One scan films every camera (Aimin 2026-12-12), so the extra
# count is what one session can show.  fix59 speed: five
# full-length direction takes per shot (each filmed, converted
# and composited) helped make 3 videos take ~1h, so the cap is
# three -- the highest-priority directions (opposite / low /
# top; spiral / opposite / low on the finale).  slice_windows
# tiles [0, duration] by TARGET_WINDOW_SECONDS chunks rotating
# through whatever angles exist, independent of the count, so
# fewer angles cannot leave a coverage gap: the same three
# simply rotate sooner.
MAX_EXTRA_ANGLES = 3
KILL_WINDOW_SECONDS = 0.6
# Non-kill windows aim for about this length: long enough to read
# the new viewpoint, short enough to switch a few times per shot
# (shorter than before so more of the filmed directions show).
TARGET_WINDOW_SECONDS = 1.1
MIN_WINDOW_SECONDS = 0.45


# --- fix64 recording / 3D contrast ranges -----------------------
# Recording head targets (frames at FPS): the opening shot gets
# the longest recording scene so the video starts on the real
# match; later shots get a shorter transition bridge; the finale
# only a brief bridge so its 3D linger dominates.  The head is
# additionally capped so the 3D climax always starts at least
# CLIMAX_PRE_MIN_FRAMES before the first event (the 0.30s
# crossfade centred on the boundary then ends >=0.45s before
# the kill, so the kill itself is fully 3D, never a dissolve).
CONTRAST_HEAD_FRAMES_FIRST = 54     # 0.90s opening
CONTRAST_HEAD_FRAMES = 42           # 0.70s transition
CONTRAST_HEAD_FRAMES_FINALE = 36    # 0.60s into the finale
# A recording head shorter than this reads as a blink, not a
# scene: the shot then stays 3D from the start (kill coverage
# wins over a token recording insert).
CONTRAST_MIN_RECORDING_HEAD_FRAMES = 24   # 0.40s
# The 3D climax runs to this far past the last event; only a
# longer linger returns to the recording as a transition out
# (and only when that tail is long enough to read as a scene).
# The finale never returns: its tail is the 3D ending.
CONTRAST_CLIMAX_POST_FRAMES = 72          # 1.20s
CONTRAST_MIN_RECORDING_TAIL_FRAMES = 27   # 0.45s
CONTRAST_CLIMAX_PRE_MIN_FRAMES = 36       # 0.60s


def contrast_source_ranges(shot, *, is_first=False,
                           is_finale=False,
                           recording_available=True):
    """Partition one shot into recording / 3D source ranges.

    Returns [{"source": "recording"|"3d", "role": str,
    "start_frame": int, "end_frame": int,
    "start_seconds": float, "end_seconds": float}, ...] in
    shot-local frames, tiling [0, n] exactly once in order --
    match time only moves forward across a source switch and
    no instant is shown twice.  Structure: recording head
    (opening / transition-in), one continuous 3D climax range
    covering every event (multi-kill stays 3D between kills),
    and a recording tail only when the post-event linger is
    long (never on the finale).  A shot with no event has no
    climax and stays recording.  ``recording_available=False``
    is the all-3D fallback (no recording material); the caller
    records that fallback in the diagnostics."""
    if not isinstance(shot, dict) \
            or type(shot.get("output_start")) is not int \
            or type(shot.get("output_end")) is not int:
        raise PlanError("対比構造のショット区間が不正です")
    start = shot["output_start"]
    n = shot["output_end"] - start
    if n < 1:
        raise PlanError("対比構造のショット区間が不正です")
    finale = bool(is_finale or shot.get("finale_tail"))

    def row(source, role, a, b):
        return {"source": source, "role": role,
                "start_frame": a, "end_frame": b,
                "start_seconds": round(a / FPS, 6),
                "end_seconds": round(b / FPS, 6)}

    if not recording_available:
        return [row("3d", "all_3d_no_recording", 0, n)]
    ats = sorted(
        e["output_frame"] - start
        for e in shot.get("events") or ()
        if isinstance(e, dict)
        and type(e.get("output_frame")) is int
        and 0 <= e["output_frame"] - start < n)
    if not ats:
        return [row("recording", "recording_no_climax", 0, n)]
    head_target = (CONTRAST_HEAD_FRAMES_FINALE if finale
                   else CONTRAST_HEAD_FRAMES_FIRST if is_first
                   else CONTRAST_HEAD_FRAMES)
    climax_start = min(head_target,
                       ats[0] - CONTRAST_CLIMAX_PRE_MIN_FRAMES)
    if climax_start < CONTRAST_MIN_RECORDING_HEAD_FRAMES:
        climax_start = 0
    if finale:
        climax_end = n
    else:
        climax_end = min(n, ats[-1] + CONTRAST_CLIMAX_POST_FRAMES)
        if n - climax_end < CONTRAST_MIN_RECORDING_TAIL_FRAMES:
            climax_end = n
    # The climax must contain every event even on degenerate
    # geometry (event at the very edge).
    climax_start = min(climax_start, ats[0])
    climax_end = max(climax_end, min(n, ats[-1] + 1))
    rows = []
    if climax_start > 0:
        rows.append(row(
            "recording",
            "opening" if is_first else "transition_in",
            0, climax_start))
    rows.append(row("3d", "finale_climax" if finale else "climax",
                    climax_start, climax_end))
    if climax_end < n:
        rows.append(row("recording", "transition_out",
                        climax_end, n))
    return rows


def contrast_3d_ranges(shot, **kwargs):
    """The 3D ranges of contrast_source_ranges as (a, b) tuples,
    in the shape the cutaway overlay graph consumes."""
    return [(r["start_frame"], r["end_frame"])
            for r in contrast_source_ranges(shot, **kwargs)
            if r["source"] == "3d"]


def extra_angles(normal_style, approved_styles=None,
                 limit=MAX_EXTRA_ANGLES, is_finale=False):
    """Extra angles to film for one shot, at most ``limit``.

    An angle whose plain style equals the normal take's style is
    the same view again, so it is dropped; parameter variants
    (opposite side, low close-up, ...) are a different view and
    stay.  The finale leads with the spiral-rise angle.  When
    ``approved_styles`` is given, angles outside it are dropped
    too (bind_capture_arguments enforces the side ledger again
    at filming time)."""
    approved = None
    if approved_styles is not None:
        approved = {s for s in approved_styles if isinstance(s, str)}
    defs = ((FINALE_ANGLE_DEF,) + ANGLE_DEFS) if is_finale \
        else ANGLE_DEFS
    out = []
    for angle in defs:
        if approved is not None and angle["style"] not in approved:
            continue
        if angle["style"] == normal_style and not angle["params"]:
            continue
        out.append({"key": angle["key"], "label": angle["label"],
                    "style": angle["style"],
                    "params": dict(angle["params"])})
        if len(out) >= max(0, int(limit)):
            break
    return out


def slice_windows(duration, kill_offsets, angle_count, finale=False,
                  visible_ranges=None):
    """Tile [0, duration] into viewpoint windows.

    Returns [{"start": s, "end": e, "angle": i}, ...] with
    angle 0 = the normal take and 1..angle_count-1 = the extra
    angles in filming order.  Kill windows (each kill offset
    +-KILL_WINDOW_SECONDS, merged) are always angle 0, so the
    kill instant is shown from the normal, verified view.  The
    remaining gaps rotate through the extra angles.  Boundaries
    are strictly increasing, the windows sum to ``duration`` and
    no instant repeats.  With no extra angle the whole shot is
    one angle-0 window.

    fix64: ``visible_ranges`` (seconds, [(a, b), ...]) is where
    the composite picture is actually shown -- the 3D climax
    ranges of the contrast structure; the recording covers the
    rest.  Extra angles then rotate only inside the visible
    ranges (concentrating the viewpoint changes where they can
    be seen instead of spending them under the recording), the
    hidden stretches stay angle 0, and a visible gap shorter
    than MIN_WINDOW_SECONDS stays angle 0 too (a sub-0.45s
    extra-angle blink right before the kill window would read
    as a jerk).  None keeps the previous whole-shot rotation."""
    try:
        duration = float(duration)
    except (TypeError, ValueError):
        raise PlanError("複数視点のショット尺が不正です") from None
    if not math.isfinite(duration) or duration <= 0:
        raise PlanError("複数視点のショット尺が不正です")
    if type(angle_count) is not int or angle_count < 1:
        raise PlanError("複数視点の視点数が不正です")
    if angle_count == 1:
        return [{"start": 0.0, "end": duration, "angle": 0}]
    kills = []
    for value in kill_offsets or ():
        try:
            t = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(t) and 0.0 <= t <= duration:
            kills.append(t)
    kills.sort()
    protected = []
    for t in kills:
        a = max(0.0, t - (1.2 if finale else KILL_WINDOW_SECONDS))
        # fix38: finale linger stays on ONE take (the normal
        # take) -- direction switches only before the kill.
        # The 19:00 finale multi-angle shot was the roughest
        # (reversal 50%, jump 10) because switch windows cut
        # the post-kill linger.
        b = duration if finale else min(
            duration, t + KILL_WINDOW_SECONDS)
        if protected and a <= protected[-1][1]:
            protected[-1][1] = max(protected[-1][1], b)
        else:
            protected.append([a, b])
    # Gaps between protected intervals, in time order.
    gaps = []
    cursor = 0.0
    for a, b in protected:
        if a > cursor:
            gaps.append((cursor, a))
        cursor = max(cursor, b)
    if cursor < duration:
        gaps.append((cursor, duration))
    # Rotation order for non-kill windows.  With kills present the
    # extras carry the non-kill time (angle 0 already owns the
    # kill windows); without kills the normal view joins the
    # rotation so it is still shown.
    rotation = list(range(1, angle_count))
    if not protected:
        rotation.append(0)
    # fix64: split each gap into visible (composite shown) and
    # hidden (recording covers it) parts.  Hidden parts and
    # too-short visible parts are fixed angle 0; only visible
    # parts of at least MIN_WINDOW_SECONDS rotate.
    if visible_ranges is None:
        gap_events = [(a, b, None) for a, b in gaps]
    else:
        visible = []
        for item in visible_ranges:
            try:
                va, vb = float(item[0]), float(item[1])
            except (TypeError, ValueError, IndexError):
                continue
            va, vb = max(0.0, va), min(duration, vb)
            if math.isfinite(va) and math.isfinite(vb) and vb > va:
                visible.append((va, vb))
        visible.sort()
        merged_visible = []
        for va, vb in visible:
            if merged_visible and va <= merged_visible[-1][1]:
                merged_visible[-1][1] = max(
                    merged_visible[-1][1], vb)
            else:
                merged_visible.append([va, vb])
        gap_events = []
        for a, b in gaps:
            cursor = a
            for va, vb in merged_visible:
                lo, hi = max(a, va), min(b, vb)
                if hi <= lo:
                    continue
                if lo > cursor:
                    gap_events.append((cursor, lo, 0))
                gap_events.append(
                    (lo, hi,
                     None if hi - lo >= MIN_WINDOW_SECONDS else 0))
                cursor = hi
            if cursor < b:
                gap_events.append((cursor, b, 0))
    windows = []
    turn = 0
    events = sorted(
        [(a, b, 0) for a, b in protected] + gap_events)
    for a, b, angle in events:
        if angle is not None:
            windows.append({"start": a, "end": b, "angle": 0})
            continue
        length = b - a
        chunks = max(1, round(length / TARGET_WINDOW_SECONDS))
        while chunks > 1 and length / chunks < MIN_WINDOW_SECONDS:
            chunks -= 1
        for i in range(chunks):
            start = a + length * i / chunks
            end = a + length * (i + 1) / chunks
            windows.append({"start": start, "end": end,
                            "angle": rotation[turn % len(rotation)]})
            turn += 1
    # Merge neighbours showing the same angle (e.g. a protected
    # window touching a rotation window that landed on angle 0).
    merged = []
    for window in windows:
        if merged and merged[-1]["angle"] == window["angle"] \
                and abs(merged[-1]["end"] - window["start"]) < 1e-9:
            merged[-1]["end"] = window["end"]
        else:
            merged.append(dict(window))
    # Exact tiling despite float arithmetic on the boundaries.
    merged[0]["start"] = 0.0
    merged[-1]["end"] = duration
    for prev, nxt in zip(merged, merged[1:]):
        nxt["start"] = prev["end"]
    return [{"start": round(w["start"], 6),
             "end": round(w["end"], 6), "angle": w["angle"]}
            for w in merged]


def shot_kill_offsets(shot):
    """Event offsets (seconds into the shot) to protect.

    Every planned event (kill / assist / death) is protected, not
    only kills: in an assist scene the event instant is still the
    moment that must stay visible from the normal view."""
    offsets = []
    start = shot.get("output_start") or 0
    for event in shot.get("events") or ():
        if isinstance(event, dict) \
                and type(event.get("output_frame")) is int:
            offsets.append((event["output_frame"] - start) / FPS)
    return offsets


#: fix59: NVENC quality for the composite intermediate
#: (re-encoded again by the segment render, like the old
#: libx264 CRF14 it replaces).
COMPOSITE_NVENC_CQ = 18

#: fix66 (review-2357): angle windows switch with hard cuts
#: only (never a dissolve between angles), the composite is
#: always a full re-encode (no stream-copy pieces), GOP is
#: short (15), an I-frame is forced at every window boundary,
#: and the track timescale is pinned to 60000 on the CPU path
#: (NVENC: GOP rewritten in place inside the adopted profile
#: args, no unprobed option types added).
COMPOSITE_GOP_FRAMES = 15
COMPOSITE_VIDEO_TRACK_TIMESCALE = 60000


def _rewrite_gop_frames(args, gop=COMPOSITE_GOP_FRAMES):
    """args with any -g/-keyint_min value rewritten to `gop`."""
    out = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in ("-g", "-keyint_min") and i + 1 < len(args):
            out += [arg, str(gop)]
            i += 2
            continue
        out.append(arg)
        i += 1
    return out


def composite_take(ffmpeg, take_paths, windows, out, *,
                   offsets=None, width=1920, height=1080, fps=FPS,
                   encoder="auto", runner=None):
    """Splice per-angle takes into one composite take with FFmpeg.

    ``take_paths[i]`` is angle i's filmed take of the same shot;
    ``windows`` (from slice_windows) says which angle shows when.
    ``offsets[i]`` is that take's head overhead in seconds (the
    event-sync correction): the window is read at
    offset+start .. offset+end inside the take, so every angle
    shows the same match instant at the same output time.

    Every segment is scaled/padded to a fixed frame size with
    setsar/format pinned before concat (the pad-filter lesson:
    a frame size/format change mid-graph aborts the encode), and
    padded with cloned frames / trimmed to its exact frame
    count, so the composite duration equals the shot duration
    frame for frame.  Video only; the caller reuses the normal
    take's WAV.  Raises PlanError on any failure and leaves no
    partial output behind.

    fix59 speed: ``encoder="auto"`` (default) encodes the
    composite with h264_nvenc cq18 resolved through media's
    probe ladder (cached per ffmpeg) instead of libx264
    CRF14 on CPU; NVENC unavailable or the NVENC attempt
    failing retries once with the old libx264 CRF14 (partial
    output removed first), and only that failure raises.
    ``encoder="cpu"`` skips NVENC.  The result dict gains the
    phase-timer record: encoder, nvenc_profile, cq,
    composite_seconds and per-attempt {encoder, seconds, ok,
    error} -- extra keys only, existing callers unaffected."""
    paths = [Path(p) for p in take_paths or ()]
    if not paths:
        raise PlanError("複数視点の合成素材がありません")
    for path in paths:
        if not path.is_file():
            raise PlanError(f"複数視点の合成素材がありません: {path}")
    if not windows:
        raise PlanError("複数視点の窓がありません")
    offsets = list(offsets or [0.0] * len(paths))
    if len(offsets) != len(paths):
        raise PlanError("複数視点のオフセット数が合いません")
    total = float(windows[-1]["end"])
    if total <= 0 or abs(float(windows[0]["start"])) > 1e-6:
        raise PlanError("複数視点の窓が尺を覆っていません")
    # Frame-quantised boundaries: cumulative rounding keeps the
    # total exact and every segment at least one frame.
    bounds = [0]
    for window in windows:
        bounds.append(max(bounds[-1] + 1,
                          round(float(window["end"]) * fps)))
    total_frames = bounds[-1]
    # fix63: one seeked input per window instead of one
    # input per take.  The old graph decoded every take in
    # full (4 takes x shot length) although the windows tile
    # the shot exactly once; input seeking decodes only the
    # window frames (plus keyframe pre-roll), so composite
    # decode work drops roughly by the angle count.  FFmpeg
    # input seeking is frame-accurate (it decodes and
    # discards up to the timestamp), and the frame count is
    # still pinned by trim=end_frame below.
    inputs = []
    filters = []
    labels = []
    for i, window in enumerate(windows):
        angle = window["angle"]
        if type(angle) is not int or not 0 <= angle < len(paths):
            raise PlanError("複数視点の窓の視点番号が不正です")
        offset = float(offsets[angle])
        if not math.isfinite(offset) or offset < 0:
            raise PlanError("複数視点のオフセットが不正です")
        start = offset + float(window["start"])
        frames = bounds[i + 1] - bounds[i]
        inputs += ["-ss", f"{start:.6f}", "-i", str(paths[angle])]
        label = f"v{i}"
        filters.append(
            f"[{i}:v]trim=end_frame={frames},"
            f"setpts=PTS-STARTPTS,fps={fps},"
            f"scale={width}:{height}:force_original_aspect_ratio=decrease:flags=lanczos,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,"
            f"setsar=1,format=yuv420p,"
            f"tpad=stop=-1:stop_mode=clone,trim=end_frame={frames},"
            f"setpts=PTS-STARTPTS[{label}]")
        labels.append(f"[{label}]")
    filters.append(
        "".join(labels)
        + f"concat=n={len(windows)}:v=1:a=0,"
          f"fps={fps},settb=1/{fps},"
          f"trim=end_frame={total_frames},setpts=PTS-STARTPTS[out]")
    out = Path(out)
    if out.exists():
        raise PlanError(f"複数視点の合成出力が既にあります: {out}")
    if encoder not in ("auto", "nvenc", "cpu", "libx264"):
        raise PlanError(f"複数視点のエンコーダ指定が不正です: {encoder!r}")
    base = [str(ffmpeg), "-hide_banner", "-v", "error", "-nostdin",
            "-protocol_whitelist", "file,pipe", *inputs,
            "-filter_complex_threads", "2",
            "-filter_complex", ";".join(filters),
            "-map", "[out]", "-an", "-r", str(fps)]
    plan = []  # (encoder name, encode args)
    nvenc_profile = None
    cq = None
    nvenc_unavailable = ""
    if encoder in ("auto", "nvenc"):
        nvenc = None
        try:
            from . import media as _media
            nvenc = _media.nvenc_cq_encode_args(
                ffmpeg, COMPOSITE_NVENC_CQ)
            if nvenc is None:
                _ok, nvenc_unavailable = _media.probe_nvenc(ffmpeg)
        except Exception as exc:  # probe must not kill the shot
            nvenc_unavailable = str(exc)
        if nvenc is not None:
            nvenc_profile = nvenc["profile_name"]
            cq = nvenc["cq"]
            # Adopted tail pins -pix_fmt; do not append yuv420p
            # after it (could re-break an nv12-only adoption).
            # fix66: GOP 15 rewritten in place only.
            plan.append(("h264_nvenc",
                         _rewrite_gop_frames(list(nvenc["args"]))))
    plan.append(("libx264", ["-c:v", "libx264", "-preset",
                             "veryfast", "-crf", "14",
                             "-pix_fmt", "yuv420p",
                             "-g", str(COMPOSITE_GOP_FRAMES),
                             "-keyint_min",
                             str(COMPOSITE_GOP_FRAMES),
                             "-sc_threshold", "0", "-bf", "0",
                             "-video_track_timescale",
                             str(COMPOSITE_VIDEO_TRACK_TIMESCALE)]))
    # fix66: I-frame at every angle-window boundary so a hard
    # cut never predicts the new angle from the old one.
    boundary_frames = [b for b in bounds[1:-1] if b > 0]
    if boundary_frames:
        expr = "+".join(f"eq(n,{b})" for b in boundary_frames)
        plan = [(name, [*args, "-force_key_frames",
                         f"expr:{expr}"])
                for name, args in plan]
    run = runner or subprocess.run
    started = time.monotonic()
    attempts = []
    last_tail = ""
    for name, encode_args in plan:
        cmd = [*base, *encode_args,
               "-movflags", "+faststart", str(out)]
        attempt_started = time.monotonic()
        try:
            proc = run(cmd, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, timeout=1200,
                       check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            # As before: a spawn failure / timeout is not an
            # encoder-quality failure, and retrying a 1200s
            # timeout with libx264 would only double the wait.
            try:
                out.unlink()
            except OSError:
                pass
            raise PlanError(
                f"複数視点の合成に失敗しました: {exc}") from exc
        stderr = getattr(proc, "stderr", b"") or b""
        if isinstance(stderr, (bytes, bytearray)):
            stderr = bytes(stderr).decode("utf-8", "replace")
        ok = not proc.returncode and out.is_file() \
            and out.stat().st_size > 0
        attempts.append({
            "encoder": name,
            "seconds": round(time.monotonic() - attempt_started, 3),
            "ok": bool(ok),
            "error": "" if ok else stderr[-500:]})
        if ok:
            return {"path": str(out),
                    "duration_seconds": total_frames / fps,
                    "frames": total_frames,
                    "windows": [dict(w) for w in windows],
                    "encoder": name,
                    "nvenc_profile": nvenc_profile,
                    "cq": cq if name == "h264_nvenc" else None,
                    # fix66 diagnostics: full re-encode, hard
                    # angle cuts, short GOP / pinned timescale
                    # as actually present in the encode args.
                    "encode_mode": "full_reencode",
                    "angle_transition": "hard_cut",
                    "gop_frames": (
                        int(encode_args[encode_args.index("-g") + 1])
                        if "-g" in encode_args else None),
                    "video_track_timescale": (
                        int(encode_args[encode_args.index(
                            "-video_track_timescale") + 1])
                        if "-video_track_timescale" in encode_args
                        else None),
                    "composite_seconds": round(
                        time.monotonic() - started, 3),
                    "attempts": attempts,
                    "nvenc_unavailable_reason": nvenc_unavailable}
        last_tail = stderr[-500:]
        try:
            out.unlink()
        except OSError:
            pass
    raise PlanError(
        f"複数視点の合成に失敗しました: {last_tail.strip()}")
