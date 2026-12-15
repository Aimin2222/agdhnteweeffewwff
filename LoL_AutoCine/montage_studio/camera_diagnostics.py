"""Camera smoothness diagnostics (Aimin 2026-12-12).

The 3D camera still looks jerky and nobody could tell why from the
log alone, so every production now writes a diagnostics JSON next
to the MP4 (and in the .autocine root): per filmed shot, the API
send cadence and its variance, response latency, event time
offset, camera offset/rotation step sizes, angular speed, an
estimate of duplicated/dropped frames, and playback-speed
changes -- plus a plain-Japanese suspected-cause judgment.

build_report(plan, captures) reads the manifest plan and capture
QA rows (which may carry director samples recorded by
core.camera.CameraDirector.diagnostics()).  Director samples are
often missing (the filming backend lives on the PC), so
write_report can also measure the rendered segment video itself:
per-frame translation (phase correlation on small grayscale
frames), its velocity/acceleration variance, direction
reversals and duplicated frames over the 3D cutaway ranges.
That residual motion is what the viewer actually sees, so the
cause judgment works even with no director samples.  Note the
segment already carries presentation effects (beat zoom/shake,
speed ramp), so a busy reading can partly be intentional.
"""
from __future__ import annotations

import json
import math
import statistics
import re
import subprocess
import time
from pathlib import Path

SCHEMA = "AC_MONTAGE_CAMERA_DIAGNOSTICS_V1"
FPS = 60

# Thresholds for the suspected-cause judgment.  Angular speed cap
# in the planner is ~2.5 deg/s (janetto analysis); a send interval
# far from the 60Hz cadence or a latency spike makes the camera
# jump by the missed poses.
ANGULAR_SPEED_WARN = 4.0      # deg/s sustained
ANGULAR_STEP_WARN = 0.35      # deg in one API write
INTERVAL_JITTER_WARN_MS = 12.0
LATENCY_WARN_MS = 45.0
OFFSET_STEP_WARN = 90.0       # world units in one API write
SYNC_RESIDUAL_WARN = 0.05     # seconds
# Video-motion thresholds (translation scaled to 1920px width).
# A smooth slow orbit has near-constant velocity, so acceleration
# (velocity change per frame) is the jerk signal.
MOTION_ACCEL_MEAN_WARN = 3.0  # px/frame^2
MOTION_ACCEL_MEDIAN_WARN = 1.0
MOTION_ACCEL_MAX_WARN = 6.0   # px/frame^2 (jump frame count)
MOTION_REVERSAL_RATIO_WARN = 0.20
MOTION_ACCEL_P95_WARN = 6.0   # px/frame^2 sustained tail
MOTION_DUPLICATE_RATIO_WARN = 0.10
# fix48 take-QA acceptance: duplicate ratio under 5% (1610 was
# 35-46% while frame COUNT looked fine).
TAKE_DUPLICATE_RATIO_MAX = 0.05
# Dark/buried gate (1055: camera buried in tree/wall): a take
# whose sampled mean luma stays under this for >=2 consecutive
# sampled frames is buried/dark.  fix63: this is deterministic
# (same camera, same terrain), so it never retakes the same
# shot -- the game-side path falls back to conventional filming
# (fix64: game-side duplicate/dark/freeze are hard rejects);
# only the final conventional fallback accepts duplicate/dark
# with the verdict recorded, so production can still finish.
# Mean luma only, so a legitimately dark scene corner cannot
# fail it, but a frame-filling tree/wall can.
DARK_LUMA_THRESHOLD = 40.0        # mean luma, 0-255
DARK_CONSECUTIVE_SAMPLES_MIN = 2  # consecutive sampled frames
DARK_SAMPLE_FPS = 10              # sampling rate for the gate
# fix63 single-frame glitch (1842: ~20 garbage frames in 14.7s,
# same timestamps in both takes -- deterministic, retakes are
# useless).  Frame i is a glitch when it jumps away from both
# neighbours but the neighbours agree with each other:
#   d(i-1,i) > 15 and d(i,i+1) > 15
#   and d(i-1,i+1) < 0.5 * min(d(i-1,i), d(i,i+1))
# (mean abs luma diff, 0-255, small grayscale).  Detected
# frames are repaired in place as insurance only, by
# NEIGHBOUR REPLACEMENT (previous frame duplicated, fix64):
# the old prev/next blend ghosted two camera poses into one
# frame, which is itself visible flicker.  Acceptance is by
# COUNT after repair (must be 0), never by ratio, and a
# count so large it cannot be isolated glitches is rejected
# instead of being masked by repair.
SINGLE_FRAME_GLITCH_DIFF_MIN = 15.0
SINGLE_FRAME_GLITCH_SPAN_RATIO = 0.5
SINGLE_FRAME_GLITCH_REPAIR_MAX_RATIO = 0.08
SINGLE_FRAME_GLITCH_REPAIR_MAX_COUNT = 90
#: Default (and take-QA) glitch repair mode: duplicate the
#: previous frame.  "blend" remains available only when a
#: caller explicitly asks for the legacy behaviour.
GLITCH_REPAIR_DEFAULT_MODE = "duplicate"
# fix64 flicker gate: a raw take has no transitions/effects,
# a normal diff1 median is ~1, and a mean-luma jump >25 in
# one frame is a camera teleport, not subject motion.  More
# than 2% such jump frames in the measured (kill-localised)
# window is flicker -- the old 20% bound let clearly jumping
# takes through.
FLICKER_DIFF1_MEDIAN_MAX = 6.0
FLICKER_JUMP_DIFF_MIN = 25.0
FLICKER_JUMP_RATIO_MAX = 0.02
# fix64 strict (game-side) freeze gate: this many identical
# consecutive frames in a raw take is a freeze (fix49:
# 21-28 frames froze visibly), not slow motion -- raw takes
# carry no hit-stop effect yet.
TAKE_FREEZE_RUN_MAX = 20
# fix66 duplicate gate (2357 reviews: duplicates 34-82%,
# effective 10-42fps, yet QA "passed" via accepted_over_limit):
# a take over 20% duplicate frames is NOT accepted in any
# tier that has an alternative (game-side strict already
# rejects over 5%; a sequence take over 20% is rejected and
# re-filmed conventionally).  Only the final conventional
# fallback -- where rejecting would make production
# impossible -- may accept it, always with a warning and the
# verdict recorded (duplicate_gate_verdict), never as a pass.
TAKE_DUPLICATE_REJECT_RATIO = 0.20
# fix73 (DeepSeek): game-side recording (enforceFrameRate=
# false, ~39 effective fps, ~19% duplicates on PC) is judged
# AFTER duplicate removal, on unique frames only.  This is a
# JUDGMENT basis only -- mpdecimate-style time packing is
# never applied to the shipped video (same family as the
# earlier flicker cause).  Unique-frame effective fps at or
# above this floor is accepted as degraded, not discarded.
DEDUP_MIN_EFFECTIVE_FPS = 30.0


