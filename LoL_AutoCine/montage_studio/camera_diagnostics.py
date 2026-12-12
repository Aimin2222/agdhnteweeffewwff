"""Camera smoothness diagnostics (Aimin 2026-12-12).

The 3D camera still looks jerky and nobody could tell why from the
log alone, so every production now writes a diagnostics JSON next
to the MP4 (and in the .autocine root): per filmed shot, the API
send cadence and its variance, response latency, event time
offset, camera offset/rotation step sizes, angular speed, an
estimate of duplicated/dropped frames, and playback-speed
changes -- plus a plain-Japanese suspected-cause judgment.

Pure logic: build_report(plan, captures) reads the manifest plan
and capture QA rows (which may carry director samples recorded by
core.camera.CameraDirector.diagnostics()).  No media access.
"""
from __future__ import annotations

import json
import math
import statistics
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
    if not causes:
        if d:
            causes.append(
                "測定値に大きな異常はありません。ガクつきは録画と3Dの"
                "切り替わり（角度差・クロスフェード）か、対象自体の"
                "動きの可能性が高いです。")
        else:
            causes.append(
                "撮影時のAPI測定値が記録されていません（旧撮影素材の"
                "再利用など）。次回撮影時に測定値が入ります。")
    return causes


def build_report(plan, captures):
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
        }
        entry["suspected_causes_ja"] = _suspected_causes(entry) \
            if filmed else ["3D撮影していないショットです（録画映像のまま）。"]
        shots.append(entry)
    filmed = [s for s in shots if s["filmed_3d"]]
    return {
        "schema": SCHEMA,
        "説明": "3Dカメラのガクガク原因を特定するための測定値です。"
                "suspected_causes_ja が疑わしい原因の自動判定です。",
        "filmed_shots": len(filmed),
        "total_shots": len(shots),
        "shots": shots,
    }


def write_report(path, plan, captures):
    """Write the diagnostics JSON; returns the report dict."""
    report = build_report(plan, captures)
    Path(path).write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    return report
