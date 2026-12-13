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
"""
from __future__ import annotations

import math
import subprocess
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
     "params": {"third_dist": 800.0, "third_elev": 24.0,
                "elev_start": 26.0, "elev_end": 24.0,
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
                "third_dist": 1050.0, "third_elev": 30.0,
                "elev_start": 30.0, "elev_end": 30.0,
                "motion_arc": 0.0}},
    # 下→上: rising from low angle to overhead while pulling out.
    {"key": "rise", "label": "下から上へ", "style": "lolnam_cinema",
     "params": {"elev_start": 24.0, "elev_end": 50.0,
                "dist_start": 0.80, "dist_end": 1.25,
                "motion_arc": 4.0}},
    # 上→下: explicit falling shot, overhead down to low third
    # person while dollying in (the normal take descends too,
    # but shallower and from the normal side).
    {"key": "fall", "label": "上から下へ", "style": "lolnam_cinema",
     "params": {"elev_start": 54.0, "elev_end": 24.0,
                "dist_start": 1.5, "dist_end": 0.9,
                "motion_arc": 4.0}},
    # 右→左: side tracking from the other side.
    {"key": "side_rl", "label": "右から左へ", "style": "third",
     "params": {"third_yaw": -90.0, "yaw_sweep": -40.0,
                "third_dist": 1050.0, "third_elev": 30.0,
                "elev_start": 30.0, "elev_end": 30.0,
                "motion_arc": 0.0}},
    # 斜め反対: diagonal opposite, less extreme than 180.
    {"key": "diagonal", "label": "斜め反対側",
     "style": "lolnam_cinema",
     "params": {"third_yaw": 135.0, "motion_arc": 4.0}},
    # 寄り: straight dolly-in from the normal side.
    {"key": "dolly_in", "label": "寄り", "style": "third",
     "params": {"dist_start": 1.6, "dist_end": 0.75,
                "third_elev": 34.0, "elev_start": 34.0,
                "elev_end": 34.0, "motion_arc": 0.0}},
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
    "params": {"elev_start": 26.0, "elev_end": 52.0,
               "dist_start": 0.9, "dist_end": 1.5,
               "yaw_sweep": 30.0, "motion_arc": 6.0}}

# One scan films every camera (Aimin 2026-12-12), so the extra
# count is what one session can show: five direction takes per
# shot rotate through the non-kill windows.
MAX_EXTRA_ANGLES = 5
KILL_WINDOW_SECONDS = 0.6
# Non-kill windows aim for about this length: long enough to read
# the new viewpoint, short enough to switch a few times per shot
# (shorter than before so more of the filmed directions show).
TARGET_WINDOW_SECONDS = 1.1
MIN_WINDOW_SECONDS = 0.45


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


def slice_windows(duration, kill_offsets, angle_count, finale=False):
    """Tile [0, duration] into viewpoint windows.

    Returns [{"start": s, "end": e, "angle": i}, ...] with
    angle 0 = the normal take and 1..angle_count-1 = the extra
    angles in filming order.  Kill windows (each kill offset
    +-KILL_WINDOW_SECONDS, merged) are always angle 0, so the
    kill instant is shown from the normal, verified view.  The
    remaining gaps rotate through the extra angles.  Boundaries
    are strictly increasing, the windows sum to ``duration`` and
    no instant repeats.  With no extra angle the whole shot is
    one angle-0 window."""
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
    windows = []
    turn = 0
    events = sorted(
        [(a, b, 0) for a, b in protected]
        + [(a, b, None) for a, b in gaps])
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


def composite_take(ffmpeg, take_paths, windows, out, *,
                   offsets=None, width=1920, height=1080, fps=FPS):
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
    partial output behind."""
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
    inputs = []
    for path in paths:
        inputs += ["-i", str(path)]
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
        end = offset + float(window["end"])
        frames = bounds[i + 1] - bounds[i]
        label = f"v{i}"
        filters.append(
            f"[{angle}:v]trim=start={start:.6f}:end={end:.6f},"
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
          f"trim=end_frame={total_frames},setpts=PTS-STARTPTS[out]")
    out = Path(out)
    if out.exists():
        raise PlanError(f"複数視点の合成出力が既にあります: {out}")
    cmd = [str(ffmpeg), "-hide_banner", "-v", "error", "-nostdin",
           "-protocol_whitelist", "file,pipe", *inputs,
           "-filter_complex", ";".join(filters),
           "-map", "[out]", "-an", "-r", str(fps),
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "14",
           "-pix_fmt", "yuv420p", "-movflags", "+faststart",
           str(out)]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=1200,
                              check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PlanError(f"複数視点の合成に失敗しました: {exc}") from exc
    if proc.returncode or not out.is_file() or out.stat().st_size == 0:
        tail = proc.stderr.decode("utf-8", "replace")[-500:]
        try:
            out.unlink()
        except OSError:
            pass
        raise PlanError(f"複数視点の合成に失敗しました: {tail.strip()}")
    return {"path": str(out), "duration_seconds": total_frames / fps,
            "frames": total_frames,
            "windows": [dict(w) for w in windows]}