def duplicate_gate_verdict(ratio, *, final_fallback=False,
                           strict=False, dedup=None):
    """Pure duplicate-frame gate verdict for one take.

    Returns {duplicate_ratio, limit, strict_limit,
    effective_fps, verdict} where verdict is "pass",
    "reject", "dedup_accepted_with_warning", or
    "final_fallback_accepted_with_warning".
    ``strict`` (game-side) uses the 5% limit; otherwise the
    fix66 20% reject limit applies, waived only for the
    final fallback (recorded, warned -- not a pass).
    fix73: with ``dedup`` (unique-frame info from
    measure_take_qa) the verdict is by unique-frame
    effective fps: >= DEDUP_MIN_EFFECTIVE_FPS accepts as
    degraded (warning recorded, never a pass)."""
    try:
        value = float(ratio) if ratio is not None else None
    except (TypeError, ValueError):
        value = None
    limit = (TAKE_DUPLICATE_RATIO_MAX if strict
             else TAKE_DUPLICATE_REJECT_RATIO)
    if isinstance(dedup, dict) and dedup.get("unique_frames"):
        try:
            eff = float(dedup.get("effective_fps"))
        except (TypeError, ValueError):
            eff = None
        if eff is None:
            verdict = "unmeasured"
        elif eff < DEDUP_MIN_EFFECTIVE_FPS:
            verdict = "reject"
        else:
            verdict = "dedup_accepted_with_warning"
        return {
            "duplicate_ratio": (round(value, 4)
                                if value is not None else None),
            "limit": limit,
            "strict_limit": TAKE_DUPLICATE_RATIO_MAX,
            "reject_limit": TAKE_DUPLICATE_REJECT_RATIO,
            "effective_fps": (round(eff, 1)
                              if eff is not None else None),
            "final_fallback": bool(final_fallback),
            "dedup": dedup,
            "verdict": verdict,
        }
    if value is None:
        verdict = "unmeasured"
    elif value <= limit:
        verdict = "pass"
    elif final_fallback and not strict:
        verdict = "final_fallback_accepted_with_warning"
    else:
        verdict = "reject"
    return {
        "duplicate_ratio": (round(value, 4)
                            if value is not None else None),
        "limit": limit,
        "strict_limit": TAKE_DUPLICATE_RATIO_MAX,
        "reject_limit": TAKE_DUPLICATE_REJECT_RATIO,
        "effective_fps": (round(FPS * (1.0 - value), 1)
                          if value is not None else None),
        "final_fallback": bool(final_fallback),
        "verdict": verdict,
    }


def _game_duration_diagnosis(game_rec):
    """duration_ratio_diagnosis dict nested in a game record."""
    if not isinstance(game_rec, dict):
        return None
    candidates = [game_rec, game_rec.get("probe"),
                  (game_rec.get("diagnostics") or {}).get("probe")
                  if isinstance(game_rec.get("diagnostics"), dict)
                  else None,
                  game_rec.get("game_recording_diagnostics")]
    for cand in candidates:
        if isinstance(cand, dict):
            diag = cand.get("duration_ratio_diagnosis")
            if isinstance(diag, dict):
                return diag
            if isinstance(cand.get("probe"), dict):
                diag = cand["probe"].get(
                    "duration_ratio_diagnosis")
                if isinstance(diag, dict):
                    return diag
    return None


def _num(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _stats(values):
    vals = [v for v in (_num(v) for v in values or []) if v is not None]
    if not vals:
        return None
    vals.sort()
    def pct(p):
        return vals[min(len(vals) - 1, int(p * len(vals)))]
    return {
        "count": len(vals),
        "min": round(vals[0], 4),
        "mean": round(statistics.fmean(vals), 4),
        "median": round(statistics.median(vals), 4),
        "p95": round(pct(0.95), 4),
        "max": round(vals[-1], 4),
        "stdev": round(statistics.pstdev(vals), 4) if len(vals) > 1 else 0.0,
    }


def _longest_duplicate_run(diffs, threshold=0.5):
    """Longest run of near-identical consecutive frames.

    fix49: 1714 shot-001 froze 21-28 frames (0.35-0.47s) --
    the ratio alone hides whether duplicates are scattered
    (slow glide) or one long freeze (capture starvation)."""
    longest = run = 0
    for diff in diffs:
        run = run + 1 if diff < threshold else 0
        longest = max(longest, run)
    return longest


def _phase_shift(prev, cur):
    """Subpixel (dx, dy) content shift prev -> cur.

    Phase correlation with the peak search limited to +-24px
    (a camera does not teleport between 60fps frames; an
    unlimited search picks false peaks on repeating game
    textures) and parabolic interpolation around the peak, so
    sub-pixel jitter at the measurement size is not quantized
    into 10px steps at 1920 width."""
    import numpy as np
    h, w = prev.shape
    win = np.outer(np.hanning(h), np.hanning(w))
    fa = np.fft.rfft2((prev - prev.mean()) * win)
    fb = np.fft.rfft2((cur - cur.mean()) * win)
    cross = fa * np.conj(fb)
    cross /= np.abs(cross) + 1e-9
    corr = np.fft.irfft2(cross, s=(h, w))
    limit = 24
    masked = np.full_like(corr, -np.inf)
    masked[:limit + 1, :limit + 1] = corr[:limit + 1, :limit + 1]
    masked[:limit + 1, -limit:] = corr[:limit + 1, -limit:]
    masked[-limit:, :limit + 1] = corr[-limit:, :limit + 1]
    masked[-limit:, -limit:] = corr[-limit:, -limit:]
    y, x = np.unravel_index(int(np.argmax(masked)), corr.shape)

    def subpixel(axis_values):
        a, b, c = axis_values
        denom = a - 2 * b + c
        if denom == 0:
            return 0.0
        return max(-1.0, min(1.0, 0.5 * (a - c) / denom))

    dx = subpixel((corr[y, (x - 1) % w], corr[y, x],
                   corr[y, (x + 1) % w]))
    dy = subpixel((corr[(y - 1) % h, x], corr[y, x],
                   corr[(y + 1) % h, x]))
    if x > w // 2:
        x -= w
    if y > h // 2:
        y -= h
    # corr peaks at the shift of prev relative to cur; content
    # moved by the negation.
    return -(x + dx), -(y + dy)


def measure_motion_frames(frames, source_width=1920, cut_frames=()):
    """Jerk metrics from a T x H x W uint8 grayscale stack.

    Pure function (synthetic-testable).  Translation is scaled to
    a 1920px-wide picture so thresholds are resolution-free.
    Returns None for fewer than 3 frames.

    ``cut_frames`` are frame indices where a new viewpoint window
    starts (multi-angle cuts): the shift crossing a cut, and any
    acceleration / reversal pair touching it, are excluded --
    a deliberate viewpoint switch is not camera jerk, and on the
    PC it inflated acceleration/jump/reversal readings
    (2026-12-12 diagnostics)."""
    import numpy as np
    arr = np.asarray(frames, dtype=np.float64)
    if arr.ndim != 3 or len(arr) < 3:
        return None
    scale = source_width / arr.shape[2]
    diffs = np.abs(np.diff(arr, axis=0)).mean(axis=(1, 2))
    shifts = np.array([_phase_shift(arr[i], arr[i + 1])
                       for i in range(len(arr) - 1)]) * scale
    # Shift i crosses frame i -> i+1; a cut starting at frame c
    # contaminates shift c-1 only.
    cut_shifts = {int(c) - 1 for c in (cut_frames or ())
                  if isinstance(c, int) and 1 <= c < len(arr)}
    keep = np.array([i not in cut_shifts
                     for i in range(len(shifts))], dtype=bool)
    velocity = np.hypot(shifts[:, 0], shifts[:, 1])[keep]
    if len(shifts) > 1:
        accel_all = np.hypot(*np.diff(shifts, axis=0).T)
        # Accel i combines shifts i and i+1.
        accel_keep = keep[:-1] & keep[1:]
        accel = accel_all[accel_keep]
    else:
        accel = np.zeros(0)
    # Direction reversal: consecutive shifts pointing opposite
    # ways while both actually move (>1px at 1920 width).
    reversals = 0
    moving = 0
    for i, (a, b) in enumerate(zip(shifts, shifts[1:])):
        if i in cut_shifts or i + 1 in cut_shifts:
            continue
        if np.hypot(*a) > 1.0 and np.hypot(*b) > 1.0:
            moving += 1
            if float(np.dot(a, b)) < 0:
                reversals += 1
    # Jerk: frame-to-frame change of acceleration.  A smooth
    # orbit has near-zero jerk even while accelerating into a
    # dolly; keyframe velocity steps show up here first.
    if len(accel) > 1:
        jerk = np.abs(np.diff(accel))
    else:
        jerk = np.zeros(0)
    kept_diffs = diffs[keep]
    duplicates = int((kept_diffs < 0.5).sum())
    return {
        "frames_measured": int(len(arr)),
        "cut_frames_excluded": len(cut_shifts),
        "frame_diff_mean": _stats(kept_diffs.tolist()),
        "velocity_px_per_frame": _stats(velocity.tolist()),
        "acceleration_px_per_frame2": _stats(accel.tolist()),
        "jerk_px_per_frame3": _stats(jerk.tolist()),
        "direction_reversals": reversals,
        "reversal_ratio": round(reversals / moving, 4) if moving else 0.0,
        "duplicate_frames": duplicates,
        "duplicate_ratio": round(
            duplicates / max(1, len(kept_diffs)), 4),
        "duplicate_longest_run": _longest_duplicate_run(
            kept_diffs.tolist()),
        "effective_fps": round(
            FPS * (1.0 - duplicates / max(1, len(kept_diffs))), 1),
        "jump_frames": int((accel > MOTION_ACCEL_MAX_WARN).sum()),
    }


def measure_video_motion(path, ffmpeg, ranges=None, cut_frames=None):
    """Measure motion of a rendered segment over frame ranges.

    Extracts small grayscale frames once with FFmpeg and slices
    the requested ranges (the 3D cutaway ranges; whole file when
    ranges is empty/None).  ``cut_frames`` (segment frame indices
    where a multi-angle viewpoint window starts) are excluded
    from the metrics.  Returns None on any failure --
    diagnostics must never stop a production."""
    import numpy as np
    try:
        width, height = 480, 270
        proc = subprocess.run(
            [str(ffmpeg), "-hide_banner", "-v", "error", "-nostdin",
             "-protocol_whitelist", "file,pipe", "-i", str(path),
             "-vf", f"fps=60,scale={width}:{height},format=gray",
             "-f", "rawvideo", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, timeout=300, check=False)
        if proc.returncode:
            return None
        frame_bytes = width * height
        count = len(proc.stdout) // frame_bytes
        if count < 3:
            return None
        frames = np.frombuffer(
            proc.stdout[:count * frame_bytes], dtype=np.uint8
        ).reshape(count, height, width)
        cuts = [c for c in (cut_frames or [])
                if isinstance(c, int) and 0 < c < count]
        spans = [(a, b) for a, b in (ranges or [])
                 if isinstance(a, int) and isinstance(b, int)
                 and 0 <= a < b]
        if not spans:
            return measure_motion_frames(frames, cut_frames=cuts)
        parts = [measure_motion_frames(
                     frames[a:min(b, count)],
                     cut_frames=[c - a for c in cuts if a < c < b])
                 for a, b in spans]
        parts = [m for m in parts if m]
        if not parts:
            return None
        if len(parts) == 1:
            return parts[0]
        # Merge ranges: counts/ratios combine, stats keep the
        # worst (max p95/max) so one jerky range is not averaged
        # away by a calm one.
        merged = dict(parts[0])
        merged["frames_measured"] = sum(
            m["frames_measured"] for m in parts)
        merged["cut_frames_excluded"] = sum(
            m.get("cut_frames_excluded", 0) for m in parts)
        for key in ("direction_reversals", "duplicate_frames",
                    "jump_frames"):
            merged[key] = sum(m[key] for m in parts)
        total = max(1, merged["frames_measured"] - len(parts))
        merged["duplicate_ratio"] = round(
            merged["duplicate_frames"] / total, 4)
        merged["duplicate_longest_run"] = max(
            m.get("duplicate_longest_run", 0) for m in parts)
        merged["effective_fps"] = round(
            FPS * (1.0 - merged["duplicate_ratio"]), 1)
        merged["reversal_ratio"] = max(
            m["reversal_ratio"] for m in parts)
        for key in ("frame_diff_mean", "velocity_px_per_frame",
                    "acceleration_px_per_frame2",
                    "jerk_px_per_frame3"):
            merged[key] = max(
                (m[key] for m in parts if m[key]),
                key=lambda st: st["p95"], default=None)
        return merged
    except Exception:
        return None


def _director_summary(raw):
    """Normalise director samples/stats from capture QA, if any."""
    if not isinstance(raw, dict):
        return None
    samples = raw.get("samples")
    if isinstance(samples, list) and samples:
        rows = [r for r in samples if isinstance(r, dict)]
        return {
            "api_sends": len(rows),
            "send_interval_ms": _stats(r.get("interval_ms") for r in rows),
            "api_latency_ms": _stats(r.get("latency_ms") for r in rows),
            "offset_step_world_units": _stats(
                r.get("offset_delta") for r in rows),
            "yaw_step_degrees": _stats(
                abs(r["yaw_delta_degrees"]) if _num(r.get("yaw_delta_degrees"))
                is not None else None for r in rows),
            "angular_speed_deg_per_sec": _stats(
                r.get("angular_speed_deg_per_sec") for r in rows),
            "playback_speed": _stats(r.get("speed") for r in rows),
            "errors": raw.get("errors"),
            "api_slow_calls": raw.get("api_slow_calls"),
            "max_clock_drift_seconds": _num(raw.get("max_clock_drift")),
        }
    # Pre-summarised stats (CameraDirector.diagnostics()).
    if any(k in raw for k in ("api_sends", "send_interval_ms",
                              "api_latency_ms")):
        return raw
    return None


def _p0_experiment_summary(qa):
    """P0 measurement bundle for the diagnostics JSON."""
    if not isinstance(qa, dict):
        return None
    game = qa.get("game_recording") or {}
    if not isinstance(game, dict):
        game = {}
    probe = game.get("probe") if isinstance(
        game.get("probe"), dict) else {}
    dup = qa.get("duplicate_qa") or {}
    if not game and not dup:
        return None
    return {
        "recording_method": game.get("recording_method")
            or probe.get("recording_method"),
        "recording_experiment": game.get(
            "recording_experiment")
            or probe.get("recording_experiment"),
        "duration_diagnosis": _game_duration_diagnosis(game),
        "playback_slope": game.get("playback_slope"),
        "frame_intervals": probe.get("frame_intervals"),
        "duplicate_ratio": dup.get("duplicate_ratio")
            if isinstance(dup, dict) else None,
        "effective_fps": dup.get("effective_fps")
            if isinstance(dup, dict) else None,
    }


def _suspected_causes(shot):
    causes = []
    d = shot.get("director") or {}
    interval = d.get("send_interval_ms") or {}
    if interval.get("stdev", 0) > INTERVAL_JITTER_WARN_MS:
        causes.append(
            "API送信間隔のばらつきが大きい（標準偏差"
            f"{interval['stdev']:.1f}ms）。遅れた分だけカメラが飛んで"
            "見える可能性が高いです。")
    latency = d.get("api_latency_ms") or {}
    if latency.get("p95", 0) > LATENCY_WARN_MS:
        causes.append(
            f"API応答遅延が大きい（p95 {latency['p95']:.1f}ms）。"
            "送信が詰まって姿勢が間引かれている可能性があります。")
    angular = d.get("angular_speed_deg_per_sec") or {}
    if angular.get("p95", 0) > ANGULAR_SPEED_WARN:
        causes.append(
            f"角速度が速い（p95 {angular['p95']:.2f}度/秒、目安2.5度/秒）。"
            "回り込み自体が速すぎて滑らかに見えません。")
    yaw_step = d.get("yaw_step_degrees") or {}
    if yaw_step.get("max", 0) > ANGULAR_STEP_WARN:
        causes.append(
            f"1回の送信で向きが大きく変わる瞬間がある"
            f"（最大{yaw_step['max']:.3f}度）。その瞬間がガクッと見えます。")
    offset_step = d.get("offset_step_world_units") or {}
    if offset_step.get("max", 0) > OFFSET_STEP_WARN:
        causes.append(
            f"1回の送信でカメラ位置が大きく飛ぶ瞬間がある"
            f"（最大{offset_step['max']:.0f}）。対象の急な移動か"
            "送信の詰まりが疑われます。")
    if d.get("errors"):
        causes.append(
            f"撮影中にAPIエラーが{d['errors']}回ありました。"
            "エラー直後の再送で姿勢が飛ぶ可能性があります。")
    frames = shot.get("frames") or {}
    if frames.get("estimated_dropped_frames", 0) > 2:
        causes.append(
            "撮影素材のフレーム数が期待より少なく、"
            f"約{frames['estimated_dropped_frames']}フレーム欠落して"
            "いる推定です。録画側の取りこぼしが疑われます。")
    if frames.get("estimated_duplicated_frames", 0) > 6:
        causes.append(
            "撮影素材に重複フレームが多い推定です"
            f"（約{frames['estimated_duplicated_frames']}フレーム）。"
            "再生速度の変化や録画の詰まりが疑われます。")
    residual = shot.get("event_sync_residual_max_seconds")
    if residual is not None and residual > SYNC_RESIDUAL_WARN:
        causes.append(
            f"イベント時刻の残りずれが{residual:.3f}秒あります。"
            "3Dと録画の切り替わりで時刻が跳ねて見える可能性があります。")
    speed = d.get("playback_speed") or {}
    if speed and speed.get("max", 1) - speed.get("min", 1) > 0.05:
        causes.append(
            f"再生速度が{speed['min']:.2f}〜{speed['max']:.2f}倍で"
            "変化しています。速度変化の瞬間が不自然に見える場合があります。")
    sequence = shot.get("sequence_camera") or {}
    if sequence.get("mode") == "sequence":
        causes.append(
            "キーフレーム撮影（sequence方式）で撮影しました"
            f"（位置キー{sequence.get('position_keyframes')}点／"
            f"抑止した姿勢送信{sequence.get('suppressed_pose_writes')}回）。"
            "実機未検証のため、画角がずれていたらこの方式が原因の"
            "可能性があります（MONTAGE_SEQUENCE_CAMERA=0で従来方式）。")
    elif sequence.get("mode") == "conventional_fallback":
        causes.append(
            "キーフレーム撮影が使えず従来方式で撮影しました"
            f"（理由：{sequence.get('reason')}）。")
    key_smooth = sequence.get("keyframe_smoothness") or {}
    if key_smooth.get("reversal_ratio", 0) > MOTION_REVERSAL_RATIO_WARN:
        causes.append(
            "キーフレーム自体の移動方向が頻繁に反転しています"
            f"（反転率{key_smooth['reversal_ratio']:.0%}、"
            f"速度変化p95 {key_smooth.get('velocity_change_p95')}）。"
            "対象軌道の平滑化不足が疑われます。")
    game_rec = shot.get("game_recording") or {}
    if game_rec.get("status") == "used":
        causes.append(
            "ゲーム側録画（lolnam方式、enforceFrameRate）で"
            "撮影しました。probe合格済みですが、出力形式と"
            "イベント同期は実機未検証です。画角・同期がずれて"
            "いたらこの方式が原因の可能性があります"
            "（MONTAGE_GAME_RECORDING=0で従来撮影）。")
    elif game_rec.get("status") == "fallback_to_conventional":
        causes.append(
            "ゲーム側録画が使えず従来撮影にフォールバック"
            f"しました（理由：{game_rec.get('reason')}）。")
    # fix66: surface the game-recording duration-ratio
    # diagnosis (requested/measured/ratio + cause candidates)
    # in plain Japanese, not only as nested probe numbers.
    duration_diag = _game_duration_diagnosis(game_rec)
    if duration_diag and duration_diag.get("classification") \
            not in (None, "ok"):
        top = (duration_diag.get("cause_candidates") or [{}])[0]
        causes.append(
            "ゲーム側録画の長さの比が異常です"
            f"（方式：{game_rec.get('recording_method') or '不明'}）"
            f"（要求{duration_diag.get('requested_seconds')}秒／"
            f"実測{duration_diag.get('measured_seconds')}秒／"
            f"{duration_diag.get('duration_ratio')}倍、"
            f"分類：{duration_diag.get('classification')}）。"
            f"推定原因候補：{top.get('description_ja', '不明')}")
    dup_qa = shot.get("duplicate_qa") or {}
    if dup_qa.get("duplicate_ratio", 0) > TAKE_DUPLICATE_RATIO_MAX:
        causes.append(
            "撮影テイク自体の重複フレームが多い"
            f"（{dup_qa['duplicate_ratio']:.0%}、最長"
            f"{dup_qa.get('duplicate_longest_run')}フレーム静止、"
            f"実効約{dup_qa.get('effective_fps')}fps"
            + ("、最終フォールバック（従来方式）として"
               "撮り直さず受け入れ"
               if dup_qa.get("accepted_over_limit") else "")
            + "）。撮影側（ゲーム描画／キャプチャ）の"
            "フレーム供給不足が疑われます。描画時に"
            "重複除去して使います。"
            + ("実効30fps未満は質の門として不合格水準です。"
               "ゲーム側録画（enforceFrameRate）への切替か"
               "撮影負荷の低減が必要です。"
               if dup_qa.get("effective_fps", 60) < 30 else ""))
    dark_qa = shot.get("dark_qa") or {}
    if dark_qa.get("buried_dark"):
        causes.append(
            "撮影テイクに暗いフレームが連続しています"
            f"（平均輝度{DARK_LUMA_THRESHOLD:.0f}未満が最大"
            f"{dark_qa.get('max_consecutive_dark')}サンプル連続、"
            f"最小平均輝度{dark_qa.get('min_mean_luma')}）。"
            "カメラが木・壁などの地形に埋まって被写体が見えて"
            "いない疑いがあります"
            + ("。最終フォールバック（従来方式）として"
               "撮り直さず受け入れています。"
               if dark_qa.get("accepted_over_limit") else "。"))
    glitch_qa = shot.get("glitch_qa") or {}
    if glitch_qa.get("detected_count"):
        # Wording follows the recorded repair mode (fix64:
        # neighbour replacement by default; blend only in
        # legacy records that explicitly used it).
        repair_ja = {
            "duplicate": "前フレーム複写（近傍置換）",
            "blend": "前後ブレンド",
        }.get(glitch_qa.get("mode"), "近傍置換")
        causes.append(
            "単発ゴミフレーム（前後と食い違う1フレーム）を"
            f"{glitch_qa['detected_count']}枚検出し、"
            f"{glitch_qa.get('repaired_count', 0)}枚を{repair_ja}で"
            f"修復しました（修復後の残り"
            f"{glitch_qa.get('remaining_count')}枚）。"
            "同じ時刻に再現する決定的な現象のため撮り直しでは"
            "直りません。")
    motion = shot.get("video_motion") or {}
    accel = motion.get("acceleration_px_per_frame2") or {}
    if accel.get("mean", 0) > MOTION_ACCEL_MEAN_WARN or \
            accel.get("median", 0) > MOTION_ACCEL_MEDIAN_WARN:
        causes.append(
            "完成映像の動きの加速度が大きい"
            f"（平均 {accel.get('mean', 0):.1f}、中央値"
            f"{accel.get('median', 0):.1f} px/フレーム²）。"
            "カメラ速度がフレームごとに跳ねています"
            "（演出のズーム・揺れが一部含まれる場合があります）。")
    if accel.get("p95", 0) > MOTION_ACCEL_P95_WARN or \
            motion.get("jump_frames", 0) > 0:
        causes.append(
            "完成映像に速度が跳ねるフレームがある"
            f"（加速度p95 {accel.get('p95', 0):.1f} px/フレーム²、"
            f"jump {motion.get('jump_frames', 0)}フレーム）。"
            "切り替わり・演出の瞬間か、カメラ速度の段差が疑われます。")
    if motion.get("reversal_ratio", 0) > MOTION_REVERSAL_RATIO_WARN:
        causes.append(
            "完成映像でカメラの移動方向が頻繁に反転しています"
            f"（反転率{motion['reversal_ratio']:.0%}）。"
            "対象追従の振動か送信の詰まりが疑われます。")
    if motion.get("duplicate_ratio", 0) > MOTION_DUPLICATE_RATIO_WARN:
        causes.append(
            "完成映像にほぼ同じフレームが多い"
            f"（{motion['duplicate_ratio']:.0%}）。"
            "撮影側のフレーム取りこぼし・重複が疑われます。")
    if not causes:
        if d or motion:
            causes.append(
                "測定値に大きな異常はありません。ガクつきは録画と3Dの"
                "切り替わり（角度差・クロスフェード）か、対象自体の"
                "動きの可能性が高いです。")
        else:
            causes.append(
                "撮影時のAPI測定値も完成映像の動き測定もありません。"
                "次回制作時に測定値が入ります。")
    return causes


def build_report(plan, captures, motion=None):
    """Diagnostics dict for one production (plan + capture QA)."""
    plan = plan if isinstance(plan, dict) else {}
    captures = captures if isinstance(captures, dict) else {}
    shots = []
    for shot in plan.get("shots") or []:
        if not isinstance(shot, dict):
            continue
        sid = shot.get("shot_id")
        record = captures.get(sid) or {}
        qa = record.get("qa") if isinstance(record, dict) else None
        qa = qa if isinstance(qa, dict) else {}
        filmed = bool(qa)
        frames = _num(qa.get("frames"))
        expected = _num(qa.get("expected_frames"))
        take_seconds = _num(qa.get("take_duration_seconds"))
        frame_info = None
        if filmed and frames is not None and expected is not None:
            # Overhead frames are trimmed in editing; only a short
            # take implies dropped frames.  Duplication is estimated
            # from wall-clock duration vs frame count at 60fps.
            dropped = max(0, int(expected - frames))
            duplicated = 0
            if take_seconds:
                duplicated = max(0, int(round(
                    frames - take_seconds * FPS)))
            frame_info = {
                "frames": int(frames),
                "expected_frames": int(expected),
                "fps": _num(qa.get("fps")),
                "take_duration_seconds": take_seconds,
                "duration_overhead_seconds": _num(
                    qa.get("duration_overhead_seconds")),
                "estimated_dropped_frames": dropped,
                "estimated_duplicated_frames": duplicated,
            }
        entry = {
            "shot_id": sid,
            "filmed_3d": filmed,
            "output_seconds": [
                round((shot.get("output_start") or 0) / FPS, 3),
                round((shot.get("output_end") or 0) / FPS, 3)],
            "camera_style": (shot.get("camera") or {}).get("style")
            if isinstance(shot.get("camera"), dict) else None,
            "event_offset_seconds": qa.get("event_offset_seconds"),
            "event_sync_correction_seconds": _num(
                qa.get("event_sync_correction_seconds")),
            "event_sync_residual_max_seconds": _num(
                qa.get("event_sync_residual_max_seconds")),
            "frames": frame_info,
            "director": _director_summary(qa.get("camera_diagnostics")),
            "sequence_camera": qa.get("sequence_camera"),
            # fix49: take duplicate QA was recorded in the
            # manifest but never reached diagnostics, so the
            # 1714 retake could not even be confirmed.
            "duplicate_qa": qa.get("duplicate_qa"),
            # fix66: explicit gate verdict (pass / reject /
            # final-fallback warning) beside the raw ratio.
            "duplicate_gate": duplicate_gate_verdict(
                (qa.get("duplicate_qa") or {}).get(
                    "duplicate_ratio")
                if isinstance(qa.get("duplicate_qa"), dict)
                else None,
                final_fallback=bool(
                    (qa.get("duplicate_qa") or {}).get(
                        "final_fallback_accepted"))
                if isinstance(qa.get("duplicate_qa"), dict)
                else False),
            "game_recording_duration_diagnosis":
                _game_duration_diagnosis(qa.get("game_recording")),
            # fix66 P0 experiment measurements in one place:
            # method/experiment label, duration diagnosis,
            # playback slope, frame intervals, duplicates.
            "p0_experiment": _p0_experiment_summary(qa),
            # fix59 E: dark/buried-frame gate outcome per take.
            "dark_qa": qa.get("dark_qa"),
            "flicker_qa": qa.get("flicker_qa"),
            "glitch_qa": qa.get("glitch_qa"),
            "phase_timings": qa.get("phase_timings"),
            # fix51: game-side recording outcome per take
            # (used / fallback reason / probe), so the PC test
            # can prove which path filmed each shot.
            "game_recording": qa.get("game_recording"),
            "video_motion": (motion or {}).get(sid),
        }
        entry["suspected_causes_ja"] = _suspected_causes(entry) \
            if filmed else ["3D撮影していないショットです（録画映像のまま）。"]
        shots.append(entry)
    filmed = [s for s in shots if s["filmed_3d"]]
    # Multi-angle record (Aimin 2026-12-12): per shot, the angles
    # filmed, the viewpoint windows and every failure reason, as
    # recorded in plan["multiangle"] by production.  Absent on
    # productions without the multi-angle pass.
    multiangle = plan.get("multiangle") \
        if isinstance(plan.get("multiangle"), dict) else None
    if multiangle is not None:
        by_shot = multiangle.get("shots") or {}
        for entry in shots:
            record = by_shot.get(entry["shot_id"]) \
                if isinstance(by_shot, dict) else None
            if isinstance(record, dict):
                entry["multiangle"] = record
    # Replay-only record (Aimin 2026-12-12): per shot, whether
    # the replay-only version used a 3D take or fell back to
    # recording footage, with the reason.
    replayonly = plan.get("replayonly") \
        if isinstance(plan.get("replayonly"), dict) else None
    if replayonly is not None:
        by_shot = replayonly.get("shots") or {}
        for entry in shots:
            record = by_shot.get(entry["shot_id"]) \
                if isinstance(by_shot, dict) else None
            if isinstance(record, dict):
                entry["replayonly"] = record
    return {
        "schema": SCHEMA,
        "説明": "3Dカメラのガクガク原因を特定するための測定値です。"
                "suspected_causes_ja が疑わしい原因の自動判定です。",
        "filmed_shots": len(filmed),
        "total_shots": len(shots),
        "shots": shots,
        "multiangle": multiangle,
        "replayonly": replayonly,
        # fix48 sync precision: kill anchor vs measured hit.
        "beat_alignment": plan.get("beat_alignment"),
        # fix49: which beat engine actually ran (1714 could
        # not prove Beat This! was used from diagnostics).
        "optional_tools": plan.get("optional_tools"),
        "music_analysis": plan.get("music_analysis"),
    }


def write_report(path, plan, captures, ffmpeg=None, root=None,
                 segments=None):
    """Write the diagnostics JSON; returns the report dict.

    With ffmpeg + root + segment rows, each filmed shot's
    rendered segment is measured over its 3D cutaway ranges
    (whole segment for filming-only shots) so the judgment has
    video evidence even without director samples."""
    motion = {}
    if ffmpeg and root and segments:
        for row in segments:
            if not isinstance(row, dict):
                continue
            sid = row.get("shot_id")
            if sid not in (captures or {}):
                continue
            seg = Path(root) / str(row.get("filename") or "")
            if not seg.is_file():
                continue
            ranges = [(a, b) for a, b in
                      (row.get("cutaway_ranges") or [])
                      if isinstance(a, int) and isinstance(b, int)]
            # Multi-angle viewpoint windows (shot seconds, which
            # are segment seconds): their boundaries are cuts,
            # not jerk, so exclude them from the measurement.
            cut_frames = []
            multi = (plan or {}).get("multiangle") \
                if isinstance(plan, dict) else None
            record = ((multi or {}).get("shots") or {}).get(sid) \
                if isinstance(multi, dict) else None
            if isinstance(record, dict):
                for window in record.get("windows") or []:
                    start = _num(window.get("start")) \
                        if isinstance(window, dict) else None
                    if start and start > 0:
                        cut_frames.append(round(start * FPS))
            measured = measure_video_motion(
                seg, ffmpeg, ranges, cut_frames=cut_frames)
            if measured:
                measured["stabilization"] = row.get("stabilization")
                motion[sid] = measured
    report = build_report(plan, captures, motion=motion)
    Path(path).write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    return report


def measure_duplicate_ratio(path, ffmpeg, start_frame=0,
                            frame_count=None):
    """Duplicate-frame ratio of a take window (fix48 take QA).

    Small grayscale frames, mean abs diff < 0.5/255 counts as a
    duplicate (same threshold as measure_motion_frames).  Returns
    {duplicate_frames, frames_measured, duplicate_ratio} or None
    on failure -- QA measurement must never crash filming.
    fix64: a measured ratio over TAKE_DUPLICATE_RATIO_MAX
    rejects a game-side take (caller falls back to
    conventional filming); only the final conventional
    fallback accepts it with the verdict recorded.
    """
    import numpy as np
    try:
        width, height = 320, 180
        proc = subprocess.run(
            [str(ffmpeg), "-hide_banner", "-v", "error", "-nostdin",
             "-protocol_whitelist", "file,pipe", "-i", str(path),
             "-vf", f"fps=60,scale={width}:{height},format=gray",
             "-f", "rawvideo", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, timeout=300, check=False)
        if proc.returncode:
            return None
        frame_bytes = width * height
        count = len(proc.stdout) // frame_bytes
        lo = max(0, int(start_frame or 0))
        hi = count if frame_count is None else min(
            count, lo + int(frame_count))
        if hi - lo < 3:
            return None
        frames = np.frombuffer(
            proc.stdout[lo * frame_bytes:hi * frame_bytes],
            dtype=np.uint8).reshape(hi - lo, height, width)
        diffs = np.abs(np.diff(
            frames.astype(np.float64), axis=0)).mean(axis=(1, 2))
        duplicates = int((diffs < 0.5).sum())
        ratio = duplicates / max(1, len(diffs))
        return {"duplicate_frames": duplicates,
                "frames_measured": int(hi - lo),
                "duplicate_ratio": round(ratio, 4),
                "duplicate_longest_run": _longest_duplicate_run(
                    diffs.tolist()),
                "effective_fps": round(FPS * (1.0 - ratio), 1)}
    except Exception:
        return None


def dark_luma_stats(mean_lumas):
    """Dark/buried verdict from sampled mean lumas (fix59 E).

    Pure function (synthetic-testable).  ``buried_dark`` is
    True when at least DARK_CONSECUTIVE_SAMPLES_MIN consecutive
    sampled frames have mean luma under DARK_LUMA_THRESHOLD.
    Non-numeric entries are skipped (they break a run)."""
    values = []
    longest = run = 0
    dark = 0
    for value in mean_lumas or []:
        number = _num(value)
        if number is None:
            run = 0
            continue
        values.append(number)
        if number < DARK_LUMA_THRESHOLD:
            dark += 1
            run += 1
            longest = max(longest, run)
        else:
            run = 0
    return {
        "sampled_frames": len(values),
        "dark_frames": dark,
        "max_consecutive_dark": longest,
        "min_mean_luma": round(min(values), 1) if values else None,
        "mean_luma": (round(statistics.fmean(values), 1)
                      if values else None),
        "dark_luma_threshold": DARK_LUMA_THRESHOLD,
        "dark_consecutive_samples_min":
            DARK_CONSECUTIVE_SAMPLES_MIN,
        "buried_dark": longest >= DARK_CONSECUTIVE_SAMPLES_MIN,
    }


def measure_dark_frames(path, ffmpeg, start_seconds=0.0,
                        duration_seconds=None,
                        sample_fps=DARK_SAMPLE_FPS):
    """Sampled mean-luma dark gate for one converted take.

    Extracts small grayscale frames at ``sample_fps`` over the
    planned window (``start_seconds`` skips head-seek overhead)
    and returns dark_luma_stats plus the sampling parameters,
    or None on any failure -- QA measurement must never crash
    filming, and an unmeasured take simply has no dark verdict.
    """
    import numpy as np
    try:
        width, height = 160, 90
        fps = float(sample_fps)
        if not math.isfinite(fps) or fps <= 0:
            return None
        cmd = [str(ffmpeg), "-hide_banner", "-v", "error",
               "-nostdin", "-protocol_whitelist", "file,pipe"]
        start = _num(start_seconds) or 0.0
        if start > 0:
            cmd += ["-ss", f"{start:.6f}"]
        cmd += ["-i", str(path)]
        duration = _num(duration_seconds)
        if duration is not None and duration > 0:
            cmd += ["-t", f"{duration:.6f}"]
        cmd += ["-vf", f"fps={fps:g},scale={width}:{height},"
                       "format=gray",
                "-f", "rawvideo", "-"]
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
            timeout=300, check=False)
        if proc.returncode:
            return None
        frame_bytes = width * height
        count = len(proc.stdout) // frame_bytes
        if count < 1:
            return None
        frames = np.frombuffer(
            proc.stdout[:count * frame_bytes], dtype=np.uint8
        ).reshape(count, height, width)
        stats = dark_luma_stats(
            frames.mean(axis=(1, 2)).tolist())
        stats["sample_fps"] = fps
        stats["window_start_seconds"] = round(start, 6)
        stats["window_duration_seconds"] = (
            round(duration, 6) if duration is not None else None)
        return stats
    except Exception:
        return None


def analyze_frame_flicker(frames):
    """Alternating-camera flicker signature (fix61, 1620).

    frames: list of equal-length grayscale byte strings.
    Two interleaved cameras give huge consecutive diffs but
    small diffs two frames apart (A B A B...).  Normal motion
    has diff2 >= diff1.  Returns stats + flicker verdict.
    fix64: the verdict also trips on jump-frame excess
    (>2% of diffs over FLICKER_JUMP_DIFF_MIN), not only on
    a high median -- a mostly-calm take with repeated camera
    teleports is flicker too, and the old 20% bound passed
    it.  Jump count/ratio/thresholds are recorded so the
    rejection reason is auditable."""
    if len(frames) < 8:
        return {"frames_measured": len(frames), "flicker": False,
                "jump_frame_count": 0, "jump_frame_ratio": 0.0}
    def diff(a, b):
        return sum(abs(x - y) for x, y in zip(a, b)) / len(a)
    d1 = sorted(diff(frames[i], frames[i - 1])
                for i in range(1, len(frames)))
    d2 = sorted(diff(frames[i], frames[i - 2])
                for i in range(2, len(frames)))
    med1 = d1[len(d1) // 2]
    med2 = d2[len(d2) // 2]
    jump_count = sum(1 for v in d1
                     if v > FLICKER_JUMP_DIFF_MIN)
    jump_ratio = jump_count / len(d1)
    # fix62: 1725 flicker was NOT pure A/B alternation
    # (shot medians diff1 35.7/diff2 37.0, whole-video
    # 12.5/18.8) so the fix61 med2<med1/2 signature missed
    # it.  A normal take measures diff1 median ~1 (1511:
    # 0.97); any raw take whose median consecutive-frame
    # diff exceeds 6 is a jumping camera, whatever the
    # period.  Raw takes carry no transitions/effects yet,
    # so the median is a safe hard gate.
    return {"frames_measured": len(frames),
            "diff1_median": round(med1, 2),
            "diff2_median": round(med2, 2),
            "jump_frame_count": jump_count,
            "jump_frame_ratio": round(jump_ratio, 4),
            "jump_diff_threshold": FLICKER_JUMP_DIFF_MIN,
            "jump_ratio_max": FLICKER_JUMP_RATIO_MAX,
            "diff1_median_max": FLICKER_DIFF1_MEDIAN_MAX,
            "flicker": bool(
                med1 > FLICKER_DIFF1_MEDIAN_MAX
                or jump_ratio > FLICKER_JUMP_RATIO_MAX)}


def measure_frame_flicker(path, ffmpeg, frame_count=None,
                          start_frame=0):
    """Frame-level flicker QA on a converted take (fix61).

    160x90 gray, first ``frame_count`` frames.  Returns
    analyze_frame_flicker stats or None on failure."""
    try:
        width, height = 160, 90
        proc = subprocess.run(
            [str(ffmpeg), "-hide_banner", "-v", "error", "-nostdin",
             "-protocol_whitelist", "file,pipe", "-i", str(path),
             "-vf", (f"trim=start_frame={int(start_frame)},"
                     f"scale={width}:{height},format=gray"),
             "-f", "rawvideo", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, timeout=300, check=False)
        if proc.returncode:
            return None
        fb = width * height
        count = len(proc.stdout) // fb
        if frame_count:
            count = min(count, int(frame_count))
        frames = [proc.stdout[i * fb:(i + 1) * fb]
                  for i in range(count)]
        return analyze_frame_flicker(frames)
    except Exception:
        return None


# ----------------------------------------------------------------
# fix63 single-frame glitch detection / repair + combined take QA
# ----------------------------------------------------------------

def _frame_diffs(frames):
    """Mean-abs-diff arrays d1[i]=d(i,i+1) from gray frames.

    ``frames`` is a list of equal-length bytes or a T x H x W
    array.  Returns (numpy float64 array, frame count)."""
    import numpy as np
    if frames and isinstance(frames[0], (bytes, bytearray)):
        arr = np.stack([np.frombuffer(f, dtype=np.uint8)
                        for f in frames])
    else:
        arr = np.asarray(frames)
    arr = arr.reshape(len(arr), -1).astype(np.float64)
    if len(arr) < 2:
        return np.zeros(0), len(arr), arr
    return np.abs(np.diff(arr, axis=0)).mean(axis=1), len(arr), arr


def detect_single_frame_glitches(frames):
    """Indices of single-frame go-and-return glitches (pure).

    Frame i (1..n-2) is a glitch when d(i-1,i) and d(i,i+1)
    both exceed SINGLE_FRAME_GLITCH_DIFF_MIN while the span
    d(i-1,i+1) is under half the smaller jump -- the picture
    leaves and comes back in one frame, which no real camera
    or subject motion does.  ``frames``: list of equal-length
    grayscale bytes or a T x H x W array."""
    import numpy as np
    d1, n, arr = _frame_diffs(frames)
    if n < 3:
        return []
    out = []
    for i in range(1, n - 1):
        a, b = d1[i - 1], d1[i]
        if a <= SINGLE_FRAME_GLITCH_DIFF_MIN or \
                b <= SINGLE_FRAME_GLITCH_DIFF_MIN:
            continue
        span = float(np.abs(arr[i - 1] - arr[i + 1]).mean())
        if span < SINGLE_FRAME_GLITCH_SPAN_RATIO * min(a, b):
            out.append(i)
    return out


def analyze_single_frame_glitches(frames):
    """Count-based glitch verdict for a frame stack (pure).

    ``repairable`` is False when the count is so large the
    frames cannot be isolated glitches (alternating cameras):
    repairing those would mask a broken take, so the caller
    rejects / switches filming mode instead."""
    indices = detect_single_frame_glitches(frames)
    n = len(frames)
    cap = min(SINGLE_FRAME_GLITCH_REPAIR_MAX_COUNT,
              max(4, int(SINGLE_FRAME_GLITCH_REPAIR_MAX_RATIO * n)))
    return {
        "frames_measured": n,
        "detected_count": len(indices),
        "glitch_frame_indices": indices,
        "glitch_ratio": round(len(indices) / max(1, n), 4),
        "repair_max_count": cap,
        "repairable": len(indices) <= cap,
        "diff_threshold": SINGLE_FRAME_GLITCH_DIFF_MIN,
        "span_ratio": SINGLE_FRAME_GLITCH_SPAN_RATIO,
    }


def _extract_gray_frames(path, ffmpeg, start_frame=0,
                         frame_count=None, width=160, height=90):
    """Small grayscale frames of a window, or None on failure.

    One cheap whole-window decode shared by duplicate / dark /
    flicker / glitch QA (fix63 speed: was three decodes)."""
    try:
        proc = subprocess.run(
            [str(ffmpeg), "-hide_banner", "-v", "error", "-nostdin",
             "-protocol_whitelist", "file,pipe", "-i", str(path),
             "-vf", (f"trim=start_frame={max(0, int(start_frame))},"
                     f"scale={width}:{height},format=gray"),
             "-f", "rawvideo", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, timeout=300, check=False)
        if proc.returncode:
            return None
        fb = width * height
        count = len(proc.stdout) // fb
        if frame_count:
            count = min(count, int(frame_count))
        if count < 3:
            return None
        return [proc.stdout[i * fb:(i + 1) * fb]
                for i in range(count)]
    except Exception:
        return None


def measure_single_frame_glitches(path, ffmpeg, start_frame=0,
                                  frame_count=None):
    """Glitch count over a whole take / final MP4 window.

    Cheap (160x90 gray) so it always covers the whole window,
    unlike the localised flicker check.  Indices are relative
    to ``start_frame``.  None on measurement failure."""
    frames = _extract_gray_frames(path, ffmpeg, start_frame,
                                  frame_count)
    if frames is None:
        return None
    result = analyze_single_frame_glitches(frames)
    result["window_start_frame"] = max(0, int(start_frame))
    return result


def measure_take_qa(path, ffmpeg, start_frame=0, frame_count=None,
                    kill_frames=None):
    """All take QA from ONE small-grayscale decode (fix63).

    Returns {duplicate_qa, dark_qa, flicker_qa, glitch_qa,
    qa_measure_seconds} or None when the decode failed.
    Duplicate/dark/glitch cover the whole window (cheap);
    flicker is localised to kill +-1.5s when kill frames are
    known (Qwen 1842), because that is where a jumping camera
    is visible and where the verdict matters.  Glitch indices
    are relative to ``start_frame``."""
    import numpy as np
    started = time.monotonic()
    frames = _extract_gray_frames(path, ffmpeg, start_frame,
                                  frame_count)
    if frames is None:
        return None
    d1, n, arr = _frame_diffs(frames)
    duplicates = int((d1 < 0.5).sum())
    ratio = duplicates / max(1, len(d1))
    duplicate_qa = {
        "duplicate_frames": duplicates,
        "frames_measured": n,
        "duplicate_ratio": round(ratio, 4),
        "duplicate_longest_run": _longest_duplicate_run(
            d1.tolist()),
        "effective_fps": round(FPS * (1.0 - ratio), 1)}
    step = max(1, int(round(FPS / DARK_SAMPLE_FPS)))
    dark_qa = dark_luma_stats(arr[::step].mean(axis=1).tolist())
    dark_qa["sample_fps"] = FPS / step
    dark_qa["window_start_seconds"] = round(
        max(0, int(start_frame)) / FPS, 6)
    dark_qa["window_duration_seconds"] = round(n / FPS, 6)
    # Flicker localised around kills when known.
    flicker_frames = frames
    window = "whole_take"
    if kill_frames:
        keep = sorted({i for k in kill_frames
                       for i in range(max(0, int(k) - 90),
                                      min(n, int(k) + 91))})
        if len(keep) >= 8:
            flicker_frames = [frames[i] for i in keep]
            window = "kill_pm_1.5s"
    flicker_qa = analyze_frame_flicker(flicker_frames)
    flicker_qa["window"] = window
    glitch_qa = analyze_single_frame_glitches(frames)
    glitch_qa["window_start_frame"] = max(0, int(start_frame))
    # fix73 dedup judgment basis: unique frames only (a frame
    # whose diff from the previous KEPT frame is >= 0.5).
    # Computed from the already-extracted gray frames; the
    # video itself is never time-packed.  Flicker on unique
    # frames is not diluted/inflated by duplicate runs.
    unique = [frames[0]]
    for i in range(1, n):
        if d1[i - 1] >= 0.5:
            unique.append(frames[i])
    dedup_qa = {
        "source_frames": n,
        "unique_frames": len(unique),
        "removed_ratio": round(1.0 - len(unique) / max(1, n), 4),
        "effective_fps": round(FPS * len(unique) / max(1, n), 1),
        "flicker_unique": analyze_frame_flicker(unique),
        "basis": "unique_frames_judgment_only",
    }
    return {"duplicate_qa": duplicate_qa, "dark_qa": dark_qa,
            "flicker_qa": flicker_qa, "glitch_qa": glitch_qa,
            "dedup_qa": dedup_qa,
            "qa_measure_seconds": round(
                time.monotonic() - started, 3)}


def _probe_video_shape(path, ffmpeg):
    """(width, height, fps) from `ffmpeg -i` stderr, or None."""
    try:
        proc = subprocess.run(
            [str(ffmpeg), "-hide_banner", "-nostdin",
             "-protocol_whitelist", "file,pipe", "-i", str(path)],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL, timeout=60, check=False)
        text = proc.stderr.decode("utf-8", "replace")
    except Exception:
        return None
    match = re.search(
        r"Video:.*?(\d{2,5})x(\d{2,5}).*?(\d+(?:\.\d+)?)\s*fps",
        text)
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)),
            float(match.group(3)))


def repair_single_frame_glitches(
        path, ffmpeg, indices, output=None,
        mode=GLITCH_REPAIR_DEFAULT_MODE, fps=None, verify=True):
    """Replace glitch frames by neighbour replacement.

    fix64: the default ``mode="duplicate"`` copies the
    previous frame over the glitch (近傍置換).  The old
    prev/next ``"blend"`` default ghosted two camera poses
    into one frame -- itself visible flicker -- so blend is
    now legacy opt-in only.  Repair is insurance for isolated
    glitches; it never makes a QA-failed take acceptable
    (callers still gate on remaining count / flicker).

    Streams the video through raw pipes frame by frame (one
    frame in memory), re-encodes h264 CRF12 like the take
    conversion, and copies any audio track from the original.
    Frame count and timing are unchanged.  ``indices`` are
    absolute frame numbers in ``path``.  With ``output=None``
    the file is repaired in place via a same-directory temp
    file + atomic replace; the original is untouched on any
    failure.  Returns a diagnostics dict; raises RuntimeError
    on failure so the caller can reject / switch mode instead
    of shipping a half-repaired file.

    Public API for the production/final-MP4 side: pair with
    measure_single_frame_glitches(), or use the one-call
    detect_and_repair_single_frame_glitches()."""
    import numpy as np
    from pathlib import Path as _Path
    src = _Path(path)
    wanted = sorted({int(i) for i in (indices or []) if int(i) > 0})
    result = {"detected_count": len(wanted),
              "glitch_frame_indices": wanted,
              "repaired_count": 0, "mode": mode,
              "output": str(output or src)}
    if mode not in ("blend", "duplicate"):
        raise ValueError(f"repair mode が不正です: {mode!r}")
    if not wanted:
        result["remaining_count"] = 0
        return result
    shape = _probe_video_shape(src, ffmpeg)
    if shape is None:
        raise RuntimeError(
            f"ゴミフレーム修復: 映像形状を読めません: {src}")
    width, height, probed_fps = shape
    fps = float(fps or probed_fps or FPS)
    frame_bytes = width * height * 3  # rgb24
    dst = _Path(output) if output else src.with_name(
        src.stem + ".glitch-repair" + src.suffix)
    if dst.exists():
        dst.unlink()
    decode = subprocess.Popen(
        [str(ffmpeg), "-hide_banner", "-v", "error", "-nostdin",
         "-protocol_whitelist", "file,pipe", "-i", str(src),
         "-map", "0:v:0", "-f", "rawvideo", "-pix_fmt", "rgb24",
         "-"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL)
    encode = subprocess.Popen(
        [str(ffmpeg), "-hide_banner", "-v", "error", "-nostdin",
         # fd: the rawvideo stdin pipe (ffmpeg 8 rejects it
         # under a file,pipe-only whitelist).
         "-protocol_whitelist", "file,pipe,fd",
         "-f", "rawvideo", "-pix_fmt", "rgb24",
         "-s", f"{width}x{height}", "-r", f"{fps:g}", "-i", "-",
         "-i", str(src), "-map", "0:v:0", "-map", "1:a?",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "12",
         "-pix_fmt", "yuv420p", "-r", f"{fps:g}",
         "-fps_mode", "cfr", "-c:a", "copy",
         "-colorspace", "bt709", "-color_primaries", "bt709",
         "-color_trc", "bt709", str(dst)],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE)
    wanted_set = set(wanted)
    repaired = 0
    started = time.monotonic()
    try:
        prev = None
        pending = None  # (index, frame) held one frame back
        index = -1
        while True:
            frame = decode.stdout.read(frame_bytes)
            if len(frame) < frame_bytes:
                break
            index += 1
            if pending is not None:
                p_index, p_frame = pending
                if p_index in wanted_set and prev is not None:
                    if mode == "blend":
                        blended = ((np.frombuffer(
                            prev, dtype=np.uint8).astype(np.uint16)
                            + np.frombuffer(
                                frame, dtype=np.uint8).astype(
                                    np.uint16)) // 2)
                        p_frame = blended.astype(np.uint8).tobytes()
                    else:
                        p_frame = prev
                    repaired += 1
                encode.stdin.write(p_frame)
                # prev for the next repair is the ORIGINAL
                # previous frame, not the repaired copy.
                prev = pending[1]
                pending = None
            pending = (index, frame)
        if pending is not None:
            # Last frame cannot be a detected glitch (needs a
            # next neighbour); write it unchanged.
            encode.stdin.write(pending[1])
        encode.stdin.close()
        encode.wait(timeout=1200)
        decode.wait(timeout=1200)
    except Exception:
        for proc in (decode, encode):
            try:
                proc.kill()
            except Exception:
                pass
        try:
            dst.unlink()
        except OSError:
            pass
        raise
    if encode.returncode or not dst.is_file() \
            or dst.stat().st_size <= 0:
        try:
            dst.unlink()
        except OSError:
            pass
        detail = encode.stderr.read().decode(
            "utf-8", "replace")[-300:] if encode.stderr else ""
        raise RuntimeError(
            "ゴミフレーム修復の再エンコードに失敗しました: "
            + detail)
    if output is None:
        dst.replace(src)
    result["repaired_count"] = repaired
    result["repair_seconds"] = round(time.monotonic() - started, 3)
    if verify:
        check = measure_single_frame_glitches(
            output or src, ffmpeg)
        result["remaining_count"] = (
            check["detected_count"] if check else None)
        result["verify"] = check
    return result


def detect_and_repair_single_frame_glitches(
        path, ffmpeg, start_frame=0, frame_count=None,
        mode=GLITCH_REPAIR_DEFAULT_MODE):
    """One-call glitch detect + repair for a take / final MP4.

    fix64: repair defaults to neighbour replacement
    (``mode="duplicate"``, previous frame copied), never the
    ghosting prev/next blend.  Public API for production:
    measure the whole window cheaply, repair in place when
    the count is repairable,
    and return the QA dict to record in diagnostics
    ({detected_count, repaired_count, remaining_count,
    repairable, ...}).  Raises RuntimeError when glitches are
    present but unrepairable or remain after repair, so the
    caller switches mode / holds instead of shipping them;
    returns a zero-count dict when clean.  ``start_frame`` /
    ``frame_count`` limit detection to a window; repair
    indices are shifted to absolute frame numbers."""
    qa = measure_single_frame_glitches(
        path, ffmpeg, start_frame=start_frame,
        frame_count=frame_count)
    if qa is None:
        raise RuntimeError(
            "単発ゴミフレーム検査が測れなかったため採用しません")
    if not qa["detected_count"]:
        qa.update(repaired_count=0, remaining_count=0, mode=mode)
        return qa
    if not qa["repairable"]:
        raise RuntimeError(
            f"単発ゴミフレームが{qa['detected_count']}枚と多すぎて"
            "修復では隠せません（カメラ競合の疑い）")
    absolute = [i + qa["window_start_frame"]
                for i in qa["glitch_frame_indices"]]
    repair = repair_single_frame_glitches(
        path, ffmpeg, absolute, mode=mode)
    qa.update(repaired_count=repair["repaired_count"],
              remaining_count=repair.get("remaining_count"),
              repair_seconds=repair.get("repair_seconds"),
              mode=mode)
    if qa["remaining_count"]:
        raise RuntimeError(
            f"ゴミフレーム修復後も{qa['remaining_count']}枚"
            "残っています")
    return qa
